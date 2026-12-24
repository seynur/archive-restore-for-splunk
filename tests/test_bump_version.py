"""scripts/bump_version.py: one command sets the version in app.conf and app.manifest."""

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump_version.py")
bv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bv)


@pytest.fixture
def app(tmp_path):
    """A copy of the real app.conf and app.manifest."""
    d = tmp_path / "archive_restore"
    (d / "default").mkdir(parents=True)
    shutil.copy(str(ROOT / "archive_restore" / "default" / "app.conf"), str(d / "default"))
    shutil.copy(str(ROOT / "archive_restore" / "app.manifest"), str(d))
    return d


def versions(app):
    conf = (app / "default" / "app.conf").read_text()
    stanzas, current = {}, None
    for line in conf.splitlines():
        if line.startswith("["):
            current = line.strip("[] ")
        elif line.startswith("version"):
            stanzas[current] = line.split("=", 1)[1].strip()
    manifest = json.loads((app / "app.manifest").read_text())
    return stanzas, manifest["info"]["id"]["version"]


def test_sets_every_version(app):
    bv.bump(app, "2.3.4")
    assert versions(app) == ({"launcher": "2.3.4", "id": "2.3.4"}, "2.3.4")


def test_keeps_the_rest_of_app_conf(app):
    before = (app / "default" / "app.conf").read_text()
    bv.bump(app, "2.3.4")
    after = (app / "default" / "app.conf").read_text()
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert len(before.splitlines()) == len(after.splitlines())
    assert [b for _, b in changed] == ["version = 2.3.4"] * 2


def test_manifest_stays_valid_and_otherwise_unchanged(app):
    before = json.loads((app / "app.manifest").read_text())
    bv.bump(app, "2.3.4")
    after = json.loads((app / "app.manifest").read_text())
    before["info"]["id"]["version"] = "2.3.4"
    assert after == before


@pytest.mark.parametrize("bad", ["", "1.2", "v1.2.3", "1.2.3-beta", "1.2.3 ", "1..3"])
def test_rejects_a_bad_version_and_writes_nothing(app, bad):
    before = versions(app)
    with pytest.raises(bv.BumpError, match="version must look like"):
        bv.bump(app, bad)
    assert versions(app) == before


def test_missing_stanza_version_writes_nothing(app):
    conf = app / "default" / "app.conf"
    text = conf.read_text()
    head, tail = text.split("[id]", 1)
    conf.write_text(head + "[id]" + tail.replace("\nversion", "\n# version", 1))
    manifest_before = (app / "app.manifest").read_text()
    with pytest.raises(bv.BumpError, match=r"no version in \[id\]"):
        bv.bump(app, "2.3.4")
    assert (app / "app.manifest").read_text() == manifest_before


def test_cli_exit_codes(app, monkeypatch, capsys):
    monkeypatch.setattr(bv, "APP", app)
    assert bv.main(["2.3.4"]) == 0
    assert bv.main(["nope"]) == 1
    assert bv.main([]) == 2
    assert versions(app)[1] == "2.3.4"
