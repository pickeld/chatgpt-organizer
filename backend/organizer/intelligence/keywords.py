"""Deterministic Hebrew + English keyword and entity extraction (offline heuristics).

Used by the conversation analyzer (topics / entities when no LLM is configured) and by the project profiler
(aggregated, TF-IDF-distinct topics). Hebrew tokens are prefix-normalised with
`llm.embeddings.normalise_token`, so 'והמשכנתא' and 'משכנתא' count as one term.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..llm.embeddings import normalise_token

_TOKEN = re.compile(r"[A-Za-z0-9\u05d0-\u05ea]+(?:['\u2019][A-Za-z]+)?")
_HEBREW = re.compile(r"^[\u05d0-\u05ea]+$")
_HEBREW_ANY = re.compile(r"[\u05d0-\u05ea]")
_ACRONYM_PLURAL = re.compile(r"^[A-Z][A-Z0-9]+s$")

STOPWORDS_EN = frozenset("""
a about above after again against all also am an and any are aren't as at be because been before being below
between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down during each else
etc ever every few for from further get gets getting give go goes going got had hadn't has hasn't have haven't
having he he'd he'll he's her here here's hers herself him himself his how how's however i i'd i'll i'm i've if
in into is isn't it it's its itself just let let's like make makes many may me might more most much must
mustn't my myself need needs no nor not now of off often on once one only or other ought our ours ourselves out
over own please put really same shan't she she'd she'll she's should shouldn't so some such sure than thank
thanks that that's the their theirs them themselves then there there's these they they'd they'll they're
they've thing things this those through to too under until up upon us use used uses using very via want wants
was wasn't way we we'd we'll we're we've well were weren't what what's when when's where where's whether which
while who who's whom why why's will with within without won't would wouldn't yes yet you you'd you'll you're
you've your yours yourself yourselves
able actually already always another anything around ask asked back best better bit come could done else
enough example find first good great help helps hi hello hey here instead keep know last later look lot maybe
mean new next okay ok part right said say says see seem show something start still take tell try trying two
understand work works yeah
across add adding based build building change check checking clear compare create creating describe
detailed details explain fix following give including include issue issues list lists provide question
questions remove run running set setting show step steps update write writing long take takes taking took
""".split())

STOPWORDS_HE = frozenset("""
את של על עם זה זו זאת אני אתה את הוא היא אנחנו אתם אתן הם הן לי לך לו לה לנו לכם להם מה איך למה מתי איפה
כי אם או גם רק כל יש אין היה היתה היו להיות יהיה עוד כמו אבל לא כן אז שלי שלך שלו שלה שלנו שלכם שלהם אחד אחת
מאוד יותר פחות בין אחרי לפני תוך כדי אל מן עד הזה הזאת האלה האם אפשר צריך צריכה רוצה רוצים תעזור עזרה בבקשה
תודה שלום היי בוא בואו כאן שם פה הנה ככה כך כן לכן אולי עכשיו היום מישהו משהו כלום הרבה קצת טוב ממש בטח
אותו אותה אותם אותי אותך עליו עליה עלי אצל בגלל למשל כלומר וגם שזה שהוא שהיא אשר ידי לגבי איזה איזו אילו
""".split())

_STOP_NORMALISED = frozenset(normalise_token(w) for w in STOPWORDS_HE) | STOPWORDS_HE

# All-caps words that are role labels or shouting, not entities.
_NOT_ENTITIES = frozenset({"SYSTEM", "USER", "ASSISTANT", "OK", "I", "A", "FAQ", "TODO", "NOTE", "IMPORTANT",
                           "ASAP", "PS", "TL", "DR", "TLDR"})

_UNIT = (r"%|₪|\$|€|£|kg|g|mg|mm|cm|km|m|°C|°F|°|GB|MB|TB|KB|ms|sec|min|h|hrs?|years?|months?|days?|"
         r"USD|EUR|ILS|NIS|שקלים|שקל|ש\"ח|אחוז|שנים|חודשים|ימים|מ\"ר|sqm|m2|W|kW|kWh|V|mAh")
_NUMBER_UNIT = re.compile(rf"(?:[$€£₪]\s?\d[\d,]*(?:\.\d+)?)|(?:\d[\d,]*(?:\.\d+)?\s?(?:{_UNIT})(?![A-Za-z]))")
_MULTIWORD = re.compile(r"\b[A-Z][A-Za-z0-9]+(?:[ -](?:[A-Z][A-Za-z0-9]*|\d+[A-Za-z]*))+\b")
_CAMEL = re.compile(r"\b[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*\b|\b[A-Z]{2,}[a-z]+[A-Za-z0-9]*\b")
_ACRONYM = re.compile(r"\b[A-Z][A-Z0-9]{1,9}s?\b")
_ALNUM = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9-]{1,40}\b")
_FILENAME = re.compile(r"\b[\w-]+\.(?:json|ya?ml|toml|py|ts|js|md|csv|xlsx?|docx?|pdf|sql|sh|ini|cfg)\b")
_CAPITALISED = re.compile(r"\b[A-Z][a-z]{2,}\b")
_SENTENCE_START = re.compile(r"(?:^|[.!?:;\n]\s*|[\"“(]\s*)$")


def is_stopword(token: str) -> bool:
    t = token.lower()
    return t in STOPWORDS_EN or t in STOPWORDS_HE or t in _STOP_NORMALISED or normalise_token(t) in _STOP_NORMALISED


def _id_like(tok: str) -> bool:
    """Hashes, ids and other machine strings (long, or mostly digits)."""
    digits = sum(ch.isdigit() for ch in tok)
    return len(tok) > 30 or (len(tok) > 8 and digits / len(tok) > 0.4)


def _code_name(tok: str) -> bool:
    """Short alphanumeric product / model codes such as P1S, 3D, GPT-4, RTX4090."""
    has_digit = any(ch.isdigit() for ch in tok)
    has_alpha = any(ch.isalpha() for ch in tok)
    return has_digit and has_alpha and len(tok) <= 16 and not _id_like(tok) and not tok.startswith("-")


def _keep(raw: str, norm: str) -> bool:
    if norm.isdigit() or is_stopword(raw) or _id_like(norm):
        return False
    if _HEBREW.match(norm):
        return len(norm) >= 2
    has_digit = any(ch.isdigit() for ch in norm)
    if has_digit:
        return len(norm) >= 2  # "3d", "p1s", "gpt4"
    if raw.isupper() and len(raw) >= 2:
        return True  # acronyms: RSU, PLA, AI
    return len(norm) >= 3


def _display(raw: str) -> str:
    """Surface form shown to users: keep acronyms / CamelCase / alphanumerics, lowercase the rest."""
    if (raw.isupper() and len(raw) > 1) or any(c.isdigit() for c in raw) or re.search(r"[a-z][A-Z]", raw):
        return raw
    return raw.lower()


@dataclass
class TermBag:
    """Weighted term counts of one document plus the surface forms seen for each normalised term."""

    counts: Counter[str] = field(default_factory=Counter)
    surfaces: dict[str, Counter[str]] = field(default_factory=dict)

    def add(self, text: str, weight: float = 1.0) -> None:
        for m in _TOKEN.finditer(text or ""):
            raw = m.group(0)
            norm = normalise_token(raw)
            if not _keep(raw, norm):
                continue
            norm = singular(norm[:-1] if _ACRONYM_PLURAL.match(raw) else norm)
            self.counts[norm] += weight
            self.surfaces.setdefault(norm, Counter())[_display(raw)] += 1

    def merge(self, other: TermBag, weight: float = 1.0) -> None:
        for t, c in other.counts.items():
            self.counts[t] += c * weight
        for t, s in other.surfaces.items():
            self.surfaces.setdefault(t, Counter()).update(s)

    def surface(self, term: str) -> str:
        s = self.surfaces.get(term)
        return s.most_common(1)[0][0] if s else term

    @property
    def terms(self) -> set[str]:
        return set(self.counts)


def term_bag(parts: Iterable[tuple[str, float]]) -> TermBag:
    bag = TermBag()
    for text, weight in parts:
        bag.add(text, weight)
    return bag


def singular(tok: str) -> str:
    """Crude English singular for comparison keys ('taxes' -> 'tax', 'RSUs' -> 'rsu'); Hebrew unchanged."""
    if not tok.isascii() or len(tok) <= 3 or not tok.isalpha():
        return tok
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith(("xes", "ses", "ches", "shes", "zes")):
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def topic_key(topic: str) -> str:
    """Normalised comparison key for a topic or entity (case, Hebrew prefixes, plurals, punctuation)."""
    raw = [t[:-1] if _ACRONYM_PLURAL.match(t) else t for t in _TOKEN.findall(topic or "")]
    toks = [singular(normalise_token(t)) for t in raw]
    toks = [t for t in toks if not is_stopword(t)] or toks
    return " ".join(toks)


class KeywordModel:
    """TF-IDF over a corpus of term bags (sublinear tf, smoothed idf)."""

    def __init__(self, docs: Iterable[TermBag] = ()):
        self.n_docs = 0
        self.df: Counter[str] = Counter()
        for d in docs:
            self.add(d)

    def add(self, doc: TermBag) -> None:
        self.n_docs += 1
        self.df.update(doc.terms)

    def idf(self, term: str) -> float:
        return math.log((1 + self.n_docs) / (1 + self.df.get(term, 0))) + 1.0

    def scores(self, doc: TermBag) -> dict[str, float]:
        return {t: (1.0 + math.log(c)) * self.idf(t) for t, c in doc.counts.items() if c > 0}

    def top_terms(self, doc: TermBag, k: int = 5) -> list[str]:
        """Top-k display forms by TF-IDF (ties broken alphabetically for determinism)."""
        ranked = sorted(self.scores(doc).items(), key=lambda kv: (-kv[1], kv[0]))
        return [doc.surface(t) for t, _ in ranked[:k]]


def extract_entities(parts: Iterable[tuple[str, float]], k: int = 10) -> list[str]:
    """Named things in (text, weight) parts: products, code names, acronyms, files, numbers with units.

    Heuristic: capitalised multi-word names, CamelCase and alphanumeric code names, acronyms, file names,
    capitalised words that do not start a sentence, and numbers with units or currency.
    """
    score: Counter[str] = Counter()
    forms: dict[str, str] = {}
    multi: set[str] = set()

    def add(ent: str, w: float, *, is_multi: bool = False) -> None:
        ent = ent.strip(" -.,:;")
        if len(ent) < 2 or ent.upper() in _NOT_ENTITIES:
            return
        key = topic_key(ent) or ent.casefold()
        score[key] += w
        forms.setdefault(key, ent)
        if is_multi:
            multi.add(key)

    for text, w in parts:
        if not text:
            continue
        for m in _NUMBER_UNIT.finditer(text):
            add(re.sub(r"\s+", "", m.group(0)) if not _HEBREW_ANY.search(m.group(0)) else m.group(0), w)
        for m in _FILENAME.finditer(text):
            add(m.group(0), w)
        for m in _MULTIWORD.finditer(text):
            words = m.group(0).split()
            # Drop a sentence-initial common word ("How Bambu P1S" -> "Bambu P1S").
            if _SENTENCE_START.search(text[: m.start()]) and is_stopword(words[0]):
                words = words[1:]
            if len(words) >= 2 and not all(is_stopword(x) for x in words):
                add(" ".join(words), w, is_multi=True)
        for rx in (_CAMEL, _ACRONYM, _ALNUM):
            for m in rx.finditer(text):
                tok = m.group(0)
                if rx is _ALNUM and not _code_name(tok):
                    continue
                if not is_stopword(tok) and not _id_like(tok):
                    add(tok, w)
        for m in _CAPITALISED.finditer(text):
            if _SENTENCE_START.search(text[: m.start()]) or is_stopword(m.group(0)):
                continue
            add(m.group(0), w)

    # A single word inside a chosen multi-word name is redundant unless it is more frequent on its own.
    for key in list(score):
        if key in multi:
            continue
        for mk in multi:
            if key != mk and re.search(rf"(?<!\w){re.escape(key)}(?!\w)", mk) and score[mk] >= score[key] * 0.5:
                del score[key]
                break
    ranked = sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))
    return [forms[key] for key, _ in ranked[:k]]


_DECISION = re.compile(
    r"\b(?:decided|decide to|we will go|we'll go with|let's go with|i'll go with|going with|chose|i choose|"
    r"we chose|final decision|settled on)\b|החלטתי|החלטנו|נלך על|נלך עם|בחרתי|בחרנו|סגרנו",
    re.I,
)


def extract_decisions(sentences: Iterable[str], k: int = 5, max_chars: int = 200) -> list[str]:
    out: list[str] = []
    for s in sentences:
        if _DECISION.search(s):
            s = re.sub(r"\s+", " ", s).strip()
            out.append(s if len(s) <= max_chars else s[: max_chars - 1] + "…")
        if len(out) >= k:
            break
    return out
