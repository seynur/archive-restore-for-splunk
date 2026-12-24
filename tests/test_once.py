"""One run per request: copies of one dashboard dispatch run once and all show its rows."""

import os
import threading
import time

import pytest

from archive_restore import actions, ops
from archive_restore.config import MinFree, Settings
from conftest import LOCAL_GUID, make_bucket

HOST = ops.Instance(role=ops.STANDALONE, min_free=MinFree(mb=0), guid=LOCAL_GUID)
BIG = 10**10


def thawed_dir(tmp_path):
    d = tmp_path / "thawed" / "idx"
    d.mkdir(parents=True, exist_ok=True)
    return d


def restore(archive, tmp_path, logger, dry_run=False, request="same", user="alice", arrived=None):
    """A run_restore of index idx, all time; request="same" uses the real fingerprint."""
    settings = Settings(archive_root=archive)
    plans = actions.plan_restore(
        settings,
        ["idx"],
        0,
        BIG,
        lambda name: thawed_dir(tmp_path),
        lambda name: [tmp_path / "live" / "db"],
    )
    if request == "same":
        request = actions.restore_fingerprint(user, ["idx"], 0, BIG, dry_run)
    return list(
        actions.run_restore(
            plans,
            settings,
            logger,
            user,
            dry_run,
            instance=HOST,
            request=request,
            arrived=arrived,
        )
    )


def delete(archive, tmp_path, logger, bucket, request="same", arrived=None):
    if request == "same":
        request = actions.delete_fingerprint("alice", "idx", bucket, 0, BIG, True)
    rows = actions.run_delete(
        "idx",
        thawed_dir(tmp_path),
        [bucket],
        logger,
        "alice",
        archive,
        request=request,
        arrived=arrived,
    )
    return list(rows)


def rebuilds(splunk_home):
    path = splunk_home / "calls.log"
    lines = path.read_text().splitlines() if path.exists() else []
    return [c for c in lines if c.startswith("rebuild")]


class Run(threading.Thread):
    """Runs fn in a thread, keeping its result or exception."""

    def __init__(self, fn):
        super().__init__(daemon=True)
        self.fn, self.result, self.error = fn, None, None

    def run(self):
        try:
            self.result = self.fn()
        except Exception as exc:  # noqa: BLE001 - handed to the test
            self.error = exc


def started(splunk_home, timeout=10.0):
    """Wait until the first splunk call: the run lock is held by then."""
    deadline = time.monotonic() + timeout
    while not (splunk_home / "calls.log").exists():
        assert time.monotonic() < deadline, "run never started"
        time.sleep(0.01)


@pytest.fixture
def two_buckets(archive):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_400_300_2")


def test_identical_concurrent_requests_run_once_and_return_the_same_rows(
    archive, tmp_path, splunk_home, logger, monkeypatch, two_buckets
):
    monkeypatch.setenv("STUB_SLEEP", "0.3")
    now = time.time()
    first = Run(lambda: restore(archive, tmp_path, logger, arrived=now))
    first.start()
    started(splunk_home)
    # Before: "another archive restore or delete is in progress". Now it waits, then replays.
    second = Run(lambda: restore(archive, tmp_path, logger, arrived=now + 0.1))
    second.start()
    first.join(30)
    second.join(30)
    assert first.error is None and second.error is None
    assert [r["status"] for r in first.result] == ["restored", "restored"]
    assert second.result == first.result
    assert len(rebuilds(splunk_home)) == 2  # the work ran once
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert log.count("status=restored") == 2 and log.count("status=replayed") == 1


def test_a_copy_of_a_long_run_is_replayed_however_long_it_waited(
    archive, tmp_path, splunk_home, logger, monkeypatch, two_buckets
):
    # Before: replay depended on the time since the first run ENDED (REPLAY_TTL); now on the
    # arrivals only. The copy arrives with the first and waits out the whole (long) run.
    monkeypatch.setenv("STUB_SLEEP", "0.5")
    now = time.time()
    first = Run(lambda: restore(archive, tmp_path, logger, arrived=now))
    copy = Run(lambda: restore(archive, tmp_path, logger, arrived=now))
    first.start()
    started(splunk_home)
    copy.start()
    first.join(30)
    copy.join(30)
    assert first.error is None and copy.error is None
    assert copy.result == first.result and len(rebuilds(splunk_home)) == 2


def test_three_copies_of_one_delete_all_show_deleted(archive, tmp_path, logger):
    from conftest import make_thawed

    make_thawed(thawed_dir(tmp_path), "db_200_100_1")
    now = time.time()
    copies = [
        Run(lambda: delete(archive, tmp_path, logger, "db_200_100_1", arrived=now))
        for _ in range(3)
    ]
    for c in copies:
        c.start()
    for c in copies:
        c.join(30)
    assert [c.error for c in copies] == [None, None, None]
    # Before: deleted, not_found, not_found, and the dashboard showed one of the last two.
    assert [[r["status"] for r in c.result] for c in copies] == [["deleted"]] * 3
    assert not (thawed_dir(tmp_path) / "db_200_100_1").exists()


def test_a_different_request_is_still_busy(
    archive, tmp_path, splunk_home, logger, monkeypatch, two_buckets
):
    monkeypatch.setenv("STUB_SLEEP", "0.3")
    first = Run(lambda: restore(archive, tmp_path, logger))
    first.start()
    started(splunk_home)
    with pytest.raises(ops.RestoreBusy, match="another archive restore or delete"):
        restore(archive, tmp_path, logger, dry_run=True)
    with pytest.raises(ops.RestoreBusy, match="another archive restore or delete"):
        restore(archive, tmp_path, logger, user="bob")
    first.join(30)
    assert first.error is None and len(rebuilds(splunk_home)) == 2


def test_a_deliberate_repeat_while_the_first_runs_is_busy(
    archive, tmp_path, splunk_home, logger, monkeypatch, two_buckets
):
    # Same request, arrived 30 s after the first: a second Submit, not a dispatch copy.
    monkeypatch.setenv("STUB_SLEEP", "0.3")
    now = time.time()
    first = Run(lambda: restore(archive, tmp_path, logger, arrived=now))
    first.start()
    started(splunk_home)
    with pytest.raises(ops.RestoreBusy, match="the same request, started earlier"):
        restore(archive, tmp_path, logger, arrived=now + 30)
    first.join(30)
    assert first.error is None


def test_a_copy_waits_only_so_long(
    archive, tmp_path, splunk_home, logger, monkeypatch, two_buckets
):
    monkeypatch.setenv("STUB_SLEEP", "0.5")
    monkeypatch.setattr(ops, "DUPLICATE_WAIT", 0.3)
    now = time.time()
    first = Run(lambda: restore(archive, tmp_path, logger, arrived=now))
    first.start()
    started(splunk_home)
    with pytest.raises(ops.RestoreBusy, match="the same request is still running"):
        restore(archive, tmp_path, logger, arrived=now)
    first.join(30)
    assert first.error is None


def test_duplicate_window_is_5_seconds():
    # Copies of one dispatch arrive within milliseconds; a wider window would answer a
    # deliberate repeated Submit with the earlier run's rows.
    assert ops.DUPLICATE_WINDOW == 5.0
    assert not hasattr(ops, "REPLAY_TTL")


def test_a_copy_arriving_0_1_s_later_is_replayed(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    now = time.time()
    rows = restore(archive, tmp_path, logger, arrived=now)
    assert restore(archive, tmp_path, logger, arrived=now + 0.1) == rows
    assert [r["status"] for r in rows] == ["restored"] and len(rebuilds(splunk_home)) == 1


def test_a_copy_arriving_5_s_later_is_replayed(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    now = time.time()
    rows = restore(archive, tmp_path, logger, arrived=now)
    assert restore(archive, tmp_path, logger, arrived=now + 5) == rows


def test_the_same_request_30_s_later_runs_for_real(archive, tmp_path, splunk_home, logger):
    # Before: replayed for 60 s after the first run ended. Now it is a deliberate repeat.
    make_bucket(archive, "idx", "db_200_100_1")
    now = time.time()
    restore(archive, tmp_path, logger, arrived=now)
    assert [r["status"] for r in restore(archive, tmp_path, logger, arrived=now + 30)] == [
        "skipped"
    ]
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert "status=replayed" not in log


def test_a_copy_is_replayed_even_after_another_request_ran(archive, tmp_path, splunk_home, logger):
    # The copy shows what its dispatch did; another run in between does not delete that.
    make_bucket(archive, "idx", "db_200_100_1")
    now = time.time()
    rows = restore(archive, tmp_path, logger, arrived=now)
    delete(archive, tmp_path, logger, "db_200_100_1")
    assert restore(archive, tmp_path, logger, arrived=now + 0.1) == rows
    assert len(rebuilds(splunk_home)) == 1


def test_cli_runs_are_never_replayed(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    now = time.time()
    restore(archive, tmp_path, logger, arrived=now)
    assert restore(archive, tmp_path, logger, request=None, arrived=now)[0]["status"] == "skipped"


def test_old_stored_results_are_pruned(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    restore(archive, tmp_path, logger)
    stored = list(ops.state_dir().glob("*.json"))
    assert len(stored) == 1
    old = time.time() - ops.RESULT_KEEP - 1
    os.utime(str(stored[0]), (old, old))
    restore(archive, tmp_path, logger, request=None)
    assert not stored[0].exists()


def test_pruning_skips_a_slot_file_in_use(splunk_home):
    # Before: an old slot file was unlinked even while a request held it, so a new copy
    # would lock a fresh file and run a second time.
    fp = "a" * 64
    with ops.request_slot(fp, time.time()):
        slot = ops.state_dir() / (fp + ".lock")
        old = time.time() - ops._SLOT_KEEP - 1
        os.utime(str(slot), (old, old))
        ops.prune_state()
        assert slot.exists()
    os.utime(str(slot), (old, old))
    ops.prune_state()
    assert not slot.exists()


def test_a_stored_result_is_read_under_the_store_mutex(splunk_home, monkeypatch):
    # Before: load_result read the file with no lock while a run could be replacing it.
    fp = "b" * 64
    ops.store_result(fp, 100.0, [])
    held = []
    real = ops._results_locked

    def spy():
        held.append(True)
        return real()

    monkeypatch.setattr(ops, "_results_locked", spy)
    assert ops.load_result(fp, 100.0) == []
    assert held


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"fingerprint": "x", "arrived": %(now)s, "rows": []}',
        '{"fingerprint": "%(fp)s", "rows": []}',
        '{"fingerprint": "%(fp)s", "arrived": %(now)s, "rows": [{"a": 1}]}',
    ],
)
def test_a_damaged_stored_result_is_ignored(archive, tmp_path, splunk_home, logger, content):
    make_bucket(archive, "idx", "db_200_100_1")
    now = time.time()
    restore(archive, tmp_path, logger, arrived=now)
    fp = actions.restore_fingerprint("alice", ["idx"], 0, BIG, False)
    (ops.state_dir() / (fp + ".json")).write_text(content % {"fp": fp, "now": now})
    rows = restore(archive, tmp_path, logger, arrived=now)
    assert [r["status"] for r in rows] == ["skipped"]


def test_a_symlinked_state_dir_fails_closed(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    ops.state_dir().parent.mkdir(parents=True, exist_ok=True)
    os.symlink(str(elsewhere), str(ops.state_dir()))
    with pytest.raises(ops.PreflightError, match="not a real directory"):
        restore(archive, tmp_path, logger)
    assert os.listdir(str(thawed_dir(tmp_path))) == [] and os.listdir(str(elsewhere)) == []


def test_state_files_are_private(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    restore(archive, tmp_path, logger)
    assert ops.state_dir().stat().st_mode & 0o777 == 0o700
    for f in ops.state_dir().iterdir():
        assert f.stat().st_mode & 0o077 == 0, f.name


def test_fingerprint_covers_every_part():
    base = dict(user="a", indexes=["x"], earliest=1, latest=2, dry_run=False)
    fp = actions.restore_fingerprint(**base)
    for key, other in [
        ("user", "b"),
        ("indexes", ["x", "y"]),
        ("earliest", 0),
        ("latest", 3),
        ("dry_run", True),
    ]:
        assert actions.restore_fingerprint(**dict(base, **{key: other})) != fp
    d = actions.delete_fingerprint("a", "x", "db_2_1_1", 1, 2, True)
    assert d != actions.delete_fingerprint("a", "x", "db_2_1_1", 1, 2, False)
    assert d != actions.delete_fingerprint("a", "x", "*", 1, 2, True)
