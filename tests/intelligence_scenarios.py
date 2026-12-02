"""Synthetic scenario helpers for the intelligence tests (no real chat data)."""

from __future__ import annotations

from organizer.config import Settings
from organizer.indexing.vector_store import embed_conversations
from organizer.intelligence.conversation_analyzer import analyze_all
from organizer.intelligence.project_profiler import build_profiles
from organizer.storage.db import Database, utcnow
from organizer.storage.repo import insert_simple_conversation, upsert_project

APT = "g-p-apt00000000000000000000000000006"
HOME = "g-p-hom00000000000000000000000000004"

# Varied, unrelated conversations so corpus similarity baselines are meaningful.
OTHER_TOPICS = [
    ("Recipe for a lentil soup with cumin and lemon", "Simmer the lentils for 30 minutes."),
    ("Best stretches for lower back pain after running", "Try cat-cow and hamstring stretches."),
    ("Explain the difference between TCP and UDP", "TCP is connection oriented; UDP is not."),
    ("Plan a weekend trip to Haifa with kids", "Visit the Bahai gardens and the science museum."),
    ("How to repot a monstera plant", "Use a pot one size larger with chunky soil."),
    ("Write a birthday poem for my grandmother", "Here is a short rhyming poem."),
    ("Which vaccines does a puppy need", "Puppies need distemper and parvo shots."),
    ("Summarise the causes of the French revolution", "Debt, inequality and Enlightenment ideas."),
]


def add_second_home_project(db: Database) -> None:
    """A second, named home-buying project plus one more English conversation in the unnamed one."""
    upsert_project(db, APT, "Apartment hunting")
    insert_simple_conversation(db, "c-apt-1", "Mortgage for apartment", APT, [
        ("user", "Mortgage options for buying an apartment in Tel Aviv, fixed vs prime rate"),
        ("assistant", "Compare a prime track mortgage with a fixed rate mortgage for the apartment.")])
    insert_simple_conversation(db, "c-apt-2", "Apartment lawyer", APT, [
        ("user", "Do I need a lawyer and an engineer inspection before buying an apartment in Tel Aviv?"),
        ("assistant", "Yes, a lawyer checks the tabu extract; an engineer inspection finds defects.")])
    insert_simple_conversation(db, "c-hom-3", "Mortgage approval", HOME, [
        ("user", "How long does mortgage approval take for an apartment purchase in Tel Aviv?"),
        ("assistant", "Mortgage approval in principle takes about a week; the bank appraiser visits the apartment.")])


def make_snapshot(db: Database, snapshot_id: str, *, created_at: str | None = None,
                  overrides: dict[str, str | None] | None = None) -> None:
    """Freeze the current membership (optionally overridden per conversation) as a snapshot."""
    overrides = overrides or {}
    rows = db.query("SELECT id, content_hash, current_project_id, membership_known FROM conversations")
    with db.tx() as c:
        c.execute("INSERT INTO snapshots (id, created_at, source, is_complete, conversation_count, project_count, "
                  "checksum) VALUES (?,?,?,?,?,?,?)",
                  (snapshot_id, created_at or utcnow(), "export", 1, len(rows), 0, "test"))
        for r in rows:
            pid = overrides.get(r["id"], r["current_project_id"])
            c.execute("INSERT INTO snapshot_conversations (snapshot_id, conversation_id, content_hash, project_id, "
                      "membership_known) VALUES (?,?,?,?,?)",
                      (snapshot_id, r["id"], r["content_hash"], pid, r["membership_known"]))


async def prepare(db: Database, embedder, *, llm=None, profiles: bool = True):
    """Analyse, embed and (optionally) profile the database (offline unless an llm is given)."""
    await analyze_all(db, None)
    embed_conversations(db, embedder)
    if profiles:
        return await build_profiles(db, llm, embedder)
    return None


def settings() -> Settings:
    return Settings()
