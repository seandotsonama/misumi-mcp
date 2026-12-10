"""HttpClient：唯一的對外出口，涵蓋封鎖的分類與冷卻、逾時、下載與期限範圍。"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from pathlib import Path

import aiohttp
import pytest

from fakes import http_get
from fakes.clock import settle_until
from fakes.upstream import HTML_HEADERS, FakeUpstream, Reply, read_fixture
from misumi_mcp.api.errors import Blocked, DeadlineExceeded, UpstreamError


def _closed_loopback_port() -> int:
    """回傳一個目前沒有任何程式監聽的本機埠。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.asyncio
async def test_akamai_json_rejection_cools_down_across_clients_without_logging_reference(
    make_client, upstream, caplog
):
    http = make_client()
    reference = "synthetic-private-edge-reference"
    upstream.route(
        "GET",
        "/guarded",
        Reply(
            status=200,
            body=json.dumps(
                {"status": "not_processed", "http_status": 200, "reference": reference}
            ).encode(),
            headers={"Server": "AkamaiGHost", "Content-Type": "application/json; charset=utf-8"},
        ),
    )
    with pytest.raises(Blocked) as first:
        await http.request(http_get(upstream.url("/guarded")))
    assert first.value.kind.value == "akamai"
    with pytest.raises(Blocked) as second:
        await make_client().request(http_get(upstream.url("/guarded")))
    assert second.value.until == first.value.until
    assert upstream.count("/guarded") == 1
    assert reference not in caplog.text
    assert reference not in str(first.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server", "body"),
    [
        ("Vercel", b'{"status":"not_processed","http_status":200,"reference":"example"}'),
        ("AkamaiGHost", b'{"status":"not_processed"}'),
        ("AkamaiGHost", b'{"status":"1","outPutPath":"example"}'),
        ("AkamaiGHost", b"[]"),
        ("AkamaiGHost", b"not-json"),
    ],
)
async def test_other_json_responses_do_not_trigger_edge_cooldown(
    make_client, upstream, server, body
):
    http = make_client()
    upstream.route(
        "GET",
        "/reply",
        Reply(
            body=body,
            headers={"Server": server, "Content-Type": "application/json"},
        ),
    )
    for _ in range(2):
        response = await http.request(http_get(upstream.url("/reply")))
        assert response.body == body
    assert upstream.count("/reply") == 2


@pytest.mark.case("T-53")
@pytest.mark.parametrize(
    ("fixture", "extra_headers"),
    [
        ("blocked_akamai.html", {}),
        ("blocked_akamai.html", {"cf-mitigated": "challenge"}),
        ("blocked_cloudflare.html", {}),
    ],
    ids=["akamai-page", "cloudflare-header", "cloudflare-challenge-page"],
)
@pytest.mark.asyncio
async def test_bot_block_page_stops_the_call_and_the_request_is_sent_once(
    make_client, upstream, fixture, extra_headers
):
    http = make_client()
    upstream.route(
        "GET",
        "/guarded",
        Reply(status=403, body=read_fixture(fixture), headers={**HTML_HEADERS, **extra_headers}),
    )

    with pytest.raises(Blocked) as info:
        await asyncio.wait_for(http.request(http_get(upstream.url("/guarded"))), 10)

    assert info.value.until is not None, "the block carries no pause time"
    assert upstream.count("/guarded") == 1, "the blocked request was retried"


@pytest.mark.case("T-54")
@pytest.mark.asyncio
async def test_blocked_host_refuses_calls_during_cooldown_and_other_hosts_are_unaffected(
    make_client, upstream, clock
):
    http = make_client()
    upstream.route(
        "GET",
        "/guarded",
        Reply(status=403, body=read_fixture("blocked_akamai.html"), headers=HTML_HEADERS),
    )
    upstream.route("GET", "/ping", Reply(body=b"pong"))

    with pytest.raises(Blocked) as first:
        await asyncio.wait_for(http.request(http_get(upstream.url("/guarded"))), 10)

    with pytest.raises(Blocked) as during:
        await asyncio.wait_for(http.request(http_get(upstream.url("/ping"))), 10)
    assert during.value.kind == first.value.kind
    assert during.value.until == first.value.until
    assert upstream.count("/ping") == 0, "a request was sent to the host during its cooldown"

    # 冷卻以 host:port 為鍵，所以「另一個主機」必須是另一個伺服器（另一個埠）。
    other_upstream = FakeUpstream(clock=clock)
    await other_upstream.start()
    try:
        other_upstream.route("GET", "/ping", Reply(body=b"pong"))
        other = await asyncio.wait_for(http.request(http_get(other_upstream.url("/ping"))), 10)
    finally:
        await other_upstream.stop()
    assert other.status == 200, "a block on one host affected a different host"

    clock.advance(601)  # 超過 600 秒的冷卻
    recovered = await asyncio.wait_for(http.request(http_get(upstream.url("/ping"))), 10)
    assert recovered.status == 200, "the host did not recover after its cooldown"


@pytest.mark.case("T-54")
@pytest.mark.asyncio
async def test_request_queued_behind_a_throttle_wait_is_refused_when_its_host_gets_blocked(
    make_client, upstream, clock
):
    http = make_client(min_request_interval_seconds=10)
    gate = asyncio.Event()
    upstream.route(
        "GET",
        "/guarded",
        Reply(
            status=403,
            body=read_fixture("blocked_akamai.html"),
            headers=HTML_HEADERS,
            gate=gate,
        ),
    )
    upstream.route("GET", "/ping", Reply(body=b"pong"))

    first = asyncio.create_task(http.request(http_get(upstream.url("/guarded"))))
    await settle_until(lambda: upstream.count("/guarded") == 1)  # 第一個請求已取得時段並送出

    queued = asyncio.create_task(http.request(http_get(upstream.url("/ping"))))
    await clock.until_waiting()  # 第二個請求已通過送出前的檢查，正在節流等待中

    gate.set()  # 第一個請求收到封鎖回應，主機進入冷卻
    with pytest.raises(Blocked):
        await asyncio.wait_for(first, 10)

    clock.advance(10)  # 等待結束；第二個請求在送出之前必須再檢查一次封鎖
    with pytest.raises(Blocked):
        await asyncio.wait_for(queued, 10)
    assert upstream.count("/ping") == 0, (
        "a request queued before the block reached the blocked host"
    )


@pytest.mark.case("T-123")
@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (
            b'<?xml version="1.0" encoding="UTF-8"?><Error><Code>AccessDenied</Code></Error>',
            "application/xml",
        ),
        (b'{"message": "forbidden"}', "application/json"),
    ],
    ids=["xml-error", "json-error"],
)
@pytest.mark.asyncio
async def test_non_html_forbidden_is_an_upstream_error_and_does_not_block_the_host(
    make_client, upstream, body, content_type
):
    http = make_client()
    upstream.route(
        "GET",
        "/guarded",
        Reply(status=403, body=body, headers={"Content-Type": content_type}),
    )
    upstream.route("GET", "/ping", Reply(body=b"pong"))

    # 非 HTML 的 403 是一般的上游錯誤，不能被當成 bot 封鎖。
    with pytest.raises(UpstreamError) as info:
        await asyncio.wait_for(http.request(http_get(upstream.url("/guarded"))), 10)
    assert not isinstance(info.value, Blocked), "a non-HTML 403 was reported as a bot block"
    assert info.value.status == 403, "the upstream error does not carry the 403 status"

    # 同一主機之後的請求照常送出，沒有冷卻。
    follow_up = await asyncio.wait_for(http.request(http_get(upstream.url("/ping"))), 10)
    assert follow_up.status == 200, "a request to the same host was refused after a non-HTML 403"
    assert upstream.count("/ping") == 1, "the follow-up request to the same host was not sent"


@pytest.mark.case("T-58")
@pytest.mark.asyncio
async def test_redirect_is_returned_not_followed_and_location_is_readable(make_client, upstream):
    http = make_client()
    upstream.route("GET", "/redirect-me", Reply(status=302, headers={"Location": "/landing"}))
    upstream.route("GET", "/landing", Reply(body=b"landed"))

    response = await asyncio.wait_for(http.request(http_get(upstream.url("/redirect-me"))), 10)

    assert response.status == 302
    assert response.location is not None and response.location.endswith("/landing")
    assert upstream.count("/landing") == 0, "the client followed the redirect"


@pytest.mark.case("T-58")
@pytest.mark.parametrize(
    ("fixture", "extra_headers", "kind"),
    [
        ("blocked_akamai.html", {}, "akamai"),
        ("blocked_akamai.html", {"cf-mitigated": "challenge"}, "cloudflare"),
        ("blocked_cloudflare.html", {}, "cloudflare"),
    ],
    ids=["akamai-by-content", "cloudflare-by-header", "cloudflare-by-content"],
)
@pytest.mark.asyncio
async def test_forbidden_html_is_classified_by_header_and_content(
    make_client, upstream, fixture, extra_headers, kind
):
    http = make_client()
    upstream.route(
        "GET",
        "/guarded",
        Reply(status=403, body=read_fixture(fixture), headers={**HTML_HEADERS, **extra_headers}),
    )

    with pytest.raises(Blocked) as info:
        await asyncio.wait_for(http.request(http_get(upstream.url("/guarded"))), 10)

    assert info.value.kind == kind


@pytest.mark.case("T-58")
@pytest.mark.asyncio
async def test_every_request_carries_the_fixed_browser_identity(make_client, upstream):
    http = make_client()
    upstream.route("GET", "/headers", Reply(body=b"ok"))
    for _ in range(2):
        await asyncio.wait_for(http.request(http_get(upstream.url("/headers"))), 10)

    seen = upstream.requests("/headers")
    assert len(seen) == 2
    user_agents = {record.headers.get("user-agent") for record in seen}
    assert len(user_agents) == 1 and None not in user_agents, "User-Agent is not fixed"

    user_agent = user_agents.pop()
    assert user_agent.startswith("Mozilla/"), "User-Agent does not look like a browser"
    assert "HeadlessChrome" not in user_agent
    assert "aiohttp" not in user_agent.lower(), "the library default User-Agent leaked through"
    for record in seen:
        assert "en-US" in record.headers.get("accept-language", ""), "Accept-Language is not zh-TW"


# 連線上限（http_connect_timeout_seconds）沒有在這裡重現：loopback 上的連線不會逾時，
# 也沒有不依賴網路、又能確定重現的方法讓連線卡住。以下案例只覆蓋總時間上限。
@pytest.mark.case("T-58")
@pytest.mark.asyncio
async def test_exceeding_the_total_time_limit_raises_upstream_error(make_client, upstream):
    http = make_client(http_total_timeout_seconds=0.5)
    upstream.route("GET", "/stall", Reply(stall=True))

    with pytest.raises(UpstreamError):
        await asyncio.wait_for(http.request(http_get(upstream.url("/stall"))), 30)


@pytest.mark.case("T-59")
@pytest.mark.asyncio
async def test_download_streams_the_body_to_the_destination(make_client, upstream, clock, tmp_path):
    http = make_client()
    body = bytes(range(256)) * 512  # 128 KiB
    upstream.route("GET", "/file.bin", Reply(body=body))
    dest = tmp_path / "file.bin"

    async with http.within(clock.monotonic() + 1000.0):
        returned = await asyncio.wait_for(
            http.download(upstream.url("/file.bin"), dest, max_bytes=1_000_000), 10
        )

    assert dest.read_bytes() == body
    assert Path(returned) == dest


@pytest.mark.case("T-59")
@pytest.mark.asyncio
async def test_download_over_the_byte_limit_raises_and_leaves_no_file(
    make_client, upstream, clock, tmp_path
):
    http = make_client()
    upstream.route("GET", "/big.bin", Reply(body=b"z" * 200_000))
    dest = tmp_path / "big.bin"

    async with http.within(clock.monotonic() + 1000.0):
        # 超過上限時必須是上游錯誤；若下載卡住，wait_for 會以 TimeoutError 讓測試失敗。
        with pytest.raises(UpstreamError):
            await asyncio.wait_for(
                http.download(upstream.url("/big.bin"), dest, max_bytes=100_000), 10
            )

    assert not dest.exists(), "a partial file was left at the destination"


@pytest.mark.case("T-59")
@pytest.mark.asyncio
async def test_chunked_download_over_the_byte_limit_raises_and_leaves_no_file(
    make_client, upstream, clock, tmp_path
):
    http = make_client()
    upstream.route("GET", "/chunked.bin", Reply(body=b"z" * 200_000, chunked=True))
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    dest = downloads / "chunked.bin"

    # 先確認替身真的沒有附 Content-Length；否則這個案例與有長度的案例沒有差別。
    async with aiohttp.ClientSession(trust_env=False) as session:
        async with session.get(upstream.url("/chunked.bin")) as probe:
            assert "Content-Length" not in probe.headers, "the fake reply carries a Content-Length"

    async with http.within(clock.monotonic() + 1000.0):
        # 沒有長度資訊，超過上限只能在串流途中發現；若下載卡住，wait_for 會以 TimeoutError 讓測試失敗。
        with pytest.raises(UpstreamError):
            await asyncio.wait_for(
                http.download(upstream.url("/chunked.bin"), dest, max_bytes=100_000), 10
            )

    assert list(downloads.iterdir()) == [], "a file was left in the download directory"


@pytest.mark.case("T-81")
@pytest.mark.asyncio
async def test_refused_connection_is_an_upstream_error_that_names_the_host(make_client):
    port = _closed_loopback_port()
    http = make_client()

    with pytest.raises(UpstreamError) as info:
        await asyncio.wait_for(http.request(http_get(f"http://127.0.0.1:{port}/ping")), 30)

    assert "127.0.0.1" in str(info.value.host)

    from misumi_mcp.tools.errors import error_response

    result = error_response(info.value)
    assert isinstance(result.get("error"), str)
    assert "127.0.0.1" in result["error"], "the error text does not say which service failed"


@pytest.mark.case("T-81")
@pytest.mark.asyncio
async def test_timed_out_request_is_sent_once_and_reported_as_upstream_error(make_client, upstream):
    http = make_client(http_total_timeout_seconds=0.5)
    upstream.route("GET", "/stall", Reply(stall=True))

    with pytest.raises(UpstreamError) as info:
        await asyncio.wait_for(http.request(http_get(upstream.url("/stall"))), 30)

    assert upstream.count("/stall") == 1, "the timed-out request was retried automatically"

    from misumi_mcp.tools.errors import error_response

    result = error_response(info.value)
    assert "127.0.0.1" in result["error"], "the error text does not say which service failed"


@pytest.mark.case("T-95")
@pytest.mark.asyncio
async def test_stalled_upstream_is_given_up_within_the_configured_limit(make_client, upstream):
    http = make_client(http_total_timeout_seconds=0.5)
    upstream.route("GET", "/stall", Reply(stall=True))

    started = time.monotonic()
    with pytest.raises(UpstreamError):
        await asyncio.wait_for(http.request(http_get(upstream.url("/stall"))), 30)
    elapsed = time.monotonic() - started

    # 上限是 0.5 秒；10 秒只是為了不讓慢速的機器造成誤判。
    assert elapsed < 10.0, f"stalled call took {elapsed:.1f}s against a 0.5s limit"


@pytest.mark.case("T-116")
@pytest.mark.asyncio
async def test_expired_deadline_in_one_task_does_not_fail_a_request_in_another(
    make_client, upstream, clock
):
    http = make_client()
    upstream.route("GET", "/ping", Reply(body=b"pong"))
    short = clock.monotonic() + 1.0
    long_ = clock.monotonic() + 1000.0
    clock.advance(2.0)  # 短的期限已經過了

    async def within_short() -> object:
        async with http.within(short):
            return await http.request(http_get(upstream.url("/ping")))

    async def within_long() -> object:
        async with http.within(long_):
            return await http.request(http_get(upstream.url("/ping")))

    expired, live = await asyncio.wait_for(
        asyncio.gather(within_short(), within_long(), return_exceptions=True), 10
    )

    assert isinstance(expired, DeadlineExceeded)
    assert not isinstance(live, BaseException), f"the live task failed: {live!r}"
    assert live.status == 200
    assert upstream.count("/ping") == 1, "the expired task sent a request"


@pytest.mark.case("T-116")
@pytest.mark.asyncio
async def test_request_outside_any_deadline_scope_is_not_limited_by_that_scope(
    make_client, upstream, clock
):
    http = make_client()
    upstream.route("GET", "/ping", Reply(body=b"pong"))

    async with http.within(clock.monotonic() + 1.0):
        pass
    clock.advance(5.0)  # 那個範圍的期限已經過了

    response = await asyncio.wait_for(http.request(http_get(upstream.url("/ping"))), 10)
    assert response.status == 200


@pytest.mark.case("T-116")
@pytest.mark.asyncio
async def test_reserved_slot_past_the_deadline_raises_without_waiting_or_sending(
    make_client, upstream, clock
):
    http = make_client(min_request_interval_seconds=10)
    upstream.route("GET", "/ping", Reply(body=b"pong"))
    await asyncio.wait_for(http.request(http_get(upstream.url("/ping"))), 10)  # 取得現在的時段

    async def scoped() -> object:
        # 期限是 5 秒後；下一個時段在 10 秒後，早於期限之後。
        async with http.within(clock.monotonic() + 5.0):
            return await http.request(http_get(upstream.url("/ping")))

    before = clock.monotonic()
    with pytest.raises(DeadlineExceeded):
        await asyncio.wait_for(scoped(), 10)  # 若等待時鐘，這裡會逾時而不是 DeadlineExceeded

    assert clock.monotonic() == before, "the call waited on the clock before giving up"
    assert upstream.count("/ping") == 1, "a request was sent past its deadline"


@pytest.mark.case("T-116")
@pytest.mark.asyncio
async def test_deadline_that_passes_during_the_throttle_wait_sends_nothing(
    make_client, upstream, clock
):
    http = make_client(min_request_interval_seconds=10)
    upstream.route("GET", "/ping", Reply(body=b"pong"))
    await asyncio.wait_for(http.request(http_get(upstream.url("/ping"))), 10)  # 取得現在的時段

    async def scoped() -> object:
        # 期限是 15 秒後，時段在 10 秒後，所以一開始會進入等待。
        async with http.within(clock.monotonic() + 15.0):
            return await http.request(http_get(upstream.url("/ping")))

    waiting = asyncio.create_task(scoped())
    await clock.until_waiting()
    clock.advance(20.0)  # 等待結束時，期限已經過了

    with pytest.raises(DeadlineExceeded):
        await asyncio.wait_for(waiting, 10)
    assert upstream.count("/ping") == 1, "a request was sent after its deadline had passed"
