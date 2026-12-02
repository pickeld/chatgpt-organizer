"""Redaction before any text leaves the machine (spec §19) and before tracing.

Two layers:

- `redact_secrets()` masks credentials: private keys (also a BEGIN block whose END was cut off, and the tail of
  a key whose BEGIN was cut off), vendor API keys, bearer / Basic authorization values, JWTs, `key=value`
  secrets (`password: …`, `DB_PASSWORD=…`, `AWS_SECRET_ACCESS_KEY=…`, `api_key: …`, `client_secret=…`) and the
  user:password part of URLs (`postgres://user:pass@host`). Credentials never help classification, so the
  message loaders apply it at the source, unconditionally, before any text is clipped, split or summarised.
  Clipping first would cut a secret into pieces the patterns no longer recognise.
- `redact()` adds personal data on top: emails, phone numbers (IL + international), Israeli ID numbers (check
  digit), payment cards (Luhn), IBANs and IPv4 addresses. The OpenAI-compatible client applies it to every
  outbound request when `privacy.redact_sensitive_data` is on; the tracer always applies it.

Redaction is lossy on purpose; placeholders keep the text readable for classification.
"""

from __future__ import annotations

import base64
import binascii
import re

_KEY_BEGIN = r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
_KEY_END = r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
# A complete key, or a BEGIN marker whose END was lost: then everything that can be key material (PEM headers,
# base64 lines) up to a blank line or the first other character.
_PRIVATE_KEY = re.compile(
    _KEY_BEGIN + r"(?:.*?" + _KEY_END + r"|(?:[ \t]*\n?[ \t]*(?:[A-Za-z-]+: [^\n]*|[A-Za-z0-9+/=]+))*)", re.S)
_ORPHAN_END = re.compile(_KEY_END)
_KEY_MATERIAL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/= \t\r\n")

# Words that name a credential when they are a key (`<word>=value`, `<word>: value`), alone or inside an
# identifier: DB_PASSWORD, GITHUB_TOKEN, AWS_SECRET_ACCESS_KEY, OPENAI_API_KEY, clientSecret, "api-key".
_CREDENTIAL_WORDS = (r"(?:pass(?:word|wd|phrase)|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key"
                r"|auth[_-]?key|credentials?)")
_KEYVAL = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"(?P<key>[A-Za-z0-9_-]*?" + _CREDENTIAL_WORDS + r"(?:[_-][A-Za-z0-9]+)*"
    r"|ה?סיסמ[הא])"
    r"(?P<sep>[\"']?\s*(?::=|=>|[:=])\s*)"
    r"(?P<val>\"[^\"\n]*\"|'[^'\n]*'|\S+)"
)
_BASIC = re.compile(r"(?i)\bbasic\s+(?P<b64>[A-Za-z0-9+/]{6,}={0,2})(?![A-Za-z0-9+/=])")
_URL_USERINFO = re.compile(r"(?i)\b(?P<scheme>[a-z][a-z0-9+.-]{1,20}://)[^\s/?#@:]+:[^\s/?#@]+@")

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("API_KEY", re.compile(r"\b(?:sk|pk|rk|gh[pousr]|xox[abpr]|AKIA|ASIA|AIza)[-_A-Za-z0-9]{12,}\b")),
    ("API_KEY", re.compile(r"\b(?:glpat-|github_pat_|hf_|npm_)[A-Za-z0-9_-]{16,}")),
    ("BEARER", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
]

_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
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


def _orphan_key_tails(text: str) -> str:
    """Mask an END marker together with the key material before it (a key whose BEGIN was clipped off).

    Done by scanning back from each END marker instead of with a regex: a backwards-unbounded pattern over
    base64 runs would backtrack quadratically on long blobs without an END marker.
    """
    if "-----END" not in text:
        return text
    out: list[str] = []
    pos = 0
    for m in _ORPHAN_END.finditer(text):
        start = m.start()
        while start > pos and text[start - 1] in _KEY_MATERIAL:
            start -= 1
        while start < m.start() and text[start].isspace():  # the whitespace before the material stays
            start += 1
        out.append(text[pos:start])
        out.append("[PRIVATE_KEY]")
        pos = m.end()
    out.append(text[pos:])
    return "".join(out)


def _basic(m: re.Match[str]) -> str:
    """`Basic <base64 of user:password>` only; 'basic understanding' and the like stay."""
    b64 = m.group("b64")
    try:
        raw = base64.b64decode(b64 + "=" * (-len(b64) % 4), validate=True)
        decoded = raw.decode("utf-8")
    except (binascii.Error, ValueError):
        return m.group(0)
    if ":" not in decoded or not decoded.isprintable():
        return m.group(0)
    return m.group(0)[: m.start("b64") - m.start()] + "[SECRET]"


def redact_secrets(text: str) -> str:
    """Mask credentials only (see the module docstring). Safe to run on the full text before any clipping."""
    if not text:
        return text
    out = _PRIVATE_KEY.sub("[PRIVATE_KEY]", text)
    out = _orphan_key_tails(out)
    out = _URL_USERINFO.sub(lambda m: f"{m.group('scheme')}[CREDENTIALS]@", out)
    for name, pat in _SECRET_PATTERNS:
        out = pat.sub(f"[{name}]", out)
    out = _BASIC.sub(_basic, out)
    out = _KEYVAL.sub(lambda m: f"{m.group('key')}: [SECRET]", out)
    return out


def redact(text: str) -> str:
    """Mask credentials and personal data."""
    if not text:
        return text
    out = redact_secrets(text)
    for name, pat in _PII_PATTERNS:
        out = pat.sub(f"[{name}]", out)

    def card(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return "[CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)

    out = _CARD.sub(card, out)
    out = _ILID.sub(lambda m: "[IL_ID]" if _il_id_ok(m.group(0)) else m.group(0), out)
    return out
