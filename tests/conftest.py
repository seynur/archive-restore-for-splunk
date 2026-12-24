import logging
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "archive_restore" / "bin"))

GUID = "1D7B6C3E-2F4A-4B5C-8D9E-0A1B2C3D4E5F"  # another indexer's (an archived bucket's)
LOCAL_GUID = "5E4D3C2B-1A0F-4E9D-8C7B-6A5F4E3D2C1B"  # this instance's (etc/instance.cfg)

STUB = """#!/bin/sh
echo "$@" >> "$SPLUNK_HOME/calls.log"
[ -n "$STUB_SLEEP" ] && sleep "$STUB_SLEEP"
case "$1" in
  rebuild) echo "${STUB_REBUILD_OUT:-rebuilding $2}"; : > "$2.rbsentinel"
           rc="${STUB_REBUILD_RC:-0}"; [ "$rc" = 0 ] && echo t > "$2/1700000000-1700000000-1.tsidx"
           exit "$rc" ;;
  check-integrity) echo "${STUB_INTEGRITY_OUT:-succeeded=1, failed=0}"; exit 0 ;;
  btool) [ "${STUB_BTOOL_FAIL:-}" = "$4" ] && exit 1; f="$SPLUNK_HOME/btool/$2.$4"; [ -f "$f" ] && cat "$f"; exit "${STUB_BTOOL_RC:-0}" ;;
esac
exit 2
"""


def hash_suffix(name: str) -> str:
    """<id>_<guid> as Splunk names a bucket's hash files (guid-less buckets use the server's)."""
    parts = name.split("_")
    local_id = parts[3] if len(parts) > 3 else "0"
    guid = parts[4] if len(parts) > 4 else GUID
    return "%s_%s" % (local_id, guid)


def make_bucket(root: Path, index: str, name: str, l2hash: bool = True, size: int = 10) -> Path:
    """An archived bucket. With l2hash, rawdata carries the files a Splunk 9.4 bucket has when
    data integrity is on: l1Hashes_<id>_<guid>.dat and l2Hash_<id>_<guid>.dat."""
    raw = root / index / name / "rawdata"
    raw.mkdir(parents=True)
    (raw / "journal.zst").write_bytes(b"x" * size)
    if l2hash:
        (raw / ("l1Hashes_%s.dat" % hash_suffix(name))).write_bytes(b"h")
        (raw / ("l2Hash_%s.dat" % hash_suffix(name))).write_bytes(b"h")
    return root / index / name


def btool_file(splunk_home: Path, conf: str, stanza: str, body: str) -> None:
    """What the stub's `splunk btool <conf> list <stanza>` prints."""
    d = splunk_home / "btool"
    d.mkdir(exist_ok=True)
    (d / ("%s.%s" % (conf, stanza))).write_text("[%s]\n%s" % (stanza, body))


def make_thawed(thawed_dir: Path, name: str, rebuilt: bool = True) -> Path:
    """A bucket directory in thaweddb; rebuilt ones hold a tsidx as `splunk rebuild` leaves."""
    d = thawed_dir / name
    (d / "rawdata").mkdir(parents=True)
    (d / "rawdata" / "journal.zst").write_bytes(b"x")
    if rebuilt:
        (d / "1700000000-1700000000-1.tsidx").write_bytes(b"t")
    return d


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    root = tmp_path / "archive"
    root.mkdir()
    return root


@pytest.fixture
def splunk_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "splunk"
    (home / "bin").mkdir(parents=True)
    (home / "var" / "log" / "splunk").mkdir(parents=True)
    (home / "etc").mkdir()
    (home / "etc" / "instance.cfg").write_text("[general]\nguid = %s\n" % LOCAL_GUID)
    stub = home / "bin" / "splunk"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("SPLUNK_HOME", str(home))
    # Splunk's default server.conf always has it; tests that need another mode overwrite it.
    btool_file(home, "server", "clustering", "mode = disabled\n")
    btool_file(home, "server", "shclustering", "disabled = true\nmode = member\n")
    for var in (
        "STUB_SLEEP",
        "STUB_REBUILD_RC",
        "STUB_INTEGRITY_OUT",
        "STUB_REBUILD_OUT",
        "STUB_BTOOL_RC",
        "STUB_BTOOL_FAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture
def logger(splunk_home: Path) -> logging.Logger:
    from archive_restore.log import setup_logger

    lg = setup_logger("test-%d" % os.getpid())
    yield lg
    for h in list(lg.handlers):
        h.close()
        lg.removeHandler(h)
