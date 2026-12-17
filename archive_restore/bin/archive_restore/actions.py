"""List / restore / delete flows shared by the search commands and the CLI.

No Splunk SDK imports. The caller supplies how to find an index's thaweddb
(REST from a search command, btool from the CLI) as ``thawed_dir_fn``.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional

from . import buckets as bk
from . import ops
from .config import Settings
from .log import kv_fields

Row = Dict[str, object]
LIST_STATE = {bk.ABSENT: "archived", bk.THAWED: "thawed", bk.CONFLICT: "conflict"}
ThawedDirFn = Callable[[str], Path]
LiveDirsFn = Callable[[str], List[Path]]


class IndexNotFound(LookupError):
    """The index does not exist on this instance (or has no thawedPath)."""


def list_index_names(archive_root: Path) -> Iterator[Row]:
    """One row per archived index directory, without reading any bucket (for pickers)."""
    for name in bk.list_indexes(archive_root):
        yield {"index": name}


def list_summary(archive_root: Path, sizes: bool = False) -> Iterator[Row]:
    """One row per archived index: bucket count and time span from directory names only.

    With sizes, every bucket is opened and every file stat'ed to fill in bytes: slow on a
    large or networked archive, so only on request.
    """
    for name in bk.list_indexes(archive_root):
        if sizes:
            yield bk.summarise(name, bk.scan_index(archive_root, name)[0])
        else:
            yield bk.summarise_names(archive_root, name)


def list_buckets(
    archive_root: Path,
    indexes: Iterable[str],
    earliest: int,
    latest: int,
    thawed_dir_fn: ThawedDirFn,
    live_dirs_fn: LiveDirsFn,
    local_guid: str,
) -> Iterator[Row]:
    """One row per archived bucket in the time range, with its thaw state.

    Bucket-like entries that cannot be restored come first, as state ``invalid`` with a reason
    (see buckets.scan_index); every row carries ``reason``, the same field list throughout.
    State ``conflict`` (with the reason) is a bucket the restore would fail: another bucket
    with its identity is in thaweddb, or its bucket ID clashes (ops.id_conflicts; live_dirs_fn
    gives homePath and coldPath, local_guid names guid-less buckets).
    """
    for name in indexes:
        try:
            thawed: Optional[Path] = thawed_dir_fn(name)
        except IndexNotFound:
            thawed = None
        by_key = bk.thawed_by_key(thawed) if thawed is not None else {}
        found, invalid = bk.scan_index(archive_root, name, earliest, latest)
        conflicts: Dict[str, str] = {}
        if thawed is not None:
            plan = ops.IndexPlan(name, thawed, found, live_dirs_fn(name))
            conflicts = ops.id_conflicts(plan, local_guid)
        for entry, reason in invalid:
            yield {
                "index": name,
                "bucket": entry,
                "earliest": None,
                "latest": None,
                "bytes": None,
                "has_l2hash": None,
                "state": ops.INVALID,
                "reason": reason,
            }
        for b in found:
            reason: Optional[str] = None
            if thawed is None:
                state = "index_missing"
            else:
                # Same rule as the restore: by identity; conflict = the restore would fail.
                st, reason = bk.thawed_state(thawed, b.bucket, by_key)
                if st == bk.ABSENT and b.name in conflicts:
                    st, reason = bk.CONFLICT, conflicts[b.name]
                state = LIST_STATE[st]
                if st != bk.CONFLICT:
                    reason = None
            yield {
                "index": name,
                "bucket": b.name,
                "earliest": b.bucket.earliest,
                "latest": b.bucket.latest,
                "bytes": b.size,
                "has_l2hash": int(b.has_l2hash),
                "state": state,
                "reason": reason,
            }


def plan_restore(
    settings: Settings,
    indexes: Iterable[str],
    earliest: int,
    latest: int,
    thawed_dir_fn: ThawedDirFn,
    live_dirs_fn: LiveDirsFn,
) -> List[ops.IndexPlan]:
    """live_dirs_fn gives an index's homePath and coldPath, for the bucket ID check."""
    plans = []
    for name in indexes:
        found, invalid = bk.scan_index(settings.archive_root, name, earliest, latest)
        plans.append(ops.IndexPlan(name, thawed_dir_fn(name), found, live_dirs_fn(name), invalid))
    return plans


def restore_fingerprint(
    user: str, indexes: Iterable[str], earliest: int, latest: int, dry_run: bool
) -> str:
    """Identity of a restore request: copies of one dashboard dispatch share it."""
    return ops.request_fingerprint(
        user=user,
        action="restore",
        indexes=list(indexes),
        earliest=earliest,
        latest=latest,
        dry_run=bool(dry_run),
    )


def delete_fingerprint(
    user: str, index: str, bucket: str, earliest: int, latest: int, confirm: bool
) -> str:
    """Identity of a delete request: copies of one dashboard dispatch share it."""
    return ops.request_fingerprint(
        user=user,
        action="delete",
        index=index,
        bucket=bucket,
        earliest=earliest,
        latest=latest,
        confirm=bool(confirm),
    )


def _run_once(
    request: Optional[str],
    arrived: Optional[float],
    body: Callable[[], Iterator[Row]],
    logger: logging.Logger,
    user: str,
    action: str,
) -> Iterator[Row]:
    """Run body under the run lock, once per dispatch (see ops: one run per request).

    With a request fingerprint, a copy of it (same fingerprint, arrived within
    ops.DUPLICATE_WINDOW of the first) waits for the first and returns its rows; nothing runs
    again. The same request arriving later runs for real (or is busy while the first runs),
    and a different request gets RestoreBusy. Without one (the CLI) the body just runs.
    """
    arrived = time.time() if arrived is None else arrived
    if request is None:
        with ops.exclusive_lock(ops.lock_path()):
            ops.prune_state()
            yield from body()
        return
    with ops.request_slot(request, arrived):
        stored = ops.load_result(request, arrived)
        if stored is not None:
            logger.info(
                kv_fields(
                    user=user,
                    action=action,
                    status="replayed",
                    request=request[:16],
                    rows=len(stored),
                    reason="copy of a request that already ran; its rows are returned again",
                )
            )
            yield from stored
            return
        with ops.exclusive_lock(ops.lock_path()):
            ops.prune_state()
            rows: List[Row] = []
            for row in body():
                rows.append(row)
                yield row
            ops.store_result(request, arrived, rows)


def run_restore(
    plans: List[ops.IndexPlan],
    settings: Settings,
    logger: logging.Logger,
    user: str,
    dry_run: bool = False,
    *,
    instance: ops.Instance,
    request: Optional[str] = None,
    arrived: Optional[float] = None,
) -> Iterator[Row]:
    """Take the run lock, preflight, then restore. Raises PreflightError before any change.

    Preflight runs under the lock so two runs can never both count the same free space.
    instance.role is where this instance sits (ops.STANDALONE, ...); see ops.check_instance.
    request: restore_fingerprint(), so dashboard copies of one request run once; arrived:
    when the request came in (time.time()), default now.
    """
    ops.check_instance(instance.role)
    yield from _run_once(
        request,
        arrived,
        lambda: _restore_body(plans, settings, logger, user, dry_run, instance),
        logger,
        user,
        "restore",
    )


def _restore_body(
    plans: List[ops.IndexPlan],
    settings: Settings,
    logger: logging.Logger,
    user: str,
    dry_run: bool,
    instance: ops.Instance,
) -> Iterator[Row]:
    """The restore itself; runs under the run lock."""
    ops.check_outside_archive(settings.archive_root, [p.thawed_dir for p in plans])
    if not dry_run:
        # Leftovers of killed runs hold disk space; under the lock nothing else owns them.
        for plan in plans:
            for name in ops.clear_stale_staging(plan.thawed_dir):
                logger.info(
                    kv_fields(
                        user=user,
                        action="restore",
                        index=plan.index,
                        bucket=name,
                        status="staging_cleared",
                    )
                )
    ops.preflight(plans, settings, instance, dry_run)
    for plan in plans:
        yield from ops.restore_buckets(plan, settings, logger, user, dry_run)


def delete_targets(thawed: Path, bucket: str, earliest: int, latest: int) -> List[str]:
    """A named bucket as-is (validated on delete), or with ``*`` every thawed one in range.

    ``*`` needs a bounded time range: with all time it would take every thawed bucket of the
    index, including ones thawed by hand whose source may no longer be in the archive.
    """
    if bucket != "*":
        return [bucket]
    if earliest <= 0:
        raise ops.PreflightError(
            "bucket=* needs a bounded time range, not all time; set an earliest time"
        )
    names = []
    for n in bk.thawed_names(thawed):
        parsed = bk.parse_bucket_name(n)
        if parsed is not None and bk.overlaps(parsed, earliest, latest):
            names.append(n)
    return sorted(names)


def run_delete(
    index: str,
    thawed: Path,
    targets: List[str],
    logger: logging.Logger,
    user: str,
    archive_root: Path,
    dry_run: bool = False,
    *,
    request: Optional[str] = None,
    arrived: Optional[float] = None,
) -> Iterator[Row]:
    """Delete under the run lock, or with dry_run report would_delete and change nothing.

    Raises PreflightError if thaweddb overlaps the archive. The preview takes no lock and
    changes nothing, so its copies may simply all run. request: delete_fingerprint(), so
    dashboard copies of one real delete run once and all show its rows; arrived: when the
    request came in, default now.
    """
    if dry_run:
        ops.check_outside_archive(archive_root, [thawed])
        yield from ops.delete_thawed(index, thawed, targets, logger, user, dry_run=True)
        return

    def body() -> Iterator[Row]:
        ops.check_outside_archive(archive_root, [thawed])
        yield from ops.delete_thawed(index, thawed, targets, logger, user)

    yield from _run_once(request, arrived, body, logger, user, "delete")
