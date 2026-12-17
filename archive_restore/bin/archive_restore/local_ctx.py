"""Instance context for the CLI: settings and thawed paths from `splunk btool` (no splunkd login).

The CLI runs on the instance as the Splunk OS user; OS access to that account is the access
control. Everything here fails closed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List

from . import ops
from .actions import IndexNotFound
from .buckets import is_valid_index
from .config import MinFree, Settings, parse_min_free, parse_settings

BTOOL_TIMEOUT = 120


class LocalContextError(RuntimeError):
    """The instance does not allow the operation."""


class UnknownIndex(LocalContextError, IndexNotFound):
    """The index has no stanza or thawedPath on this instance."""


def btool(conf: str, stanza: str) -> Dict[str, str]:
    """Merged ``key = value`` pairs of one stanza, as splunkd sees them. Empty if absent."""
    rc, out = ops.run([ops.splunk_bin(), "btool", conf, "list", stanza], BTOOL_TIMEOUT)
    if rc != 0:
        raise LocalContextError("splunk btool %s failed (rc=%d): %s" % (conf, rc, out[-300:]))
    values: Dict[str, str] = {}
    inside = False
    for line in out.splitlines():
        if line.startswith("["):
            inside = line.strip() == "[%s]" % stanza
            continue
        if inside and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def load_settings() -> Settings:
    raw = btool("archive_restore", "settings")
    if not raw:
        raise LocalContextError("archive_restore.conf [settings] not found (is the app installed?)")
    return parse_settings(raw)


_CLUSTER_MODES = {
    "disabled": ops.STANDALONE,
    "peer": ops.CLUSTER_PEER,
    "slave": ops.CLUSTER_PEER,
    "searchhead": ops.SEARCH_HEAD,
    "manager": ops.CLUSTER_MANAGER,
    "master": ops.CLUSTER_MANAGER,
}


_TRUE = {"1", "t", "true", "y", "yes", "on"}
_FALSE = {"0", "f", "false", "n", "no", "off"}


def instance_role() -> str:
    """ops role from server.conf via btool: [clustering] mode, then [shclustering] disabled.

    Modes per the server.conf spec: manager | peer | searchhead | disabled (master and slave
    are the older names, still accepted by Splunk). Splunk's default server.conf always sets
    ``mode = disabled``, so a missing stanza, key or value means a broken config: refused.
    A search head cluster member is set up in [shclustering] (``splunk init shcluster-config``
    sets ``disabled = false``); its ``mode`` defaults to ``member`` even when SHC is off, so
    only ``disabled`` tells. Splunk's default sets ``disabled = true``; missing or unreadable
    is refused too.
    """
    mode = btool("server", "clustering").get("mode", "").strip().lower()
    if not mode:
        raise LocalContextError(
            "server.conf [clustering] mode not found in btool output; Splunk's default sets "
            "mode = disabled, so the configuration looks broken"
        )
    try:
        role = _CLUSTER_MODES[mode]
    except KeyError:
        raise LocalContextError("unknown server.conf [clustering] mode %r" % mode) from None
    disabled = btool("server", "shclustering").get("disabled", "").strip().lower()
    if disabled in _FALSE:
        return ops.SEARCH_HEAD  # a search head cluster member
    if disabled not in _TRUE:
        raise LocalContextError(
            "server.conf [shclustering] disabled is %r in btool output, not true or false; "
            "Splunk's default sets disabled = true, so the configuration looks broken" % disabled
        )
    return role


def local_guid() -> str:
    """This instance's GUID from $SPLUNK_HOME/etc/instance.cfg [general] guid (fails closed)."""
    path = os.path.join(os.environ.get("SPLUNK_HOME", "/opt/splunk"), "etc", "instance.cfg")
    try:
        with open(path) as fh:
            text = fh.read()
    except OSError as exc:
        raise LocalContextError("cannot read %s: %s" % (path, exc)) from None
    inside, guid = False, ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            inside = line == "[general]"
        elif inside and line.partition("=")[0].strip() == "guid":
            guid = line.partition("=")[2].strip()
    try:
        return ops.parse_guid(guid)
    except ops.PreflightError:
        raise LocalContextError("no valid [general] guid in %s" % path) from None


def instance() -> ops.Instance:
    """Role, minFreeSpace and GUID of this instance, all without splunkd credentials."""
    return ops.Instance(role=instance_role(), min_free=min_free(), guid=local_guid())


def min_free() -> MinFree:
    """server.conf [diskUsage] minFreeSpace via btool (defaults included). Fails closed.

    Used by the CLI and by the restore search command alike. Not REST: restmap.conf guards
    configs/conf-server with list_settings, which only admin holds, and granting it to the
    operator role would expose every server setting. The search command runs on this host
    (distributed=False), so btool sees the same merged config as splunkd.
    """
    return parse_min_free(btool("server", "diskUsage").get("minFreeSpace"))


def _index_stanza(index: str) -> Dict[str, str]:
    if not is_valid_index(index):
        raise LocalContextError("invalid index name: %r" % index)
    stanza = btool("indexes", index)
    if not stanza.get("thawedPath"):
        raise UnknownIndex("index %s does not exist on this instance" % index)
    return stanza


def _resolve(raw: str, index: str, key: str) -> Path:
    """Expand an indexes.conf path as splunkd does: volume:<name>/..., $_index_name, $VARS.

    Anything left unresolved, or a relative result, fails closed.
    """
    path = raw.replace("$_index_name", index)
    if path.startswith("volume:"):
        volume, _, rest = path[len("volume:") :].partition("/")
        base = btool("indexes", "volume:%s" % volume).get("path", "") if volume else ""
        if not base:
            raise LocalContextError("%s of index %s uses unknown volume %r" % (key, index, volume))
        path = os.path.join(base, rest) if rest else base
    path = os.path.expandvars(path)
    if "$" in path or not os.path.isabs(path):
        raise LocalContextError(
            "cannot resolve %s %r for index %s (run via `splunk cmd`)" % (key, raw, index)
        )
    return Path(path)


def thawed_dir(index: str) -> Path:
    """Expanded thawedPath of an index defined on this instance."""
    return _resolve(_index_stanza(index)["thawedPath"], index, "thawedPath")


def live_dirs(index: str) -> List[Path]:
    """Expanded homePath and coldPath of an index, for the bucket ID check."""
    stanza = _index_stanza(index)
    paths = []
    for key in ("homePath", "coldPath"):
        if not stanza.get(key):
            raise LocalContextError("index %s has no %s" % (index, key))
        paths.append(_resolve(stanza[key], index, key))
    return paths


def check_owner(paths: List[Path]) -> None:
    """Refuse unless this process runs as the owner of every thaweddb (the Splunk user).

    Running as root would leave root-owned buckets that splunkd cannot read.
    """
    uid = os.geteuid()
    for p in paths:
        owner = p.stat().st_uid
        if owner != uid:
            raise LocalContextError(
                "run as the user that owns %s (uid %d), not uid %d" % (p, owner, uid)
            )
