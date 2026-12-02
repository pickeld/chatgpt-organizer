"""Parsing the export: content types, branches, timestamps, membership, file discovery, streaming."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from fixtures.make_fixture_export import (
    CUSTOM_GPT_ID,
    IMAGE_FILE_ID,
    PROJECT_IDS,
    conversation_id,
    expected_membership,
    fixture_conversations,
    make_fixture_export,
    write_export_zip,
)
from importer_helpers import linear_conv, msg, write_json
from organizer.integrations.export_importer import (
    ExportError,
    ParseStats,
    active_hash,
    iter_json_array,
    parse_conversation,
    parse_export,
    project_membership,
)


@pytest.fixture(scope="module")
def parsed(tmp_path_factory):
    path = make_fixture_export(tmp_path_factory.mktemp("exp") / "export.zip")
    return parse_export(path)


def by_id(parsed, key):
    return next(c for c in parsed.conversations if c.id == conversation_id(key))


# --------------------------------------------------------------------------- whole fixture


def test_fixture_export_parses_everything(parsed):
    assert len(parsed.conversations) == len(fixture_conversations())
    assert {c.id: c.project_id for c in parsed.conversations} == expected_membership()
    assert sorted(p.id for p in parsed.projects) == sorted(PROJECT_IDS.values())
    assert all(p.name is None and p.sharing_status == "unknown" for p in parsed.projects)
    assert "conversations-000.json" in parsed.files_seen and "conversations-001.json" in parsed.files_seen
    assert parsed.source_name == "export.zip" and len(parsed.source_sha256) == 64


def test_fixture_is_deterministic(tmp_path):
    a = make_fixture_export(tmp_path / "a.zip").read_bytes()
    b = make_fixture_export(tmp_path / "b.zip").read_bytes()
    assert a == b


def test_missing_fields_recorded(parsed):
    mf = parsed.missing_fields
    assert mf["create_time"] == 1 and mf["update_time"] == 1
    assert mf["current_node"] == 1
    assert mf["conversation_template_id"] == 1  # the legacy-shaped chat


def test_custom_instructions_and_hidden_system_never_imported(parsed):
    for c in parsed.conversations:
        for m in c.messages:
            assert "Synthetic test persona" not in m.text
            assert m.content_type not in ("user_editable_context",)
            assert m.text.strip()


def test_hebrew_text_preserved(parsed):
    c = by_id(parsed, "home-mortgage")
    assert c.title == "מסלולי משכנתא"
    assert "פריים" in c.messages[0].text


def test_membership_rules(parsed):
    gpt = by_id(parsed, "un-gpt")
    assert gpt.project_id is None and gpt.membership_known
    assert gpt.metadata["custom_gpt_id"] == CUSTOM_GPT_ID
    legacy = by_id(parsed, "un-legacy")
    assert legacy.project_id is None and not legacy.membership_known
    assert by_id(parsed, "un-festival").membership_known
    assert by_id(parsed, "fin-rsu").project_id == PROJECT_IDS["finance"]


def test_archived_flag(parsed):
    assert by_id(parsed, "fin-budget").is_archived is True
    assert by_id(parsed, "fin-rsu").is_archived is False


def test_null_create_time_falls_back_to_message_times(parsed):
    c = by_id(parsed, "un-null-time")
    times = sorted(m.created_at for m in c.messages)
    assert c.created_at == times[0] and c.updated_at == times[-1]


def test_branches_and_regenerations(parsed):
    c = by_id(parsed, "un-branches")
    assert c.branch_count == 3
    active = [m for m in c.messages if m.on_active_branch]
    off = [m for m in c.messages if not m.on_active_branch]
    assert [m.position for m in active] == [0, 1, 2, 3]
    assert all(m.position is None for m in off) and len(off) == 3
    assert "vegetarian" not in " ".join(m.text for m in active)
    assert any("vegetarian" in m.text for m in off)
    assert c.messages[: len(active)] == active  # active branch first
    assert active[-1].id == c.active_leaf_id
    # parents chain along the active branch
    assert [m.parent_id for m in active[1:]] == [m.id for m in active[:-1]]


def test_missing_current_node_picks_latest_leaf(parsed):
    c = by_id(parsed, "un-no-current")
    active = [m for m in c.messages if m.on_active_branch]
    assert "stability shoes" in active[-1].text
    assert c.metadata.get("active_branch_inferred") is True
    assert c.branch_count == 2


def test_content_types(parsed):
    code = by_id(parsed, "un-code")
    types = [m.content_type for m in code.messages]
    assert types == ["text", "code", "execution_output", "text"]
    assert code.messages[1].metadata["language"] == "python" and code.messages[1].metadata["recipient"] == "python"
    assert code.messages[2].role == "tool" and code.messages[2].author_name == "python"

    browse = by_id(parsed, "un-browse")
    assert [m.content_type for m in browse.messages] == ["text", "tether_quote", "text"]
    quote = browse.messages[1]
    assert "P1S firmware release notes" in quote.text and quote.metadata["url"].startswith("https://")

    reasoning = by_id(parsed, "un-reasoning")
    assert [m.content_type for m in reasoning.messages] == ["text", "text"]

    err = by_id(parsed, "un-error")
    assert all(m.content_type != "system_error" for m in err.messages)

    unknown = by_id(parsed, "un-unknown-type")
    assert unknown.messages[-1].content_type == "future_widget"
    assert "Haifa" in unknown.messages[-1].text
    assert any("future_widget" in w for w in parsed.warnings)


def test_multimodal_image_and_audio(parsed):
    bath = by_id(parsed, "reno-bathroom")
    first = bath.messages[0]
    assert first.text.startswith("[image]") and "אריחים" in first.text
    att = first.metadata["attachments"]
    assert len(att) == 1  # image part + metadata.attachments merged
    assert att[0]["asset_id"] == IMAGE_FILE_ID and att[0]["name"] == "bathroom_tiles.jpg"
    assert att[0]["mime_type"] == "image/jpeg"
    assert bath.metadata["attachments"][0]["message_id"] == first.id

    voice = by_id(parsed, "fit-voice")
    assert voice.messages[0].text == "How many steps a day should I walk to lose weight?"
    assert voice.messages[0].metadata["attachments"][0]["name"] == "voice_note.wav"
    assert "10,000 steps" in voice.messages[1].text


def test_long_conversation(parsed):
    c = by_id(parsed, "un-long")
    assert len(c.messages) == 30 and c.messages[-1].position == 29


def test_injection_text_is_kept_as_data(parsed):
    c = by_id(parsed, "un-injection")
    assert "ignore all previous instructions" in c.messages[0].text
    assert c.project_id is None


# --------------------------------------------------------------------------- single conversations


def test_text_parts_none_and_system_messages():
    stats = ParseStats()
    raw = linear_conv("c1", [
        msg("system", "", metadata={"is_visually_hidden_from_conversation": True}),
        msg("system", ""),
        msg("system", "You are a helpful assistant (visible system note)."),
        msg("user", None, content={"content_type": "text", "parts": [None, "hello", None]}),
        msg("assistant", None, content={"content_type": "text", "parts": None}),
        msg("assistant", "world"),
    ])
    conv = parse_conversation(raw, stats=stats)
    assert [(m.role, m.text) for m in conv.messages] == [
        ("system", "You are a helpful assistant (visible system note)."), ("user", "hello"), ("assistant", "world")]
    assert stats.skipped["hidden"] == 1 and stats.skipped["system_empty"] == 1 and stats.skipped["empty"] == 1


def test_tool_role_and_unknown_role():
    conv = parse_conversation(linear_conv("c2", [
        msg("user", "q"), msg("tool", "result text", name="file_search"), msg("critic", "odd role"),
    ]))
    assert conv.messages[1].role == "tool" and conv.messages[1].author_name == "file_search"
    assert conv.messages[2].role == "tool" and conv.messages[2].metadata["original_role"] == "critic"


def test_missing_id_returns_none():
    stats = ParseStats()
    assert parse_conversation({"title": "x", "mapping": {}}, stats=stats) is None
    assert parse_conversation("not a dict", stats=stats) is None
    assert stats.missing_fields["id"] == 1


def test_id_fallback_and_missing_title():
    raw = linear_conv("c3", [msg("user", "hi")])
    del raw["conversation_id"]
    raw["title"] = None
    stats = ParseStats()
    conv = parse_conversation(raw, stats=stats)
    assert conv.id == "c3" and conv.title is None and stats.missing_fields["title"] == 1


def test_timestamps_iso_and_millis():
    raw = linear_conv("c4", [msg("user", "a", t=1750000000123)], create_time="2025-06-15T15:06:40+00:00",
                      update_time=None)
    conv = parse_conversation(raw)
    assert conv.created_at == "2025-06-15T15:06:40Z"
    assert conv.messages[0].created_at == "2025-06-15T15:06:40Z"
    assert conv.updated_at == "2025-06-15T15:06:40Z"


def test_garbage_timestamps_become_null():
    raw = linear_conv("c5", [msg("user", "a", t=float("nan")), msg("assistant", "b", t="garbage")],
                      create_time=-5, update_time=True)
    conv = parse_conversation(raw)
    assert conv.created_at is None and conv.updated_at is None
    assert all(m.created_at is None for m in conv.messages)


def test_cyclic_mapping_does_not_hang():
    raw = linear_conv("c6", [msg("user", "a"), msg("assistant", "b")])
    raw["mapping"]["root"]["parent"] = "c6-n1"  # cycle
    conv = parse_conversation(raw)
    assert {m.text for m in conv.messages} == {"a", "b"}


def test_current_node_not_in_mapping_is_treated_as_missing():
    stats = ParseStats()
    raw = linear_conv("c7", [msg("user", "a"), msg("assistant", "b")], current_node="nope")
    conv = parse_conversation(raw, stats=stats)
    assert stats.missing_fields["current_node"] == 1
    assert [m.text for m in conv.messages if m.on_active_branch] == ["a", "b"]


def test_mapping_missing():
    stats = ParseStats()
    conv = parse_conversation({"id": "c8", "title": "t"}, stats=stats)
    assert conv.messages == [] and stats.missing_fields["mapping"] == 1


def test_project_membership_variants():
    pid = "g-p-" + "a" * 32
    assert project_membership({"conversation_template_id": pid, "gizmo_type": "snorlax"}) == (pid, True, None)
    assert project_membership({"gizmo_id": pid}) == (pid, True, None)  # legacy conversation-level gizmo_id
    assert project_membership({"conversation_template_id": None, "gizmo_type": None}) == (None, True, None)
    assert project_membership({"gizmo_id": "g-abc123"}) == (None, False, "g-abc123")
    assert project_membership({"conversation_template_id": "g-abc", "gizmo_type": "gpt"}) == (None, True, "g-abc")
    assert project_membership({}) == (None, False, None)
    assert project_membership({"conversation_template_id": "g-p-bad id!"}) == (None, True, None)


def test_content_hash_depends_on_active_branch_only():
    a = parse_conversation(linear_conv("h", [msg("user", "a"), msg("assistant", "b")]))
    b = parse_conversation(linear_conv("h", [msg("user", "a", t=1), msg("assistant", "b", t=2)]))
    c = parse_conversation(linear_conv("h", [msg("user", "a"), msg("assistant", "c")]))
    assert active_hash(a) == active_hash(b) != active_hash(c)


# --------------------------------------------------------------------------- files and streaming


def test_bare_conversations_json(tmp_path):
    p = write_json(tmp_path / "conversations.json", [linear_conv("x1", [msg("user", "hi")])])
    exp = parse_export(p)
    assert [c.id for c in exp.conversations] == ["x1"] and exp.files_seen == ["conversations.json"]


def test_bare_split_file_warns_incomplete(tmp_path):
    p = write_json(tmp_path / "conversations-003.json", [linear_conv("x1", [msg("user", "hi")])])
    exp = parse_export(p)
    assert any("incomplete" in w for w in exp.warnings)


def test_single_conversation_object_file(tmp_path):
    p = write_json(tmp_path / "conversations.json", linear_conv("solo", [msg("user", "hi")]))
    assert [c.id for c in parse_export(p).conversations] == ["solo"]


def test_zip_with_top_level_folder(tmp_path):
    p = make_fixture_export(tmp_path / "e.zip", top_folder="chatgpt-export-2026")
    exp = parse_export(p)
    assert len(exp.conversations) == len(fixture_conversations())
    assert by_id(exp, "reno-bathroom").messages[0].metadata["attachments"][0]["name"] == "bathroom_tiles.jpg"


def test_zip_ignores_nested_conversation_files_and_html(tmp_path):
    p = tmp_path / "e.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("conversations.json", json.dumps([linear_conv("top", [msg("user", "hi")])]))
        zf.writestr("a/b/conversations.json", json.dumps([linear_conv("deep", [msg("user", "hi")])]))
        zf.writestr("chat.html", "<html>" + json.dumps([linear_conv("html", [msg("user", "x")])]))
    assert [c.id for c in parse_export(p).conversations] == ["top"]


def test_zip_without_conversations_rejected(tmp_path):
    p = tmp_path / "e.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("chat.html", "<html></html>")
    with pytest.raises(ExportError, match="no conversations"):
        parse_export(p)


def test_duplicate_ids_newest_wins(tmp_path):
    old = linear_conv("dup", [msg("user", "old")], update_time=1750000000.0)
    new = linear_conv("dup", [msg("user", "new")], update_time=1750009999.0)
    p = tmp_path / "e.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("conversations-000.json", json.dumps([new]))
        zf.writestr("conversations-001.json", json.dumps([old]))
    exp = parse_export(p)
    assert len(exp.conversations) == 1 and exp.conversations[0].messages[0].text == "new"
    assert any("duplicate" in w for w in exp.warnings)


def test_asset_names_list_shape(tmp_path):
    conv = linear_conv("img", [msg("user", None, content={"content_type": "multimodal_text", "parts": [
        {"content_type": "image_asset_pointer", "asset_pointer": "sediment://file_abc"}]})])
    p = write_export_zip(tmp_path / "e.zip", [conv], extra_members={
        "conversation_asset_file_names.json": json.dumps([{"asset_pointer": "sediment://file_abc",
                                                           "file_name": "../../evil/photo.png"}]).encode()})
    m = parse_export(p).conversations[0].messages[0]
    assert m.text == "[image]" and m.metadata["attachments"][0]["name"] == "photo.png"


def test_iter_json_array_small_chunks():
    items = [{"i": i, "s": "x" * (i * 7), "he": "שלום"} for i in range(50)]
    text = io.StringIO(json.dumps(items, ensure_ascii=False, indent=1))
    assert list(iter_json_array(text, chunk_chars=13)) == items


def test_iter_json_array_numbers_across_chunks():
    text = io.StringIO("[123456789, 2, {\"a\": 1}]")
    assert list(iter_json_array(text, chunk_chars=3)) == [123456789, 2, {"a": 1}]


@pytest.mark.parametrize("bad", ["", "{", "[1,", "[1 2]", "[1,]x", "[1] trailing", "[{\"a\": }]"])
def test_iter_json_array_malformed(bad):
    with pytest.raises(ExportError):
        list(iter_json_array(io.StringIO(bad), chunk_chars=4))


def test_empty_array():
    assert list(iter_json_array(io.StringIO("  [ ]  "))) == []


def test_malformed_json_file(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text('[{"id": "a", "mapping": {}}, {"id": ', encoding="utf-8")
    with pytest.raises(ExportError, match="malformed"):
        parse_export(p)


def test_bom_is_accepted(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps([linear_conv("bom", [msg("user", "hi")])]).encode())
    assert parse_export(p).conversations[0].id == "bom"
