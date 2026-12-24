"""The search commands' generate(), run against fake splunkd services and the splunk stub."""

import io
import json
import logging
from types import SimpleNamespace

import archivedelete
import archivelist
import archiverestore
import pytest
from splunklib.binding import HTTPError

from conftest import LOCAL_GUID, btool_file, make_bucket, make_thawed


def forbidden(path):
    response = SimpleNamespace(
        status=403, reason="Forbidden", headers=[], body=io.BytesIO(b"<msg>no list_settings</msg>")
    )
    return HTTPError(response, "GET %s" % path)


class Confs:
    """configs/conf-*: archive_restore.conf is readable; server.conf needs list_settings."""

    def __init__(self, archive_root):
        self.settings = SimpleNamespace(content={"archive_root": str(archive_root)})

    def __getitem__(self, name):
        if name == "archive_restore":
            return {"settings": self.settings}
        raise forbidden("configs/conf-%s" % name)


class Service:
    def __init__(self, archive_root, db, roles=("indexer", "license_master", "kv_store")):
        self.roles = list(roles)
        self.confs = Confs(archive_root)
        content = {
            "thawedPath_expanded": str(db / "thaweddb"),
            "homePath_expanded": str(db / "db"),
            "coldPath_expanded": str(db / "colddb"),
        }
        self.indexes = {"idx": SimpleNamespace(content=content)}

    def get(self, path, **kw):
        if path == "authentication/current-context":
            content = {"capabilities": ["archive_restore"]}
        elif path == "server/info":
            content = {"server_roles": self.roles, "guid": LOCAL_GUID}
        else:
            raise AssertionError("unexpected REST call %s" % path)
        return SimpleNamespace(
            body=io.BytesIO(json.dumps({"entry": [{"content": content}]}).encode())
        )


def command(cls, service, earliest="0", **options):
    def error_exit(exc, message):
        raise AssertionError("command rejected: %s" % message)

    searchinfo = SimpleNamespace(username="alice", earliest_time=earliest, latest_time="1000")
    return SimpleNamespace(
        service=service,
        metadata=SimpleNamespace(searchinfo=searchinfo),
        error_exit=error_exit,
        **options,
    )


@pytest.fixture(autouse=True)
def fresh_command_loggers():
    # setup_logger caches its handler per process; each test has its own SPLUNK_HOME.
    yield
    for component in ("restore", "delete", "list"):
        lg = logging.getLogger("archive_restore.%s" % component)
        for h in list(lg.handlers):
            h.close()
            lg.removeHandler(h)


@pytest.fixture
def db(tmp_path):
    d = tmp_path / "idx"
    for sub in ("db", "colddb", "thaweddb"):
        (d / sub).mkdir(parents=True)
    return d


def test_restore_reads_min_free_with_btool_not_rest(archive, splunk_home, db, logger):
    # Real 9.4: configs/conf-server needs list_settings, which archive_restore_admin lacks.
    # The command must not depend on it: minFreeSpace comes from `splunk btool`.
    make_bucket(archive, "idx", "db_200_100_1")
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 0\n")
    cmd = command(
        archiverestore.ArchiveRestoreCommand, Service(archive, db), index="idx", dry_run=False
    )
    rows = list(archiverestore.ArchiveRestoreCommand.generate(cmd))
    assert [r["status"] for r in rows] == ["restored"]
    calls = (splunk_home / "calls.log").read_text().splitlines()
    assert "btool server list diskUsage" in calls


def test_restore_fails_closed_when_btool_fails(archive, splunk_home, db, logger, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_1")
    monkeypatch.setenv("STUB_BTOOL_RC", "1")
    cmd = command(
        archiverestore.ArchiveRestoreCommand, Service(archive, db), index="idx", dry_run=False
    )
    with pytest.raises(AssertionError, match="command rejected: splunk btool server failed"):
        list(archiverestore.ArchiveRestoreCommand.generate(cmd))
    assert list((db / "thaweddb").iterdir()) == []


def _delete(service, **options):
    cmd = command(archivedelete.ArchiveDeleteCommand, service, index="idx", **options)
    return list(archivedelete.ArchiveDeleteCommand.generate(cmd))


def test_delete_without_confirm_only_previews(archive, splunk_home, db):
    make_thawed(db / "thaweddb", "db_200_100_1")
    svc = Service(archive, db)
    rows = _delete(svc, earliest="1", bucket="*", confirm=False)
    assert [(r["bucket"], r["status"]) for r in rows] == [("db_200_100_1", "would_delete")]
    assert (db / "thaweddb" / "db_200_100_1").is_dir()
    rows = _delete(svc, earliest="1", bucket="*", confirm=True)
    assert [(r["bucket"], r["status"]) for r in rows] == [("db_200_100_1", "deleted")]
    assert not (db / "thaweddb" / "db_200_100_1").exists()


@pytest.mark.parametrize("confirm", [False, True])
def test_delete_star_for_all_time_is_refused(archive, splunk_home, db, confirm):
    make_thawed(db / "thaweddb", "db_200_100_1")
    with pytest.raises(AssertionError, match="bounded time range"):
        _delete(Service(archive, db), earliest="0", bucket="*", confirm=confirm)
    assert (db / "thaweddb" / "db_200_100_1").is_dir()


def test_restore_refused_on_a_search_head(archive, splunk_home, db):
    make_bucket(archive, "idx", "db_200_100_1")
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 0\n")
    svc = Service(archive, db, roles=("search_head", "kv_store"))
    cmd = command(archiverestore.ArchiveRestoreCommand, svc, index="idx", dry_run=False)
    with pytest.raises(AssertionError, match="search head, not an indexer"):
        list(archiverestore.ArchiveRestoreCommand.generate(cmd))
    assert list((db / "thaweddb").iterdir()) == []


def test_restore_uses_server_info_guid_for_id_conflicts(archive, splunk_home, db):
    make_bucket(archive, "idx", "db_200_100_7")  # guid-less: this instance's id 7
    (db / "db" / ("db_900_800_7_" + LOCAL_GUID)).mkdir()
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 0\n")
    cmd = command(
        archiverestore.ArchiveRestoreCommand, Service(archive, db), index="idx", dry_run=False
    )
    (row,) = list(archiverestore.ArchiveRestoreCommand.generate(cmd))
    assert row["status"] == "failed" and "bucket ID 7~%s is" % LOCAL_GUID in row["reason"]


def test_archivelist_marks_id_conflicts_with_server_info_guid(archive, splunk_home, db):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_400_300_8")
    (db / "colddb" / ("db_900_800_7_" + LOCAL_GUID)).mkdir()
    cmd = command(archivelist.ArchiveListCommand, Service(archive, db), index="idx")
    rows = {r["bucket"]: r for r in archivelist.ArchiveListCommand.generate(cmd)}
    assert rows["db_200_100_7"]["state"] == "conflict"
    assert "colddb" in rows["db_200_100_7"]["reason"]
    assert rows["db_400_300_8"]["state"] == "archived"


# --- instance role: server/info server_roles AND server.conf [clustering] mode -------------


def _restore_with(archive, splunk_home, db, roles, mode=None):
    make_bucket(archive, "idx", "db_200_100_1")
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 0\n")
    if mode is not None:
        btool_file(splunk_home, "server", "clustering", "mode = %s\n" % mode)
    cmd = command(
        archiverestore.ArchiveRestoreCommand,
        Service(archive, db, roles=roles),
        index="idx",
        dry_run=False,
    )
    return list(archiverestore.ArchiveRestoreCommand.generate(cmd))


INDEXER = ("indexer", "license_master", "kv_store")


@pytest.mark.parametrize("mode", ["peer", "slave"])
def test_restore_refused_when_btool_says_peer_though_roles_say_indexer(
    archive, splunk_home, db, mode
):
    # A peer whose server_roles name splunkd does not report as a peer role still has
    # [clustering] mode = peer: that alone refuses it.
    with pytest.raises(AssertionError, match="cluster peer.*indexer clusters are not supported"):
        _restore_with(archive, splunk_home, db, INDEXER, mode=mode)
    assert list((db / "thaweddb").iterdir()) == []


@pytest.mark.parametrize("mode", ["searchhead", "manager", "master"])
def test_restore_refused_when_btool_says_not_an_indexer(archive, splunk_home, db, mode):
    with pytest.raises(AssertionError, match="not an indexer; indexer clusters are not supported"):
        _restore_with(archive, splunk_home, db, INDEXER, mode=mode)
    assert list((db / "thaweddb").iterdir()) == []


def test_restore_refused_on_a_search_head_cluster_member(archive, splunk_home, db):
    btool_file(splunk_home, "server", "shclustering", "disabled = false\nmode = member\n")
    with pytest.raises(AssertionError, match="search head, not an indexer"):
        _restore_with(archive, splunk_home, db, INDEXER)
    assert list((db / "thaweddb").iterdir()) == []


@pytest.mark.parametrize("role", ["search_head", "shc_member", "shc_captain"])
def test_restore_refused_when_roles_name_a_search_head_next_to_indexer(
    archive, splunk_home, db, role
):
    with pytest.raises(AssertionError, match="search head, not an indexer"):
        _restore_with(archive, splunk_home, db, INDEXER + (role,))
    assert list((db / "thaweddb").iterdir()) == []


def test_restore_refused_when_btool_shclustering_fails(archive, splunk_home, db, monkeypatch):
    monkeypatch.setenv("STUB_BTOOL_FAIL", "shclustering")
    with pytest.raises(AssertionError, match="command rejected: splunk btool server failed"):
        _restore_with(archive, splunk_home, db, INDEXER)
    assert list((db / "thaweddb").iterdir()) == []


def test_restore_refused_when_btool_mode_is_unknown(archive, splunk_home, db):
    with pytest.raises(AssertionError, match="unknown server.conf \\[clustering\\] mode"):
        _restore_with(archive, splunk_home, db, INDEXER, mode="galaxy")
    assert list((db / "thaweddb").iterdir()) == []


def test_restore_refused_without_indexer_role_though_mode_is_disabled(archive, splunk_home, db):
    # e.g. a search head doing distributed search, not attached to any cluster.
    with pytest.raises(AssertionError, match="search head, not an indexer"):
        _restore_with(archive, splunk_home, db, ("search_head", "kv_store"), mode="disabled")
    assert list((db / "thaweddb").iterdir()) == []


def test_restore_refused_when_btool_clustering_fails(archive, splunk_home, db, monkeypatch):
    monkeypatch.setenv("STUB_BTOOL_FAIL", "clustering")
    with pytest.raises(AssertionError, match="command rejected: splunk btool server failed"):
        _restore_with(archive, splunk_home, db, INDEXER, mode="disabled")
    assert list((db / "thaweddb").iterdir()) == []
    calls = (splunk_home / "calls.log").read_text().splitlines()
    assert "btool server list clustering" in calls


def test_restore_runs_on_a_standalone_indexer(archive, splunk_home, db):
    rows = _restore_with(archive, splunk_home, db, INDEXER, mode="disabled")
    assert [r["status"] for r in rows] == ["restored"]
    assert (db / "thaweddb" / "db_200_100_1").is_dir()
    calls = (splunk_home / "calls.log").read_text().splitlines()
    assert "btool server list clustering" in calls


@pytest.mark.parametrize("body", [None, "mode =\n"])
def test_restore_refused_when_btool_has_no_clustering_mode(archive, splunk_home, db, body):
    # server_roles alone says standalone indexer; a missing mode must still refuse.
    f = splunk_home / "btool" / "server.clustering"
    if body is None:
        f.unlink()
    else:
        btool_file(splunk_home, "server", "clustering", body)
    with pytest.raises(AssertionError, match="\\[clustering\\] mode not found"):
        _restore_with(archive, splunk_home, db, INDEXER)
    assert list((db / "thaweddb").iterdir()) == []


def test_restore_with_no_buckets_in_range_returns_an_informational_row(archive, splunk_home, db):
    make_bucket(archive, "idx", "db_5000_4000_1")  # outside the search range (0..1000)
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 0\n")
    cmd = command(
        archiverestore.ArchiveRestoreCommand, Service(archive, db), index="idx", dry_run=False
    )
    rows = list(archiverestore.ArchiveRestoreCommand.generate(cmd))
    assert [(r["status"], r["reason"]) for r in rows] == [
        ("no_buckets", "no archived buckets for index idx in this time range")
    ]
    assert list((db / "thaweddb").iterdir()) == []


def test_a_second_copy_of_a_confirmed_delete_shows_the_real_result(archive, splunk_home, db):
    # Seen on 9.4.8: one Submit dispatched the delete three times; the copies said not_found.
    make_thawed(db / "thaweddb", "db_200_100_1")
    svc = Service(archive, db)
    first = _delete(svc, earliest="1", bucket="db_200_100_1", confirm=True)
    second = _delete(svc, earliest="1", bucket="db_200_100_1", confirm=True)
    assert [r["status"] for r in first] == ["deleted"] and second == first


def test_a_second_copy_of_a_restore_shows_the_real_result(archive, splunk_home, db):
    make_bucket(archive, "idx", "db_200_100_1")
    btool_file(splunk_home, "server", "diskUsage", "minFreeSpace = 0\n")
    svc = Service(archive, db)

    def run():
        cmd = command(archiverestore.ArchiveRestoreCommand, svc, index="idx", dry_run=False)
        return list(archiverestore.ArchiveRestoreCommand.generate(cmd))

    first, second = run(), run()
    assert [r["status"] for r in first] == ["restored"] and second == first
    calls = (splunk_home / "calls.log").read_text().splitlines()
    assert len([c for c in calls if c.startswith("rebuild")]) == 1
