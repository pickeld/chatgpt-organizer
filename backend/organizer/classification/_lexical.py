"""BM25-style lexical and title matching for candidate retrieval (private).

Lexical terms are lowercase tokens indexed in two forms: the surface form and the form after
``llm.embeddings.normalise_token`` strips one Hebrew prefix cluster (ו/ה/ב/ל/מ/ש/כ...). Matching either form on
both sides makes 'והמשכנתא' match 'משכנתא' even though the normaliser alone would also strip the מ of the bare
word. Scores are normalised to 0..1 so they can be fused with the other features.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping

from ..llm.embeddings import normalise_token, tokens

_TOKEN = re.compile(r"[\w\u0590-\u05ff]+", re.UNICODE)


def term_forms(token: str) -> set[str]:
    """Surface form and prefix-normalised form of one token."""
    low = token.lower()
    return {low, normalise_token(low)}


def term_counts(texts: Iterable[str], *, weight: int = 1) -> Counter[str]:
    c: Counter[str] = Counter()
    for t in texts:
        for raw in _TOKEN.findall(t or ""):
            for tok in term_forms(raw):
                if len(tok) >= 2 and not tok.isdigit():
                    c[tok] += weight
    return c


class LexicalIndex:
    """One weighted bag of terms per project; BM25 term saturation, IDF across projects.

    ``score`` returns the IDF-weighted share of the query's vocabulary that this project covers, each term
    saturated BM25-style. Terms every project shares get almost no weight; terms no project knows get the maximum
    weight (they are distinctive and covered by nobody), so a conversation about something new scores low
    everywhere instead of matching on a few common words.
    """

    def __init__(self, docs: Mapping[str, Counter[str]], *, k1: float = 1.2, b: float = 0.75):
        self.docs = dict(docs)
        self.k1, self.b = k1, b
        n = max(1, len(self.docs))
        df: Counter[str] = Counter()
        for c in self.docs.values():
            df.update(t for t, v in c.items() if v > 0)
        self.idf = {t: math.log(1.0 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}
        self.unseen_idf = math.log(1.0 + (n + 0.5) / 0.5)
        self.lengths = {p: sum(c.values()) for p, c in self.docs.items()}
        self.avg_len = (sum(self.lengths.values()) / len(self.lengths)) if self.lengths else 1.0

    def score(self, query: Counter[str], doc_id: str, *, minus: Counter[str] | None = None) -> float:
        """0..1. ``minus`` removes one member's own terms from the document (leave-one-out)."""
        doc = self.docs.get(doc_id)
        if doc is None or not query:
            return 0.0
        length = self.lengths.get(doc_id, 0)
        if minus:
            length -= sum(min(v, doc.get(t, 0)) for t, v in minus.items())
        norm = 1.0 - self.b + self.b * (max(length, 0) / (self.avg_len or 1.0))
        num = den = 0.0
        for term in query:
            idf = self.idf.get(term, self.unseen_idf)
            den += idf
            tf = doc.get(term, 0) - (minus.get(term, 0) if minus else 0)
            if tf > 0:
                num += idf * (tf * (self.k1 + 1) / (tf + self.k1 * norm)) / (self.k1 + 1)
        return num / den if den > 0 else 0.0


def trigram_set(text: str) -> set[str]:
    out: set[str] = set()
    for tok in tokens(text):
        padded = f" {tok} "
        out.update(padded[i : i + 3] for i in range(len(padded) - 2))
    return out


def dice(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return 2.0 * len(a & b) / (len(a) + len(b))


def entity_overlap(conv_entities: Iterable[str], project_entities: Iterable[str]) -> float | None:
    """Share of the conversation's entities the project also names. None when either side has none."""
    ce = {" ".join(tokens(e)) for e in conv_entities if e and e.strip()}
    pe = {" ".join(tokens(e)) for e in project_entities if e and e.strip()}
    ce.discard("")
    pe.discard("")
    if not ce or not pe:
        return None
    return len(ce & pe) / len(ce)
