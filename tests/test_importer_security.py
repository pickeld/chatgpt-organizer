"""The export is untrusted: zip-slip names, symlinks, size limits, zip bombs, JSON bombs."""

from __future__ import annotations

import json
import stat
import zipfile

import pytest
from fixtures.make_fixture_export import fixture_conversations, write_export_zip
from importer_helpers import linear_conv, msg
from organizer.integrations.export_importer import (
    ExportError,
    ImportLimits,
    UnsafeExportError,
    import_export,
    parse_export,
)

CONV = json.dumps([linear_conv("a", [msg("user", "hi")])])


def make_zip(path, members: dict[str, bytes | str], *, symlink: str | None = None):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
        if symlink:
            zi = zipfile.ZipInfo(symlink)
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
    return path


@pytest.mark.parametrize("name", ["../evil.json", "/abs/conversations.json", "a/../../x", "C:/x.json",
                                  "a\\..\\x.json"])
def test_zip_slip_names_rejected(tmp_path, name):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV, name: "x"})
    with pytest.raises(UnsafeExportError, match="unsafe member path"):
        parse_export(p)


def test_nothing_is_written_to_disk(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV, "file-abc-photo.dat": b"\x00" * 10})
    before = set(tmp_path.rglob("*"))
    parse_export(p)
    assert set(tmp_path.rglob("*")) == before


def test_symlink_member_rejected(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV}, symlink="link.json")
    with pytest.raises(UnsafeExportError, match="symbolic link"):
        parse_export(p)


def test_too_many_members(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV, **{f"f{i}.txt": "x" for i in range(10)}})
    with pytest.raises(UnsafeExportError, match="too many members"):
        parse_export(p, limits=ImportLimits(max_members=5))


def test_uncompressed_size_limit(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV, "big.bin": b"\x00" * 50_000})
    with pytest.raises(UnsafeExportError, match="uncompressed size"):
        parse_export(p, limits=ImportLimits(max_uncompressed_bytes=10_000))


def test_zip_bomb_ratio(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV, "bomb.bin": b"\x00" * 2_000_000})
    with pytest.raises(UnsafeExportError, match="compression ratio"):
        parse_export(p, limits=ImportLimits(ratio_min_bytes=1_000_000, max_compression_ratio=50))


def test_archive_file_size_limit(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV})
    with pytest.raises(UnsafeExportError):
        parse_export(p, limits=ImportLimits(max_archive_bytes=10))


def test_conversation_file_size_limit(tmp_path):
    p = write_export_zip(tmp_path / "e.zip", fixture_conversations())
    with pytest.raises(UnsafeExportError, match="size limit"):
        parse_export(p, limits=ImportLimits(max_conversation_file_bytes=1000))


def test_bare_file_size_limit(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text(CONV)
    with pytest.raises(UnsafeExportError):
        parse_export(p, limits=ImportLimits(max_conversation_file_bytes=10))


def test_single_conversation_size_limit(tmp_path):
    big = linear_conv("big", [msg("user", "x" * 50_000)])
    p = tmp_path / "conversations.json"
    p.write_text(json.dumps([big]))
    with pytest.raises(UnsafeExportError, match="exceeds the size limit"):
        parse_export(p, limits=ImportLimits(max_conversation_bytes=10_000, read_chunk_bytes=1024))


def test_too_many_conversations(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text(json.dumps([linear_conv(f"c{i}", [msg("user", "hi")]) for i in range(5)]))
    with pytest.raises(UnsafeExportError, match="too many conversations"):
        parse_export(p, limits=ImportLimits(max_conversations=3))


def test_deeply_nested_json_bomb(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text("[" + "[" * 200_000 + "]" * 200_000 + "]")
    with pytest.raises(UnsafeExportError, match="nesting"):
        parse_export(p)


def test_deeply_nested_aux_json(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV,
                                      "export_manifest.json": "[" * 200_000 + "]" * 200_000})
    with pytest.raises(UnsafeExportError, match="nesting"):
        parse_export(p)


def test_not_a_zip_nor_json(tmp_path):
    p = tmp_path / "export.zip"
    p.write_bytes(b"PK\x03\x04 garbage that is not really a zip")
    with pytest.raises(ExportError):
        parse_export(p)


def test_non_utf8(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_bytes(b'[{"id": "a", "title": "\xff\xfe"}]')
    with pytest.raises(ExportError, match="UTF-8"):
        parse_export(p)


def test_encrypted_member_rejected(tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV})
    data = bytearray(p.read_bytes())
    # set the "encrypted" general purpose flag in the local and central headers
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        i = data.find(sig)
        off = i + (6 if sig == b"PK\x03\x04" else 8)
        data[off] |= 0x1
    p.write_bytes(bytes(data))
    with pytest.raises(ExportError, match="encrypted"):
        parse_export(p)


def test_rejected_import_is_recorded_as_failed(db, tmp_path):
    p = make_zip(tmp_path / "e.zip", {"conversations.json": CONV, "../evil": "x"})
    with pytest.raises(UnsafeExportError):
        import_export(db, p, actor="test")
    imp = db.one("SELECT * FROM imports")
    assert imp["status"] == "failed" and "unsafe" in imp["error"]
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 0


def test_missing_file(db, tmp_path):
    with pytest.raises(ExportError, match="not found"):
        import_export(db, tmp_path / "nope.zip", actor="test")
