from __future__ import annotations

import pytest
from organizer.execution.deep_links import (
    conversation_link,
    project_link,
    project_link_from_db,
    project_slug,
)
from organizer.storage.db import dumps

PID = "g-p-fin00000000000000000000000000001"


def test_conversation_link():
    assert conversation_link("6650a1b2-1234-4cde-9f00-aabbccddeeff") == (
        "https://chatgpt.com/c/6650a1b2-1234-4cde-9f00-aabbccddeeff")


@pytest.mark.parametrize("bad", ["", "a b", "../x", "x)](javascript:alert(1)", "c/../../", None, "ש"])
def test_conversation_link_rejects_unsafe_ids(bad):
    with pytest.raises(ValueError):
        conversation_link(bad)


def test_project_link_requires_known_slug():
    assert project_link(PID, "Finance") is None  # never guessed from the name
    assert project_link(PID, None) is None
    assert project_link(PID, "Finance", slug="finance") == f"https://chatgpt.com/g/{PID}-finance/project"


@pytest.mark.parametrize("pid,slug", [("not-a-project", "x"), (None, "x"), (PID, "bad slug"), (PID, "a/b"),
                                      (PID, "-")])
def test_project_link_rejects_invalid(pid, slug):
    assert project_link(pid, None, slug=slug) is None


def test_project_link_from_db(seeded_db):
    assert project_link_from_db(seeded_db, PID) is None
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET metadata = ? WHERE id = ?", (dumps({"slug": "personal-finance"}), PID))
    assert project_slug(seeded_db, PID) == "personal-finance"
    assert project_link_from_db(seeded_db, PID) == f"https://chatgpt.com/g/{PID}-personal-finance/project"
    assert project_link_from_db(seeded_db, None) is None
