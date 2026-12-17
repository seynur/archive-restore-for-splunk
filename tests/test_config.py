from pathlib import Path

import pytest

from archive_restore.config import ConfigError, MinFree, parse_min_free, parse_settings


def test_defaults():
    s = parse_settings({"archive_root": "/archive"})
    assert s.archive_root == Path("/archive")
    assert s.max_buckets_per_run == 200 and s.check_integrity is True and s.space_factor == 5.0


def test_overrides():
    s = parse_settings(
        {
            "archive_root": "/a",
            "max_buckets_per_run": "5",
            "check_integrity": "0",
            "space_factor": "1.5",
            "rebuild_timeout": "60",
        }
    )
    assert (s.max_buckets_per_run, s.check_integrity, s.space_factor, s.rebuild_timeout) == (
        5,
        False,
        1.5,
        60,
    )


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"archive_root": ""},
        {"archive_root": "relative/path"},
        {"archive_root": "/a", "max_buckets_per_run": "0"},
        {"archive_root": "/a", "max_buckets_per_run": "lots"},
        {"archive_root": "/a", "space_factor": "0.5"},
        {"archive_root": "/a", "check_integrity": "maybe"},
    ],
)
def test_invalid_fails_closed(raw):
    with pytest.raises(ConfigError):
        parse_settings(raw)


@pytest.mark.parametrize(
    "raw,mb,percent",
    [
        ("5000", 5000, None),
        (" 0 ", 0, None),
        ("10%", None, 10.0),
        ("2.5 %", None, 2.5),
        ("", 5000, None),
    ],
)
def test_parse_min_free(raw, mb, percent):
    m = parse_min_free(raw)
    assert (m.mb, m.percent) == (mb, percent)


@pytest.mark.parametrize("raw", ["x", "-1", "100%", "-5%", "10GB"])
def test_parse_min_free_rejects(raw):
    with pytest.raises(ConfigError):
        parse_min_free(raw)


def test_min_free_bytes():
    assert MinFree(mb=2).bytes_for(10**12) == 2 * 1024 * 1024
    assert MinFree(percent=10.0).bytes_for(5000) == 500


def test_unknown_settings_are_ignored():
    # Only the documented settings are read; nothing else in local/archive_restore.conf can
    # change what a run does.
    s = parse_settings({"archive_root": "/a", "some_unknown_setting": "true"})
    assert s == parse_settings({"archive_root": "/a"})
