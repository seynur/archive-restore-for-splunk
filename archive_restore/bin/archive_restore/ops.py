"""Restore / delete operations on a thaweddb. No Splunk SDK imports.

Processes run only through run(): argv list, timeout, output cap, never a shell.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from . import buckets as bk
from .buckets import Bucket, has_bucket_name_syntax, has_symlink, parse_bucket_name, safe_child
from .config import MinFree, Settings
from .log import kv_fields

STAGING_DIR = ".archive_restore_staging"
MAX_OUTPUT = 64 * 1024
TIMEOUT_RC = 124
_INTEGRITY_RE = re.compile(r"succeeded=(\d+),\s*failed=(\d+)")
_HOT_RE = re.compile(r"^hot_v1_(\d{1,10})$")
# A bucket restored while check_integrity is on but that carries no l2Hash file: it is
# restored (the archive may predate data integrity), but never silently.
RESTORED_UNVERIFIED = "restored_unverified"
UNVERIFIED_REASON = "no l2Hash file; integrity not verified"
# An index with nothing to restore in the selected time range: information, not a failure.
NO_BUCKETS = "no_buckets"
# A bucket-like archive entry that cannot be restored (bad name, no journal, symlink).
INVALID = "invalid"
# Splunk's bucket identity within an index is id~guid; a guid-less bucket name (db_..._<id>,
# hot_v1_<id>) belongs to this instance, so it carries the instance's own GUID.
BucketId = Tuple[int, str]
GUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)


class PreflightError(RuntimeError):
    """A run-level check failed; nothing was changed."""


class RestoreBusy(PreflightError):
    """Another restore or delete holds the lock."""


# Where this instance sits, as the front ends detect it (splunk_ctx / local_ctx).
STANDALONE, CLUSTER_PEER, SEARCH_HEAD, CLUSTER_MANAGER = (
    "standalone",
    "cluster_peer",
    "search_head",
    "cluster_manager",
)
NOT_SUPPORTED = "indexer clusters are not supported; restore on a standalone indexer"


def check_instance(role: str) -> None:
    """Fail closed unless this is a standalone indexer, the only scope of SPEC-001.

    A cluster peer is refused because thawed buckets are never replicated. A search head or
    cluster manager is refused because data would land where nothing searches it.
    """
    if role == STANDALONE:
        return
    if role == CLUSTER_PEER:
        raise PreflightError(
            "this instance is an indexer cluster peer and thawed buckets are not replicated; "
            + NOT_SUPPORTED
        )
    if role in (SEARCH_HEAD, CLUSTER_MANAGER):
        raise PreflightError(
            "this instance is a %s, not an indexer; %s" % (role.replace("_", " "), NOT_SUPPORTED)
        )
    raise PreflightError("unknown instance role %r; %s" % (role, NOT_SUPPORTED))


def combine_roles(*roles: str) -> str:
    """One role from several independent sources; any non-standalone answer wins.

    The search command asks both splunkd (server/info server_roles) and server.conf
    ([clustering] mode via btool). Either source alone can miss a role, so a restore is
    allowed only when every source says standalone (fail closed).
    """
    if not roles:
        raise PreflightError("instance role unknown; " + NOT_SUPPORTED)
    for role in roles:
        if role != STANDALONE:
            return role
    return STANDALONE


@dataclass(frozen=True)
class Instance:
    """What a restore needs to know about this Splunk instance (from REST or btool).

    role: STANDALONE, CLUSTER_PEER, ...; min_free: server.conf [diskUsage] minFreeSpace;
    guid: this instance's GUID (server/info guid, or etc/instance.cfg [general] guid).
    """

    role: str
    min_free: MinFree
    guid: str


def parse_guid(raw: Optional[str]) -> str:
    """Validate an instance GUID (fails closed); returned upper-case like bucket names."""
    value = str(raw or "").strip()
    if not GUID_RE.match(value):
        raise PreflightError("cannot determine this instance's GUID (got %r)" % value)
    return value.upper()


class StepError(RuntimeError):
    """One bucket step failed; other buckets continue."""


@dataclass
class IndexPlan:
    index: str
    thawed_dir: Path
    buckets: List[Bucket]
    # homePath and coldPath: checked for bucket IDs a restore would duplicate.
    live_dirs: List[Path]
    # Bucket-like archive entries that cannot be restored, as (name, reason): reported only.
    invalid: List[Tuple[str, str]] = field(default_factory=list)
    # Set by preflight: bucket name -> why its bucket ID conflicts. Those buckets fail alone.
    id_conflicts: Dict[str, str] = field(default_factory=dict)


def run(argv: List[str], timeout: int, max_output: int = MAX_OUTPUT) -> Tuple[int, str]:
    """Run argv (no shell). Return (rc, combined output capped to max_output chars).

    The child runs in its own process group. A timeout, or SIGTERM to this process (search
    cancelled), kills the whole group so no `splunk` grandchild outlives the lock.
    A timeout returns rc 124.
    """
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True
    )
    main = threading.current_thread() is threading.main_thread()
    if main:

        def _on_term(signum: int, _frame: object) -> None:
            _kill_group(proc)
            sys.exit(128 + signum)

        previous = signal.signal(signal.SIGTERM, _on_term)
    try:
        out, _ = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        out, _ = proc.communicate()
        rc = TIMEOUT_RC
    except BaseException:
        # Ctrl+C (KeyboardInterrupt), SystemExit from _on_term, anything else: the child is in
        # its own session, so SIGINT never reached it. Kill and reap the group before the
        # caller's cleanup removes the staging copy and the lock is released.
        _kill_group(proc)
        proc.communicate()
        raise
    finally:
        if main:
            signal.signal(signal.SIGTERM, previous)
    text = (out or b"").decode("utf-8", "replace")
    if len(text) > max_output:
        text = text[:max_output] + "...[truncated]"
    return rc, text.strip()


def _kill_group(proc: "subprocess.Popen[bytes]") -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def splunk_bin() -> str:
    return os.path.join(os.environ.get("SPLUNK_HOME", "/opt/splunk"), "bin", "splunk")


def lock_path() -> Path:
    return Path(
        os.environ.get("SPLUNK_HOME", "/opt/splunk"), "var", "run", "splunk", "archive_restore.lock"
    )


# --- one run per request ---------------------------------------------------------------
#
# A dashboard can dispatch the same search two or three times within milliseconds (seen in
# _audit on 9.4.8). Each request has a fingerprint and an arrival time. Copies of one request
# (same fingerprint, arrived within DUPLICATE_WINDOW of each other) wait for each other on a
# per-fingerprint slot lock instead of failing on the run lock, and the later copies return
# the first copy's rows, however long that run took. The same request arriving later is a
# deliberate repeat: it is busy while the first runs, and runs for real after it.

DUPLICATE_WINDOW = 5.0  # seconds between the arrivals of two copies of one dispatch
DUPLICATE_WAIT = 3600  # seconds a copy waits for the first copy's run to end
RESULT_KEEP = 600  # stored results older than this are removed (housekeeping only)
_SLOT_POLL = 0.2
_SLOT_KEEP = 86400  # slot lock files unused for longer are removed
_FP_RE = re.compile(r"^[0-9a-f]{64}$")
_STORE_MUTEX = "results.mutex"  # guards every read and write of stored results


def state_dir() -> Path:
    return Path(
        os.environ.get("SPLUNK_HOME", "/opt/splunk"), "var", "run", "splunk", "archive_restore"
    )


def _state_dir() -> Path:
    """state_dir(), created 0700; a symlink or non-directory there fails closed."""
    d = state_dir()
    d.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(str(d), 0o700)
    except FileExistsError:
        pass
    if d.is_symlink() or not d.is_dir():
        raise PreflightError("%s is not a real directory; move it away" % d)
    return d


def request_fingerprint(**parts: object) -> str:
    """sha256 of the request's parts (user, action, indexes, times, options)."""
    text = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _open_nofollow(path: Path, flags: int) -> int:
    return os.open(str(path), flags | os.O_NOFOLLOW, 0o600)


def _check_fp(fp: str) -> None:
    if not _FP_RE.match(fp):
        raise ValueError("invalid request fingerprint")


def is_copy(arrived: float, first: float) -> bool:
    """True when two requests with one fingerprint arrived close enough to be one dispatch."""
    return abs(arrived - first) <= DUPLICATE_WINDOW


def _holder_arrival(path: Path) -> Optional[float]:
    """Arrival time the slot's holder wrote into its slot file, if it has yet."""
    try:
        fd = _open_nofollow(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        text = os.read(fd, 64).decode("ascii", "replace").strip()
    finally:
        os.close(fd)
    try:
        return float(text)
    except ValueError:
        return None


@contextmanager
def request_slot(fp: str, arrived: float, wait: Optional[float] = None) -> Iterator[None]:
    """Hold the slot of one request, and write its arrival time into the slot file.

    A copy (see is_copy) waits, up to wait seconds, for the holder. The same request arriving
    later is a deliberate repeat: RestoreBusy, as for any other request while one runs.
    """
    _check_fp(fp)
    wait = DUPLICATE_WAIT if wait is None else wait
    path = _state_dir() / (fp + ".lock")
    fd = _open_nofollow(path, os.O_RDWR | os.O_CREAT)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                holder = _holder_arrival(path)  # None until the holder has written it
                if holder is not None and not is_copy(arrived, holder):
                    raise RestoreBusy(
                        "another archive restore or delete is in progress (the same request, "
                        "started earlier)"
                    ) from None
                if time.monotonic() >= deadline:
                    raise RestoreBusy(
                        "the same request is still running (waited %ds); its results will be "
                        "in archive_restore.log" % wait
                    ) from None
                time.sleep(_SLOT_POLL)
        os.ftruncate(fd, 0)
        os.pwrite(fd, ("%.6f" % arrived).encode("ascii"), 0)
        os.utime(fd)  # in use: keep it out of the clean-up of old slot files
        try:
            yield
        finally:
            os.ftruncate(fd, 0)  # no arrival time outlives its holder
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def _results_locked() -> Iterator[Path]:
    """The state directory, with the store mutex held (blocking; every holder is brief)."""
    d = _state_dir()
    fd = _open_nofollow(d / _STORE_MUTEX, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield d
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def prune_state() -> None:
    """Housekeeping: remove old stored results and unused slot files.

    A stored result is only ever replayed to a copy, which reads it as soon as the first run
    ends, so results older than RESULT_KEEP are of no use. A slot file is removed only when
    unused for _SLOT_KEEP and not locked by anyone (non-blocking flock first).
    """
    now = time.time()
    with _results_locked() as d:
        for e in os.scandir(str(d)):
            try:
                age = now - e.stat(follow_symlinks=False).st_mtime
                if e.name.endswith((".json", ".json.tmp")) and age > RESULT_KEEP:
                    os.unlink(e.path)
                elif e.name.endswith(".lock") and age > _SLOT_KEEP:
                    _unlink_if_unlocked(Path(e.path))
            except FileNotFoundError:
                pass


def _unlink_if_unlocked(path: Path) -> None:
    try:
        fd = _open_nofollow(path, os.O_RDWR)
    except OSError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # a request holds or waits on it
        os.unlink(str(path))
    finally:
        os.close(fd)


def store_result(fp: str, arrived: float, rows: List[Dict[str, object]]) -> None:
    """Store a finished run's rows, with its arrival time, for its copies (see is_copy)."""
    _check_fp(fp)
    data = json.dumps(
        {"fingerprint": fp, "arrived": arrived, "finished": time.time(), "rows": rows},
        default=str,
    )
    with _results_locked() as d:
        tmp, final = d / (fp + ".json.tmp"), d / (fp + ".json")
        fd = _open_nofollow(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        with os.fdopen(fd, "w") as fh:
            fh.write(data)
        os.replace(str(tmp), str(final))


def load_result(fp: str, arrived: float) -> Optional[List[Dict[str, object]]]:
    """The stored rows of this request, if this request is a copy of the run that stored them.

    Read under the store mutex. Anything unreadable, malformed, for another request, or from a
    run that did not arrive within DUPLICATE_WINDOW of this one is ignored: the request then
    runs for real.
    """
    if not _FP_RE.match(fp):
        return None
    try:
        with _results_locked() as d:
            fd = _open_nofollow(d / (fp + ".json"), os.O_RDONLY)
            with os.fdopen(fd) as fh:
                data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("fingerprint") != fp:
        return None
    first, rows = data.get("arrived"), data.get("rows")
    if not isinstance(first, (int, float)) or not isinstance(rows, list):
        return None
    if not is_copy(arrived, first):
        return None
    if not all(isinstance(r, dict) and set(r) == set(ROW_FIELDS) for r in rows):
        return None
    return rows


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Non-blocking exclusive lock; raises RestoreBusy when held elsewhere."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RestoreBusy("another archive restore or delete is in progress") from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def clear_stale_staging(thawed_dir: Path) -> List[str]:
    """Remove what interrupted runs left in thaweddb/.archive_restore_staging. Returns names.

    Call only under the run lock: then no other run owns anything there. Only real
    directories with a bucket name, directly under the real staging directory, are removed
    (rmtree never follows the links inside). A symlinked or non-directory staging path fails
    closed; symlinks and other entries inside are left alone.
    """
    staging_root = thawed_dir / STAGING_DIR
    if not os.path.lexists(str(staging_root)):
        return []
    if staging_root.is_symlink() or not staging_root.is_dir():
        raise PreflightError("%s is not a real directory; remove it by hand" % staging_root)
    real_root = os.path.realpath(str(staging_root))
    removed = []
    for entry in sorted(staging_root.iterdir()):
        if not has_bucket_name_syntax(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        if os.path.dirname(os.path.realpath(str(entry))) != real_root:
            continue
        shutil.rmtree(str(entry))
        removed.append(entry.name)
    if not any(staging_root.iterdir()):
        staging_root.rmdir()
    return removed


def check_outside_archive(archive_root: Path, thawed_dirs: Iterable[Path]) -> None:
    """Fail closed when a thaweddb and the archive overlap (one inside the other, or the same).

    Restore and delete write only under thaweddb; this keeps those writes out of the archive
    whatever thawedPath or archive_root say. Compared by real path, so links cannot hide it.
    """
    root = Path(os.path.realpath(str(archive_root)))
    for t in thawed_dirs:
        real = Path(os.path.realpath(str(t)))
        if real == root or root in real.parents or real in root.parents:
            raise PreflightError(
                "thaweddb %s and archive_root %s overlap; the archive must never be written"
                % (t, archive_root)
            )


def pending_buckets(plan: IndexPlan) -> List[Bucket]:
    """The plan's buckets that a run would really restore: nothing with their identity is in
    thaweddb yet and their bucket ID is free (see id_conflicts). Thawed ones are skipped and
    conflicting ones fail, so neither is counted."""
    by_key = bk.thawed_by_key(plan.thawed_dir)
    return [
        b
        for b in plan.buckets
        if bk.thawed_state(plan.thawed_dir, b.bucket, by_key)[0] == bk.ABSENT
        and b.name not in plan.id_conflicts
    ]


def preflight(
    plans: Iterable[IndexPlan], settings: Settings, instance: Instance, dry_run: bool = False
) -> None:
    """Find per-bucket ID conflicts, then fail closed on caps, missing thaweddb or space.

    Bucket ID conflicts do not reject the run: they are stored on each plan (id_conflicts)
    and those buckets fail alone. Free space must cover size x space_factor and still leave
    server.conf minFreeSpace, below which Splunk stops indexing on that partition; it is
    checked only for partitions that really get data, and not in a dry run, which writes
    nothing. Call it under the run lock.
    """
    plans = list(plans)
    for p in plans:
        p.id_conflicts = id_conflicts(p, instance.guid)
    pending_by_plan = [pending_buckets(p) for p in plans]
    pending = [b for bs in pending_by_plan for b in bs]
    count = len(pending)
    size = sum(b.size for b in pending)
    if count > settings.max_buckets_per_run:
        raise PreflightError(
            "%d buckets to restore, max_buckets_per_run is %d; narrow the time range"
            % (count, settings.max_buckets_per_run)
        )
    if size > settings.max_bytes_per_run:
        raise PreflightError(
            "%d bytes to restore, max_bytes_per_run is %d; narrow the time range"
            % (size, settings.max_bytes_per_run)
        )
    needed: Dict[int, int] = {}
    paths: Dict[int, Path] = {}
    for p, pending in zip(plans, pending_by_plan):
        if not p.thawed_dir.is_dir():
            raise PreflightError(
                "thaweddb for index %s does not exist: %s" % (p.index, p.thawed_dir)
            )
        if not pending:
            continue  # nothing is written to this thaweddb
        dev = os.stat(str(p.thawed_dir)).st_dev
        needed[dev] = needed.get(dev, 0) + int(sum(b.size for b in pending) * settings.space_factor)
        paths.setdefault(dev, p.thawed_dir)
    if dry_run:
        return
    for dev, need in needed.items():
        usage = shutil.disk_usage(str(paths[dev]))
        min_free = instance.min_free
        floor = min_free.bytes_for(usage.total)
        if usage.free - need < floor:
            raise PreflightError(
                "need ~%d bytes free under %s (size x space_factor) plus minFreeSpace %s "
                "(%d bytes), only %d available" % (need, paths[dev], min_free, floor, usage.free)
            )


def _bucket_id(local_id: int, guid: Optional[str], local_guid: str) -> BucketId:
    return (local_id, (guid or local_guid).upper())


def _bucket_id_text(bid: BucketId) -> str:
    return "%d~%s" % bid


def _ids_in(directory: Path, local_guid: str) -> Dict[BucketId, Path]:
    """Bucket IDs (id, guid) used in one index directory, hot buckets included."""
    found: Dict[BucketId, Path] = {}
    if not directory.is_dir():
        return found
    for e in directory.iterdir():
        parsed = parse_bucket_name(e.name)
        if parsed is not None:
            found.setdefault(_bucket_id(parsed.local_id, parsed.guid, local_guid), e)
            continue
        m = _HOT_RE.match(e.name)
        if m:
            # hot_v1_<id> is always this instance's own bucket.
            found.setdefault(_bucket_id(int(m.group(1)), None, local_guid), e)
    return found


ID_SHARED = "Splunk needs bucket IDs to be unique in an index"


def id_conflicts(
    plan: IndexPlan, local_guid: str, buckets: Optional[List[Bucket]] = None
) -> Dict[str, str]:
    """Archived buckets whose bucket ID would clash, as {name: reason}. Each fails alone.

    Splunk keys buckets by index~id~guid, and a guid-less name gets this instance's GUID: on
    restart it disables one of two buckets with the same key ("Detecting bucket ID
    conflicts", DISABLED-<name>; verified on 9.4.8). So a guid-less archived bucket conflicts
    with a local bucket named with this GUID or hot_v1_<id>, an archived bucket with this
    GUID conflicts with guid-less local ones, and the same id with another GUID does not.
    A clash is an ID used under another name in homePath, coldPath or thaweddb, or two
    archived buckets of the selection with one ID: then both fail, as which one is right
    cannot be told. Only buckets that would be restored are checked (buckets, default: those
    of the plan not thawed yet): a bucket whose own identity is already thawed is skipped,
    so not a conflict.
    """
    if buckets is None:
        by_key = bk.thawed_by_key(plan.thawed_dir)
        buckets = [
            b
            for b in plan.buckets
            if bk.thawed_state(plan.thawed_dir, b.bucket, by_key)[0] == bk.ABSENT
        ]
    existing: Dict[BucketId, Path] = {}
    for d in list(plan.live_dirs) + [plan.thawed_dir]:
        for bid, path in _ids_in(d, local_guid).items():
            existing.setdefault(bid, path)
    by_id: Dict[BucketId, List[str]] = {}
    for b in buckets:
        by_id.setdefault(_bucket_id(b.bucket.local_id, b.bucket.guid, local_guid), []).append(
            b.name
        )
    out: Dict[str, str] = {}
    for bid, names in by_id.items():
        if bid in existing:
            for n in names:
                out[n] = "bucket ID %s is already used by %s; %s" % (
                    _bucket_id_text(bid),
                    existing[bid],
                    ID_SHARED,
                )
        elif len(names) > 1:
            for n in names:
                others = ", ".join(o for o in names if o != n)
                out[n] = "bucket ID %s is shared with archived bucket %s; %s" % (
                    _bucket_id_text(bid),
                    others,
                    ID_SHARED,
                )
    return out


_SEVERE_RE = re.compile(r"\b(ERROR|FATAL)\b")
# splunkd health lines that `splunk` prints around a command; never about the bucket.
_HEALTH_RE = re.compile(r"health_?reporter", re.IGNORECASE)
DETAIL_MAX = 500
_FAIL_REASON = "failReason="


def failure_detail(out: str) -> str:
    """The useful part of a failed `splunk check-integrity` / `splunk rebuild` output.

    The tail of the output is often splunkd health noise, so pick, in order: the reason
    lines (check-integrity's ``... Reason=<why>`` whole; fsck's ``... failReason=<why>``, as
    printed by ``splunk rebuild``, from ``<why>`` on), else the ``checked=..., succeeded=,
    failed=`` summary, else the last ERROR/FATAL lines, else the tail. Capped at DETAIL_MAX
    chars, keeping the end, where Splunk puts the cause.
    """
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    picked = []
    for ln in lines:
        _, sep, why = ln.partition(_FAIL_REASON)
        if sep:
            picked.append(why.strip())
        elif "Reason=" in ln:
            picked.append(ln)
    if not picked:
        picked = [ln for ln in lines if _INTEGRITY_RE.search(ln)][-1:]
    if not picked:
        picked = [ln for ln in lines if _SEVERE_RE.search(ln) and not _HEALTH_RE.search(ln)]
        picked = picked[-3:]
    text = " | ".join(picked) if picked else out.strip()
    if not text:
        return "no output"
    return text if len(text) <= DETAIL_MAX else "..." + text[-(DETAIL_MAX - 3) :]


def _step_error(step: str, rc: int, out: str, timeout: int) -> "StepError":
    if rc == TIMEOUT_RC:
        return StepError("%s timed out after %ds: %s" % (step, timeout, failure_detail(out)))
    return StepError("%s failed (rc=%d): %s" % (step, rc, failure_detail(out)))


def check_integrity(bucket_path: Path, timeout: int) -> None:
    rc, out = run([splunk_bin(), "check-integrity", "-bucketPath", str(bucket_path)], timeout)
    # check-integrity exits 0 even when a bucket fails: the summary line decides.
    m = _INTEGRITY_RE.search(out)
    if rc != 0 or not m or int(m.group(2)) != 0 or int(m.group(1)) == 0:
        raise _step_error("integrity check", rc, out, timeout)


def rebuild(bucket_path: Path, index: str, timeout: int) -> None:
    rc, out = run([splunk_bin(), "rebuild", str(bucket_path), index], timeout)
    if rc != 0:
        raise _step_error("rebuild", rc, out, timeout)


# splunklib fixes the output field list from the first row, so every row has every field.
ROW_FIELDS = (
    "action",
    "index",
    "bucket",
    "status",
    "bytes",
    "earliest",
    "latest",
    "duration_ms",
    "reason",
)


def result_row(
    action: str, index: str, name: str, status: str, **extra: object
) -> Dict[str, object]:
    unknown = set(extra) - set(ROW_FIELDS)
    if unknown:
        raise KeyError("unknown result fields: %s" % ", ".join(sorted(unknown)))
    row: Dict[str, object] = dict.fromkeys(ROW_FIELDS)
    row.update(action=action, index=index, bucket=name, status=status, **extra)
    return row


def restore_buckets(
    plan: IndexPlan,
    settings: Settings,
    logger: logging.Logger,
    user: str,
    dry_run: bool = False,
) -> Iterator[Dict[str, object]]:
    """Copy -> (integrity) -> rebuild -> rename each bucket into thaweddb. Yields a row each.

    An index with no archived bucket in the time range yields one NO_BUCKETS row (logged), so
    an empty selection is never silent. Invalid archive entries come first, one INVALID row
    each (logged at WARNING, dry run too): they are never restored, and never silently.
    """
    for name, reason in plan.invalid:
        row = result_row("restore", plan.index, name, INVALID, reason=reason)
        logger.warning(kv_fields(user=user, **row))
        yield row
    if not plan.buckets:
        row = result_row(
            "restore",
            plan.index,
            "",
            NO_BUCKETS,
            reason="no archived buckets for index %s in this time range" % plan.index,
        )
        logger.info(kv_fields(user=user, **row))
        yield row
        return
    staging_root = plan.thawed_dir / STAGING_DIR
    by_key = bk.thawed_by_key(plan.thawed_dir)
    try:
        for b in plan.buckets:
            start = time.time()
            row = _restore_one(b, plan, staging_root, settings, dry_run, by_key)
            row["duration_ms"] = int((time.time() - start) * 1000)
            if row["status"] == "failed":
                level = logging.ERROR
            elif row["reason"] == UNVERIFIED_REASON:
                level = logging.WARNING
            else:
                level = logging.INFO
            logger.log(level, kv_fields(user=user, **row))
            yield row
    finally:
        if staging_root.is_dir() and not any(staging_root.iterdir()):
            staging_root.rmdir()


def _restore_one(
    b: Bucket,
    plan: IndexPlan,
    staging_root: Path,
    settings: Settings,
    dry_run: bool,
    by_key: Dict[Tuple[int, int, int, Optional[str]], List[str]],
) -> Dict[str, object]:
    common = {"bytes": b.size, "earliest": b.bucket.earliest, "latest": b.bucket.latest}
    # Per-bucket parent: `splunk rebuild` leaves <name>.rbsentinel next to the bucket, and a
    # leftover from a killed run is cleared here. The bucket keeps its own name inside it.
    parent: Optional[Path] = None
    try:
        # By identity, not name: db_X and rb_X are one bucket (see buckets.thawed_state).
        state, reason = bk.thawed_state(plan.thawed_dir, b.bucket, by_key)
        if state == bk.THAWED:
            return result_row("restore", plan.index, b.name, "skipped", reason=reason, **common)
        if state == bk.CONFLICT:
            return result_row("restore", plan.index, b.name, "failed", reason=reason, **common)
        if b.name in plan.id_conflicts:
            reason = plan.id_conflicts[b.name]
            return result_row("restore", plan.index, b.name, "failed", reason=reason, **common)
        final = safe_child(plan.thawed_dir, b.name)
        unverified = settings.check_integrity and not b.has_l2hash
        if unverified:
            common["reason"] = UNVERIFIED_REASON
        if dry_run:
            return result_row("restore", plan.index, b.name, "would_restore", **common)
        if staging_root.is_symlink():
            raise StepError("staging directory is a symlink: %s" % staging_root)
        staging_root.mkdir(exist_ok=True)
        parent = safe_child(staging_root, b.name)
        if parent.exists():
            shutil.rmtree(str(parent))
        parent.mkdir()
        staging = parent / b.name
        # Copy links as links (never follow them), then refuse if the copy holds any.
        shutil.copytree(str(b.path), str(staging), symlinks=True)
        if has_symlink(staging):
            raise StepError("archive bucket contains a symlink")
        if settings.check_integrity and b.has_l2hash:
            check_integrity(staging, settings.integrity_timeout)
        rebuild(staging, plan.index, settings.rebuild_timeout)
        # rename() would silently replace an empty directory that appeared meanwhile.
        if os.path.lexists(str(final)):
            raise StepError("%s appeared in thaweddb during the restore" % b.name)
        os.rename(str(staging), str(final))
        status = RESTORED_UNVERIFIED if unverified else "restored"
        return result_row("restore", plan.index, b.name, status, **common)
    except (OSError, StepError, ValueError) as exc:
        common["reason"] = str(exc)
        return result_row("restore", plan.index, b.name, "failed", **common)
    finally:
        if parent is not None and parent.exists():
            shutil.rmtree(str(parent), ignore_errors=True)


def delete_thawed(
    index: str,
    thawed_dir: Path,
    names: Iterable[str],
    logger: logging.Logger,
    user: str,
    dry_run: bool = False,
) -> Iterator[Dict[str, object]]:
    """Remove restored buckets from thaweddb only. Yields a row per name.

    dry_run runs every check and reports would_delete instead of removing (not logged).
    """
    for name in names:
        # Syntax only: a bad bucket (newest < oldest) restored by an earlier version must
        # stay removable. The regex keeps the name one safe path component.
        if not has_bucket_name_syntax(name):
            row = result_row("delete", index, name, "failed", reason="invalid bucket name")
        else:
            try:
                target = safe_child(thawed_dir, name)
                if not target.is_dir():
                    row = result_row("delete", index, name, "not_found")
                elif dry_run:
                    row = result_row("delete", index, name, "would_delete")
                else:
                    shutil.rmtree(str(target))
                    row = result_row("delete", index, name, "deleted")
            except (OSError, ValueError) as exc:
                row = result_row("delete", index, name, "failed", reason=str(exc))
        if dry_run:
            yield row
            continue
        level = logging.ERROR if row["status"] == "failed" else logging.INFO
        logger.log(level, kv_fields(user=user, **row))
        yield row
