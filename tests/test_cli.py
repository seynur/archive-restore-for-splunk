import json
import logging
import os
import time

import pytest

import archive_restore_cli as cli
from archive_restore import local_ctx as lc
from conftest import LOCAL_GUID, btool_file, make_bucket


@pytest.fixture
def instance(archive, splunk_home, tmp_path, monkeypatch):
    """An installed app (archive_root) and index `idx` with thawedPath under $SPLUNK_DB."""
    db = tmp_path / "db"
    (db / "idx" / "thaweddb").mkdir(parents=True)
    monkeypatch.setenv("SPLUNK_DB", str(db))
    btool_file(splunk_home, "archive_restore", "settings", "archive_root = %s\n" % archive)
    btool_file(
        splunk_home,
        "indexes",
        "idx",
        "federated.dataset = \nhomePath = $SPLUNK_DB/$_index_name/db\n"
        "coldPath = volume:cold/idx/colddb\nthawedPath = $SPLUNK_DB/idx/thaweddb\n",
    )
    btool_file(splunk_home, "indexes", "volume:cold", "path = %s\n" % (tmp_path / "cold"))
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 0\n")
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_400_300_2")
    return db / "idx" / "thaweddb"


@pytest.fixture(autouse=True)
def fresh_cli_logger():
    # setup_logger caches its handler per process; each test has its own SPLUNK_HOME.
    yield
    lg = logging.getLogger("archive_restore.cli")
    for h in list(lg.handlers):
        h.close()
        lg.removeHandler(h)


def run_json(capsys, *argv):
    rc = cli.main(list(argv) + ["--json"])
    out = capsys.readouterr().out
    return rc, [json.loads(line) for line in out.splitlines()]


# --- local_ctx ---------------------------------------------------------------


def test_btool_reads_only_its_stanza(splunk_home):
    btool_file(
        splunk_home, "indexes", "idx", "thawedPath = /t\nkey = a=b\n[other]\nthawedPath = /x\n"
    )
    assert lc.btool("indexes", "idx") == {"thawedPath": "/t", "key": "a=b"}
    assert lc.btool("indexes", "missing") == {}


def test_btool_failure_fails_closed(splunk_home, monkeypatch):
    monkeypatch.setenv("STUB_BTOOL_RC", "1")
    with pytest.raises(lc.LocalContextError, match="btool"):
        lc.btool("indexes", "idx")


def test_thawed_dir_expands_splunk_db(instance):
    assert lc.thawed_dir("idx") == instance


def test_live_dirs_resolve_index_name_and_volume(instance, tmp_path):
    assert lc.live_dirs("idx") == [
        tmp_path / "db" / "idx" / "db",
        tmp_path / "cold" / "idx" / "colddb",
    ]


def test_live_dirs_unknown_volume_fails_closed(instance, splunk_home):
    (splunk_home / "btool" / "indexes.volume:cold").unlink()
    with pytest.raises(lc.LocalContextError, match="unknown volume 'cold'"):
        lc.live_dirs("idx")


def test_restore_fails_only_the_bucket_whose_id_a_live_bucket_uses(instance, tmp_path, capsys):
    # Before: exit 2 (rejected) and nothing restored.
    live = tmp_path / "db" / "idx" / "db" / "db_900_800_2"  # same local id as db_400_300_2
    live.mkdir(parents=True)
    rc = cli.main(["restore", "--index", "idx", "--yes", "--json"])
    rows = {r["bucket"]: r for r in map(json.loads, capsys.readouterr().out.splitlines())}
    assert rc == cli.EXIT_FAILED
    assert rows["db_200_100_1"]["status"] == "restored"
    assert rows["db_400_300_2"]["status"] == "failed"
    assert (
        "bucket ID 2~%s is already used by %s" % (LOCAL_GUID, live)
        in (rows["db_400_300_2"]["reason"])
    )


def test_list_shows_the_id_conflict(instance, tmp_path, capsys):
    (tmp_path / "db" / "idx" / "db" / "hot_v1_2").mkdir(parents=True)
    assert cli.main(["list", "--index", "idx", "--json"]) == cli.EXIT_OK
    rows = {r["bucket"]: r for r in map(json.loads, capsys.readouterr().out.splitlines())}
    assert rows["db_400_300_2"]["state"] == "conflict"
    assert rows["db_200_100_1"]["state"] == "archived"


def test_min_free_from_btool(instance, splunk_home, capsys):
    assert lc.min_free().mb == 0
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 99%\n")
    assert lc.min_free().percent == 99.0
    rc = cli.main(["restore", "--index", "idx", "--yes"])  # nobody has 99% of a disk free
    assert rc == cli.EXIT_REJECTED and "minFreeSpace 99.0%" in capsys.readouterr().err
    (splunk_home / "btool" / "server.diskUsage").unlink()
    assert lc.min_free().mb == 5000  # absent: Splunk's default


@pytest.mark.parametrize(
    "mode,role",
    [
        ("disabled", "standalone"),
        ("peer", "cluster_peer"),
        ("slave", "cluster_peer"),
        ("searchhead", "search_head"),
        ("manager", "cluster_manager"),
        ("master", "cluster_manager"),
    ],
)
def test_instance_role_from_btool(splunk_home, mode, role):
    btool_file(splunk_home, "server", "clustering", "mode = %s\n" % mode)
    assert lc.instance_role() == role


@pytest.mark.parametrize("value", ["false", "0", "False", "no"])
def test_shc_member_is_a_search_head(splunk_home, value):
    # Before: only [clustering] was read, so an SHC member with mode = disabled passed.
    btool_file(splunk_home, "server", "shclustering", "disabled = %s\nmode = member\n" % value)
    assert lc.instance_role() == "search_head"


@pytest.mark.parametrize("body", ["disabled = true\nmode = member\n", "disabled = 1\n"])
def test_disabled_shclustering_does_not_matter(splunk_home, body):
    # Splunk's default [shclustering] has mode = member but disabled = true.
    btool_file(splunk_home, "server", "shclustering", body)
    assert lc.instance_role() == "standalone"


@pytest.mark.parametrize("body", [None, "", "disabled =\n", "disabled = maybe\n"])
def test_shclustering_without_disabled_fails_closed(splunk_home, body):
    f = splunk_home / "btool" / "server.shclustering"
    if body is None:
        f.unlink()
    else:
        btool_file(splunk_home, "server", "shclustering", body)
    with pytest.raises(lc.LocalContextError, match="\\[shclustering\\] disabled"):
        lc.instance_role()


@pytest.mark.parametrize("body", [None, "", "mode =\n", "mode =   \n"])
def test_instance_role_without_mode_fails_closed(splunk_home, body):
    # Splunk's default always sets mode = disabled; no stanza, no key or no value is broken.
    f = splunk_home / "btool" / "server.clustering"
    if body is None:
        f.unlink()
    else:
        btool_file(splunk_home, "server", "clustering", body)
    with pytest.raises(lc.LocalContextError, match="\\[clustering\\] mode not found"):
        lc.instance_role()


def test_instance_role_unknown_mode_fails_closed(splunk_home):
    btool_file(splunk_home, "server", "clustering", "mode = galaxy\n")
    with pytest.raises(lc.LocalContextError, match="galaxy"):
        lc.instance_role()


@pytest.mark.parametrize("mode", ["peer", "slave", "searchhead", "manager"])
def test_restore_refused_in_a_cluster(instance, archive, splunk_home, capsys, mode):
    btool_file(splunk_home, "server", "clustering", "mode = %s\n" % mode)
    for argv in (["restore", "--index", "idx"], ["restore", "--index", "idx", "--yes"]):
        rc = cli.main(argv)
        assert rc == cli.EXIT_REJECTED
        assert "indexer clusters are not supported" in capsys.readouterr().err
    assert os.listdir(str(instance)) == []


def test_local_guid_from_instance_cfg(splunk_home):
    assert lc.local_guid() == LOCAL_GUID
    (splunk_home / "etc" / "instance.cfg").write_text("[general]\nguid = nope\n")
    with pytest.raises(lc.LocalContextError, match="guid"):
        lc.local_guid()
    (splunk_home / "etc" / "instance.cfg").unlink()
    with pytest.raises(lc.LocalContextError, match="cannot read"):
        lc.local_guid()


def test_restore_rejected_without_instance_guid(instance, splunk_home, capsys):
    (splunk_home / "etc" / "instance.cfg").unlink()
    rc = cli.main(["restore", "--index", "idx", "--yes"])
    assert rc == cli.EXIT_REJECTED and os.listdir(str(instance)) == []


def test_thawed_dir_unknown_index(instance):
    with pytest.raises(lc.UnknownIndex):
        lc.thawed_dir("nope")


def test_thawed_dir_unresolved_variable_fails(instance, monkeypatch):
    monkeypatch.delenv("SPLUNK_DB")
    with pytest.raises(lc.LocalContextError, match="splunk cmd"):
        lc.thawed_dir("idx")


def test_load_settings_missing_app(splunk_home):
    with pytest.raises(lc.LocalContextError, match="not found"):
        lc.load_settings()


def test_check_owner(tmp_path, monkeypatch):
    lc.check_owner([tmp_path])
    monkeypatch.setattr(lc.os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(lc.LocalContextError, match="run as the user"):
        lc.check_owner([tmp_path])


# --- CLI ---------------------------------------------------------------------


def test_list_summary_and_buckets(instance, capsys):
    rc, rows = run_json(capsys, "list")
    assert rc == 0 and rows[0]["index"] == "idx" and rows[0]["buckets"] == 2
    rc, rows = run_json(capsys, "list", "--index", "idx", "--earliest", "150", "--latest", "250")
    assert rc == 0 and [(r["bucket"], r["state"]) for r in rows] == [("db_200_100_1", "archived")]


def test_list_sizes_only_on_request(instance, capsys):
    rc, rows = run_json(capsys, "list")
    assert rc == 0 and rows[0]["bytes"] is None
    rc, rows = run_json(capsys, "list", "--sizes")
    assert rc == 0 and rows[0]["bytes"] == 2 * (10 + 2)


def test_list_names_only(instance, capsys):
    rc, rows = run_json(capsys, "list", "--names-only")
    assert rc == 0 and rows == [{"index": "idx"}]


def test_list_text_table(instance, capsys):
    assert cli.main(["list", "--index", "idx"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == [
        "index",
        "bucket",
        "earliest",
        "latest",
        "bytes",
        "has_l2hash",
        "state",
        "reason",
    ]
    assert len(lines) == 3


def test_restore_is_a_dry_run_without_yes(instance, capsys):
    rc, rows = run_json(capsys, "restore", "--index", "idx")
    assert rc == cli.EXIT_DRY_RUN
    assert {r["status"] for r in rows} == {"would_restore"}
    assert os.listdir(str(instance)) == []


def test_restore_yes_then_skip(instance, splunk_home, capsys):
    rc, rows = run_json(capsys, "restore", "--index", "idx", "--yes")
    assert rc == 0 and [r["status"] for r in rows] == ["restored", "restored"]
    rc, rows = run_json(capsys, "restore", "--index", "idx", "--yes")
    assert rc == 0 and {r["status"] for r in rows} == {"skipped"}
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert "user=cli:" in log and "status=restored" in log


def test_restore_counts_unsigned_buckets(instance, archive, capsys):
    make_bucket(archive, "idx", "db_600_500_3", l2hash=False)
    rc, rows = run_json(capsys, "restore", "--index", "idx")
    assert rc == cli.EXIT_DRY_RUN
    rc = cli.main(["restore", "--index", "idx", "--yes", "--json"])
    captured = capsys.readouterr()
    statuses = [json.loads(line)["status"] for line in captured.out.splitlines()]
    assert rc == cli.EXIT_OK and statuses == ["restored", "restored", "restored_unverified"]
    assert "warning: 1 bucket(s) restored without integrity verification" in captured.err


@pytest.mark.parametrize("yes, code", [(True, cli.EXIT_OK), (False, cli.EXIT_DRY_RUN)])
def test_restore_with_no_buckets_in_range_informs(instance, splunk_home, capsys, yes, code):
    # Not a failure (1) and not a refused precondition (2): the run completed with nothing
    # to do, like an all-skipped run.
    argv = ["restore", "--index", "idx", "--earliest", "1000", "--latest", "2000", "--json"]
    rc = cli.main(argv + (["--yes"] if yes else []))
    captured = capsys.readouterr()
    rows = [json.loads(line) for line in captured.out.splitlines()]
    assert rc == code
    assert [r["status"] for r in rows] == ["no_buckets"]
    assert "note: no archived buckets for index idx in this time range" in captured.err
    assert os.listdir(str(instance)) == []
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert "status=no_buckets" in log


def test_restore_failure_exit_code(instance, capsys, monkeypatch):
    monkeypatch.setenv("STUB_REBUILD_RC", "1")
    rc, rows = run_json(capsys, "restore", "--index", "idx", "--yes")
    assert rc == cli.EXIT_FAILED and rows[0]["status"] == "failed"


def test_restore_rejected(instance, splunk_home, capsys):
    rc = cli.main(["restore", "--index", "nope", "--yes"])
    assert rc == cli.EXIT_REJECTED and "does not exist" in capsys.readouterr().err
    log = (splunk_home / "var" / "log" / "splunk" / "archive_restore.log").read_text()
    assert "status=rejected" in log


def test_restore_refused_for_other_user(instance, capsys, monkeypatch):
    monkeypatch.setattr(lc.os, "geteuid", lambda: os.getuid() + 1)
    rc, _ = run_json(capsys, "restore", "--index", "idx", "--yes")
    assert rc == cli.EXIT_REJECTED and os.listdir(str(instance)) == []


def test_delete_dry_run_then_yes(instance, capsys):
    run_json(capsys, "restore", "--index", "idx", "--yes")
    rc, rows = run_json(
        capsys, "delete", "--index", "idx", "--bucket", "*", "--earliest", "1", "--latest", "250"
    )
    assert rc == cli.EXIT_DRY_RUN and [(r["bucket"], r["status"]) for r in rows] == [
        ("db_200_100_1", "would_delete")
    ]
    assert len(os.listdir(str(instance))) == 2
    rc, rows = run_json(capsys, "delete", "--index", "idx", "--bucket", "db_200_100_1", "--yes")
    assert rc == 0 and rows[0]["status"] == "deleted"
    assert os.listdir(str(instance)) == ["db_400_300_2"]


@pytest.mark.parametrize("yes", [[], ["--yes"]])
def test_delete_star_for_all_time_is_rejected(instance, capsys, yes):
    run_json(capsys, "restore", "--index", "idx", "--yes")
    rc = cli.main(["delete", "--index", "idx", "--bucket", "*"] + yes)
    assert rc == cli.EXIT_REJECTED and "bounded time range" in capsys.readouterr().err
    assert len(os.listdir(str(instance))) == 2


def test_delete_takes_one_index(instance, capsys):
    rc, _ = run_json(capsys, "delete", "--index", "idx,other", "--bucket", "*", "--yes")
    assert rc == cli.EXIT_REJECTED


@pytest.mark.parametrize(
    "value,epoch",
    [
        ("2024-01-01T00:00:00+03:00", 1704056400),
        ("2024-01-01 00:00:00+03:00", 1704056400),
        ("2024-01-01T00:00+03:00", 1704056400),
        ("2024-01-01T05:30:00-05:30", 1704106800),  # 11:00 UTC
        ("2024-01-01T00:00:00Z", 1704067200),
        ("2024-01-01T00:00:00+0000", 1704067200),
        ("1704067200", 1704067200),
    ],
)
def test_parse_time_with_utc_offset(value, epoch):
    assert cli.parse_time(value) == epoch


@pytest.mark.parametrize(
    "value,fields",
    [
        ("2024-01-31", (2024, 1, 31, 0, 0, 0)),
        ("2024-01-31T10:30", (2024, 1, 31, 10, 30, 0)),
        ("2024-01-31 10:30:15", (2024, 1, 31, 10, 30, 15)),
    ],
)
def test_parse_time_without_offset_is_local(value, fields, monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Istanbul")
    time.tzset()
    try:
        expected = int(time.mktime(fields + (0, 0, -1)))
        assert cli.parse_time(value) == expected
        if value == "2024-01-31":
            assert expected == 1706648400  # 2024-01-31 00:00 +03:00
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


@pytest.mark.parametrize(
    "value",
    ["x", "2024-13-01", "2024-01-01T00:00+25:00", "2024-01-01 00:00:00 +03:00", "01/02/2024"],
)
def test_parse_time_rejects(value):
    with pytest.raises(cli.argparse.ArgumentTypeError):
        cli.parse_time(value)


@pytest.mark.parametrize(
    "value,ok",
    [("1700000000", True), ("2024-01-31", True), ("2024-01-31T10:30", True), ("x", False)],
)
def test_parse_time(value, ok):
    if ok:
        assert cli.parse_time(value) > 0
    else:
        with pytest.raises(cli.argparse.ArgumentTypeError):
            cli.parse_time(value)


def test_list_and_restore_warn_about_invalid_entries(instance, archive, capsys):
    make_bucket(archive, "idx", "db_1797240115_1797240116_6")
    make_bucket(archive, "idx", "db_bad_name")
    rc, rows = run_json(capsys, "list", "--index", "idx")
    assert rc == 0
    assert [(r["bucket"], r["state"]) for r in rows if r["state"] == "invalid"] == [
        ("db_1797240115_1797240116_6", "invalid"),
        ("db_bad_name", "invalid"),
    ]
    rc = cli.main(["restore", "--index", "idx", "--yes", "--json"])
    captured = capsys.readouterr()
    rows = [json.loads(line) for line in captured.out.splitlines()]
    # Reported, not a failed run: exit 0; the good buckets are restored.
    assert rc == cli.EXIT_OK
    assert [r["status"] for r in rows] == ["invalid", "invalid", "restored", "restored"]
    assert sorted(os.listdir(str(instance))) == ["db_200_100_1", "db_400_300_2"]
    assert (
        "warning: archive entry idx/db_1797240115_1797240116_6 is not restorable: "
        "newest < oldest" in captured.err
    )
    assert "warning: archive entry idx/db_bad_name is not restorable: not a bucket name" in (
        captured.err
    )


def test_help_lists_the_exit_codes(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "exit codes: 0 ok, 1 some buckets failed, 2 rejected (usage, config, preflight or "
        "another run in progress), 3 dry run" in out
    )
    assert (cli.EXIT_OK, cli.EXIT_FAILED, cli.EXIT_REJECTED, cli.EXIT_DRY_RUN) == (0, 1, 2, 3)
