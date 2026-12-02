"""Redaction before any text leaves the machine (spec §19) and before tracing.

Masks emails, phone numbers (IL + international), Israeli ID numbers (check digit), payment cards (Luhn),
IBANs, API keys / bearer tokens, private keys, passwords in `password: ...` form and IPv4 addresses.
Redaction is lossy on purpose; placeholders keep the text readable for classification.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("API_KEY", re.compile(r"\b(?:sk|pk|rk|gh[pousr]|xox[abpr]|AKIA|AIza)[-_A-Za-z0-9]{12,}\b")),
    ("BEARER", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("SECRET", re.compile(r"(?i)\b(password|passwd|pwd|סיסמה|סיסמא|token|secret)\s*[:=]\s*\S+")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,3})?\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+972[- ]?|0)(?:5\d|[2-489]|7\d)[- ]?\d{3}[- ]?\d{4}(?!\d)")),
    ("PHONE", re.compile(r"(?<![\w+])\+\d{1,3}[ -]?\(?\d{1,4}\)?(?:[ -]?\d{2,4}){2,4}(?!\d)")),
    ("IPV4", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")),
]

_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_ILID = re.compile(r"(?<!\d)\d{9}(?!\d)")


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _il_id_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(digits):
        d = int(ch) * (1 if i % 2 == 0 else 2)
        total += d if d < 10 else d - 9
    return total % 10 == 0


def redact(text: str) -> str:
    if not text:
        return text
    out = text
    for name, pat in _PATTERNS:
        if name == "SECRET":
            out = pat.sub(lambda m: f"{m.group(1)}: [SECRET]", out)
        else:
            out = pat.sub(f"[{name}]", out)

    def card(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return "[CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)

    out = _CARD.sub(card, out)
    out = _ILID.sub(lambda m: "[IL_ID]" if _il_id_ok(m.group(0)) else m.group(0), out)
    return out
