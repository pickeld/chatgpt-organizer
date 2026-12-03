"""Read-only ChatGPT reader: credentials, typed errors, pagination, budget and the P0 probe (mock server only)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from email.utils import format_datetime

import httpx
import pytest
from chatgpt_fakes import (
    CANARIES,
    COOKIE_NAME,
    COOKIE_PARTS,
    COOKIE_VALUE,
    EMAIL,
    EXCHANGED,
    TOKEN,
    WALL,
    FakeChatGPT,
    FakeClock,
    env_with,
)
from organizer import services
from organizer.config import LiveSyncCfg
from organizer.discovery.chatgpt_sync import last_probe, load_state, run_probe
from organizer.integrations.chatgpt_auth import (
    CredentialError,
    credential_problem,
    load_credentials,
    parse_session_cookie,
)
from organizer.integrations.chatgpt_reader import (
    ChatGPTReader,
    LiveSyncError,
    NotFoundError,
    is_cloudflare_challenge,
    parse_retry_after,
)


def reader(fake: FakeChatGPT, *, env=None, mode="bearer_only", clock=None, **cfg) -> ChatGPTReader:
    clock = clock or FakeClock()
    return ChatGPTReader(load_credentials(env if env is not None else env_with()), mode, LiveSyncCfg(**cfg),
                         transport=fake.transport(), clock=clock, sleep=clock.sleep, wall=lambda: WALL)


def no_canary(text: str) -> bool:
    return not any(c in text for c in CANARIES)


# --------------------------------------------------------------------------- credentials


def test_env_wins_over_file_and_file_is_reread_each_run(tmp_path):
    f = tmp_path / "token"
    f.write_text("file-token-aaaaaaaaaaaaaaaa\n")
    env = {"ORGANIZER_CHATGPT_ACCESS_TOKEN_FILE": str(f)}
    assert load_credentials(env).access_token.reveal() == "file-token-aaaaaaaaaaaaaaaa"
    f.write_text("file-token-bbbbbbbbbbbbbbbb")  # rotated in place: the next run reads the new value
    assert load_credentials(env).access_token.reveal() == "file-token-bbbbbbbbbbbbbbbb"
    env["ORGANIZER_CHATGPT_ACCESS_TOKEN"] = "env-token-cccccccccccccccc"
    assert load_credentials(env).access_token.reveal() == "env-token-cccccccccccccccc"
    env["ORGANIZER_CHATGPT_ACCESS_TOKEN"] = "   "  # blank env falls back to the file
    assert load_credentials(env).access_token.reveal() == "file-token-bbbbbbbbbbbbbbbb"


def test_credential_states_never_reveal_values_or_paths(tmp_path):
    missing = load_credentials({"ORGANIZER_CHATGPT_ACCESS_TOKEN_FILE": str(tmp_path / "nope")})
    assert missing.token_state == "absent" and missing.modes() == []
    unreadable = load_credentials({"ORGANIZER_CHATGPT_ACCESS_TOKEN_FILE": str(tmp_path)})  # a directory
    assert unreadable.token_state == "unreadable"
    (tmp_path / "blank").write_text("\n")
    assert load_credentials({"ORGANIZER_CHATGPT_ACCESS_TOKEN_FILE": str(tmp_path / "blank")}).token_state == "invalid"
    dev_key = load_credentials({"ORGANIZER_CHATGPT_ACCESS_TOKEN": "sk-proj-" + "x" * 40})
    assert dev_key.token_state == "invalid" and dev_key.access_token is None  # an OpenAI developer key is refused
    bearer = load_credentials({"ORGANIZER_CHATGPT_ACCESS_TOKEN": f"Bearer {TOKEN}"})
    assert bearer.access_token.reveal() == TOKEN
    problem = credential_problem(unreadable, "bearer_only")
    assert isinstance(problem, CredentialError) and problem.code == "invalid"
    assert str(tmp_path) not in str(problem) and "ORGANIZER_CHATGPT_ACCESS_TOKEN" in str(problem)
    good = load_credentials(env_with(cookie=COOKIE_VALUE))
    assert no_canary(repr(good)) and no_canary(repr(good.access_token)) and no_canary(repr(good.session_cookie))
    assert good.modes() == ["bearer_only", "session_context"]
    assert load_credentials(env_with()).modes() == ["bearer_only"]
    assert credential_problem(load_credentials(env_with()), "session_context").code == "not_configured"


@pytest.mark.parametrize(("raw", "ok"), [
    (COOKIE_VALUE, True),
    (f"{COOKIE_NAME}={COOKIE_VALUE}", True),
    (f"{COOKIE_NAME}.0={COOKIE_PARTS[0]}; {COOKIE_NAME}.1={COOKIE_PARTS[1]}", True),
    (f"{COOKIE_NAME}.1={COOKIE_PARTS[1]}; {COOKIE_NAME}.0={COOKIE_PARTS[0]}", True),
    (f"{COOKIE_NAME}.0={COOKIE_PARTS[0]}", False),                                   # incomplete pair
    (f"{COOKIE_NAME}={COOKIE_VALUE}; {COOKIE_NAME}.0={COOKIE_PARTS[0]}", False),     # mixed
    (f"{COOKIE_NAME}={COOKIE_VALUE}; {COOKIE_NAME}={COOKIE_VALUE}", False),          # duplicate
    (f"{COOKIE_NAME}={COOKIE_VALUE}; cf_clearance=abc", False),                      # extra cookie
    ("other-cookie=abc", False),                                                     # arbitrary name
    ("value with spaces", False),
    (f"{COOKIE_NAME}=", False),
])
def test_session_cookie_allowlist(raw, ok):
    assert (parse_session_cookie(raw) is not None) is ok


def test_split_cookie_header_is_ordered():
    c = parse_session_cookie(f"{COOKIE_NAME}.1={COOKIE_PARTS[1]}; {COOKIE_NAME}.0={COOKIE_PARTS[0]}")
    assert c.header() == f"{COOKIE_NAME}.0={COOKIE_PARTS[0]}; {COOKIE_NAME}.1={COOKIE_PARTS[1]}"


# --------------------------------------------------------------------------- HTTP behaviour


async def test_get_only_pinned_origin_and_bearer_header():
    fake = FakeChatGPT()
    r = reader(fake)
    scan = await r.scan_offset()
    cid = next(iter(scan.items))
    await r.conversation(cid)
    await r.aclose()
    assert {req.method for req in fake.requests} == {"GET"} and fake.non_get == 0
    assert {req.url.host for req in fake.requests} == {"chatgpt.com"}
    assert all(req.url.scheme == "https" for req in fake.requests)
    assert all(req.headers["authorization"] == f"Bearer {TOKEN}" for req in fake.requests)
    assert all("cookie" not in req.headers for req in fake.requests)
    assert not hasattr(r, "patch") and not hasattr(r, "post")


@pytest.mark.parametrize(("location", "code"), [
    ("https://auth.openai.com/log-in", "token_expired"),
    ("/auth/login?next=/backend-api/conversations", "token_expired"),
    ("https://example.org/elsewhere", "upstream_changed"),
])
async def test_redirects_are_never_followed(location, code):
    fake = FakeChatGPT(statuses={"list_conversations": (302, {"location": location}, b"")})
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    await r.aclose()
    assert e.value.code == code and e.value.http_status == 302 and len(fake.requests) == 1
    assert location not in str(e.value)


async def test_401_stops_without_cookie_fallback():
    fake = FakeChatGPT(accept=set())  # the static token is rejected
    r = reader(fake, env=env_with(cookie=COOKIE_VALUE))  # a cookie is configured too
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    await r.aclose()
    assert e.value.code == "token_expired" and e.value.operation == "list_conversations"
    assert fake.ops() == ["list_conversations"]  # no session exchange, no retry


@pytest.mark.parametrize(("headers", "body", "code"), [
    ({"cf-mitigated": "challenge", "content-type": "text/html"}, b"<html></html>", "blocked_cloudflare"),
    ({"content-type": "text/html; charset=UTF-8"}, b"<title>Just a moment...</title><script src=/cdn-cgi/challenge-platform/x>",
     "blocked_cloudflare"),
    ({"content-type": "application/json"}, b'{"detail": "forbidden"}', "permission_denied"),
])
async def test_403_cloudflare_versus_permission(headers, body, code):
    fake = FakeChatGPT(statuses={"list_conversations": (403, headers, body)})
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    await r.aclose()
    assert e.value.code == code and len(fake.requests) == 1


async def test_429_retry_after_seconds_and_http_date():
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "120"}, b"{}")})
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    assert e.value.code == "rate_limited" and e.value.retry_at == WALL + 120
    when = datetime.fromtimestamp(WALL + 3600, UTC)
    fake.statuses["list_conversations"] = (429, {"retry-after": format_datetime(when, usegmt=True)}, b"{}")
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    assert e.value.retry_at == WALL + 3600
    fake.statuses["list_conversations"] = (429, {}, b"{}")
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    assert e.value.retry_at == WALL + 900  # 15-minute default cooldown
    await r.aclose()


def test_parse_retry_after_edges():
    assert parse_retry_after(None, 10.0) is None
    assert parse_retry_after("garbage", 10.0) is None
    assert parse_retry_after("²", 10.0) is None and parse_retry_after("١٢٠", 10.0) is None  # non-ASCII digits


async def test_429_with_non_ascii_retry_after_uses_the_default_cooldown():
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "²".encode("latin-1")}, b"{}")})
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    await r.aclose()
    assert e.value.code == "rate_limited" and e.value.retry_at == WALL + 900
    assert parse_retry_after("999999999", 0.0) == 7 * 24 * 3600  # capped
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", WALL) == WALL  # a past date: now


async def test_5xx_and_transport_errors_have_fixed_messages():
    fake = FakeChatGPT(statuses={"list_conversations": (502, {}, b"<html>upstream body</html>")})
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    assert e.value.code == "upstream_error" and "upstream body" not in str(e.value)
    await r.aclose()

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url} with {TOKEN}")

    creds = load_credentials(env_with())
    clock = FakeClock()
    r2 = ChatGPTReader(creds, "bearer_only", LiveSyncCfg(), transport=httpx.MockTransport(boom), clock=clock,
                       sleep=clock.sleep)
    with pytest.raises(LiveSyncError) as e:
        await r2.scan_offset()
    await r2.aclose()
    assert e.value.code == "transport_error" and no_canary(str(e.value)) and "chatgpt.com/" not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


@pytest.mark.parametrize("statuses", [
    {"list_conversations": (200, {"content-type": "text/html"}, b"<html>login</html>")},
    {"list_conversations": (200, {"content-type": "application/json"}, b'{"rows": []}')},
    {"list_conversations": (200, {"content-type": "application/json"}, b'{"items": [{"title": "no id"}]}')},
    {"list_conversations": (200, {"content-type": "application/json"}, b'{"items": [], "total": "many"}')},
    {"list_conversations": (200, {"content-type": "application/json"}, b'{"items": [{"id": "a", "update_time": {}}]}')},
])
async def test_unexpected_shapes_are_upstream_changed(statuses):
    fake = FakeChatGPT(statuses=statuses)
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    await r.aclose()
    assert e.value.code == "upstream_changed"


async def test_detail_validation_and_404():
    fake = FakeChatGPT()
    cid = next(iter(fake.convs))
    r = reader(fake)
    fake.convs[cid]["conversation_id"] = fake.convs[cid]["id"] = "someone-else"  # served under cid, wrong id inside
    with pytest.raises(LiveSyncError) as e:
        await r.conversation(cid)
    assert e.value.code == "upstream_changed"
    fake2 = FakeChatGPT()
    cid2 = next(iter(fake2.convs))
    del fake2.convs[cid2]["mapping"]
    r2 = reader(fake2)
    with pytest.raises(LiveSyncError) as e:
        await r2.conversation(cid2)
    assert e.value.code == "upstream_changed"
    fake2.detail_missing.add(cid2)
    with pytest.raises(NotFoundError):
        await r2.conversation(cid2)
    with pytest.raises(ValueError):
        await r2.conversation("../../api/auth/session")
    await r.aclose()
    await r2.aclose()


async def test_detail_echoing_the_credential_is_credential_echo():
    fake = FakeChatGPT()
    cid = next(iter(fake.convs))
    fake.convs[cid]["title"] = f"pasted {TOKEN} here"
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.conversation(cid)
    await r.aclose()
    assert e.value.code == "credential_echo" and e.value.operation == "get_conversation"
    assert no_canary(str(e.value))


async def test_escaped_credential_echo_is_detected():
    fake = FakeChatGPT()
    cid = next(iter(fake.convs))
    escaped = "".join(f"\\u{ord(ch):04x}" for ch in TOKEN)  # the raw bytes never contain the token itself
    body = json.dumps(fake.convs[cid]).replace('"title": ', f'"title": "{escaped}", "x": ', 1).encode()
    fake.detail_override[cid] = (200, {"content-type": "application/json"}, body)
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.conversation(cid)
    await r.aclose()
    assert e.value.code == "credential_echo"


async def test_listing_echo_skips_only_the_echoing_items():
    fake = FakeChatGPT(server_page_cap=5)
    rows = fake._sorted(archived=False)
    echoing = {rows[4]["conversation_id"], rows[5]["conversation_id"]}  # across a page boundary
    for cid in echoing:
        fake.convs[cid]["title"] = TOKEN
    r = reader(fake)
    scan = await r.scan_offset()
    await r.aclose()
    assert scan.clean and scan.last_offset == len(rows)  # echoing items still count for paging
    assert scan.echo == echoing and not echoing & set(scan.items)
    assert len(scan.items) == len(rows) - 2


async def test_listing_echo_outside_the_items_fails_the_page():
    fake = FakeChatGPT(statuses={"list_conversations": (200, {"content-type": "application/json"},
                                                        json.dumps({"items": [], "note": TOKEN}).encode())})
    r = reader(fake)
    with pytest.raises(LiveSyncError) as e:
        await r.scan_offset()
    await r.aclose()
    assert e.value.code == "credential_echo" and e.value.operation == "list_conversations"


async def test_unexpected_transport_exception_is_sanitized():
    def boom(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"weird failure for {request.url} with {TOKEN}")

    clock = FakeClock()
    r = ChatGPTReader(load_credentials(env_with()), "bearer_only", LiveSyncCfg(), transport=httpx.MockTransport(boom),
                      clock=clock, sleep=clock.sleep)
    with pytest.raises(LiveSyncError) as e:
        await r.conversations_page(0, 1)
    await r.aclose()
    assert e.value.code == "transport_error" and no_canary(str(e.value)) and e.value.__cause__ is None


async def test_slow_response_hits_the_total_request_time_limit():
    clock = FakeClock()

    async def drip():
        for _ in range(10):
            clock.now += 10.0  # 10 s per chunk: each read is fast enough, the whole response is not
            yield b" "

    def slow(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/json"}, content=drip())

    r = ChatGPTReader(load_credentials(env_with()), "bearer_only", LiveSyncCfg(request_timeout_seconds=30),
                      transport=httpx.MockTransport(slow), clock=clock, sleep=clock.sleep)
    with pytest.raises(LiveSyncError) as e:
        await r.conversations_page(0, 1)
    await r.aclose()
    assert e.value.code == "transport_error" and e.value.operation == "list_conversations"


async def test_stalled_response_hits_the_wall_clock_request_limit():
    import asyncio

    async def stall():
        yield b"{"
        await asyncio.sleep(5)
        yield b"}"

    def slow(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/json"}, content=stall())

    clock = FakeClock()
    r = ChatGPTReader(load_credentials(env_with()), "bearer_only", LiveSyncCfg(request_timeout_seconds=0.2),
                      transport=httpx.MockTransport(slow), clock=clock, sleep=clock.sleep)
    with pytest.raises(LiveSyncError) as e:
        await r.conversations_page(0, 1)
    await r.aclose()
    assert e.value.code == "transport_error"


def test_staged_detail_limit_default_fits_the_container():
    assert LiveSyncCfg().max_staged_bytes == 64 * 1024**2


def test_iso_listing_times_keep_subsecond_precision():
    from organizer.integrations.chatgpt_reader import decode_offset_page

    items, _ = decode_offset_page({"items": [{"id": "a", "update_time": "2026-01-01T00:00:00.750Z"},
                                             {"id": "b", "update_time": 1767225600.25}]}, "list_conversations")
    base = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    assert items[0].update_epoch == base + 0.75 and items[1].update_epoch == 1767225600.25


def test_cloudflare_detection_needs_a_marker():
    assert not is_cloudflare_challenge({"content-type": "text/html"}, b"<html>hello</html>")
    assert is_cloudflare_challenge({"cf-mitigated": "challenge"}, b"")


# --------------------------------------------------------------------------- pagination and budget


async def test_short_page_is_not_terminal():
    fake = FakeChatGPT(server_page_cap=7)  # the server returns 7 even though 100 were asked for
    r = reader(fake)
    scan = await r.scan_offset()
    await r.aclose()
    expected = sum(1 for c in fake.convs.values() if not c["is_archived"])
    assert len(scan.items) == expected and scan.clean and scan.last_offset == expected
    offsets = [int(q.url.params["offset"]) for q in fake.requests]
    assert offsets == list(range(0, expected, 7))  # advanced by items returned, stopped at the total


async def test_empty_page_terminates_without_total():
    fake = FakeChatGPT(server_page_cap=10)
    orig = fake.handler

    def no_total(request):
        resp = orig(request)
        data = json.loads(resp.content)
        data.pop("total", None)
        return httpx.Response(200, json=data)

    clock = FakeClock()
    r = ChatGPTReader(load_credentials(env_with()), "bearer_only", LiveSyncCfg(page_size=10),
                      transport=httpx.MockTransport(no_total), clock=clock, sleep=clock.sleep)
    scan = await r.scan_offset()
    await r.aclose()
    assert scan.clean and scan.total is None and scan.pages == 5  # 36 rows: 10+10+10+6, then an empty page


async def test_empty_first_page_with_a_positive_total_is_not_clean():
    fake = FakeChatGPT(statuses={"list_conversations": (200, {"content-type": "application/json"},
                                                        b'{"items": [], "total": 40}')})
    r = reader(fake)
    scan = await r.scan_offset()
    await r.aclose()
    assert not scan.clean and scan.reason == "total_drift" and scan.total == 40
    fake.statuses["list_conversations"] = (200, {"content-type": "application/json"}, b'{"items": [], "total": 0}')
    r = reader(fake)
    scan = await r.scan_offset()
    await r.aclose()
    assert scan.clean  # a genuinely empty account


async def test_repeated_and_drifting_pages_downgrade_coverage():
    fake = FakeChatGPT(repeat_main=True)
    r = reader(fake, page_size=10)
    scan = await r.scan_offset()
    assert not scan.clean and scan.reason == "repeated_page" and scan.pages == 2
    fake2 = FakeChatGPT(total_drift=True)
    r2 = reader(fake2, page_size=10)
    scan2 = await r2.scan_offset()
    assert not scan2.clean and scan2.reason == "total_drift"
    await r.aclose()
    await r2.aclose()


async def test_dedupe_keeps_newest_update_time():
    from organizer.integrations.chatgpt_reader import Listed, ScanResult

    s = ScanResult()
    assert s.add(Listed("a", 10.0, None, None, False, None))
    assert not s.add(Listed("a", 20.0, None, None, False, None))
    assert not s.add(Listed("a", 5.0, None, None, False, None))
    assert s.items["a"].update_epoch == 20.0


async def test_request_cap_and_throttle():
    fake = FakeChatGPT(server_page_cap=5)
    clock = FakeClock()
    r = reader(fake, clock=clock, max_requests_per_run=3, min_interval_seconds=2.0)
    scan = await r.scan_offset()
    await r.aclose()
    assert scan.reason == "budget_exhausted" and not scan.clean and len(fake.requests) == 3
    assert clock.slept and all(s <= 2.0 for s in clock.slept) and sum(clock.slept) >= 4.0


# --------------------------------------------------------------------------- live runs: inline 429 retries, pacing


def serve_first(fake: FakeChatGPT, op: str, responses: list[tuple[int, dict, bytes]]) -> None:
    """`op` answers with `responses` in order, then normally."""
    queue = list(responses)

    def hook(o, _req):
        if o == op:
            if queue:
                fake.statuses[op] = queue.pop(0)
            else:
                fake.statuses.pop(op, None)

    fake.on_request = hook


def live_reader(fake: FakeChatGPT, clock: FakeClock, *, env=None, mode="bearer_only", **cfg) -> ChatGPTReader:
    r = reader(fake, clock=clock, env=env, mode=mode, **cfg)
    r.live_run = True
    return r


async def test_short_429_is_retried_on_the_same_request_and_slows_the_run():
    fake = FakeChatGPT()
    serve_first(fake, "list_conversations", [(429, {"retry-after": "5"}, b"{}")])
    clock = FakeClock()
    r = live_reader(fake, clock, min_interval_seconds=2.0)
    items, _ = await r.conversations_page(0, 10)
    assert items and fake.count("list_conversations") == 2 and r.requests == 2 and r.retries == 1
    assert fake.requests[0].url == fake.requests[1].url
    assert fake.requests[0].headers["authorization"] == fake.requests[1].headers["authorization"]
    assert clock.slept == [5.0] and r.pace == 2.0
    await r.conversations_page(10, 10)
    assert clock.slept == [5.0, 4.0]  # the spacing doubled for the rest of the run
    await r.aclose()


async def test_http_date_retry_after_waits_in_heartbeat_slices():
    fake = FakeChatGPT()
    when = datetime.fromtimestamp(WALL + 30, UTC)
    serve_first(fake, "list_conversations", [(429, {"retry-after": format_datetime(when, usegmt=True)}, b"{}")])
    clock = FakeClock()
    waits: list[tuple[str, float]] = []
    r = live_reader(fake, clock)
    r.on_wait = lambda kind, left: waits.append((kind, left))
    await r.conversations_page(0, 10)
    await r.aclose()
    assert sum(clock.slept) == 30.0 and max(clock.slept) <= 10.0 and fake.count("list_conversations") == 2
    assert [k for k, _ in waits] == ["retry"] * 3


async def test_repeated_429_stops_after_two_retries():
    fake = FakeChatGPT(statuses={"get_conversation": (429, {"retry-after": "1"}, b"{}")})
    clock = FakeClock()
    r = live_reader(fake, clock)
    with pytest.raises(LiveSyncError) as e:
        await r.conversation(next(iter(fake.convs)))
    await r.aclose()
    assert e.value.code == "rate_limited" and e.value.retry_at == WALL + 1
    # max(server delay, 5 s * 2^retry, remaining pace): the doubled 3 s detail spacing (6 s) wins the first wait
    assert fake.count("get_conversation") == 3 and clock.slept == [6.0, 10.0]


@pytest.mark.parametrize("header", [{"retry-after": "121"}, {}, {"retry-after": "soon"}])
async def test_long_missing_or_invalid_retry_after_stops_at_once(header):
    fake = FakeChatGPT(statuses={"list_conversations": (429, header, b"{}")})
    r = live_reader(fake, FakeClock())
    with pytest.raises(LiveSyncError) as e:
        await r.conversations_page(0, 10)
    await r.aclose()
    assert e.value.code == "rate_limited" and fake.count("list_conversations") == 1


@pytest.mark.parametrize("cfg", [{"max_requests_per_run": 1}, {"fetch_deadline_seconds": 4.0}])
async def test_no_budget_for_a_retry_stays_rate_limited(cfg):
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "5"}, b"{}")})
    r = live_reader(fake, FakeClock(), **cfg)
    with pytest.raises(LiveSyncError) as e:
        await r.conversations_page(0, 10)
    await r.aclose()
    assert e.value.code == "rate_limited" and fake.count("list_conversations") == 1


@pytest.mark.parametrize(("status", "headers"), [(401, {}), (403, {"cf-mitigated": "challenge"}), (503, {})])
async def test_live_runs_never_retry_other_failures(status, headers):
    fake = FakeChatGPT(statuses={"list_conversations": (status, headers, b"{}")})
    r = live_reader(fake, FakeClock())
    with pytest.raises(LiveSyncError):
        await r.conversations_page(0, 10)
    await r.aclose()
    assert fake.count("list_conversations") == 1 and r.retries == 0


async def test_detail_spacing_floor_applies_to_live_runs_only():
    fake = FakeChatGPT()
    cids = list(fake.convs)[:2]
    for live_run, expected in ((True, 3.0), (False, 2.0)):
        clock = FakeClock()
        r = reader(fake, clock=clock, min_interval_seconds=2.0)
        r.live_run = live_run
        for cid in cids:
            await r.conversation(cid)
        await r.aclose()
        assert clock.slept == [expected]


async def test_live_session_exchange_is_one_logical_exchange():
    """A live run retries the exchange on 429 at the HTTP layer; the auth publishes one success, used afterwards."""
    fake = FakeChatGPT()
    serve_first(fake, "session_exchange", [(429, {"retry-after": "5"}, b"{}")])
    r = live_reader(fake, FakeClock(), env=env_with(token=None, cookie=COOKIE_VALUE), mode="session_context")
    await r.conversations_page(0, 10)
    await r.conversations_page(10, 10)
    await r.aclose()
    assert fake.ops() == ["session_exchange", "session_exchange", "list_conversations", "list_conversations"]
    assert r.retries == 1


def test_probe_never_retries_a_429(db, settings):
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "5"}, b"{}")})
    clock = FakeClock()
    run_probe(db, settings, "bearer_only", actor="test", transport=fake.transport(), env=env_with(),
              clock=clock, sleep=clock.sleep, wall=lambda: WALL)
    assert fake.count("list_conversations") == 1 and clock.slept == []


async def test_project_cursor_paging_and_sidebar():
    fake = FakeChatGPT(project_page_size=2)
    r = reader(fake)
    projects, side = await r.scan_sidebar()
    assert side.clean and len(projects) == 6
    pid = max(projects, key=lambda p: sum(1 for c in fake.convs.values() if c.get("conversation_template_id") == p))
    scan = await r.scan_project(pid)
    await r.aclose()
    members = {c for c, v in fake.convs.items() if v.get("conversation_template_id") == pid}
    assert scan.clean and set(scan.items) == members and scan.pages == (len(members) + 1) // 2


# --------------------------------------------------------------------------- session exchange


async def test_cookie_exchange_bearer_only_sends_only_the_bearer():
    fake = FakeChatGPT()
    r = reader(fake, env=env_with(token=None, cookie=COOKIE_VALUE))
    await r.conversations_page(0, 1)
    await r.conversations_page(0, 1)
    await r.aclose()
    ex, data = fake.requests[0], fake.requests[1:]
    assert fake.ops()[0] == "session_exchange" and fake.count("session_exchange") == 1
    assert ex.headers["cookie"] == f"{COOKIE_NAME}={COOKIE_VALUE}" and "authorization" not in ex.headers
    assert all(q.headers["authorization"] == f"Bearer {EXCHANGED}" and "cookie" not in q.headers for q in data)
    assert r.requests == 3


async def test_session_context_never_mixes_the_static_token():
    fake = FakeChatGPT()
    cookie = f"{COOKIE_NAME}.0={COOKIE_PARTS[0]}; {COOKIE_NAME}.1={COOKIE_PARTS[1]}"
    r = reader(fake, env=env_with(token=TOKEN, cookie=cookie), mode="session_context")
    await r.conversations_page(0, 1)
    await r.aclose()
    data = fake.requests[1]
    assert data.headers["authorization"] == f"Bearer {EXCHANGED}" and TOKEN not in str(data.headers)
    assert data.headers["cookie"] == cookie


async def test_signed_out_session_is_token_expired():
    fake = FakeChatGPT(session_body={})
    r = reader(fake, env=env_with(token=None, cookie=COOKIE_VALUE))
    with pytest.raises(LiveSyncError) as e:
        await r.conversations_page(0, 1)
    await r.aclose()
    assert e.value.code == "token_expired" and e.value.operation == "session_exchange"
    assert fake.ops() == ["session_exchange"]


@pytest.mark.parametrize("mode", ["bearer_only", "session_context"])
async def test_set_cookie_is_never_stored_or_replayed(mode):
    fake = FakeChatGPT(set_cookies=True)
    r = reader(fake, env=env_with(token=None, cookie=COOKIE_VALUE), mode=mode)
    for _ in range(3):
        await r.conversations_page(0, 1)
    await r.aclose()
    data = [q for q in fake.requests if q.url.path != "/api/auth/session"]
    assert fake.count("session_exchange") == 1 and len(data) == 3
    if mode == "bearer_only":
        assert all("cookie" not in q.headers for q in data)  # only the exchanged bearer
    else:
        assert all(q.headers["cookie"] == f"{COOKIE_NAME}={COOKIE_VALUE}" for q in data)  # never the rotated one
    assert "rotated" not in json.dumps([dict(q.headers) for q in fake.requests])


async def test_static_token_requests_never_carry_response_cookies():
    fake = FakeChatGPT(set_cookies=True)
    r = reader(fake)
    for _ in range(3):
        await r.conversations_page(0, 1)
    await r.aclose()
    assert all("cookie" not in q.headers for q in fake.requests)


@pytest.mark.parametrize(("response", "status"), [
    ((200, {"content-type": "text/html"}, b"<html>hi</html>"), 200),
    ((404, {"content-type": "application/json"}, b"{}"), 404),
])
async def test_failed_session_exchange_is_terminal_and_never_repeated(response, status):
    fake = FakeChatGPT(statuses={"session_exchange": response})
    r = reader(fake, env=env_with(token=None, cookie=COOKIE_VALUE))
    for _ in range(3):
        with pytest.raises(LiveSyncError) as e:
            await r.conversations_page(0, 1)
        assert e.value.operation == "session_exchange" and e.value.code == "upstream_changed"
        assert e.value.http_status == status
    with pytest.raises(LiveSyncError):
        await r.exchange_session()
    await r.aclose()
    assert fake.ops() == ["session_exchange"] and r.requests == 1


async def test_lazy_exchange_never_exceeds_the_request_cap():
    fake = FakeChatGPT()
    r = reader(fake, env=env_with(token=None, cookie=COOKIE_VALUE), max_requests_per_run=1)
    with pytest.raises(LiveSyncError) as e:
        await r.conversations_page(0, 1)
    await r.aclose()
    assert e.value.code == "budget_exhausted" and r.requests == 1 and fake.ops() == ["session_exchange"]


# --------------------------------------------------------------------------- probe


def _probe(db, settings, fake, mode="bearer_only", env=None):
    clock = FakeClock()
    return run_probe(db, settings, mode, actor="test", transport=fake.transport(),
                     env=env if env is not None else env_with(), clock=clock, sleep=clock.sleep, wall=lambda: WALL)


def test_probe_matrix_with_static_bearer(db, settings, caplog):
    caplog.set_level(logging.DEBUG)
    assert settings.live_sync.enabled is False  # a probe runs while imports are off
    fake = FakeChatGPT()
    report = _probe(db, settings, fake)
    rows = {r["operation"]: r for r in report["rows"]}
    assert [r["operation"] for r in report["rows"]] == ["session_exchange", "list_conversations", "list_projects",
                                                         "list_project_conversations", "get_conversation",
                                                         "list_archived_conversations"]
    assert rows["session_exchange"] == {"operation": "session_exchange", "ok": None, "http_status": None,
                                        "auth_mode_used": None, "schema_ok": None, "reason": "not_used"}
    for op in ("list_conversations", "list_projects", "list_project_conversations", "get_conversation",
               "list_archived_conversations"):
        assert rows[op]["ok"] is True and rows[op]["schema_ok"] is True and rows[op]["auth_mode_used"] == "bearer_only"
    assert report["requests"] == 5 and len(fake.requests) == 5
    lc = [q for q in fake.requests if q.url.path == "/backend-api/conversations"]
    assert [q.url.params["limit"] for q in lc] == ["1", "1"]  # first pages only, no pagination
    assert fake.count("get_conversation") == 1
    assert last_probe(db, "bearer_only") == report and last_probe(db, "session_context") is None
    dumped = json.dumps(report)
    titles = [c["title"] for c in fake.convs.values() if c.get("title")]
    assert no_canary(dumped) and not any(t in dumped for t in titles)
    assert not any(cid in dumped for cid in fake.convs) and "g-p-" not in dumped
    assert no_canary(caplog.text)
    audit = json.dumps([dict(r) for r in db.query("SELECT * FROM audit_log")])
    assert no_canary(audit) and "g-p-" not in audit


def test_probe_cookie_mode_reports_the_exchange(db, settings):
    fake = FakeChatGPT()
    report = _probe(db, settings, fake, mode="session_context", env=env_with(token=None, cookie=COOKIE_VALUE))
    rows = {r["operation"]: r for r in report["rows"]}
    assert rows["session_exchange"]["ok"] is True and rows["session_exchange"]["auth_mode_used"] == "cookie_exchange"
    assert rows["list_conversations"]["auth_mode_used"] == "session_context"
    assert report["requests"] == 6
    stored = json.dumps([dict(r) for r in db.query("SELECT * FROM sync_state")])
    assert EMAIL not in stored and EXCHANGED not in stored and no_canary(stored)


@pytest.mark.parametrize("mode", ["bearer_only", "session_context"])
@pytest.mark.parametrize(("response", "status", "schema_ok", "code"), [
    ((200, {"content-type": "text/html"}, b"<html>hi</html>"), 200, False, "upstream_changed"),
    ((404, {"content-type": "application/json"}, b"{}"), 404, None, "upstream_changed"),
    ((200, {"content-type": "application/json"}, b"{}"), 200, None, "token_expired"),
])
def test_probe_stops_after_a_failed_session_exchange(db, settings, mode, response, status, schema_ok, code):
    fake = FakeChatGPT(statuses={"session_exchange": response})
    report = _probe(db, settings, fake, mode=mode, env=env_with(token=None, cookie=COOKIE_VALUE))
    rows = {r["operation"]: r for r in report["rows"]}
    assert rows["session_exchange"] == {"operation": "session_exchange", "ok": False, "http_status": status,
                                        "auth_mode_used": "cookie_exchange", "schema_ok": schema_ok, "reason": code}
    for op in ("list_conversations", "list_projects", "list_project_conversations", "get_conversation",
               "list_archived_conversations"):
        assert rows[op] == {"operation": op, "ok": None, "http_status": None, "auth_mode_used": None,
                            "schema_ok": None, "reason": "stopped"}, op
    assert fake.ops() == ["session_exchange"] and report["requests"] == 1


def test_probe_samples_skip_echoing_items(db, settings):
    fake = FakeChatGPT()
    first = fake._sorted(archived=False)[0]["conversation_id"]
    fake.convs[first]["title"] = TOKEN
    report = _probe(db, settings, fake)
    rows = {r["operation"]: r for r in report["rows"]}
    assert rows["list_conversations"]["ok"] is True and rows["get_conversation"]["ok"] is True
    assert not any(q.url.path.endswith(first) for q in fake.requests)


def test_probe_without_samples(db, settings):
    fake = FakeChatGPT(convs={}, names={})
    report = _probe(db, settings, fake)
    rows = {r["operation"]: r for r in report["rows"]}
    assert rows["list_conversations"]["ok"] is True
    assert rows["list_project_conversations"] == {**rows["list_project_conversations"], "ok": None,
                                                  "reason": "no_sample"}
    assert rows["get_conversation"]["ok"] is None and rows["get_conversation"]["reason"] == "no_sample"
    assert report["requests"] == 3


def test_probe_stops_after_401_and_disabled_archive(db, settings):
    settings.live_sync.include_archived = False
    fake = FakeChatGPT(accept=set())
    report = _probe(db, settings, fake)
    rows = {r["operation"]: r for r in report["rows"]}
    assert rows["list_conversations"] == {"operation": "list_conversations", "ok": False, "http_status": 401,
                                          "auth_mode_used": "bearer_only", "schema_ok": None,
                                          "reason": "token_expired"}
    assert {rows[o]["reason"] for o in ("list_projects", "list_project_conversations", "get_conversation")} == \
        {"stopped"}
    assert rows["list_archived_conversations"]["reason"] == "disabled"
    assert report["requests"] == 1


def test_probe_unsupported_sidebar_and_rate_limit(db, settings):
    fake = FakeChatGPT(statuses={"list_projects": (404, {"content-type": "application/json"}, b"{}"),
                                 "list_archived_conversations": (429, {"retry-after": "60"}, b"{}")})
    report = _probe(db, settings, fake)
    rows = {r["operation"]: r for r in report["rows"]}
    assert rows["list_projects"]["ok"] is False and rows["list_projects"]["reason"] == "unsupported"
    assert rows["list_project_conversations"]["reason"] == "no_sample"
    assert rows["get_conversation"]["ok"] is True
    assert rows["list_archived_conversations"]["reason"] == "rate_limited"
    assert load_state(db)["retry_at"]
    with pytest.raises(services.CoolingDown) as e:
        _probe(db, settings, fake)
    assert int(e.value.headers["Retry-After"]) >= 1


def test_probe_needs_credentials_for_the_mode(db, settings):
    with pytest.raises(services.Conflict):
        _probe(db, settings, FakeChatGPT(), env={})
    with pytest.raises(services.Conflict):
        _probe(db, settings, FakeChatGPT(), mode="session_context", env=env_with())
