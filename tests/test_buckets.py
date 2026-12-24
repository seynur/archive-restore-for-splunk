import os

import pytest

from archive_restore import buckets as bk
from conftest import GUID, make_bucket


@pytest.mark.parametrize(
    "name,expected",
    [
        ("db_200_100_7", ("db", 200, 100, 7, None)),
        ("rb_200_100_7_" + GUID, ("rb", 200, 100, 7, GUID)),
        ("db_1700000000_1690000000_12_" + GUID, ("db", 1700000000, 1690000000, 12, GUID)),
    ],
)
def test_parse_valid_names(name, expected):
    p = bk.parse_bucket_name(name)
    assert (p.kind, p.latest, p.earliest, p.local_id, p.guid) == expected


@pytest.mark.parametrize(
    "name",
    [
        "",
        "db_1_2",
        "hot_v1_3",
        "wineventlog_200_100_7",
        "db_200_100_7_../../x",
        "db_200_100_7_" + GUID + "_x",
        "../db_200_100_7",
        "inflight-db_200_100_7",
    ],
)
def test_parse_rejects_junk(name):
    assert bk.parse_bucket_name(name) is None


@pytest.mark.parametrize(
    "earliest,latest,hit",
    [
        (0, 99, False),
        (0, 100, True),
        (150, 160, True),
        (200, 300, True),
        (201, 300, False),
        (50, 250, True),
    ],
)
def test_overlaps_boundaries(earliest, latest, hit):
    assert bk.overlaps(bk.parse_bucket_name("db_200_100_1"), earliest, latest) is hit


@pytest.mark.parametrize("name", ["Bad", "a b", "../x", "-x", "x/y", ""])
def test_invalid_index_names(name):
    assert not bk.is_valid_index(name)


def test_scan_dedupes_rb_and_prefers_db(archive):
    make_bucket(archive, "idx", "rb_200_100_7_" + GUID)
    make_bucket(archive, "idx", "db_200_100_7_" + GUID)
    make_bucket(archive, "idx", "db_400_300_8_" + GUID)
    found, skipped = bk.scan_index(archive, "idx")
    assert [b.name for b in found] == ["db_200_100_7_" + GUID, "db_400_300_8_" + GUID]
    assert skipped == []


def test_scan_reports_bucket_like_entries_it_cannot_restore(archive, tmp_path):
    make_bucket(archive, "idx", "db_200_100_7")
    (archive / "idx" / "notes.txt").write_text("x")  # not bucket-like: ignored, not counted
    (archive / "idx" / "tmp").mkdir()  # not bucket-like either
    (archive / "idx" / "db_note.txt").write_text("x")  # a file: only directories count
    (archive / "idx" / "db_300_250_9" / "rawdata").mkdir(parents=True)  # no journal
    make_bucket(archive, "idx", "db_1797240115_1797240116_6")  # newest < oldest
    make_bucket(archive, "idx", "db_bad_name")
    outside = make_bucket(tmp_path, "elsewhere", "db_500_400_1")
    os.symlink(str(outside), str(archive / "idx" / "db_500_400_1"))
    found, invalid = bk.scan_index(archive, "idx")
    assert [b.name for b in found] == ["db_200_100_7"]
    assert invalid == [
        ("db_1797240115_1797240116_6", "newest < oldest"),
        ("db_300_250_9", "no rawdata journal"),
        ("db_500_400_1", "symlink, not followed"),
        ("db_bad_name", "not a bucket name"),
    ]


def test_scan_reports_bad_names_whatever_the_range_but_journal_only_in_range(archive):
    (archive / "idx" / "db_300_250_9" / "rawdata").mkdir(parents=True)  # no journal, 250..300
    make_bucket(archive, "idx", "db_100_200_1")  # newest < oldest: its span is unknown
    _, invalid = bk.scan_index(archive, "idx", 1000, 2000)
    assert invalid == [("db_100_200_1", "newest < oldest")]


def test_newest_before_oldest_is_not_a_bucket_name():
    assert bk.parse_bucket_name("db_1797240115_1797240116_6") is None
    assert bk.bucket_name_problem("db_1797240115_1797240116_6") == "newest < oldest"
    assert bk.bucket_name_problem("db_bad_name") == "not a bucket name"
    assert bk.bucket_name_problem("db_200_200_1") is None  # one-second bucket is fine
    assert bk.parse_bucket_name("db_200_200_1") is not None
    # Still removable from thaweddb by name, where an earlier version may have put it.
    assert bk.has_bucket_name_syntax("db_1797240115_1797240116_6")
    assert not bk.has_bucket_name_syntax("db_bad_name")


def test_summary_does_not_count_bad_names(archive):
    make_bucket(archive, "idx", "db_200_100_7")
    make_bucket(archive, "idx", "db_100_200_8")
    assert bk.summarise_names(archive, "idx")["buckets"] == 1


def test_scan_size_and_l2hash(archive):
    make_bucket(archive, "idx", "db_200_100_7", l2hash=False, size=42)
    (b,) = bk.scan_index(archive, "idx")[0]
    assert b.size == 42 and b.has_l2hash is False


def test_scan_detects_real_l2hash_file(archive):
    make_bucket(archive, "idx", "db_200_100_7_" + GUID)
    (b,) = bk.scan_index(archive, "idx")[0]
    assert b.has_l2hash is True
    assert sorted(os.listdir(str(b.path / "rawdata"))) == [
        "journal.zst",
        "l1Hashes_7_%s.dat" % GUID,
        "l2Hash_7_%s.dat" % GUID,
    ]


def test_scan_counts_only_splunks_l2hash_file_name(archive):
    # Only l2Hash_<id>_<guid>.dat counts; a file named "l2hash" is not Splunk's hash file.
    raw = make_bucket(archive, "idx", "db_200_100_7", l2hash=False) / "rawdata"
    (raw / "l2hash").write_bytes(b"h")
    (b,) = bk.scan_index(archive, "idx")[0]
    assert b.has_l2hash is False


def test_l2hash_must_be_a_regular_file(tmp_path):
    raw = tmp_path / "rawdata"
    (raw / "l2Hash_7_x.dat").mkdir(parents=True)  # a directory does not count
    assert bk.has_l2hash(raw) is False
    os.symlink("/etc/hosts", str(raw / "l2Hash_8_x.dat"))  # nor does a symlink
    assert bk.has_l2hash(raw) is False
    (raw / "l2Hash_9_x.dat").write_bytes(b"h")
    assert bk.has_l2hash(raw) is True
    assert bk.has_l2hash(tmp_path / "missing") is False


def test_scan_missing_index_is_empty(archive):
    assert bk.scan_index(archive, "nope") == ([], [])


def test_scan_rejects_invalid_index(archive):
    with pytest.raises(ValueError):
        bk.scan_index(archive, "../etc")


def test_list_indexes_skips_symlinks_and_bad_names(archive, tmp_path):
    (archive / "good_idx").mkdir()
    (archive / "Bad Name").mkdir()
    (tmp_path / "other").mkdir()
    os.symlink(str(tmp_path / "other"), str(archive / "linked"))
    assert bk.list_indexes(archive) == ["good_idx"]


def test_list_indexes_missing_root(tmp_path):
    with pytest.raises(FileNotFoundError):
        bk.list_indexes(tmp_path / "missing")


def test_summarise(archive):
    make_bucket(archive, "idx", "db_200_100_1", size=5)
    make_bucket(archive, "idx", "db_400_300_2", size=7)
    found = bk.scan_index(archive, "idx")[0]
    assert bk.summarise("idx", found) == {
        "index": "idx",
        "buckets": 2,
        "earliest": 100,
        "latest": 400,
        "bytes": 5 + 2 + 7 + 2,  # journal + l1Hashes + l2Hash
    }
    assert bk.summarise("empty", [])["earliest"] is None


@pytest.mark.parametrize("name", ["..", ".", "a/b", "", "../x"])
def test_safe_child_rejects_traversal(tmp_path, name):
    with pytest.raises(bk.UnsafePathError):
        bk.safe_child(tmp_path, name)


def test_safe_child_rejects_symlink(tmp_path):
    os.symlink("/etc", str(tmp_path / "db_1_1_1"))
    with pytest.raises(bk.UnsafePathError):
        bk.safe_child(tmp_path, "db_1_1_1")


def test_thawed_names_only_buckets(tmp_path):
    (tmp_path / "db_2_1_1").mkdir()
    (tmp_path / ".archive_restore_staging").mkdir()
    (tmp_path / "junk").mkdir()
    assert bk.thawed_names(tmp_path) == {"db_2_1_1"}
    assert bk.thawed_names(tmp_path / "missing") == set()


def test_scan_sizes_only_buckets_in_range(archive, monkeypatch):
    for name in ("db_200_100_1", "db_400_300_2", "db_600_500_3", "rb_400_300_2"):
        make_bucket(archive, "idx", name)
    sized = []
    real = bk.dir_size
    monkeypatch.setattr(bk, "dir_size", lambda p: sized.append(p.name) or real(p))
    found, _ = bk.scan_index(archive, "idx", 250, 450)
    assert [b.name for b in found] == ["db_400_300_2"] and found[0].size == 12
    assert sized == ["db_400_300_2"]  # out-of-range and the deduped rb_ copy are never walked


def test_scan_out_of_range_bucket_rawdata_is_not_read(archive, monkeypatch):
    make_bucket(archive, "idx", "db_200_100_1")
    make_bucket(archive, "idx", "db_900_800_2")
    checked = []
    real = bk.has_l2hash
    monkeypatch.setattr(bk, "has_l2hash", lambda r: checked.append(r.parent.name) or real(r))
    assert [b.name for b in bk.scan_index(archive, "idx", 0, 300)[0]] == ["db_200_100_1"]
    assert checked == ["db_200_100_1"]
