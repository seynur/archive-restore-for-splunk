"""The package identity a Splunkbase upload checks: one app id and one version everywhere."""

import configparser
import json
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "archive_restore"


def app_conf():
    conf = configparser.ConfigParser(interpolation=None)
    conf.read(str(APP / "default" / "app.conf"))
    return conf


def manifest():
    return json.loads((APP / "app.manifest").read_text())


def test_versions_agree():
    conf, info = app_conf(), manifest()["info"]
    versions = {conf["launcher"]["version"], conf["id"]["version"], info["id"]["version"]}
    assert len(versions) == 1, versions


def test_app_id_is_the_folder_name():
    conf, info = app_conf(), manifest()["info"]
    assert conf["id"]["name"] == conf["package"]["id"] == info["id"]["name"] == APP.name


def test_manifest_matches_the_scope():
    # SPEC-001: one standalone instance; indexer clusters and search head clusters are refused.
    data = manifest()
    assert data["schemaVersion"] == "2.0.0"
    assert data["supportedDeployments"] == ["_standalone"]
    assert data["info"]["license"]["name"] == "MIT"
    assert (APP / data["info"]["license"]["text"]).is_file()


def test_app_ships_its_readme_and_license():
    for name in ("README.txt", "LICENSE", "README/archive_restore.conf.spec"):
        assert (APP / name).is_file(), name
