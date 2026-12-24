import io
import json
from types import SimpleNamespace

import pytest

from archive_restore import ops
from archive_restore import splunk_ctx as ctx
from conftest import GUID


class FakeIndex:
    def __init__(self, content):
        self.content = content


class FakeService:
    def __init__(self, caps=(), indexes=None, confs=None, roles=(), guid=GUID):
        self.caps = list(caps)
        self.roles = list(roles)
        self.guid = guid
        self.indexes = indexes or {}
        self.confs = confs or {}

    def get(self, path, **kw):
        if path == "server/info":
            content = {"server_roles": self.roles, "guid": self.guid}
        else:
            assert path == "authentication/current-context"
            content = {"capabilities": self.caps}
        body = json.dumps({"entry": [{"content": content}]})
        return SimpleNamespace(body=io.BytesIO(body.encode()))


def test_parse_index_list():
    assert ctx.parse_index_list(" b, a ,a ") == ["a", "b"]
    for bad in ("", " , ", "a,../x", "A"):
        with pytest.raises(ctx.ContextError):
            ctx.parse_index_list(bad)


def test_time_range_defaults(monkeypatch):
    monkeypatch.setattr(ctx.time, "time", lambda: 1000.0)
    assert ctx.time_range(SimpleNamespace(earliest_time="100.5", latest_time="200")) == (100, 200)
    assert ctx.time_range(SimpleNamespace(earliest_time=None, latest_time=0)) == (0, 1000)


def test_require_capability_fails_closed():
    ctx.require_capability(FakeService(caps=["search", "archive_restore"]))
    with pytest.raises(ctx.ContextError):
        ctx.require_capability(FakeService(caps=["search"]))


def test_thawed_dir():
    svc = FakeService(
        indexes={"idx": FakeIndex({"thawedPath_expanded": "/t/idx"}), "nopath": FakeIndex({})}
    )
    assert str(ctx.thawed_dir(svc, "idx")) == "/t/idx"
    for name in ("missing", "nopath"):
        with pytest.raises(ctx.ContextError):
            ctx.thawed_dir(svc, name)


def test_live_dirs():
    full = {"homePath_expanded": "/h/idx/db", "coldPath_expanded": "/c/idx/colddb"}
    svc = FakeService(
        indexes={"idx": FakeIndex(full), "nocold": FakeIndex({"homePath_expanded": "/h"})}
    )
    assert [str(p) for p in ctx.live_dirs(svc, "idx")] == ["/h/idx/db", "/c/idx/colddb"]
    for name in ("missing", "nocold"):
        with pytest.raises(ctx.ContextError):
            ctx.live_dirs(svc, name)


@pytest.mark.parametrize(
    "roles,expected",
    [
        (["indexer", "license_master", "kv_store"], "standalone"),  # 9.4.8 standalone, verified
        (["indexer", "cluster_slave", "search_peer"], "cluster_peer"),
        (["indexer", "cluster_peer"], "cluster_peer"),
        (["search_head", "cluster_search_head", "kv_store"], "search_head"),
        (["deployment_client", "search_head", "search_peer", "kv_store"], "search_head"),
        # Before: "indexer" listed made these standalone.
        (["indexer", "search_head", "kv_store"], "search_head"),
        (["indexer", "shc_member", "kv_store"], "search_head"),
        (["indexer", "shc_captain", "shc_member"], "search_head"),
        (["indexer", "cluster_slave", "shc_member"], "cluster_peer"),
    ],
)
def test_server_info_role(roles, expected):
    assert ctx.server_info(FakeService(roles=roles)) == (expected, GUID)


def test_real_9_4_8_standalone_roles_stay_standalone():
    # server/info on a standalone 9.4.8 (verified); none of these is a search head role.
    roles = ["indexer", "license_manager", "deployment_server", "kv_store"]
    assert ctx.server_info(FakeService(roles=roles)) == ("standalone", GUID)


def test_server_info_fails_closed():
    with pytest.raises(ctx.ContextError):
        ctx.server_info(FakeService(roles=[]))
    with pytest.raises(ops.PreflightError, match="GUID"):
        ctx.server_info(FakeService(roles=["indexer"], guid=""))
    assert ctx.server_info(FakeService(roles=["indexer"], guid=GUID.lower()))[1] == GUID


def test_load_settings():
    svc = FakeService(
        confs={
            "archive_restore": {
                "settings": SimpleNamespace(
                    content={"archive_root": "/archive", "max_buckets_per_run": "3"}
                )
            }
        }
    )
    assert ctx.load_settings(svc).max_buckets_per_run == 3
    with pytest.raises(ctx.ContextError):
        ctx.load_settings(FakeService())
