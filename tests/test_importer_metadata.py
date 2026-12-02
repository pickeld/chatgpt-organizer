"""User-supplied project metadata: chatgpt.com URLs, names, aliases, sharing, sidecar files."""

from __future__ import annotations

import json

import pytest
from fixtures.make_fixture_export import (
    PROJECT_IDS,
    PROJECT_NAMES,
    make_fixture_export,
    project_names_sidecar,
)
from organizer.integrations.export_importer import (
    ExportError,
    MetadataError,
    apply_project_metadata,
    import_export,
    parse_project_sidecar,
    parse_project_url,
    slug_to_name,
)

FIXTURES_DIR = __import__("pathlib").Path(__file__).parent / "fixtures"
HEX = "0123456789abcdef0123456789abcdef"
PID = f"g-p-{HEX}"


@pytest.mark.parametrize("url,expected", [
    (f"https://chatgpt.com/g/{PID}-rsu-taxes/project", (PID, "rsu-taxes")),
    (f"https://chatgpt.com/g/{PID}-rsu-taxes/c/6830a1b2-1234-8000-9abc-0123456789ab", (PID, "rsu-taxes")),
    (f"https://chatgpt.com/g/{PID}/project", (PID, None)),
    (f"https://chatgpt.com/g/{PID}", (PID, None)),
    (f"https://chat.openai.com/g/{PID}-x/project?model=gpt-5", (PID, "x")),
    (f"https://chatgpt.com/g/g-p-{HEX.upper()}-Mixed-Case/project", (PID, "Mixed-Case")),
])
def test_parse_project_url(url, expected):
    assert parse_project_url(url) == expected


@pytest.mark.parametrize("url", [
    f"https://evil.example.com/g/{PID}-x/project",
    f"https://chatgpt.com.evil.example/g/{PID}-x/project",
    f"javascript://chatgpt.com/g/{PID}-x/project",
    "https://chatgpt.com/g/g-abc123-logo-gpt",  # custom GPT, not a project
    "https://chatgpt.com/c/6830a1b2-1234",
    f"https://chatgpt.com/g/g-p-{HEX[:10]}-short/project",
    f"https://chatgpt.com/g/{PID}-x/../../admin",
    "not a url",
])
def test_parse_project_url_rejects(url):
    with pytest.raises(MetadataError):
        parse_project_url(url)


def test_slug_to_name():
    assert slug_to_name("bambu-3d-printing") == "Bambu 3D Printing"
    assert slug_to_name("rsu_taxes--planning") == "Rsu Taxes Planning"
    assert slug_to_name("") is None


def test_create_and_update_with_alias(db):
    r = apply_project_metadata(db, [{"id": PID, "name": "Finance"}], actor="user:test")
    assert r == {"updated": 0, "created": 1, "unchanged": 0, "errors": []}
    p = db.one("SELECT * FROM projects WHERE id = ?", (PID,))
    assert p["current_name"] == "Finance" and p["name_known"] == 1 and p["source"] == "user"

    r = apply_project_metadata(db, [{"id": PID, "name": "Personal  Finance &   Investments"}], actor="user:test")
    assert r["updated"] == 1
    p = db.one("SELECT * FROM projects WHERE id = ?", (PID,))
    assert p["current_name"] == "Personal Finance & Investments" and p["original_name"] == "Finance"
    aliases = db.query("SELECT alias, source FROM project_aliases WHERE project_id = ?", (PID,))
    assert [(a["alias"], a["source"]) for a in aliases] == [("Finance", "previous_name")]
    ev = db.query("SELECT * FROM audit_log WHERE action = 'project.metadata_applied' ORDER BY id")
    assert len(ev) == 2 and json.loads(ev[1]["details"])["previous_name"] == "Finance"

    assert apply_project_metadata(db, [{"id": PID, "name": "Personal Finance & Investments"}],
                                  actor="t")["unchanged"] == 1


def test_naming_an_imported_unknown_project_sets_original_name(db, tmp_path):
    import_export(db, make_fixture_export(tmp_path / "e.zip"), actor="test")
    pid = PROJECT_IDS["orion"]
    placeholder = db.one("SELECT current_name FROM projects WHERE id = ?", (pid,))[0]
    assert placeholder.startswith("Project ")
    apply_project_metadata(db, [{"id": pid, "name": "Orion"}], actor="t")
    p = db.one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert p["original_name"] == "Orion" and p["current_name"] == "Orion" and p["name_known"] == 1
    assert db.scalar("SELECT COUNT(*) FROM project_aliases") == 0  # placeholders never become aliases


def test_url_slug_is_only_a_hint(db):
    url = f"https://chatgpt.com/g/{PID}-home-buying/project"
    apply_project_metadata(db, [{"url": url}], actor="t")
    p = db.one("SELECT * FROM projects WHERE id = ?", (PID,))
    assert p["current_name"] == "Home Buying" and json.loads(p["metadata"])["name_source"] == "url_slug"
    # an explicit name wins over the slug
    apply_project_metadata(db, [{"url": url, "name": "דירה ומשכנתא"}], actor="t")
    p = db.one("SELECT * FROM projects WHERE id = ?", (PID,))
    assert p["current_name"] == "דירה ומשכנתא" and json.loads(p["metadata"])["name_source"] == "user"
    # a later bare URL with another slug does not override the user's name
    r = apply_project_metadata(db, [{"url": f"https://chatgpt.com/g/{PID}-something-else/project"}], actor="t")
    assert r["unchanged"] == 1
    assert db.one("SELECT current_name FROM projects WHERE id = ?", (PID,))[0] == "דירה ומשכנתא"


def test_instructions_and_sharing(db):
    apply_project_metadata(db, [{"id": PID, "instructions": "Be brief", "sharing_status": "shared"}], actor="t")
    p = db.one("SELECT * FROM projects WHERE id = ?", (PID,))
    assert p["name_known"] == 0 and p["instructions"] == "Be brief" and p["sharing_status"] == "shared"
    r = apply_project_metadata(db, [{"id": PID, "sharing_status": "private"}], actor="t")
    assert r["updated"] == 1
    blob = db.one("SELECT details FROM audit_log ORDER BY id DESC LIMIT 1")[0]
    assert "Be brief" not in blob


def test_invalid_entries_reported_and_valid_ones_applied(db):
    entries = [
        {"id": "not-a-project"},
        {"url": "https://evil.example.com/g/x"},
        {"name": "no id"},
        {"id": PID, "url": f"https://chatgpt.com/g/g-p-{'f' * 32}-x/project"},
        {"id": PID, "sharing_status": "public"},
        {"id": PID, "name": 5},
        {"id": PID, "name": "x" * 300},
        42,
        {"id": PID, "name": "Valid"},
    ]
    r = apply_project_metadata(db, entries, actor="t")
    assert r["created"] == 1 and len(r["errors"]) == 8
    assert r["errors"][0].startswith("entry 0:")
    assert apply_project_metadata(db, "nope", actor="t")["errors"]  # type: ignore[arg-type]


def test_id_with_slug_is_normalised(db):
    apply_project_metadata(db, [{"id": f"{PID}-my-slug"}], actor="t")
    p = db.one("SELECT * FROM projects WHERE id = ?", (PID,))
    assert p["current_name"] == "My Slug"


def test_sidecar_file_round_trip(db, tmp_path):
    entries = parse_project_sidecar(FIXTURES_DIR / "sample_project_names.json")
    assert entries == project_names_sidecar()  # the committed file matches the generator
    import_export(db, make_fixture_export(tmp_path / "e.zip"), actor="test")
    r = apply_project_metadata(db, entries, actor="t")
    assert r["updated"] == 5 and not r["errors"]
    names = {row["id"]: (row["current_name"] if row["name_known"] else None)
             for row in db.query("SELECT * FROM projects")}
    assert names == {PROJECT_IDS[k]: v for k, v in PROJECT_NAMES.items()}
    fin = db.one("SELECT * FROM projects WHERE id = ?", (PROJECT_IDS["finance"],))
    assert fin["sharing_status"] == "private" and "RSU" in fin["instructions"]


@pytest.mark.parametrize("data,expected", [
    ({"projects": [{"id": PID, "name": "A"}]}, [{"id": PID, "name": "A"}]),
    ({PID: "A"}, [{"id": PID, "name": "A"}]),
    ({PID: {"name": "A", "sharing_status": "private"}}, [{"id": PID, "name": "A", "sharing_status": "private"}]),
    ([f"https://chatgpt.com/g/{PID}-a/project"], [{"url": f"https://chatgpt.com/g/{PID}-a/project"}]),
])
def test_sidecar_shapes(tmp_path, data, expected):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(data))
    assert parse_project_sidecar(p) == expected


@pytest.mark.parametrize("content", ["{bad", "5", "[1, 2]", '{"x": 5}'])
def test_sidecar_invalid(tmp_path, content):
    p = tmp_path / "s.json"
    p.write_text(content)
    with pytest.raises(ExportError):
        parse_project_sidecar(p)


def test_sidecar_too_large(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("[" + ",".join(['"x"'] * 1000) + "]")
    with pytest.raises(ExportError):
        parse_project_sidecar(p, max_bytes=100)
