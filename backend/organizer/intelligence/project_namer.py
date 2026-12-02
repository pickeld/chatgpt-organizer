"""Project naming engine (spec §5).

Evaluates whether each project's name is descriptive, distinct, concise and faithful to its profile, and
proposes a better one only when the evidence supports it:

- never for empty or ambiguous projects (status ``keep`` with the reason);
- brand and code names are preserved (a code name stays as the prefix: ``Orion – AI agent harness``);
- obvious spelling errors are corrected;
- projects whose name is unknown (the export has no names) get a *suggested* name for review, never applied;
- proposals are checked for collisions with other projects' names, suggestions and aliases;
- shared projects, or projects whose sharing status is unknown, are never auto-renamed.

``auto_eligible`` requires a *calibrated* confidence >= ``rename_threshold``. No rename calibration exists
yet, so ``calibrated_confidence`` stays None and every proposal is ``review`` at most (stated in
``blocked_reasons``). Results go to ``name_proposals`` (one ``is_latest`` row per project) and
``projects.suggested_name``. Nothing here renames anything.

Heuristic path (llm=None): only a generic one-word name (Finance, Misc, כללי, ...) is expanded with the
project's top topics (``Finance – RSU, Spreadsheet & Budget``); other names are kept, apart from spelling fixes.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata

from pydantic import BaseModel, Field

from ..config import Settings
from ..indexing.normalize import clean_text, clip_words
from ..llm.base import LLMClient, LLMError
from ..llm.prompts import UNTRUSTED_RULES, fence
from ..models import NameProposal, ProjectProfile
from ..storage.db import Database, dumps, loads, new_id, utcnow
from .keywords import singular, topic_key

log = logging.getLogger(__name__)

MAX_NAME_CHARS = 60
SEP = " – "
_USER_DECIDED = ("approved", "rejected", "applied")

GENERIC_EN = frozenset("""
admin ai archive books business car cars career chat chats code coding cooking data design dev development
diet docs documents family finance finances fitness food garden general health home house ideas insurance
insurances job jobs kids learning legal life marketing misc miscellaneous money music new notes other personal
pets project projects random research school shopping sport sports stuff study studies tax taxes tech temp
test tests todo travel trip trips untitled work writing
""".split())
GENERIC_HE = frozenset("""
כללי שונות אחר פיננסים כספים כסף בריאות עבודה אישי בית טיולים טיול לימודים מחקר קוד פיתוח רעיונות הערות משפחה
ילדים קניות אוכל בישול דיאטה כושר ספורט מוזיקה ספרים משפטי ביטוח ביטוחים מיסים מס קריירה עסקים שיווק כתיבה עיצוב
מסמכים רכב גינה פרויקט פרויקטים חדש נסיעות תחביבים
""".split())
_GENERIC_KEYS = frozenset(topic_key(w) for w in GENERIC_EN | GENERIC_HE)
_LATIN = re.compile(r"[A-Za-z]")
_HEBREW = re.compile(r"[\u05d0-\u05ea]")
_IDENTITY = re.compile(r"^(?:[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*|[A-Z][A-Z0-9]{1,}|(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9-]+)$")


class LLMNameAssessment(BaseModel):
    """Structured output of the naming model."""

    descriptive: bool
    distinct: bool
    concise: bool
    faithful: bool
    keep_current: bool
    proposed_name: str | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = ""
    evidence_conversation_ids: list[str] = Field(default_factory=list)


_SYSTEM = (
    "You review the name of one ChatGPT project for a personal history organiser. " + UNTRUSTED_RULES
    + " Judge whether the current name is descriptive, distinct from the other projects, concise and faithful "
    "to the evidence (purpose, topics, representative conversations). If it is good, set keep_current=true. "
    "Otherwise propose a better name of at most 60 characters. Rules: keep brand names, code names and the "
    "project's identity (a code name stays as the prefix, e.g. 'Orion – AI agent harness'); fix obvious "
    "spelling errors; do not broaden the scope to make the name more attractive; do not invent facts; use "
    "' – ' (en dash) between a kept name and its description. Return evidence_conversation_ids (ONLY ids given) "
    "and a confidence between 0 and 1."
)


# --------------------------------------------------------------------------- name utilities


def normalise_name(name: str) -> str:
    """Comparison form: NFKC, casefold, punctuation and dashes to spaces, single spaces."""
    t = unicodedata.normalize("NFKC", name or "").casefold()
    t = re.sub(r"[\W_]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _words(name: str) -> list[str]:
    return re.findall(r"[\w'’]+", name or "")


def is_generic(name: str) -> bool:
    """A one-word (or two generic words) name from the generic list, e.g. 'Finance', 'Misc', 'כללי'."""
    words = _words(name)
    if not words or len(words) > 2:
        return False
    return all(topic_key(w) in _GENERIC_KEYS or singular(w.lower()) in _GENERIC_KEYS for w in words)


def code_name(name: str) -> str | None:
    """The identity to preserve when the whole name is a single non-generic token (e.g. 'Orion', 'ProjectX')."""
    words = _words(name)
    if len(words) == 1 and not is_generic(name) and len(words[0]) >= 2:
        return words[0]
    if SEP.strip() in name:  # 'Orion – something': the prefix is the identity
        head = name.split(SEP.strip(), 1)[0].strip()
        return head or None
    return None


def identity_tokens(name: str) -> list[str]:
    """Brand-like tokens a proposal must keep: CamelCase, acronyms, alphanumeric codes (3D, P1S)."""
    return [w for w in _words(name) if _IDENTITY.match(w)]


def _damerau(a: str, b: str, limit: int = 2) -> int:
    """Optimal string alignment distance (capped at limit + 1)."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[-1]


def _match_case(src: str, word: str) -> str:
    if src.isupper():
        return word.upper()
    if src[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


def spelling_fix(name: str, vocabulary: set[str]) -> tuple[str, list[str]]:
    """Correct words that are one edit (two for long words) away from exactly one vocabulary word.

    Returns (fixed name, list of 'old -> new'). Identity tokens and known words are never touched.
    """
    fixes: list[str] = []
    out = name
    vocab = {v.lower() for v in vocabulary if v and _LATIN.search(v) and " " not in v and len(v) >= 4}
    for w in _words(name):
        lw = w.lower()
        if len(lw) < 4 or not lw.isalpha() or not lw.isascii() or lw in vocab or _IDENTITY.match(w):
            continue
        if singular(lw) in vocab or topic_key(lw) in _GENERIC_KEYS:
            continue
        limit = 2 if len(lw) >= 8 else 1
        hits = sorted({v for v in vocab if _damerau(lw, v, limit) <= limit})
        if len(hits) == 1:
            fixed = _match_case(w, hits[0])
            out = re.sub(rf"(?<!\w){re.escape(w)}(?!\w)", fixed, out, count=1)
            fixes.append(f"{w} -> {fixed}")
    return out, fixes


def _label(topic: str) -> str:
    return topic[:1].upper() + topic[1:] if topic.islower() else topic


def topic_phrase(topics: list[str], *, prefer_script_of: str = "", exclude: str = "",
                 max_chars: int = MAX_NAME_CHARS) -> str:
    """'RSU, Spreadsheet & Budget' from the top topics (same script as the name when possible)."""
    ex = topic_key(exclude)
    cands = [t for t in topics if topic_key(t) and topic_key(t) != ex and not re.fullmatch(r"[\d\s.,%]+", t)]
    if prefer_script_of:
        script = _HEBREW if _HEBREW.search(prefer_script_of) else _LATIN
        same = [t for t in cands if script.search(t)]
        if len(same) >= 2 or (same and len(cands) < 2):
            cands = same
    chosen = [_label(t) for t in cands[:3]]
    while chosen:
        phrase = chosen[0] if len(chosen) == 1 else ", ".join(chosen[:-1]) + " & " + chosen[-1]
        if len(phrase) <= max_chars:
            return phrase
        chosen.pop()
    return ""


def _sanitise(name: str | None) -> str:
    t = clean_text(name or "", keep_newlines=False).strip(" \"'`“”‘’*#")
    t = re.sub(r"\s+-\s+|\s+—\s+", SEP, t)
    return t


# --------------------------------------------------------------------------- per project


class _Ctx:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self.projects = [dict(r) for r in db.query("SELECT * FROM projects WHERE is_active = 1 ORDER BY id")]
        self.aliases: dict[str, list[str]] = {}
        for r in db.query("SELECT project_id, alias FROM project_aliases"):
            self.aliases.setdefault(r["project_id"], []).append(r["alias"])
        self.proposed: dict[str, str] = {}  # names proposed earlier in this run

    def collision(self, project_id: str, name: str) -> str | None:
        key = normalise_name(name)
        for p in self.projects:
            if p["id"] == project_id:
                continue
            taken = [p["current_name"]] if p["name_known"] else []
            taken += self.aliases.get(p["id"], [])
            if p["suggested_name"]:
                taken.append(p["suggested_name"])
            if p["id"] in self.proposed:
                taken.append(self.proposed[p["id"]])
            if any(normalise_name(t) == key for t in taken if t):
                return p["current_name"]
        return None


def _keep(project: dict, reason: str, confidence: float = 0.0, *, blocked: bool = True) -> NameProposal:
    """A 'keep current name' result; `blocked` when renaming is not allowed (vs. the name simply fits)."""
    return NameProposal(project_id=project["id"], current_name=project["current_name"], proposed_name=None,
                        confidence=confidence, rationale=reason, status="keep",
                        blocked_reasons=[reason] if blocked else [])


def _spelling(current: str, profile: ProjectProfile) -> tuple[str, list[str]]:
    """Spelling fixes for a known name. A one-word name is only corrected towards a generic word
    ('Finanse' -> 'Finance'): any other single word may be a code name ('Orion' must not become 'Orin')."""
    vocab = set(GENERIC_EN)
    if len(_words(current)) > 1:
        vocab |= set(profile.primary_topics + profile.unique_entities)
    return spelling_fix(current, vocab)


def _heuristic(project: dict, profile: ProjectProfile) -> tuple[str | None, str, list[str]]:
    """(proposed name or None, rationale, evidence) without a model."""
    current = project["current_name"]
    evidence = [f"topic: {t}" for t in profile.primary_topics[:5]]
    if not project["name_known"]:
        phrase = topic_phrase(profile.primary_topics)
        if not phrase:
            return None, "current name unknown and no topics to suggest one from", evidence
        return phrase, "current name unknown; suggestion from the project's top topics", evidence

    base, fixes = _spelling(current, profile)
    notes = [f"spelling: {f}" for f in fixes]
    if is_generic(base):
        phrase = topic_phrase(profile.primary_topics, prefer_script_of=base, exclude=base,
                              max_chars=MAX_NAME_CHARS - len(base) - len(SEP))
        if phrase:
            return (f"{base}{SEP}{phrase}", "generic name; made specific with the project's top topics"
                    + (f" ({'; '.join(notes)})" if notes else ""), evidence)
    if fixes:
        return base, "; ".join(notes), evidence
    return None, "name is already specific (heuristic keeps non-generic names)", evidence


async def _llm(llm: LLMClient, project: dict, profile: ProjectProfile, ctx: _Ctx) -> LLMNameAssessment | None:
    summaries = []
    for cid in profile.representative_conversation_ids:
        r = ctx.db.one("SELECT title, summary, primary_intent FROM conversations WHERE id = ?", (cid,))
        if r is not None:
            summaries.append({"id": cid, "title": r["title"] or "",
                              "summary": clip_words(r["summary"] or r["primary_intent"] or "", 300)})
    others = [p["current_name"] for p in ctx.projects if p["id"] != project["id"] and p["name_known"]]
    current = project["current_name"] if project["name_known"] else "(unknown: the export has no project names)"
    body = {
        "purpose": profile.purpose,
        "primary_topics": profile.primary_topics,
        "unique_entities": profile.unique_entities,
        "excluded_topics": profile.excluded_topics,
        "aliases": profile.aliases,
        "conversation_count": profile.conversation_count,
        "representative_conversations": summaries,
    }
    msg = (f"Current name: {fence(current, 'name')}\n\n"
           f"Other projects' names: {fence(json.dumps(others, ensure_ascii=False), 'names')}\n\n"
           f"Evidence (JSON):\n{fence(json.dumps(body, ensure_ascii=False, indent=1), 'profile')}")
    try:
        return await llm.complete_json([{"role": "system", "content": _SYSTEM}, {"role": "user", "content": msg}],
                                       LLMNameAssessment, purpose="name_project",
                                       metadata={"project_id": project["id"]})
    except LLMError as e:
        log.warning("LLM naming of %s failed (%s); heuristic used", project["id"], type(e).__name__)
        return None


def _starts_with_identity(proposed: str, code: str) -> bool:
    """The proposal starts with the code name (or with an obvious spelling fix of it)."""
    if normalise_name(proposed).startswith(normalise_name(code)):
        return True
    first = (_words(proposed) or [""])[0].casefold()
    return len(code) >= 4 and _damerau(first, code.casefold(), 1) <= 1


def _apply_identity(project: dict, profile: ProjectProfile, proposed: str) -> tuple[str | None, str | None]:
    """Enforce brand / code name preservation. Returns (name, problem)."""
    if not project["name_known"]:
        return proposed, None
    current, _ = _spelling(project["current_name"], profile)  # identity is the corrected spelling
    code = code_name(current)
    if code and not _starts_with_identity(proposed, code):
        rest = re.sub(rf"(?<!\w){re.escape(code)}(?!\w)", "", proposed, flags=re.I)
        rest = re.sub(r"\(\s*\)|\[\s*\]", "", rest)
        rest = re.sub(r"\s+", " ", rest).strip(" –-:,")
        proposed = f"{code}{SEP}{rest}" if rest else code
    missing = [t for t in identity_tokens(current) if t.casefold() not in proposed.casefold()]
    if missing:
        return None, f"proposal dropped brand/code name {', '.join(missing)}"
    return proposed, None


async def _propose_one(project: dict, profile: ProjectProfile | None, llm: LLMClient | None,
                       ctx: _Ctx) -> NameProposal:
    if profile is None:
        return _keep(project, "no profile yet: build project profiles first")
    if profile.is_empty:
        return _keep(project, "project is empty: no evidence to name it")
    if profile.is_ambiguous:
        return _keep(project, "profile is ambiguous (too few or unrelated conversations): not renamed on guesswork")

    proposed, rationale, evidence = _heuristic(project, profile)
    raw_conf = round(0.6 * profile.profile_confidence, 3)
    if llm is not None:
        out = await _llm(llm, project, profile, ctx)
        cited = [c for c in (out.evidence_conversation_ids if out else [])
                 if c in profile.representative_conversation_ids]
        if out is not None and cited:
            evidence = [f"conversation: {c}" for c in cited] + evidence
            raw_conf = round(min(out.confidence, profile.profile_confidence), 3)
            name = _sanitise(out.proposed_name)
            if out.keep_current or not name:
                if project["name_known"]:
                    proposed, rationale = None, clip_words(out.rationale, 400) or "current name fits the evidence"
            elif len(name) > MAX_NAME_CHARS + 20:
                log.warning("LLM name for %s too long; ignored", project["id"])
            else:
                proposed = clip_words(name, MAX_NAME_CHARS)
                rationale = clip_words(out.rationale, 400) or "model proposal"
        elif out is not None:
            log.warning("LLM naming of %s cited no representative conversation; ignored", project["id"])

    blocked: list[str] = []
    if proposed:
        fixed, problem = _apply_identity(project, profile, proposed)
        if problem:
            return _keep(project, problem, raw_conf)
        proposed = fixed
    if not proposed or (project["name_known"] and normalise_name(proposed) == normalise_name(project["current_name"])):
        p = _keep(project, rationale, raw_conf, blocked=False)
        p.evidence = evidence
        return p

    if not project["name_known"]:
        blocked.append("current name unknown: suggested name only, never applied automatically")
    sharing = project["sharing_status"]
    if sharing == "shared":
        blocked.append("project is shared: never renamed without explicit approval")
    elif sharing != "private":
        blocked.append("sharing status unknown: not renamed automatically")
    if (other := ctx.collision(project["id"], proposed)) is not None:
        blocked.append(f"name collides with project '{other}'")
    calibrated: float | None = None  # no rename calibration exists yet
    if calibrated is None:
        blocked.append("rename confidence is not calibrated: review required")
    if not ctx.settings.organizer.project_management.auto_rename:
        blocked.append("auto_rename is disabled")
    threshold = ctx.settings.organizer.project_management.rename_threshold
    status = "auto_eligible" if (not blocked and calibrated is not None and calibrated >= threshold) else "review"
    ctx.proposed[project["id"]] = proposed
    return NameProposal(project_id=project["id"], current_name=project["current_name"], proposed_name=proposed,
                        confidence=raw_conf, calibrated_confidence=calibrated, evidence=evidence,
                        rationale=rationale, status=status, blocked_reasons=blocked)


def _row_to_proposal(r: dict) -> NameProposal:
    return NameProposal(project_id=r["project_id"], current_name=r["current_name"], proposed_name=r["proposed_name"],
                        confidence=r["confidence"] or 0.0, calibrated_confidence=r["calibrated_confidence"],
                        evidence=loads(r["evidence"], []) or [], rationale=r["rationale"] or "",
                        status=r["status"], blocked_reasons=loads(r["blocked_reasons"], []) or [])


def _persist(db: Database, p: NameProposal, profile_version: int | None) -> NameProposal:
    """Store as the latest proposal unless it equals the latest one or the user already decided on it."""
    latest = db.one("SELECT * FROM name_proposals WHERE project_id = ? AND is_latest = 1 "
                    "ORDER BY created_at DESC LIMIT 1", (p.project_id,))
    if latest is not None:
        same_name = (latest["proposed_name"] or None) == (p.proposed_name or None)
        if same_name and latest["status"] in _USER_DECIDED:
            return _row_to_proposal(dict(latest))
        if (same_name and latest["status"] == p.status and latest["current_name"] == p.current_name
                and loads(latest["blocked_reasons"], []) == p.blocked_reasons
                and latest["profile_version"] == profile_version):
            with db.tx() as conn:
                conn.execute("UPDATE projects SET suggested_name = ? WHERE id = ?",
                             (p.proposed_name if p.status in ("review", "auto_eligible") else None, p.project_id))
            return p
    with db.tx() as conn:
        conn.execute("UPDATE name_proposals SET is_latest = 0 WHERE project_id = ?", (p.project_id,))
        conn.execute(
            "INSERT INTO name_proposals (id, project_id, current_name, proposed_name, confidence, "
            "calibrated_confidence, evidence, rationale, status, blocked_reasons, profile_version, created_at, "
            "is_latest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (new_id("np"), p.project_id, p.current_name, p.proposed_name, p.confidence, p.calibrated_confidence,
             dumps(p.evidence), p.rationale, p.status, dumps(p.blocked_reasons), profile_version, utcnow()))
        conn.execute("UPDATE projects SET suggested_name = ? WHERE id = ?",
                     (p.proposed_name if p.status in ("review", "auto_eligible") else None, p.project_id))
    return p


async def propose_names(db: Database, llm: LLMClient | None, settings: Settings) -> list[NameProposal]:
    """Evaluate every active project's name and store the latest proposal per project."""
    ctx = _Ctx(db, settings)
    out: list[NameProposal] = []
    for project in ctx.projects:
        raw = loads(project["semantic_profile"], None)
        profile = ProjectProfile.model_validate(raw) if raw else None
        proposal = await _propose_one(project, profile, llm, ctx)
        out.append(_persist(db, proposal, project["profile_version"] if profile else None))
    db.audit("system", "names_proposed", "project", None, {
        "projects": len(out), "review": sum(p.status == "review" for p in out),
        "keep": sum(p.status == "keep" for p in out), "method": "llm" if llm else "heuristic"})
    return out
