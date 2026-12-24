"""Archive bucket discovery: parse, filter, dedupe and summarise (no Splunk imports).

Archive layout (written by org_frozen_app or coldToFrozenDir):

    {archive_root}/{index}/{bucket_name}/rawdata/journal.*
        (+ rawdata/l1Hashes_<id>_<guid>.dat and l2Hash_<id>_<guid>.dat when data integrity is on)

Bucket names follow Splunk's ``db_<latest>_<earliest>_<localid>[_<guid>]``
(``rb_`` for replicated copies). Times are epoch seconds.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

INDEX_RE = re.compile(r"^[a-z0-9_][a-z0-9_-]{0,79}$")
BUCKET_RE = re.compile(r"^(db|rb)_(\d{1,12})_(\d{1,12})_(\d{1,10})(?:_([0-9A-Fa-f-]{36}))?$")
# Entries reported as invalid when they cannot be restored: directories that look like a
# bucket. Anything else in an archived index directory (notes.txt, tmp/) is ignored.
BUCKET_LIKE_RE = re.compile(r"^(db|rb)_")
NOT_A_BUCKET_NAME = "not a bucket name"
NEWEST_BEFORE_OLDEST = "newest < oldest"
NO_JOURNAL = "no rawdata journal"
SYMLINKED = "symlink, not followed"
L2HASH_PREFIX = "l2Hash"


class UnsafePathError(ValueError):
    """A path would resolve outside its allowed root."""


@dataclass(frozen=True)
class BucketName:
    name: str
    kind: str
    latest: int
    earliest: int
    local_id: int
    guid: Optional[str]

    @property
    def key(self) -> Tuple[int, int, int, Optional[str]]:
        """Identity shared by every replicated copy of the same bucket."""
        return (self.earliest, self.latest, self.local_id, self.guid)


@dataclass(frozen=True)
class Bucket:
    index: str
    bucket: BucketName
    path: Path
    size: int
    has_l2hash: bool

    @property
    def name(self) -> str:
        return self.bucket.name


def is_valid_index(name: str) -> bool:
    return bool(INDEX_RE.match(name))


def _parse(name: str) -> Optional[BucketName]:
    m = BUCKET_RE.match(name)
    if not m:
        return None
    kind, latest, earliest, local_id, guid = m.groups()
    # GUIDs compare case-insensitively (Splunk writes them upper case; a copy may not):
    # upper here so identity keys and bucket IDs agree. name keeps the entry's spelling.
    guid = guid.upper() if guid else None
    return BucketName(name, kind, int(latest), int(earliest), int(local_id), guid)


def parse_bucket_name(name: str) -> Optional[BucketName]:
    """Return the parsed bucket name, or None if it is not a valid Splunk bucket name.

    db_<newest>_<oldest>_... with newest < oldest is invalid: Splunk does not load such a
    bucket from thaweddb (verified on 9.4.8), so restoring it would only look successful.
    """
    parsed = _parse(name)
    if parsed is None or parsed.latest < parsed.earliest:
        return None
    return parsed


def has_bucket_name_syntax(name: str) -> bool:
    """True for any db_/rb_ name the regex accepts, including newest < oldest.

    Only for removing what is already in thaweddb (e.g. a bad bucket an earlier version
    restored): the regex alone keeps the name a safe single path component.
    """
    return BUCKET_RE.match(name) is not None


def bucket_name_problem(name: str) -> Optional[str]:
    """Why name is not a valid bucket name (NOT_A_BUCKET_NAME, NEWEST_BEFORE_OLDEST), or None."""
    parsed = _parse(name)
    if parsed is None:
        return NOT_A_BUCKET_NAME
    if parsed.latest < parsed.earliest:
        return NEWEST_BEFORE_OLDEST
    return None


def overlaps(b: BucketName, earliest: int, latest: int) -> bool:
    """True when the bucket's time span intersects [earliest, latest]."""
    return b.latest >= earliest and b.earliest <= latest


def safe_child(root: Path, name: str) -> Path:
    """Return root/name, refusing anything that is not a direct, real child of root."""
    if not name or name in (".", "..") or os.sep in name or (os.altsep and os.altsep in name):
        raise UnsafePathError("invalid path component: %r" % name)
    child = root / name
    if child.is_symlink():
        raise UnsafePathError("symlink not allowed: %s" % child)
    if child.resolve().parent != root.resolve():
        raise UnsafePathError("path escapes root: %s" % child)
    return child


def dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(str(path)):
        for f in files:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total += os.path.getsize(fp)
    return total


def has_l2hash(rawdata: Path) -> bool:
    """True when rawdata holds Splunk's data-integrity hash file, l2Hash_<id>_<guid>.dat.

    Only a regular file counts (lstat: a symlink never does).
    """
    try:
        with os.scandir(str(rawdata)) as it:
            return any(
                e.name.startswith(L2HASH_PREFIX) and e.is_file(follow_symlinks=False) for e in it
            )
    except OSError:
        return False


def has_symlink(path: Path) -> bool:
    for dirpath, dirs, files in os.walk(str(path)):
        for entry in dirs + files:
            if os.path.islink(os.path.join(dirpath, entry)):
                return True
    return False


def dedupe(buckets: Iterable[Bucket]) -> List[Bucket]:
    """Keep one copy per bucket identity, preferring db_ over rb_. Sorted by time."""
    best: Dict[Tuple[int, int, int, Optional[str]], Bucket] = {}
    for b in buckets:
        cur = best.get(b.bucket.key)
        if cur is None or (cur.bucket.kind == "rb" and b.bucket.kind == "db"):
            best[b.bucket.key] = b
    return sorted(best.values(), key=lambda b: (b.bucket.earliest, b.bucket.latest, b.name))


def list_indexes(archive_root: Path) -> List[str]:
    """Index directory names under archive_root (invalid names and symlinks skipped)."""
    if not archive_root.is_dir():
        raise FileNotFoundError("archive_root is not a directory: %s" % archive_root)
    return sorted(
        e.name
        for e in archive_root.iterdir()
        if e.is_dir() and not e.is_symlink() and is_valid_index(e.name)
    )


def scan_index(
    archive_root: Path,
    index: str,
    earliest: Optional[int] = None,
    latest: Optional[int] = None,
) -> Tuple[List[Bucket], List[Tuple[str, str]]]:
    """Return (deduped buckets, invalid entries as (name, reason)) for one archived index.

    With earliest and latest, buckets outside that range are dropped by name, before any of
    their files are read. Sizes (a stat of every file) are computed last, and only for the
    buckets that remain after the time filter and dedupe.

    Invalid entries are the bucket-like ones (db_/rb_ names) that cannot be restored: a
    symlink, a name that does not parse or has newest < oldest (whatever the time range: its
    span is unknown or wrong), or a bucket in range without a rawdata journal. Other entries
    (files such as notes.txt, other directories) are ignored, not reported.
    """
    if not is_valid_index(index):
        raise ValueError("invalid index name: %r" % index)
    index_dir = safe_child(archive_root, index)
    if not index_dir.is_dir():
        return [], []
    found: List[Bucket] = []
    invalid: List[Tuple[str, str]] = []
    for entry in index_dir.iterdir():
        if not BUCKET_LIKE_RE.match(entry.name):
            continue
        if entry.is_symlink():
            invalid.append((entry.name, SYMLINKED))
            continue
        if not entry.is_dir():
            continue
        parsed = parse_bucket_name(entry.name)
        if parsed is None:
            invalid.append((entry.name, bucket_name_problem(entry.name) or NOT_A_BUCKET_NAME))
            continue
        if earliest is not None and latest is not None and not overlaps(parsed, earliest, latest):
            continue
        rawdata = entry / "rawdata"
        if not rawdata.is_dir() or not any(rawdata.glob("journal*")):
            invalid.append((entry.name, NO_JOURNAL))
            continue
        found.append(
            Bucket(
                index=index,
                bucket=parsed,
                path=entry,
                size=0,  # filled in below, for the buckets that are kept
                has_l2hash=has_l2hash(rawdata),
            )
        )
    kept = [replace(b, size=dir_size(b.path)) for b in dedupe(found)]
    return kept, sorted(invalid)


def summarise_names(archive_root: Path, index: str) -> Dict[str, object]:
    """Summary row of an archived index from its directory listing alone (bytes is None).

    No bucket is opened: only entry names and their directory type (from readdir, no
    follow of links). db_/rb_ copies count once. Unlike scan_index it cannot see whether a
    bucket has a journal, so it may count an incomplete bucket directory.
    """
    if not is_valid_index(index):
        raise ValueError("invalid index name: %r" % index)
    index_dir = safe_child(archive_root, index)
    keys = set()
    if index_dir.is_dir():
        with os.scandir(str(index_dir)) as it:
            for e in it:
                parsed = parse_bucket_name(e.name)
                if parsed is not None and e.is_dir(follow_symlinks=False):
                    keys.add(parsed.key)
    return {
        "index": index,
        "buckets": len(keys),
        "earliest": min((k[0] for k in keys), default=None),
        "latest": max((k[1] for k in keys), default=None),
        "bytes": None,
    }


def summarise(index: str, buckets: List[Bucket]) -> Dict[str, object]:
    """One summary row for an archived index."""
    return {
        "index": index,
        "buckets": len(buckets),
        "earliest": min((b.bucket.earliest for b in buckets), default=None),
        "latest": max((b.bucket.latest for b in buckets), default=None),
        "bytes": sum(b.size for b in buckets),
    }


ABSENT, THAWED, CONFLICT = "absent", "thawed", "conflict"


def is_rebuilt(path: Path) -> bool:
    """True when a bucket directory holds a non-empty regular *.tsidx file.

    `splunk rebuild` writes them; the app renames a bucket into thaweddb only after a rebuild,
    so a bucket directory without one was put there by hand or is half-made.
    """
    try:
        with os.scandir(str(path)) as it:
            for e in it:
                if e.name.endswith(".tsidx") and e.is_file(follow_symlinks=False):
                    if e.stat(follow_symlinks=False).st_size > 0:
                        return True
    except OSError:
        return False
    return False


def thawed_by_key(thawed_dir: Path) -> Dict[Tuple[int, int, int, Optional[str]], List[str]]:
    """Every entry in thaweddb with a bucket name (of any file type), grouped by identity."""
    found: Dict[Tuple[int, int, int, Optional[str]], List[str]] = {}
    if not thawed_dir.is_dir():
        return found
    for e in thawed_dir.iterdir():
        parsed = parse_bucket_name(e.name)
        if parsed is not None:
            found.setdefault(parsed.key, []).append(e.name)
    return found


def thawed_state(
    thawed_dir: Path,
    b: BucketName,
    by_key: Dict[Tuple[int, int, int, Optional[str]], List[str]],
) -> Tuple[str, str]:
    """(state, reason) of an archived bucket against thaweddb, by identity rather than name.

    db_X and rb_X are the same bucket, so either one in thaweddb means the other is thawed.
    ABSENT: restore it. THAWED: a rebuilt copy is there, skip it. CONFLICT: something with that
    identity is there but is a symlink, not a directory, or not rebuilt; refuse to touch it.
    """
    names = by_key.get(b.key)
    if not names:
        return ABSENT, ""
    name = b.name if b.name in names else sorted(names)[0]
    path = thawed_dir / name
    if path.is_symlink():
        return CONFLICT, "%s in thaweddb is a symlink; move it away" % name
    if not path.is_dir():
        return CONFLICT, "%s in thaweddb exists but is not a directory; move it away" % name
    if not is_rebuilt(path):
        return CONFLICT, "%s in thaweddb exists but is not rebuilt; move it away" % name
    if name == b.name:
        return THAWED, "already thawed"
    return THAWED, "already thawed as %s" % name


def thawed_names(thawed_dir: Path) -> Set[str]:
    """Bucket directory names already present in a thaweddb."""
    if not thawed_dir.is_dir():
        return set()
    return {e.name for e in thawed_dir.iterdir() if parse_bucket_name(e.name) and e.is_dir()}
