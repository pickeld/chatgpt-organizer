"""Redaction: credentials are masked on the full text before anything clips, splits or traces it (#1), and the
patterns cover the common secret formats (#2)."""

from __future__ import annotations

import base64
import json
import random

import httpx
import pytest
from organizer.classification import _data
from organizer.classification._prompting import transcript
from organizer.indexing import chunker
from organizer.indexing.normalize import (
    Msg,
    clean_text,
    clip_words,
    render_text,
    safe_clip,
)
from organizer.llm import openai_compat, tracing
from organizer.llm.openai_compat import OpenAICompatLLM
from organizer.llm.prompts import clip
from organizer.llm.redaction import redact, redact_secrets
from organizer.llm.tracing import Tracer
from organizer.storage.repo import insert_simple_conversation
from pydantic import BaseModel


def _pem(n_bytes: int = 1190, seed: int = 7) -> tuple[str, list[str]]:
    """A PEM-shaped private key (random body, 64-char lines, like `openssl genrsa 2048`) and its body lines."""
    body = base64.b64encode(random.Random(seed).randbytes(n_bytes)).decode()
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END RSA PRIVATE KEY-----", lines


def _leaks(text: str, lines: list[str]) -> list[str]:
    """Key body pieces (24-char windows of every line) that survived in `text`."""
    flat = " ".join(text.split())
    return [ln[i:i + 24] for ln in lines for i in range(0, len(ln) - 24, 12) if ln[i:i + 24] in flat]


PEM, PEM_LINES = _pem()
BIG_PEM, BIG_LINES = _pem(2400, seed=11)  # ~RSA-4096 size: longer than one chunk


# ---------------------------------------------------------------- #1: redact before clipping


def test_private_key_without_end_marker_is_masked():
    cut = PEM[:900]
    assert "-----END" not in cut
    out = redact("why does ssh reject this key? " + cut)
    assert "[PRIVATE_KEY]" in out and _leaks(out, PEM_LINES) == []
    assert out.startswith("why does ssh reject this key?")


def test_private_key_tail_without_begin_marker_is_masked():
    tail = PEM[700:]
    assert "-----BEGIN" not in tail
    out = redact("here: " + tail + "\n\nthanks!")
    assert "[PRIVATE_KEY]" in out and _leaks(out, PEM_LINES) == [] and out.endswith("thanks!")


def test_private_key_mask_stops_at_blank_line_or_other_text():
    out = redact_secrets("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n\nNext paragraph stays.")
    assert out.startswith("[PRIVATE_KEY]") and out.endswith("Next paragraph stays.")


def test_classifier_transcript_masks_a_key_cut_by_the_per_message_limit():
    """The reviewer's repro: a 2048-bit PEM in a user message is longer than the 1500-char user budget."""
    msg = "why does ssh reject this key? " + PEM
    assert len(msg) > 1500
    out = transcript([_data.MessageView("m1", "user", msg, 0)])
    assert "[PRIVATE_KEY]" in out
    assert _leaks(out, PEM_LINES) == []


def test_classification_message_loader_masks_at_the_source(db):
    insert_simple_conversation(db, "c-key", "SSH", None, [("user", "my key:\n" + BIG_PEM + "\nwhy?")])
    msgs = _data.active_messages(db, "c-key")
    assert _leaks(msgs[0].text, BIG_LINES) == [] and "[PRIVATE_KEY]" in msgs[0].text
    conv = _data.load_conversation(db, "c-key")
    # embedding_text clips the user text to a budget; nothing of the key may survive in what gets embedded
    assert _leaks(_data.embedding_text(conv, msgs, max_chars=900), BIG_LINES) == []


@pytest.mark.parametrize("fn", [
    lambda t: clip(t, 1000),
    lambda t: safe_clip(t, 1000),
    lambda t: clip_words(t, 300),
    lambda t: render_text("t", [Msg("m", "user", t, 0, 1.0)], max_chars=800),
])
def test_clip_helpers_mask_before_cutting(fn):
    text = "intro " * 20 + BIG_PEM + " outro" * 20
    out = fn(text)
    assert _leaks(out, BIG_LINES) == []


def test_clean_text_masks_credentials_at_the_source():
    out = clean_text("config:\nDB_PASSWORD=hunter2hunter2\n" + PEM)
    assert "hunter2" not in out and _leaks(out, PEM_LINES) == []


def test_chunker_split_long_never_splits_a_key():
    """A message longer than a chunk is split; each piece is redacted separately by the embedder later, so the
    key must be masked on the whole message first."""
    text = "user: " + "context sentence. " * 100 + BIG_PEM + " more words." * 150
    assert len(text) > chunker.TARGET_CHARS * 1.25
    pieces = chunker._split_long(text, chunker.TARGET_CHARS)
    assert len(pieces) > 1
    assert all(_leaks(redact(p), BIG_LINES) == [] for p in pieces)


def test_stored_chunks_hold_no_key_material(db):
    insert_simple_conversation(db, "c-key2", "SSH", None, [("user", "context. " * 200 + BIG_PEM)])
    chunks = chunker.compute_chunks(db, "c-key2")
    assert chunks and all(_leaks(c.text, BIG_LINES) == [] for c in chunks)


class _Out(BaseModel):
    ok: bool


def test_trace_preview_is_redacted_before_it_is_clipped(monkeypatch):
    """With outbound redaction off (ollama), the tracer still redacts; it must see the whole prompt, not a
    2000-char cut that drops the END marker."""
    sent: list[dict] = []
    monkeypatch.setattr(tracing.threading, "Thread",
                        lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    tracer = Tracer("http://langfuse.invalid", "pk", "sk")
    monkeypatch.setattr(tracer, "_post", lambda body: sent.append(body))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(openai_compat.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    llm = OpenAICompatLLM("http://ollama.invalid/v1", None, "m", redact_outbound=False, tracer=tracer)
    prompt = "x " * 700 + PEM  # BEGIN before char 2000, END after it
    assert prompt.index("-----BEGIN") < 2000 < prompt.index("-----END")

    import asyncio

    asyncio.run(llm.complete_json([{"role": "user", "content": prompt}], _Out, purpose="t"))
    attrs = {a["key"]: a["value"] for a in sent[0]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]}
    preview = attrs["langfuse.observation.input"]["stringValue"]
    assert "[PRIVATE_KEY]" in preview and _leaks(preview, PEM_LINES) == []
    assert len(preview) <= tracing.PREVIEW_CHARS


# ---------------------------------------------------------------- #2: secret formats


@pytest.mark.parametrize(("text", "secret"), [
    ("DB_PASSWORD=hunter2hunter2", "hunter2hunter2"),
    ("export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("AWS_ACCESS_KEY_ID: AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ("OPENAI_API_KEY=abcdef1234567890abcd", "abcdef1234567890abcd"),
    ("GITHUB_TOKEN=ghx0123456789abcdef", "ghx0123456789abcdef"),
    ("api_key: 9f8e7d6c5b4a39281706", "9f8e7d6c5b4a39281706"),
    ("api-key = 9f8e7d6c5b4a39281706", "9f8e7d6c5b4a39281706"),
    ("client_secret=abc123def456ghi", "abc123def456ghi"),
    ("clientSecret: abc123def456ghi", "abc123def456ghi"),
    ('{"password": "correct horse battery"}', "correct horse battery"),
    ("password=hunter2", "hunter2"),
    ("Authorization: Basic YWRtaW46cGFzc3dvcmQ=", "YWRtaW46cGFzc3dvcmQ="),
    ("Authorization: Bearer abcdefghijklmnop0123456789", "abcdefghijklmnop0123456789"),
    ("postgres://admin:S3cr3tPass@db.example.com:5432/app", "S3cr3tPass"),
    ("https://deploy:tok3n-value@git.example.com/repo.git", "tok3n-value"),
    ("glpat-abcdefghijklmnopqrst", "abcdefghijklmnopqrst"),
    ("הסיסמה: 12345678", "12345678"),
    ("סיסמא=qwerty123", "qwerty123"),
])
def test_secret_formats_are_masked(text, secret):
    out = redact(text)
    assert secret not in out, out
    assert redact_secrets(text) == out or secret not in redact_secrets(text)


def test_url_userinfo_masks_the_user_name_too():
    out = redact("postgres://admin:S3cr3tPass@db.example.com:5432/app")
    assert out == "postgres://[CREDENTIALS]@db.example.com:5432/app"


@pytest.mark.parametrize("text", [
    "מה ההבדל בין משכנתא צמודה למשכנתא לא צמודה? אני רוצה לקנות דירה בתל אביב",
    "הדפסתי חלק ב־PLA והפיה נסתמה, מה עושים?",
    "max_tokens: 100, tokenizer=bpe and temperature: 0.2",
    "I have a basic understanding of basic question types",
    "Secret Santa: buy gifts for the team",
    "Use https://example.com/docs?page=2 for details",
    "the password reset flow sends an email",
])
def test_ordinary_text_is_untouched(text):
    assert redact_secrets(text) == text
    assert redact(text) == text


def test_redaction_is_linear_on_pathological_input():
    import time

    start = time.perf_counter()
    redact("-----BEGIN RSA PRIVATE KEY-----" + "abcd " * 40000)
    redact("abc " * 40000 + "-----END RSA PRIVATE KEY-----")
    redact("a_" * 40000 + "=x")
    redact("A" * 200000)
    assert time.perf_counter() - start < 5


def test_secret_placeholders_do_not_break_json_or_prompts():
    out = redact_secrets(json.dumps({"note": "DB_PASSWORD=x1"}))
    assert "x1" not in out
