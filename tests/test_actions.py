import os

import pytest

from archive_restore import actions, ops
from archive_restore import buckets as bk
from archive_restore.config import MinFree, Settings
from conftest import LOCAL_GUID, make_bucket, make_thawed

NO_FLOOR = MinFree(mb=0)


def host(role=ops.STANDALONE):
    return ops.Instance(role=role, min_free=NO_FLOOR, guid=LOCAL_GUID)


HOST = host()


def live_fn(tmp_path):
    def fn(name):
        return [tmp_path / "live" / name / "db", tmp_path / "live" / name / "colddb"]

    return fn


def thawed_fn(tmp_path, known=("idx", "other")):
    def fn(name):
        if name not in known:
            raise actions.IndexNotFound(name)
        d = tmp_path / "thawed" / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    return fn


def test_list_summary(archive):
    make_bucket(archive, "idx", "db_200_100_1", size=5)
    make_bucket(archive, "idx", "db_400_300_2", size=5)
    make_bucket(archive, "other", "db_50_10_3")
    rows = list(actions.list_summary(archive))
    assert [(r["index"], r["buckets"], r["earliest"], r["latest"]) for r in rows] == [
        ("idx", 2, 100, 400),
        ("other", 1, 10, 50),
    ]


def test_list_buckets_states(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_400_300_2")
    make_bucket(archive, "idx", "rb_300_250_5")
    make_bucket(archive, "idx", "db_340_320_6")
    make_bucket(archive, "idx", "db_900_800_3")  # outside the range
    make_bucket(archive, "gone", "db_200_100_4")
    fn = thawed_fn(tmp_path)
    make_thawed(fn("idx"), "db_400_300_2")
    make_thawed(fn("idx"), "db_300_250_5")  # the db_ copy of rb_300_250_5
    (fn("idx") / "db_340_320_6").write_text("not a bucket")  # the restore would fail
    rows = list(
        actions.list_buckets(archive, ["idx", "gone"], 150, 350, fn, live_fn(tmp_path), LOCAL_GUID)
    )
    assert [(r["index"], r["bucket"], r["state"]) for r in rows] == [
        ("idx", "db_200_100_1", "archived"),
        ("idx", "rb_300_250_5", "thawed"),
        ("idx", "db_400_300_2", "thawed"),
        ("idx", "db_340_320_6", "conflict"),
        ("gone", "db_200_100_4", "index_missing"),
    ]
    assert (
        rows[3]["reason"] == "db_340_320_6 in thaweddb exists but is not a directory; move it away"
    )
    assert [r["reason"] for r in rows if r["state"] != "conflict"] == [None] * 4


def list_rows(archive, tmp_path, earliest=0, latest=10**6):
    return {
        r["bucket"]: r
        for r in actions.list_buckets(
            archive, ["idx"], earliest, latest, thawed_fn(tmp_path), live_fn(tmp_path), LOCAL_GUID
        )
    }


@pytest.mark.parametrize("where", ["db", "colddb"])
def test_list_marks_a_bucket_id_used_in_a_live_dir_as_conflict(archive, tmp_path, where):
    # Before: "archived", and the restore then rejected the whole run.
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_8")
    used = tmp_path / "live" / "idx" / where / "db_900_800_7"
    used.mkdir(parents=True)
    rows = list_rows(archive, tmp_path)
    assert rows["db_200_100_7"]["state"] == "conflict"
    assert (
        "bucket ID 7~%s is already used by %s" % (LOCAL_GUID, used)
        in (rows["db_200_100_7"]["reason"])
    )
    assert rows["db_400_300_8"]["state"] == "archived"


def test_list_marks_a_bucket_id_thawed_under_another_name_as_conflict(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_7")
    make_thawed(thawed_fn(tmp_path)("idx"), "db_900_800_7")
    rows = list_rows(archive, tmp_path)
    assert rows["db_200_100_7"]["state"] == "conflict"
    assert "db_900_800_7" in rows["db_200_100_7"]["reason"]


def test_list_marks_buckets_sharing_an_id_in_the_selection_as_conflict(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_7")
    make_bucket(archive, "idx", "db_600_500_8")
    rows = list_rows(archive, tmp_path)
    assert {n: r["state"] for n, r in rows.items()} == {
        "db_200_100_7": "conflict",
        "db_400_300_7": "conflict",
        "db_600_500_8": "archived",
    }
    assert "shared with archived bucket db_400_300_7" in rows["db_200_100_7"]["reason"]
    # Out of the selection, the other bucket does not count.
    assert list_rows(archive, tmp_path, 0, 250)["db_200_100_7"]["state"] == "archived"


def test_list_and_restore_agree_on_id_conflicts(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_8")
    (tmp_path / "live" / "idx" / "db").mkdir(parents=True)
    (tmp_path / "live" / "idx" / "db" / "hot_v1_7").mkdir()
    listed = list_rows(archive, tmp_path)
    settings = Settings(archive_root=archive)
    plans = actions.plan_restore(
        settings, ["idx"], 0, 10**6, thawed_fn(tmp_path), live_fn(tmp_path)
    )
    rows = {
        r["bucket"]: r for r in actions.run_restore(plans, settings, logger, "u", instance=HOST)
    }
    assert rows["db_200_100_7"]["status"] == "failed"
    assert rows["db_200_100_7"]["reason"] == listed["db_200_100_7"]["reason"]
    assert rows["db_400_300_8"]["status"] == "restored"


def test_plan_and_run_restore(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "other", "db_200_100_2")
    settings = Settings(archive_root=archive)
    plans = actions.plan_restore(
        settings, ["idx", "other"], 0, 1000, thawed_fn(tmp_path), live_fn(tmp_path)
    )
    rows = list(actions.run_restore(plans, settings, logger, "u", instance=HOST))
    assert [(r["index"], r["status"]) for r in rows] == [("idx", "restored"), ("other", "restored")]


def test_overlapping_ranges_restore_only_the_new_buckets(archive, tmp_path, splunk_home, logger):
    for name in ("db_200_100_1", "db_400_300_2", "db_600_500_3"):
        make_bucket(archive, "idx", name)
    settings = Settings(archive_root=archive)
    fn = thawed_fn(tmp_path)
    first = list(
        actions.run_restore(
            actions.plan_restore(settings, ["idx"], 0, 350, fn, live_fn(tmp_path)),
            settings,
            logger,
            "u",
            instance=HOST,
        )
    )
    assert [(r["bucket"], r["status"]) for r in first] == [
        ("db_200_100_1", "restored"),
        ("db_400_300_2", "restored"),
    ]
    second = list(
        actions.run_restore(
            actions.plan_restore(settings, ["idx"], 250, 650, fn, live_fn(tmp_path)),
            settings,
            logger,
            "u",
            instance=HOST,
        )
    )
    assert [(r["bucket"], r["status"]) for r in second] == [
        ("db_400_300_2", "skipped"),
        ("db_600_500_3", "restored"),
    ]


def test_run_restore_preflight_fails_before_any_change(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_400_300_2")
    settings = Settings(archive_root=archive, max_buckets_per_run=1)
    plans = actions.plan_restore(settings, ["idx"], 0, 1000, thawed_fn(tmp_path), live_fn(tmp_path))
    with pytest.raises(ops.PreflightError):
        list(actions.run_restore(plans, settings, logger, "u", instance=HOST))
    assert list(plans[0].thawed_dir.iterdir()) == []


def test_plan_restore_unknown_index_raises(archive, tmp_path):
    with pytest.raises(actions.IndexNotFound):
        actions.plan_restore(
            Settings(archive_root=archive), ["nope"], 0, 1, thawed_fn(tmp_path), live_fn(tmp_path)
        )


def test_delete_targets(tmp_path):
    thawed = tmp_path / "thaweddb"
    for n in ("db_200_100_1", "db_400_300_2", "db_900_800_3", "junk"):
        (thawed / n).mkdir(parents=True)
    assert actions.delete_targets(thawed, "*", 150, 350) == ["db_200_100_1", "db_400_300_2"]
    assert actions.delete_targets(thawed, "db_900_800_3", 0, 1) == ["db_900_800_3"]
    assert actions.delete_targets(tmp_path / "missing", "*", 1, 1000) == []


@pytest.mark.parametrize("earliest", [0, -1])
def test_delete_star_needs_a_bounded_time_range(tmp_path, earliest):
    thawed = tmp_path / "thaweddb"
    (thawed / "db_200_100_1").mkdir(parents=True)
    with pytest.raises(ops.PreflightError, match="bounded time range"):
        actions.delete_targets(thawed, "*", earliest, 1000)
    assert actions.delete_targets(thawed, "db_200_100_1", 0, 1000) == ["db_200_100_1"]


def test_delete_dry_run_changes_nothing(tmp_path, splunk_home, logger):
    thawed = tmp_path / "thaweddb"
    (thawed / "db_200_100_1").mkdir(parents=True)
    names = ["db_200_100_1", "db_9_8_7", "../x"]
    rows = list(actions.run_delete("idx", thawed, names, logger, "u", tmp_path / "arch", True))
    assert [r["status"] for r in rows] == ["would_delete", "not_found", "failed"]
    assert (thawed / "db_200_100_1").is_dir()
    log = splunk_home / "var" / "log" / "splunk" / "archive_restore.log"
    assert not log.exists() or "action=delete" not in log.read_text()


def test_run_delete(tmp_path, splunk_home, logger):
    thawed = tmp_path / "thaweddb"
    (thawed / "db_200_100_1").mkdir(parents=True)
    rows = list(actions.run_delete("idx", thawed, ["db_200_100_1"], logger, "u", tmp_path / "arch"))
    assert rows[0]["status"] == "deleted" and not (thawed / "db_200_100_1").exists()


def test_preflight_runs_under_the_run_lock(archive, tmp_path, splunk_home, logger, monkeypatch):
    # Two runs must never both count the same free space: preflight sees the lock held.
    make_bucket(archive, "idx", "db_200_100_1")
    settings = Settings(archive_root=archive)
    plans = actions.plan_restore(settings, ["idx"], 0, 1000, thawed_fn(tmp_path), live_fn(tmp_path))
    seen = []

    def probe(plans, settings, instance, dry_run=False):
        with pytest.raises(ops.RestoreBusy):
            with ops.exclusive_lock(ops.lock_path()):
                pass
        seen.append(instance)

    monkeypatch.setattr(ops, "preflight", probe)
    list(actions.run_restore(plans, settings, logger, "u", instance=HOST))
    assert seen == [HOST]


def test_busy_lock_rejects_before_preflight(archive, tmp_path, splunk_home, logger, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_1")
    settings = Settings(archive_root=archive)
    plans = actions.plan_restore(settings, ["idx"], 0, 1000, thawed_fn(tmp_path), live_fn(tmp_path))
    monkeypatch.setattr(ops, "preflight", lambda *a: pytest.fail("preflight outside the lock"))
    with ops.exclusive_lock(ops.lock_path()):
        with pytest.raises(ops.RestoreBusy):
            list(actions.run_restore(plans, settings, logger, "u", instance=HOST))


@pytest.mark.parametrize("layout", ["thawed_in_archive", "archive_in_thawed", "same", "via_link"])
def test_thaweddb_overlapping_archive_is_refused(archive, tmp_path, splunk_home, logger, layout):
    bucket = make_bucket(archive, "idx", "db_200_100_1")
    if layout == "thawed_in_archive":
        thawed, root = archive / "idx" / "thaweddb", archive
    elif layout == "archive_in_thawed":
        thawed, root = archive.parent, archive
    elif layout == "same":
        thawed, root = archive / "idx", archive / "idx"
    else:  # thaweddb is a link into the archive
        thawed, root = tmp_path / "link", archive
        os.symlink(str(archive / "idx"), str(thawed))
    thawed.mkdir(exist_ok=True)
    settings = Settings(archive_root=root)
    plan = [ops.IndexPlan("idx", thawed, bk.scan_index(archive, "idx")[0], [])]
    with pytest.raises(ops.PreflightError, match="overlap"):
        list(actions.run_restore(plan, settings, logger, "u", instance=HOST))
    with pytest.raises(ops.PreflightError, match="overlap"):
        list(actions.run_delete("idx", thawed, [bucket.name], logger, "u", root))
    assert bucket.is_dir() and (bucket / "rawdata" / "journal.zst").exists()


def test_list_index_names_reads_no_bucket(archive, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "other", "db_50_10_3")
    monkeypatch.setattr(bk, "scan_index", lambda *a, **k: pytest.fail("scanned a bucket"))
    assert list(actions.list_index_names(archive)) == [{"index": "idx"}, {"index": "other"}]


def _leftovers(thawed):
    staging = thawed / ops.STAGING_DIR
    (staging / "db_900_800_9" / "db_900_800_9" / "rawdata").mkdir(parents=True)  # killed run
    return staging


def test_stale_staging_is_cleared_under_the_lock(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    settings = Settings(archive_root=archive)
    fn = thawed_fn(tmp_path)
    staging = _leftovers(fn("idx"))
    outside = tmp_path / "outside" / "db_700_600_8"
    outside.mkdir(parents=True)
    os.symlink(str(outside), str(staging / "db_700_600_8"))  # a link: left alone
    (staging / "notes").mkdir()  # not a bucket name: left alone
    plans = actions.plan_restore(settings, ["idx"], 0, 1000, fn, live_fn(tmp_path))
    rows = list(actions.run_restore(plans, settings, logger, "u", instance=HOST))
    assert rows[0]["status"] == "restored"
    assert sorted(os.listdir(str(staging))) == ["db_700_600_8", "notes"]
    assert outside.is_dir()  # never followed
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert "bucket=db_900_800_9 status=staging_cleared" in log


def test_stale_staging_is_kept_on_dry_run(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    settings = Settings(archive_root=archive)
    fn = thawed_fn(tmp_path)
    staging = _leftovers(fn("idx"))
    plans = actions.plan_restore(settings, ["idx"], 0, 1000, fn, live_fn(tmp_path))
    list(actions.run_restore(plans, settings, logger, "u", True, instance=HOST))
    assert os.listdir(str(staging)) == ["db_900_800_9"]


def test_symlinked_staging_root_fails_closed(archive, tmp_path, splunk_home, logger):
    make_bucket(archive, "idx", "db_200_100_1")
    settings = Settings(archive_root=archive)
    fn = thawed_fn(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "db_900_800_9").mkdir(parents=True)
    os.symlink(str(elsewhere), str(fn("idx") / ops.STAGING_DIR))
    plans = actions.plan_restore(settings, ["idx"], 0, 1000, fn, live_fn(tmp_path))
    with pytest.raises(ops.PreflightError, match="not a real directory"):
        list(actions.run_restore(plans, settings, logger, "u", instance=HOST))
    assert (elsewhere / "db_900_800_9").is_dir()


def test_empty_staging_dir_is_removed(tmp_path):
    (tmp_path / ops.STAGING_DIR / "db_900_800_9").mkdir(parents=True)
    assert ops.clear_stale_staging(tmp_path) == ["db_900_800_9"]
    assert not (tmp_path / ops.STAGING_DIR).exists()
    assert ops.clear_stale_staging(tmp_path) == []


@pytest.mark.parametrize("role", [ops.SEARCH_HEAD, ops.CLUSTER_MANAGER, ops.CLUSTER_PEER])
def test_restore_refused_off_a_standalone_indexer(archive, tmp_path, splunk_home, logger, role):
    make_bucket(archive, "idx", "db_200_100_1")
    settings = Settings(archive_root=archive)
    fn = thawed_fn(tmp_path)
    plans = actions.plan_restore(settings, ["idx"], 0, 1000, fn, live_fn(tmp_path))
    with pytest.raises(ops.PreflightError, match="indexer clusters are not supported"):
        list(actions.run_restore(plans, settings, logger, "u", instance=host(role)))
    assert list(fn("idx").iterdir()) == []


def test_default_summary_opens_no_bucket(archive, tmp_path, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "rb_200_100_1")  # same bucket: counted once
    make_bucket(archive, "idx", "db_400_300_2")
    (archive / "idx" / "notes.txt").write_text("x")
    elsewhere = make_bucket(tmp_path, "elsewhere", "db_900_800_9")
    os.symlink(str(elsewhere), str(archive / "idx" / "db_900_800_9"))  # never counted
    for fn in ("scan_index", "dir_size", "has_l2hash", "has_symlink"):
        monkeypatch.setattr(bk, fn, lambda *a, **k: pytest.fail("opened a bucket"))
    rows = list(actions.list_summary(archive))
    assert rows == [{"index": "idx", "buckets": 2, "earliest": 100, "latest": 400, "bytes": None}]


def test_summary_with_sizes(archive):
    make_bucket(archive, "idx", "db_200_100_1", size=5)
    rows = list(actions.list_summary(archive, sizes=True))
    assert rows[0]["bytes"] == 5 + 2 and rows[0]["buckets"] == 1
