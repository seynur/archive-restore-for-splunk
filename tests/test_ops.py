import os
import shutil
import subprocess
import threading
import time

import pytest

from archive_restore import buckets as bk
from archive_restore import ops
from archive_restore.config import MinFree, Settings
from conftest import GUID, LOCAL_GUID, make_bucket, make_thawed

NO_FLOOR = MinFree(mb=0)


def preflight(plans, s, min_free=NO_FLOOR):
    return ops.preflight(plans, s, ops.Instance(ops.STANDALONE, min_free, LOCAL_GUID))


def settings(archive, **kw):
    return Settings(archive_root=archive, **kw)


def plan_for(archive, tmp_path, index="idx"):
    thawed = tmp_path / "thaweddb"
    thawed.mkdir(exist_ok=True)
    return ops.IndexPlan(index, thawed, bk.scan_index(archive, index)[0], [])


def calls(splunk_home):
    path = splunk_home / "calls.log"
    return path.read_text().splitlines() if path.exists() else []


# --- run() -----------------------------------------------------------------


def test_run_argv_no_shell(splunk_home):
    tricky = str(splunk_home / "x; touch pwned")
    rc, out = ops.run([ops.splunk_bin(), "rebuild", tricky, "idx"], timeout=10)
    assert rc == 0 and ("rebuilding " + tricky) in out
    assert not (splunk_home / "pwned").exists() and not os.path.exists("pwned")


def test_run_timeout_kills_whole_group(splunk_home, monkeypatch):
    # The stub's `sleep` is a grandchild holding stdout; killing only the direct child
    # would make communicate() wait the full 30 s.
    monkeypatch.setenv("STUB_SLEEP", "30")
    start = time.time()
    rc, _ = ops.run([ops.splunk_bin(), "rebuild", "/x", "idx"], timeout=1)
    assert rc == ops.TIMEOUT_RC and time.time() - start < 10


def _live_in_group(pgid):
    """True while a process of the group is alive. A zombie is dead, so it does not count.

    run() reaps its own child, but a killed grandchild is reparented to PID 1. In a container
    whose PID 1 never reaps (GitHub Actions starts job containers with `tail -f /dev/null`) it
    stays a zombie in the group, and killpg(pgid, 0) still finds it. On Linux, read each
    process's state from /proc; elsewhere PID 1 (launchd) reaps, so killpg is enough.
    """
    if not os.path.isdir("/proc/self"):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        return True
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % entry) as fh:
                stat = fh.read()
        except OSError:
            continue  # exited meanwhile
        # "pid (comm) state ppid pgrp ...": comm may hold spaces, so split after the last ')'.
        fields = stat[stat.rindex(")") + 2 :].split()
        if int(fields[2]) == pgid and fields[0] not in ("Z", "X"):
            return True
    return False


def _group_gone(pgid, wait=5.0):
    deadline = time.time() + wait
    while time.time() < deadline:
        if not _live_in_group(pgid):
            return True
        time.sleep(0.05)
    return False


def test_run_kills_group_on_keyboard_interrupt(splunk_home, monkeypatch):
    # Ctrl+C in the CLI raises KeyboardInterrupt in communicate(); the child runs in its own
    # session and never sees SIGINT, so run() must kill the whole group and re-raise.
    monkeypatch.setenv("STUB_SLEEP", "30")
    started = []

    class InterruptedPopen(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            if timeout is not None:  # the call run() makes, not its reaping call
                started.append(self.pid)
                time.sleep(0.3)  # let the stub start its `sleep` grandchild
                raise KeyboardInterrupt
            return super().communicate(input, timeout)

    monkeypatch.setattr(ops.subprocess, "Popen", InterruptedPopen)
    start = time.time()
    with pytest.raises(KeyboardInterrupt):
        ops.run([ops.splunk_bin(), "rebuild", "/x", "idx"], timeout=60)
    assert time.time() - start < 10
    assert started and _group_gone(started[0])  # child and the sleep grandchild are gone


def test_run_caps_output(tmp_path):
    rc, out = ops.run(["/bin/sh", "-c", "yes | head -c 5000"], timeout=10, max_output=100)
    assert rc == 0 and out.endswith("[truncated]") and len(out) < 200


# --- restore ---------------------------------------------------------------


def test_restore_happy_path(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7_" + GUID)
    make_bucket(archive, "idx", "db_400_300_8", l2hash=False)
    plan = plan_for(archive, tmp_path)
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "alice"))
    assert [r["status"] for r in rows] == ["restored", ops.RESTORED_UNVERIFIED]
    assert sorted(os.listdir(plan.thawed_dir)) == ["db_200_100_7_" + GUID, "db_400_300_8"]
    log = calls(splunk_home)
    assert sum(c.startswith("check-integrity") for c in log) == 1  # only bucket with l2hash
    assert sum(c.startswith("rebuild") for c in log) == 2
    assert all(c.endswith(" idx") for c in log if c.startswith("rebuild"))
    # archive untouched
    assert (archive / "idx" / "db_400_300_8" / "rawdata" / "journal.zst").exists()


def test_restore_is_idempotent(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    plan = plan_for(archive, tmp_path)
    list(ops.restore_buckets(plan, settings(archive), logger, "alice"))
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "alice"))
    assert rows[0]["status"] == "skipped"
    assert sum(c.startswith("rebuild") for c in calls(splunk_home)) == 1


def test_dry_run_changes_nothing(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    plan = plan_for(archive, tmp_path)
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "alice", dry_run=True))
    assert rows[0]["status"] == "would_restore"
    assert os.listdir(plan.thawed_dir) == [] and calls(splunk_home) == []


def test_failed_rebuild_cleans_staging_and_continues(
    archive, tmp_path, splunk_home, logger, monkeypatch
):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_8")
    plan = plan_for(archive, tmp_path)
    monkeypatch.setenv("STUB_REBUILD_RC", "3")
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "alice"))
    assert [r["status"] for r in rows] == ["failed", "failed"]
    assert "rebuild failed (rc=3)" in rows[0]["reason"]
    assert os.listdir(plan.thawed_dir) == []  # no bucket, no staging dir left


def test_failed_integrity_skips_rebuild(archive, tmp_path, splunk_home, logger, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_7")
    monkeypatch.setenv("STUB_INTEGRITY_OUT", "succeeded=0, failed=1")
    rows = list(ops.restore_buckets(plan_for(archive, tmp_path), settings(archive), logger, "a"))
    assert rows[0]["status"] == "failed" and "integrity" in rows[0]["reason"]
    assert not any(c.startswith("rebuild") for c in calls(splunk_home))


def test_integrity_disabled(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    plan = plan_for(archive, tmp_path)
    list(ops.restore_buckets(plan, settings(archive, check_integrity=False), logger, "a"))
    assert not any(c.startswith("check-integrity") for c in calls(splunk_home))


def test_symlink_inside_bucket_fails(archive, tmp_path, splunk_home, logger):
    b = make_bucket(archive, "idx", "db_200_100_7")
    os.symlink("/etc/passwd", str(b / "rawdata" / "evil"))
    rows = list(ops.restore_buckets(plan_for(archive, tmp_path), settings(archive), logger, "a"))
    assert rows[0]["status"] == "failed" and "symlink" in rows[0]["reason"]


def test_restore_logs_kv_with_user(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    list(ops.restore_buckets(plan_for(archive, tmp_path), settings(archive), logger, "alice"))
    text = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert "user=alice action=restore index=idx bucket=db_200_100_7 status=restored" in text


# --- preflight -------------------------------------------------------------


def test_preflight_caps(archive, tmp_path):
    for i in range(3):
        make_bucket(archive, "idx", "db_%d_%d_%d" % (i * 10 + 5, i * 10, i))
    plan = plan_for(archive, tmp_path)
    with pytest.raises(ops.PreflightError, match="max_buckets_per_run"):
        preflight([plan], settings(archive, max_buckets_per_run=2))
    with pytest.raises(ops.PreflightError, match="max_bytes_per_run"):
        preflight([plan], settings(archive, max_bytes_per_run=5))
    preflight([plan], settings(archive))


def test_preflight_space(archive, tmp_path, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_7", size=1000)
    plan = plan_for(archive, tmp_path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(0, 0, 100))
    with pytest.raises(ops.PreflightError, match="free"):
        preflight([plan], settings(archive))


def test_preflight_missing_thaweddb(archive, tmp_path):
    plan = ops.IndexPlan("idx", tmp_path / "missing", [], [])
    with pytest.raises(ops.PreflightError, match="does not exist"):
        preflight([plan], settings(archive))


# --- lock ------------------------------------------------------------------


def test_lock_is_exclusive(tmp_path):
    path = tmp_path / "run" / "x.lock"
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with ops.exclusive_lock(path):
            entered.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    entered.wait(5)
    try:
        with pytest.raises(ops.RestoreBusy):
            with ops.exclusive_lock(path):
                pass
    finally:
        release.set()
        t.join()
    with ops.exclusive_lock(path):
        pass


# --- delete ----------------------------------------------------------------


def test_delete_thawed(tmp_path, splunk_home, logger):
    thawed = tmp_path / "thaweddb"
    (thawed / "db_200_100_7" / "rawdata").mkdir(parents=True)
    os.symlink("/etc", str(thawed / "db_300_250_1"))
    rows = list(
        ops.delete_thawed(
            "idx", thawed, ["db_200_100_7", "db_9_8_7", "../../etc", "db_300_250_1"], logger, "bob"
        )
    )
    assert [r["status"] for r in rows] == ["deleted", "not_found", "failed", "failed"]
    assert os.path.islink(str(thawed / "db_300_250_1"))  # symlink never followed/removed
    assert not (thawed / "db_200_100_7").exists()


def test_rows_share_one_schema(archive, tmp_path, splunk_home, logger, monkeypatch):
    # splunklib takes the output fields from the first row; later fields would be dropped.
    make_bucket(archive, "idx", "db_200_100_7")
    plan = plan_for(archive, tmp_path)
    ok = list(ops.restore_buckets(plan, settings(archive), logger, "a"))
    monkeypatch.setenv("STUB_REBUILD_RC", "1")
    make_bucket(archive, "idx", "db_400_300_8")
    plan = plan_for(archive, tmp_path)
    mixed = list(ops.restore_buckets(plan, settings(archive), logger, "a"))
    deleted = list(ops.delete_thawed("idx", plan.thawed_dir, ["db_200_100_7"], logger, "a"))
    assert {tuple(r) for r in ok + mixed + deleted} == {ops.ROW_FIELDS}
    with pytest.raises(KeyError):
        ops.result_row("restore", "idx", "b", "x", surprise=1)


def test_leftover_staging_from_killed_run_is_replaced(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    plan = plan_for(archive, tmp_path)
    stale = plan.thawed_dir / ops.STAGING_DIR / "db_200_100_7" / "db_200_100_7"
    stale.mkdir(parents=True)
    (stale / "half-copied").write_text("x")
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "a"))
    assert rows[0]["status"] == "restored"
    assert os.listdir(plan.thawed_dir) == ["db_200_100_7"]
    assert not (plan.thawed_dir / "db_200_100_7" / "half-copied").exists()


def test_preflight_caps_ignore_already_thawed(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_400_300_2")
    plan = plan_for(archive, tmp_path)
    make_thawed(plan.thawed_dir, "db_200_100_1")
    preflight([plan], settings(archive, max_buckets_per_run=1))


def test_preflight_counts_only_buckets_that_will_be_restored(archive, tmp_path, monkeypatch):
    make_bucket(archive, "idx", "rb_200_100_1_" + GUID, size=1000)  # db_ copy thawed: skipped
    make_bucket(archive, "idx", "db_400_300_2", size=1000)  # conflicting file: fails, no write
    make_bucket(archive, "idx", "db_600_500_3", size=10)  # the only real restore
    plan = plan_for(archive, tmp_path)
    make_thawed(plan.thawed_dir, "db_200_100_1_" + GUID)
    (plan.thawed_dir / "db_400_300_2").write_text("x")
    assert [b.name for b in ops.pending_buckets(plan)] == ["db_600_500_3"]
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(0, 0, 100))
    preflight([plan], settings(archive, max_buckets_per_run=1, max_bytes_per_run=20))


def _restore(archive, tmp_path, logger, setup):
    plan = plan_for(archive, tmp_path)
    setup(plan.thawed_dir)
    return plan, list(ops.restore_buckets(plan, settings(archive), logger, "a"))


@pytest.mark.parametrize(
    "archived,thawed",
    [
        ("rb_200_100_7_" + GUID, "db_200_100_7_" + GUID),
        ("db_200_100_7_" + GUID, "rb_200_100_7_" + GUID),
    ],
)
def test_db_rb_copy_already_thawed_is_skipped(
    archive, tmp_path, splunk_home, logger, archived, thawed
):
    make_bucket(archive, "idx", archived)
    plan, rows = _restore(archive, tmp_path, logger, lambda t: make_thawed(t, thawed))
    assert rows[0]["status"] == "skipped" and rows[0]["reason"] == "already thawed as " + thawed
    assert os.listdir(str(plan.thawed_dir)) == [thawed]  # no second copy of the same data
    assert calls(splunk_home) == []


def test_target_that_is_a_file_fails(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    plan, rows = _restore(archive, tmp_path, logger, lambda t: (t / "db_200_100_7").write_text("x"))
    assert rows[0]["status"] == "failed" and "not a directory" in rows[0]["reason"]
    assert (plan.thawed_dir / "db_200_100_7").read_text() == "x" and calls(splunk_home) == []


def test_target_directory_not_rebuilt_fails(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    plan, rows = _restore(
        archive, tmp_path, logger, lambda t: make_thawed(t, "db_200_100_7", rebuilt=False)
    )
    assert rows[0]["status"] == "failed"
    assert "exists but is not rebuilt; move it away" in rows[0]["reason"]
    assert calls(splunk_home) == []


def test_target_with_empty_or_linked_tsidx_is_not_rebuilt(tmp_path):
    d = make_thawed(tmp_path, "db_200_100_7", rebuilt=False)
    (d / "a.tsidx").write_bytes(b"")
    os.symlink("/etc/hosts", str(d / "b.tsidx"))
    assert bk.is_rebuilt(d) is False
    (d / "c.tsidx").write_bytes(b"t")
    assert bk.is_rebuilt(d) is True


def test_target_symlink_fails_and_is_not_followed(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    elsewhere = make_thawed(tmp_path / "elsewhere", "db_200_100_7")
    plan, rows = _restore(
        archive,
        tmp_path,
        logger,
        lambda t: os.symlink(str(elsewhere), str(t / "db_200_100_7")),
    )
    assert rows[0]["status"] == "failed" and "symlink" in rows[0]["reason"]
    assert os.path.islink(str(plan.thawed_dir / "db_200_100_7")) and calls(splunk_home) == []


def test_dry_run_reports_skip_and_conflict(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_400_300_2")
    make_bucket(archive, "idx", "db_600_500_3")
    plan = plan_for(archive, tmp_path)
    make_thawed(plan.thawed_dir, "db_200_100_1")
    make_thawed(plan.thawed_dir, "db_400_300_2", rebuilt=False)
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "a", dry_run=True))
    assert [r["status"] for r in rows] == ["skipped", "failed", "would_restore"]


def test_symlinked_staging_root_is_refused(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    plan = plan_for(archive, tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "db_200_100_7").mkdir(parents=True)
    os.symlink(str(elsewhere), str(plan.thawed_dir / ops.STAGING_DIR))
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "a"))
    assert rows[0]["status"] == "failed" and "symlink" in rows[0]["reason"]
    assert (elsewhere / "db_200_100_7").is_dir()  # nothing deleted through the link


# --- bucket ID conflicts -----------------------------------------------------


def id_plan(archive, tmp_path):
    home, cold = tmp_path / "db", tmp_path / "colddb"
    home.mkdir()
    cold.mkdir()
    thawed = tmp_path / "thaweddb"
    thawed.mkdir()
    return ops.IndexPlan("idx", thawed, bk.scan_index(archive, "idx")[0], [home, cold])


def conflicts(plan, archive, **kw):
    """Preflight one plan; it must pass, and its per-bucket ID conflicts are returned."""
    preflight([plan], settings(archive), **kw)
    return plan.id_conflicts


@pytest.mark.parametrize(
    "where,existing",
    [
        ("db", "db_900_800_7"),  # live warm bucket, other time span
        ("colddb", "db_900_800_7"),
        ("db", "hot_v1_7"),
        ("thaweddb", "db_900_800_7"),  # thawed under another name
    ],
)
def test_bucket_id_in_use_is_a_conflict_of_that_bucket(archive, tmp_path, where, existing):
    # Before: PreflightError for the whole run. Now only this bucket is marked.
    make_bucket(archive, "idx", "db_200_100_7")
    plan = id_plan(archive, tmp_path)
    (tmp_path / where / existing).mkdir()
    reason = conflicts(plan, archive)["db_200_100_7"]
    assert "bucket ID 7~%s is already used by " % LOCAL_GUID in reason
    assert reason.split(" is already used by ")[1].startswith(str(tmp_path / where / existing))


# Splunk's key is index~id~guid, and a guid-less name carries this instance's GUID.
@pytest.mark.parametrize(
    "archived,existing,conflict",
    [
        # guid-less archived bucket: conflicts with this instance's own buckets
        ("db_200_100_7", "db_900_800_7_" + LOCAL_GUID, True),
        ("db_200_100_7", "hot_v1_7", True),
        ("db_200_100_7", "db_900_800_7", True),
        ("db_200_100_7", "db_900_800_7_" + GUID, False),  # another indexer's bucket 7
        # archived with this instance's GUID: conflicts with guid-less local ones
        ("db_200_100_7_" + LOCAL_GUID, "db_900_800_7", True),
        ("db_200_100_7_" + LOCAL_GUID, "hot_v1_7", True),
        ("db_200_100_7_" + LOCAL_GUID.lower(), "hot_v1_7", True),  # GUIDs compare any case
        # archived with another GUID: only that GUID with that id conflicts
        ("db_200_100_7_" + GUID, "db_900_800_7", False),
        ("db_200_100_7_" + GUID, "hot_v1_7", False),
        ("db_200_100_7_" + GUID, "db_900_800_7_" + LOCAL_GUID, False),
        ("db_200_100_7_" + GUID, "rb_900_800_7_" + GUID, True),
        ("db_200_100_7_" + GUID, "db_900_800_7_" + GUID.lower(), True),
        ("db_200_100_7_" + GUID, "db_900_800_8_" + GUID, False),  # other id
    ],
)
def test_bucket_id_key_is_id_and_guid(archive, tmp_path, archived, existing, conflict):
    make_bucket(archive, "idx", archived)
    plan = id_plan(archive, tmp_path)
    (tmp_path / "db" / existing).mkdir()
    found = conflicts(plan, archive)
    if conflict:
        assert list(found) == [archived] and existing in found[archived]
    else:
        assert found == {}


def test_archived_guidless_and_local_guid_copies_share_a_key(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_7_" + LOCAL_GUID)
    found = conflicts(id_plan(archive, tmp_path), archive)
    assert sorted(found) == ["db_200_100_7", "db_400_300_7_" + LOCAL_GUID]
    assert "shared with archived bucket db_400_300_7_" in found["db_200_100_7"]


@pytest.mark.parametrize("raw", ["", None, "not-a-guid", LOCAL_GUID + "x"])
def test_parse_guid_fails_closed(raw):
    with pytest.raises(ops.PreflightError):
        ops.parse_guid(raw)
    assert ops.parse_guid(LOCAL_GUID.lower()) == LOCAL_GUID


def test_two_archived_buckets_with_one_id_both_conflict(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_7")  # e.g. two indexers' archives merged
    make_bucket(archive, "idx", "db_600_500_8")
    found = conflicts(id_plan(archive, tmp_path), archive)
    assert sorted(found) == ["db_200_100_7", "db_400_300_7"]
    assert (
        "7~%s is shared with archived bucket db_400_300_7;" % LOCAL_GUID in (found["db_200_100_7"])
    )
    assert "shared with archived bucket db_200_100_7;" in found["db_400_300_7"]


def test_already_thawed_bucket_is_not_an_id_conflict(archive, tmp_path):
    make_bucket(archive, "idx", "rb_200_100_7_" + GUID)
    plan = id_plan(archive, tmp_path)
    make_thawed(plan.thawed_dir, "db_200_100_7_" + GUID)  # same bucket: skipped, not a conflict
    assert conflicts(plan, archive) == {}


def test_id_conflict_fails_only_that_bucket(archive, tmp_path, splunk_home, logger):
    # Before: PreflightError, nothing restored. Now the conflicting bucket fails alone.
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_400_300_7")
    plan = id_plan(archive, tmp_path)
    (tmp_path / "db" / "hot_v1_7").mkdir()
    preflight([plan], settings(archive))
    rows = {r["bucket"]: r for r in ops.restore_buckets(plan, settings(archive), logger, "u")}
    assert rows["db_200_100_1"]["status"] == "restored"
    assert rows["db_400_300_7"]["status"] == "failed"
    assert (
        "is already used by %s" % (tmp_path / "db" / "hot_v1_7") in (rows["db_400_300_7"]["reason"])
    )
    assert sorted(os.listdir(str(plan.thawed_dir))) == ["db_200_100_1"]
    assert len([c for c in calls(splunk_home) if c.startswith("rebuild")]) == 1


def test_buckets_sharing_an_id_both_fail_and_others_restore(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_7")
    make_bucket(archive, "idx", "db_600_500_8")
    plan = id_plan(archive, tmp_path)
    preflight([plan], settings(archive))
    rows = {
        r["bucket"]: r["status"] for r in ops.restore_buckets(plan, settings(archive), logger, "u")
    }
    assert rows == {"db_200_100_7": "failed", "db_400_300_7": "failed", "db_600_500_8": "restored"}


def test_id_conflict_is_reported_in_a_dry_run_too(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_400_300_7")
    plan = id_plan(archive, tmp_path)
    (tmp_path / "colddb" / "db_900_800_7").mkdir()
    preflight([plan], settings(archive))
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "u", dry_run=True))
    assert [r["status"] for r in rows] == ["failed"]
    assert calls(splunk_home) == []


def test_id_conflicts_do_not_count_against_the_caps(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_7")
    make_bucket(archive, "idx", "db_600_500_8")
    plan = id_plan(archive, tmp_path)
    ops.preflight(
        [plan],
        settings(archive, max_buckets_per_run=1),
        ops.Instance(ops.STANDALONE, NO_FLOOR, LOCAL_GUID),
    )
    assert [b.name for b in ops.pending_buckets(plan)] == ["db_600_500_8"]


def test_lowercase_guid_in_thaweddb_is_the_same_bucket(archive, tmp_path, splunk_home, logger):
    # Before: case-sensitive identity: the upper-case archive copy looked absent from
    # thaweddb, then hit a bucket ID conflict with its own lower-case thawed copy.
    make_bucket(archive, "idx", "db_200_100_7_" + GUID)
    plan = id_plan(archive, tmp_path)
    make_thawed(plan.thawed_dir, "db_200_100_7_" + GUID.lower())
    assert conflicts(plan, archive) == {}
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "u"))
    assert [r["status"] for r in rows] == ["skipped"]


# --- minFreeSpace ----------------------------------------------------------


def _disk(monkeypatch, total, free):
    usage = shutil._ntuple_diskusage(total, total - free, free)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda p: usage)


@pytest.mark.parametrize(
    "min_free,free,ok",
    [
        (MinFree(mb=1), 60 + 1024 * 1024, True),  # need 60 (12 B x 5) + 1 MB floor: exactly fits
        (MinFree(mb=1), 60 + 1024 * 1024 - 1, False),
        (MinFree(percent=10.0), 60 + 1000, True),  # 10% of a 10000-byte partition
        (MinFree(percent=10.0), 60 + 999, False),
    ],
)
def test_preflight_keeps_min_free_space(archive, tmp_path, monkeypatch, min_free, free, ok):
    make_bucket(archive, "idx", "db_200_100_7")  # 10 B journal + 2 B hash files
    plan = plan_for(archive, tmp_path)
    total = 10000 if min_free.percent is not None else 10 * 1024 * 1024
    _disk(monkeypatch, total, free)
    if ok:
        preflight([plan], settings(archive), min_free)
    else:
        with pytest.raises(ops.PreflightError, match="minFreeSpace"):
            preflight([plan], settings(archive), min_free)


FULL = MinFree(mb=1)  # with the disk below: free 100 B, floor 1 MB


@pytest.mark.parametrize("case", ["all_thawed", "empty_range", "id_conflict"])
def test_min_free_space_is_not_checked_where_nothing_is_written(
    archive, tmp_path, monkeypatch, case
):
    # Before: free - 0 < minFreeSpace rejected even a run with nothing to write.
    if case == "all_thawed":
        make_bucket(archive, "idx", "db_200_100_7")
        plan = id_plan(archive, tmp_path)
        make_thawed(plan.thawed_dir, "db_200_100_7")
    elif case == "empty_range":
        plan = id_plan(archive, tmp_path)
    else:
        make_bucket(archive, "idx", "db_200_100_7")
        plan = id_plan(archive, tmp_path)
        (tmp_path / "db" / "hot_v1_7").mkdir()
    _disk(monkeypatch, 10 * 1024 * 1024, 100)
    preflight([plan], settings(archive), FULL)


def test_min_free_space_is_not_checked_in_a_dry_run(archive, tmp_path, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_7")
    plan = plan_for(archive, tmp_path)
    _disk(monkeypatch, 10 * 1024 * 1024, 100)
    ops.preflight([plan], settings(archive), ops.Instance(ops.STANDALONE, FULL, LOCAL_GUID), True)
    with pytest.raises(ops.PreflightError, match="minFreeSpace"):
        preflight([plan], settings(archive), FULL)


def test_min_free_space_is_checked_only_on_partitions_that_get_data(archive, tmp_path, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_7")
    full = id_plan(archive, tmp_path)
    make_thawed(full.thawed_dir, "db_200_100_7")  # nothing to write here
    other = tmp_path / "other"
    other.mkdir()
    make_bucket(archive, "idx2", "db_200_100_9")
    busy = ops.IndexPlan("idx2", other, bk.scan_index(archive, "idx2")[0], [])
    real_stat = os.stat

    def fake_stat(path, *a, **kw):  # two partitions
        st = real_stat(path, *a, **kw)
        if str(path) == str(full.thawed_dir):
            return os.stat_result((st.st_mode, st.st_ino, 1) + tuple(st)[3:])
        if str(path) == str(other):
            return os.stat_result((st.st_mode, st.st_ino, 2) + tuple(st)[3:])
        return st

    def fake_usage(path):
        free = 100 if str(path) == str(full.thawed_dir) else 10 * 1024 * 1024
        return shutil._ntuple_diskusage(10 * 1024 * 1024, 10 * 1024 * 1024 - free, free)

    monkeypatch.setattr(ops.os, "stat", fake_stat)
    monkeypatch.setattr(ops.shutil, "disk_usage", fake_usage)
    preflight([full, busy], settings(archive), FULL)


# --- unsigned buckets --------------------------------------------------------


def _log_text(splunk_home):
    return (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()


def test_unsigned_bucket_is_restored_but_marked(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7", l2hash=False)
    make_bucket(archive, "idx", "db_400_300_8")
    plan = plan_for(archive, tmp_path)
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "a"))
    assert [(r["status"], r["reason"]) for r in rows] == [
        ("restored_unverified", "no l2Hash file; integrity not verified"),
        ("restored", None),
    ]
    assert sorted(os.listdir(str(plan.thawed_dir))) == ["db_200_100_7", "db_400_300_8"]
    lines = _log_text(splunk_home).splitlines()
    (warn,) = [line for line in lines if "bucket=db_200_100_7" in line]
    assert "level=WARNING" in warn and "status=restored_unverified" in warn
    (ok,) = [line for line in lines if "bucket=db_400_300_8" in line]
    assert "level=INFO" in ok


def test_unsigned_bucket_with_integrity_off_is_plain_restored(
    archive, tmp_path, splunk_home, logger
):
    make_bucket(archive, "idx", "db_200_100_7", l2hash=False)
    plan = plan_for(archive, tmp_path)
    s = settings(archive, check_integrity=False)
    rows = list(ops.restore_buckets(plan, s, logger, "a"))
    assert (rows[0]["status"], rows[0]["reason"]) == ("restored", None)


def test_unsigned_bucket_dry_run_carries_the_reason(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7", l2hash=False)
    plan = plan_for(archive, tmp_path)
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "a", dry_run=True))
    assert (rows[0]["status"], rows[0]["reason"]) == ("would_restore", ops.UNVERIFIED_REASON)


def test_failed_unsigned_bucket_reports_the_failure(
    archive, tmp_path, splunk_home, logger, monkeypatch
):
    make_bucket(archive, "idx", "db_200_100_7", l2hash=False)
    monkeypatch.setenv("STUB_REBUILD_RC", "2")
    rows = list(ops.restore_buckets(plan_for(archive, tmp_path), settings(archive), logger, "a"))
    assert rows[0]["status"] == "failed" and "rebuild failed" in rows[0]["reason"]


# --- instance role -------------------------------------------------------------


def test_check_instance():
    assert ops.check_instance(ops.STANDALONE) is None
    with pytest.raises(ops.PreflightError, match="peer and thawed buckets are not replicated"):
        ops.check_instance(ops.CLUSTER_PEER)
    for role in (ops.CLUSTER_PEER, ops.SEARCH_HEAD, ops.CLUSTER_MANAGER, "weird"):
        with pytest.raises(ops.PreflightError, match="indexer clusters are not supported"):
            ops.check_instance(role)


def test_combine_roles_any_non_standalone_source_wins():
    S = ops.STANDALONE
    assert ops.combine_roles(S, S) == S
    assert ops.combine_roles(ops.CLUSTER_PEER, S) == ops.CLUSTER_PEER
    assert ops.combine_roles(S, ops.SEARCH_HEAD) == ops.SEARCH_HEAD
    assert ops.combine_roles(S, "weird") == "weird"  # then refused by check_instance
    with pytest.raises(ops.PreflightError, match="indexer clusters are not supported"):
        ops.combine_roles()


# --- failure detail: what a failed splunk step says ----------------------------

# Shaped like Splunk 9.4.8 output: noise before, the verdict, then health_reporter lines.
NOISE_BEFORE = (
    "12-17-2026 09:12:01.512 +0300 INFO  ServerConfig - Found no hostname options in "
    "server.conf. Will attempt to use default for now.\n"
    "Operating on: idx=idx bucket='/opt/splunk/var/lib/splunk/idx/thaweddb/db_200_100_7'\n"
)
HEALTH_AFTER = "".join(
    '12-17-2026 09:12:02.%03d +0300 INFO  health_reporter - feature="Indexer Clustering" '
    'indicator="cluster_bundles" color=green reason="none" padding=%s\n' % (i, "x" * 80)
    for i in range(8)
)
REASON_LINE = (
    "Integrity check failed for bucket with path=/opt/splunk/var/lib/splunk/idx/thaweddb/"
    "db_200_100_7, Reason=Hash of l1Hashes_7_%s.dat contents did not match the expected value in "
    "l2Hash_7_%s.dat" % (GUID, GUID)
)
SUMMARY_LINE = "Total buckets checked=1, succeeded=0, failed=1"


def test_failure_detail_prefers_reason_line():
    out = NOISE_BEFORE + REASON_LINE + "\n" + SUMMARY_LINE + "\n" + HEALTH_AFTER
    assert len(HEALTH_AFTER) > ops.DETAIL_MAX  # the old out[-500:] showed only these
    assert ops.failure_detail(out) == REASON_LINE


def test_failure_detail_falls_back_to_summary():
    out = NOISE_BEFORE + SUMMARY_LINE + "\n" + HEALTH_AFTER
    assert ops.failure_detail(out) == SUMMARY_LINE


def test_failure_detail_falls_back_to_last_error_lines_not_health():
    errors = [
        "12-17-2026 09:12:01.%03d +0300 ERROR BucketBuilder - step %d" % (i, i) for i in range(5)
    ]
    health_error = "12-17-2026 09:12:02.000 +0300 ERROR health_reporter - feature=x color=red"
    out = NOISE_BEFORE + "\n".join(errors) + "\n" + health_error + "\n" + HEALTH_AFTER
    assert ops.failure_detail(out) == " | ".join(errors[-3:])


def test_failure_detail_falls_back_to_tail_and_caps_length():
    assert ops.failure_detail("") == "no output"
    assert ops.failure_detail("just this\n") == "just this"
    long_reason = "x Reason=" + "y" * 1000
    detail = ops.failure_detail(long_reason)
    assert len(detail) == ops.DETAIL_MAX and detail.startswith("...") and detail.endswith("y")


def test_failed_integrity_reason_comes_from_reason_line(
    archive, tmp_path, splunk_home, logger, monkeypatch
):
    make_bucket(archive, "idx", "db_200_100_7")
    # check-integrity exits 0 even when the bucket fails.
    out = NOISE_BEFORE + REASON_LINE + "\n" + SUMMARY_LINE + "\n" + HEALTH_AFTER
    monkeypatch.setenv("STUB_INTEGRITY_OUT", out)
    rows = list(ops.restore_buckets(plan_for(archive, tmp_path), settings(archive), logger, "a"))
    assert rows[0]["status"] == "failed"
    assert rows[0]["reason"] == "integrity check failed (rc=0): " + REASON_LINE
    assert not any(c.startswith("rebuild") for c in calls(splunk_home))


def test_failed_rebuild_reason_comes_from_error_line(
    archive, tmp_path, splunk_home, logger, monkeypatch
):
    make_bucket(archive, "idx", "db_200_100_7")
    error = "12-17-2026 09:12:01.900 +0300 ERROR BucketBuilder - Cannot open journal: bad header"
    monkeypatch.setenv("STUB_REBUILD_OUT", NOISE_BEFORE + error + "\n" + HEALTH_AFTER)
    monkeypatch.setenv("STUB_REBUILD_RC", "1")
    rows = list(ops.restore_buckets(plan_for(archive, tmp_path), settings(archive), logger, "a"))
    assert rows[0]["reason"] == "rebuild failed (rc=1): " + error


def test_step_timeout_says_so(archive, tmp_path, splunk_home, logger, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_7")
    monkeypatch.setenv("STUB_SLEEP", "3")
    rows = list(
        ops.restore_buckets(
            plan_for(archive, tmp_path), settings(archive, integrity_timeout=1), logger, "a"
        )
    )
    assert rows[0]["status"] == "failed"
    assert rows[0]["reason"].startswith("integrity check timed out after 1s")


# --- nothing to restore ---------------------------------------------------------


def test_no_buckets_in_range_yields_an_informational_row(archive, tmp_path, splunk_home, logger):
    plan = plan_for(archive, tmp_path, index="empty")
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "alice"))
    assert [(r["status"], r["bucket"]) for r in rows] == [(ops.NO_BUCKETS, "")]
    assert rows[0]["reason"] == "no archived buckets for index empty in this time range"
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert "status=no_buckets" in log and "index=empty" in log
    assert os.listdir(plan.thawed_dir) == [] and calls(splunk_home) == []


# Verbatim `splunk rebuild <bucket> main` on a corrupt journal, Splunk 9.4.8, rc=10 (paths cut).
REBUILD_CORRUPT_OUT = """USAGE: splunk rebuild <bucketPath> [<indexName>] [--ignore-read-error] [--no-log]
Please see 'splunk fsck' for more options.  This command is just a wrapper for 'splunk fsck'.

Redirecting to 'splunkd fsck' with args:
	repair --one-bucket --include-hots --bucket-path=/x/db_1786296476_1786296476_2 --index-name=main --log-to--splunkd-log 
WARN  SSLOptions - server.conf/[sslConfig]/sslVerifyServerCert is false disabling certificate validation; must be set to "true" for increased security
ERROR JournalSlice - Error reading compressed journal /x/db_1786296476_1786296476_2/rawdata/journal.zst while streaming: Error decompressing zstd block: Data corruption detected
WARN  Fsck - Repair entire bucket, index=main, tryWarmThenCold=0, bucket=/x/db_1786296476_1786296476_2, exists=1, localrc=18, failReason=Failed to get datatype or stub type from journal. error: Error parsing rawdata inside bucket path="/x/db_1786296476_1786296476_2": msg="Error reading compressed journal /x/db_1786296476_1786296476_2/rawdata/journal.zst while streaming: Error decompressing zstd block: Data corruption detected"
Rebuilding bucket failed
"""  # noqa: E501, W291
REBUILD_CORRUPT_REASON = (
    "Failed to get datatype or stub type from journal. error: Error parsing rawdata inside "
    'bucket path="/x/db_1786296476_1786296476_2": msg="Error reading compressed journal '
    "/x/db_1786296476_1786296476_2/rawdata/journal.zst while streaming: Error decompressing "
    'zstd block: Data corruption detected"'
)


def test_failure_detail_shows_fsck_fail_reason_from_real_rebuild_output():
    # The cause is in a WARN line's failReason= field, not in the ERROR line or the tail.
    assert ops.failure_detail(REBUILD_CORRUPT_OUT) == REBUILD_CORRUPT_REASON


def test_failure_detail_keeps_the_cause_when_paths_are_long():
    long_dir = "/opt/splunk/var/lib/splunk/defaultdb/thaweddb/.archive_restore_staging/" + "d" * 300
    out = REBUILD_CORRUPT_OUT.replace("/x/", long_dir + "/")
    detail = ops.failure_detail(out)
    assert len(detail) == ops.DETAIL_MAX
    assert detail.endswith('Data corruption detected"')
    assert "WARN  Fsck" not in detail


def test_failed_rebuild_of_corrupt_journal_reports_data_corruption(
    archive, tmp_path, splunk_home, logger, monkeypatch
):
    make_bucket(archive, "idx", "db_200_100_7")
    monkeypatch.setenv("STUB_REBUILD_OUT", REBUILD_CORRUPT_OUT)
    monkeypatch.setenv("STUB_REBUILD_RC", "10")
    rows = list(ops.restore_buckets(plan_for(archive, tmp_path), settings(archive), logger, "a"))
    assert rows[0]["status"] == "failed"
    assert rows[0]["reason"] == "rebuild failed (rc=10): " + REBUILD_CORRUPT_REASON
    assert "Data corruption detected" in rows[0]["reason"]
    assert os.listdir(plan_for(archive, tmp_path).thawed_dir) == []


# --- invalid archive entries -------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
def test_invalid_entries_are_reported_and_never_restored(
    archive, tmp_path, splunk_home, logger, dry_run
):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_1797240115_1797240116_6")
    make_bucket(archive, "idx", "db_bad_name")
    (archive / "idx" / "db_300_250_9" / "rawdata").mkdir(parents=True)
    found, invalid = bk.scan_index(archive, "idx")
    plan = ops.IndexPlan("idx", tmp_path / "thaweddb", found, [], invalid)
    plan.thawed_dir.mkdir()
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "a", dry_run=dry_run))
    assert [(r["bucket"], r["status"], r["reason"]) for r in rows[:3]] == [
        ("db_1797240115_1797240116_6", "invalid", "newest < oldest"),
        ("db_300_250_9", "invalid", "no rawdata journal"),
        ("db_bad_name", "invalid", "not a bucket name"),
    ]
    assert rows[3]["bucket"] == "db_200_100_7"
    assert rows[3]["status"] == ("would_restore" if dry_run else "restored")
    assert sorted(os.listdir(plan.thawed_dir)) == ([] if dry_run else ["db_200_100_7"])
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert log.count("status=invalid") == 3 and "WARNING" in log


def test_only_invalid_entries_still_says_no_buckets(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_100_200_1")
    found, invalid = bk.scan_index(archive, "idx")
    plan = ops.IndexPlan("idx", tmp_path, found, [], invalid)
    rows = list(ops.restore_buckets(plan, settings(archive), logger, "a"))
    assert [r["status"] for r in rows] == ["invalid", "no_buckets"]


def test_a_bad_bucket_already_in_thaweddb_can_still_be_deleted(tmp_path, logger):
    # An earlier version restored newest < oldest buckets; Splunk never loads them.
    thawed = tmp_path / "thaweddb"
    make_thawed(thawed, "db_1797240115_1797240116_6")
    rows = list(ops.delete_thawed("idx", thawed, ["db_1797240115_1797240116_6"], logger, "a"))
    assert rows[0]["status"] == "deleted" and not os.listdir(thawed)
