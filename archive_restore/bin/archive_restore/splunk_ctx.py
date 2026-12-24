"""The only module that talks to splunkd (via splunklib's service from the search command)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, List, Tuple

from . import ops
from .actions import IndexNotFound
from .buckets import is_valid_index
from .config import Settings, parse_settings

CAPABILITY = "archive_restore"
CONF = "archive_restore"


class ContextError(RuntimeError):
    """splunkd state does not allow the operation (fails closed)."""


class UnknownIndex(ContextError, IndexNotFound):
    """The index does not exist here or has no thawedPath."""


def parse_index_list(value: str) -> List[str]:
    names = [n.strip() for n in (value or "").split(",") if n.strip()]
    if not names:
        raise ContextError("index is required")
    bad = [n for n in names if not is_valid_index(n)]
    if bad:
        raise ContextError("invalid index name(s): %s" % ", ".join(bad))
    return sorted(set(names))


def time_range(searchinfo: Any) -> Tuple[int, int]:
    """Search time range as epoch ints; all-time earliest=0, missing latest=now."""
    earliest = int(float(getattr(searchinfo, "earliest_time", 0) or 0))
    latest = int(float(getattr(searchinfo, "latest_time", 0) or 0)) or int(time.time())
    return earliest, latest


def load_settings(service: Any) -> Settings:
    try:
        stanza = service.confs[CONF]["settings"]
    except KeyError:
        raise ContextError("%s.conf [settings] not found" % CONF) from None
    return parse_settings(dict(stanza.content))


PEER_ROLES = ("cluster_slave", "cluster_peer")
SEARCH_HEAD_ROLES = ("search_head", "shc_member", "shc_captain")


def server_info(service: Any) -> Tuple[str, str]:
    """(ops role, instance GUID) from server/info (REST API reference, System endpoints).

    server/info needs only authentication (restmap.conf), not a capability.
    Role: "cluster_slave" (and "cluster_peer", in case a release renames it) is a cluster
    peer; "search_head", "shc_member" or "shc_captain" is a search head, even when "indexer"
    is listed too; no "indexer" at all is a search head (or other non-indexer). A standalone
    9.4.8 reports ['indexer', 'license_manager', 'deployment_server', 'kv_store'].
    """
    body = service.get("server/info", output_mode="json").body.read()
    entries = json.loads(body).get("entry") or []
    content = entries[0]["content"] if entries else {}
    roles = set(content.get("server_roles", []))
    if not roles:
        raise ContextError("server/info returned no server_roles")
    if roles.intersection(PEER_ROLES):
        role = ops.CLUSTER_PEER
    elif roles.intersection(SEARCH_HEAD_ROLES) or "indexer" not in roles:
        role = ops.SEARCH_HEAD
    else:
        role = ops.STANDALONE
    return role, ops.parse_guid(content.get("guid"))


def require_capability(service: Any) -> None:
    """Fail closed unless the calling user holds the archive_restore capability."""
    body = service.get("authentication/current-context", output_mode="json").body.read()
    entries = json.loads(body).get("entry") or []
    caps = entries[0]["content"].get("capabilities", []) if entries else []
    if CAPABILITY not in caps:
        raise ContextError("the '%s' capability is required" % CAPABILITY)


def thawed_dir(service: Any, index: str) -> Path:
    """Expanded thawedPath of an index that exists on this instance."""
    try:
        idx = service.indexes[index]
    except KeyError:
        raise UnknownIndex("index %s does not exist on this instance" % index) from None
    path = idx.content.get("thawedPath_expanded") or ""
    if not path:
        raise UnknownIndex("index %s has no thawedPath" % index)
    return Path(path)


def live_dirs(service: Any, index: str) -> List[Path]:
    """Expanded homePath and coldPath of an index, for the bucket ID check (fails closed)."""
    try:
        idx = service.indexes[index]
    except KeyError:
        raise UnknownIndex("index %s does not exist on this instance" % index) from None
    paths = []
    for key in ("homePath_expanded", "coldPath_expanded"):
        path = idx.content.get(key) or ""
        if not path:
            raise ContextError("index %s has no %s" % (index, key))
        paths.append(Path(path))
    return paths


def username(searchinfo: Any) -> str:
    return str(getattr(searchinfo, "username", "") or "unknown")
