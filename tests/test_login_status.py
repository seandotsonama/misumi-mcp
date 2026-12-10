"""保存的登入到期時的登入狀態（續期被接受、被拒絕、網路中斷、逾時）、續期 200 的實際形狀與無法辨識的本文、
續期後的 token 被 auth/check 拒絕、登入網頁的過期狀態、AuthSession.status 與 MisumiApi.auth_refresh 的契約，
以及過期時的查價。

替身：MISUMI 登入替身（tests/fakes/misumi_auth.py）與價格替身（tests/fakes/price.py）；時鐘是受控時鐘，
過期以 advance() 推進到保存的 expires_at 之後。網路中斷以把主機角色指向關閉的埠製造（替身不能中斷連線）；
逾時以停住的續期回應與 0.5 秒的 HTTP 總時限製造，這段是牆鐘時間（與既有的 T-124 案例相同）。
登入網頁以 aiohttp 的 client 讀 body 的 data-state 與密碼欄位。
續期 200 的本文形狀：REFRESH_OK 是實際觀察到的 snake_case（值是虛構的）；其他形狀以 fake 的 refresh_fixture
或 refresh_body 改寫，測試內改寫的值（例如 expires_in 超過一天）在測試的 docstring 寫明。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import aiohttp
import pytest
from filelock import FileLock

from fakes import (
    call_tool,
    make_auth_mcp,
    make_auth_stack,
    seed_session,
    settings_for,
)
from fakes.clock import settle_until
from fakes.misumi_auth import (
    ACCOUNT_A_ID,
    ACCOUNT_A_PASSWORD,
    CHECK_A,
    JSON_HEADERS,
    LOGIN_A,
    LOGIN_PATH,
    REFRESH_CAMEL_FIXTURE,
    REFRESH_NO_EXPIRY_FIXTURE,
    REFRESH_OK,
    REFRESH_PATH,
    REFRESH_UNKNOWN_SHAPE_FIXTURE,
    MisumiAuthFake,
    misumi_hosts,
    renewal_body,
    renewal_expiry,
    unreachable_roles,
)
from fakes.price import (
    CUSTOMER_FIXTURE,
    LIST_FIXTURE,
    PriceFake,
    make_price_mcp,
    ok,
    price_requests,
    seed_logged_in,
)
from fakes.upstream import Reply, read_fixture
from fakes.webassistant import world_fixture  # noqa: F401  (pytest fixture registered as "world")
from misumi_mcp.api.client import HttpResponse
from misumi_mcp.api.endpoints import HostTable
from misumi_mcp.api.errors import AuthRejected, UpstreamError
from misumi_mcp.api.misumi import MisumiApi
from misumi_mcp.auth import LoggedIn, LoginState
from misumi_mcp.config import StateBusy
from misumi_mcp.tools.cad import register_cad_tools

WAIT = 10  # 單一呼叫的牆鐘上限（秒）；只用來避免測試卡住，不是被測的行為。
HOUR = 3600
PAST_EXPIRY = HOUR + 60  # 推進到保存的到期時間之後
NEAR_EXPIRY = HOUR - 200  # 距離到期 200 秒，小於 300 秒的續期門檻，但還沒到期

# 續期成功後 MISUMI 回的 token 與 hash（取自 REFRESH_OK 的實際形狀）。
RENEWED_SESSION = REFRESH_OK["access_token_key"]
ROTATED_VALUES = (
    REFRESH_OK["access_token"],
    REFRESH_OK["access_token_key"],
    REFRESH_OK["refresh_token"],
    REFRESH_OK["refresh_token_hash"],
)
UNCONFIRMED_WARNING = "Session renewed but not confirmed; the rotated session was saved unconfirmed"
_NO_EXPIRY = "no-expiry-field"  # 效期欄位整個不存在（測試用的標記，不是 MISUMI 的值）

_BODY_STATE = re.compile(r'<body\b[^>]*\bdata-state="([^"]+)"')
_PASSWORD_FIELD = re.compile(r'type="password"')


# ---- 組裝與小工具 -----------------------------------------------------------


def _stack(
    built: Any,
    data_dir: Any,
    base: str,
    clock: Any,
    *,
    roles: dict[str, str] | None = None,
    **overrides: object,
) -> Any:
    """組出一組登入元件。roles 可為個別主機角色指定另一個基底網址（例如讓 mauth 指向關閉的埠）。"""
    hosts = misumi_hosts(base, **(roles or {}))
    return make_auth_stack(built, settings_for(data_dir, host_overrides=hosts, **overrides), clock)


async def _logged_in(built: Any, data_dir: Any, upstream: Any, clock: Any) -> Any:
    stack = _stack(built, data_dir, upstream.url(""), clock)
    outcome = await asyncio.wait_for(stack.auth.login(ACCOUNT_A_ID, ACCOUNT_A_PASSWORD), WAIT)
    assert isinstance(outcome, LoggedIn), f"fixture login did not succeed: {outcome!r}"
    return stack


async def _stored(stack: Any) -> Any:
    return await asyncio.wait_for(stack.store.snapshot(), WAIT)


async def _tool(mcp: Any, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return await asyncio.wait_for(call_tool(mcp, name, arguments), WAIT)


def _as_utc(value: Any) -> datetime:
    """工具回應的到期時間是 ISO-8601 字串；比較時一律轉成帶時區的 datetime。"""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _renewed_expiry(clock: Any) -> datetime:
    """續期成功時的到期時間：續期當下的時鐘加 1 小時。MISUMI 的 expires_in 是這個時刻的時間戳，換算後是 3600 秒。"""
    return clock.now() + timedelta(seconds=HOUR)


def _warnings(caplog: Any) -> list[str]:
    """caplog 中等級 WARNING 以上的訊息文字，依記錄順序。"""
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


def _string_values(body: dict[str, Any]) -> list[str]:
    """本文中非空的字串值；用來檢查 log 沒有寫出任何回應的值。"""
    return [value for value in body.values() if isinstance(value, str) and value]


def _renewal_body(expiry: Any) -> dict[str, Any]:
    """續期 200 的本文：以 REFRESH_OK 的實際形狀改寫 expires_in；_NO_EXPIRY 時改用沒有效期欄的 fixture。"""
    if expiry == _NO_EXPIRY:
        return json.loads(read_fixture(REFRESH_NO_EXPIRY_FIXTURE))
    return {**REFRESH_OK, "expires_in": expiry}


class _DatelessHttp:
    """只實作 request 的 HTTP 替身：不連線，回傳測試建構的回應。用來表示「沒有 Date 標頭」的回應，經 FakeUpstream 的回應一定帶 Date。"""

    def __init__(self, response: HttpResponse) -> None:
        self._response = response

    async def request(self, req: Any) -> HttpResponse:
        return self._response


def _dateless_api(body: dict[str, Any]) -> MisumiApi:
    """MisumiApi，其 http 是 _DatelessHttp，續期回應的本文是 body，headers 中沒有 Date。主機位址不會被連線。"""
    response = HttpResponse(
        status=200,
        headers={"Content-Type": "application/json; charset=utf-8"},
        body=json.dumps(body).encode(),
    )
    return MisumiApi(
        http=_DatelessHttp(response),
        hosts=HostTable.from_overrides(misumi_hosts("http://127.0.0.1:1")),
    )


def _assert_one_warning_naming_keys_only(
    caplog: Any, body: dict[str, Any], *, leaked: tuple[Any, ...] = ()
) -> None:
    """恰好一則 WARNING；它列出回應頂層的每個鍵名稱，且不含回應的任何字串值，也不含 leaked 中的值。"""
    warnings = _warnings(caplog)
    assert len(warnings) == 1, "the unusable expiry was not warned about exactly once"
    for key in body:
        assert key in warnings[0], f"the WARNING does not name the top-level key {key!r}"
    logged = "\n".join(warnings)
    for value in [*_string_values(body), *leaked]:
        assert str(value) not in logged, "the WARNING leaked a response value"


async def _yield_to_loop(times: int = 50) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


async def _login_page(login_url: str) -> tuple[str, str]:
    """以 aiohttp 扮演瀏覽器讀登入網頁：回傳 body 的 data-state 與整頁 HTML。"""
    async with aiohttp.ClientSession(trust_env=False) as session:
        async with session.get(login_url) as response:
            assert response.status == 200, f"the login page answered {response.status}"
            html = await response.text()
    match = _BODY_STATE.search(html)
    assert match is not None, "the login page has no body data-state"
    return match.group(1), html


def _world_mcp(world: Any) -> Any:
    """登入工具與 download_cad（需要登入的工具）註冊到同一個 FastMCP 實例。"""
    mcp = make_auth_mcp(world.stack)
    register_cad_tools(mcp, world.cad, world.stack.server)
    return mcp


async def _world_with_expired_login(world: Any) -> MisumiAuthFake:
    """CAD 世界的 MISUMI 替身（掛在 catalog 角色上，續期與 auth 都走這台）與一筆已到期的保存登入。"""
    misumi = MisumiAuthFake(world.catalog)
    await seed_session(
        world.stack.store,
        session_id=LOGIN_A["sessionId"],
        refresh_token_hash=LOGIN_A["refreshTokenHash"],
        expires_at=world.clock.now() - timedelta(minutes=1),
        user_code=CHECK_A["userCode"],
    )
    return misumi


# ---- T-190 ------------------------------------------------------------------


@pytest.mark.case("T-190")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "elapsed",
    [NEAR_EXPIRY, PAST_EXPIRY],
    ids=["expires-within-five-minutes", "already-expired"],
)
async def test_status_renews_an_expiring_login_when_misumi_accepts_and_reports_the_later_expiry(
    built, data_dir, upstream, misumi_auth, clock, elapsed
):
    stack = await _logged_in(built, data_dir, upstream, clock)
    clock.advance(elapsed)

    result = await _tool(make_auth_mcp(stack), "get_login_status")

    assert result["logged_in"] is True
    assert _as_utc(result["expires_at"]) == _renewed_expiry(clock), (
        "the status did not report the expiry MISUMI granted with the renewal"
    )
    assert upstream.count(REFRESH_PATH) == 1


@pytest.mark.case("T-190")
@pytest.mark.asyncio
async def test_status_reports_logged_out_with_a_login_url_when_misumi_rejects_the_renewal(
    built, data_dir, upstream, misumi_auth, clock
):
    stack = await _logged_in(built, data_dir, upstream, clock)
    clock.advance(PAST_EXPIRY)
    misumi_auth.refresh_grants.clear()  # MISUMI 不再接受這個 refresh hash（400 invalid_token）

    result = await _tool(make_auth_mcp(stack), "get_login_status")

    assert result["logged_in"] is False
    assert result.get("login_url"), "the status offered no login page after the renewal was refused"
    assert result.get("reason") != "expired_unconfirmed", (
        "a refused renewal was reported as unconfirmed instead of logged out"
    )


@pytest.mark.case("T-190")
@pytest.mark.asyncio
async def test_a_login_required_tool_after_a_refused_renewal_asks_for_login_again(world):
    misumi = await _world_with_expired_login(world)
    misumi.refresh_grants.clear()
    mcp = _world_mcp(world)
    await _tool(mcp, "get_login_status")

    result = await _tool(mcp, "download_cad", {"part_number": "CXSL6-10"})

    assert "error" in result
    assert "login" in result["error"], "the error did not tell the agent to call login again"


# ---- T-191 ------------------------------------------------------------------


@pytest.mark.case("T-191")
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connection-refused", "timeout"])
async def test_an_expired_login_whose_renewal_did_not_finish_is_unconfirmed_and_recovers_without_login(
    built, data_dir, upstream, misumi_auth, clock, failure
):
    stack = await _logged_in(built, data_dir, upstream, clock)
    clock.advance(PAST_EXPIRY)
    saved = await _stored(stack)
    if failure == "connection-refused":
        offline = _stack(built, data_dir, upstream.url(""), clock, roles=unreachable_roles("mauth"))
    else:
        misumi_auth.refresh_stalled = True
        offline = _stack(built, data_dir, upstream.url(""), clock, http_total_timeout_seconds=0.5)

    result = await _tool(make_auth_mcp(offline), "get_login_status")

    assert result["logged_in"] is False
    assert result.get("reason") == "expired_unconfirmed"
    assert result.get("login_url"), (
        "no login page URL was offered while the renewal was unconfirmed"
    )
    assert result.get("message"), "no explanation was given while the renewal was unconfirmed"
    assert _as_utc(result["expires_at"]) == saved.expires_at, (
        "the status did not report the saved (already passed) expiry"
    )
    after_failure = await _stored(offline)
    assert (
        after_failure.session_id,
        after_failure.refresh_token_hash,
        after_failure.expires_at,
    ) == (
        saved.session_id,
        saved.refresh_token_hash,
        saved.expires_at,
    ), "the stored session changed although the renewal never reached MISUMI"

    misumi_auth.refresh_stalled = False
    back_online = _stack(built, data_dir, upstream.url(""), clock)
    recovered = await _tool(make_auth_mcp(back_online), "get_login_status")

    assert recovered["logged_in"] is True
    assert _as_utc(recovered["expires_at"]) == _renewed_expiry(clock)
    assert upstream.count(LOGIN_PATH) == 1, (
        "the user had to log in again after the network returned"
    )


# ---- T-192 ------------------------------------------------------------------


@pytest.mark.case("T-192")
@pytest.mark.asyncio
@pytest.mark.parametrize("renewal", ["accepted", "rejected", "unreachable"])
async def test_the_login_page_of_an_expired_login_shows_the_outcome_of_the_renewal(
    built, data_dir, upstream, misumi_auth, clock, renewal
):
    stack = await _logged_in(built, data_dir, upstream, clock)
    clock.advance(PAST_EXPIRY)
    if renewal == "rejected":
        misumi_auth.refresh_grants.clear()
    page_stack = stack
    if renewal == "unreachable":
        page_stack = _stack(
            built, data_dir, upstream.url(""), clock, roles=unreachable_roles("mauth")
        )

    login_url = await asyncio.wait_for(page_stack.server.ensure_started(), WAIT)
    state, html = await asyncio.wait_for(_login_page(login_url), WAIT)

    expected_state = {
        "accepted": "logged-in",
        "rejected": "logged-out",
        "unreachable": "expired-unconfirmed",
    }[renewal]
    assert state == expected_state
    has_password_form = _PASSWORD_FIELD.search(html) is not None
    assert has_password_form == (renewal != "accepted"), (
        "the password form was shown or hidden against the renewal outcome"
    )
    if renewal == "unreachable":
        assert "refresh status is unconfirmed" in html, "the unconfirmed login was not explained on the page"


# ---- T-193 ------------------------------------------------------------------


@pytest.mark.case("T-193")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "elapsed",
    [NEAR_EXPIRY, PAST_EXPIRY],
    ids=["expires-within-five-minutes", "already-expired"],
)
async def test_a_renewal_in_the_observed_shape_keeps_the_login_and_later_tools_send_the_renewed_token(
    built, data_dir, upstream, misumi_auth, clock, elapsed
):
    """續期回應是 REFRESH_OK（實際觀察到的 snake_case 形狀，預設的 fake 回應）。"""
    stack = await _logged_in(built, data_dir, upstream, clock)
    clock.advance(elapsed)
    price = PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    price.by_token[RENEWED_SESSION] = ok(CUSTOMER_FIXTURE)
    mcp = make_price_mcp(stack)

    status = await _tool(mcp, "get_login_status")

    assert status["logged_in"] is True, (
        "MISUMI accepted the renewal, but the login was reported as not logged in"
    )
    assert _as_utc(status["expires_at"]) == _renewed_expiry(clock), (
        "the status did not report the expiry MISUMI granted with the renewal"
    )
    saved = await _stored(stack)
    assert saved is not None, "the saved login was cleared although MISUMI accepted the renewal"
    assert saved.session_id == RENEWED_SESSION, "the renewed session was not kept"
    assert saved.refresh_token_hash == REFRESH_OK["refresh_token_hash"], (
        "the rotated refresh hash was not kept"
    )

    quote = await _tool(
        mcp,
        "get_price",
        {"part_number": "SFJ6-100", "quantities": [1], "brand_code": "MSM1"},
    )

    assert "error" not in quote, f"a login-required tool failed after the renewal: {quote}"
    assert quote.get("price_basis") == "customer", (
        "the login-required tool did not get a customer quote"
    )
    sent = price_requests(upstream)
    assert sent, "the login-required tool sent no request to the price host"
    assert sent[-1].headers.get("authorization") == f"Bearer {RENEWED_SESSION}", (
        "the login-required tool did not send the renewed token"
    )


@pytest.mark.case("T-193")
@pytest.mark.asyncio
async def test_a_second_renewal_sends_the_rotated_hash_the_old_hash_is_refused_and_it_succeeds(
    built, data_dir, upstream, misumi_auth, clock
):
    """第一次續期後，MISUMI 已不再接受原來的 hash；續期後的登入再次到期時，第二次續期送出的是上一次輪替後的
    hash，並同樣成功。第二次續期的回應是測試內改寫的另一組虛構 token 與 hash，以區分「上一次輪替的值」與其他值。
    """
    stack = await _logged_in(built, data_dir, upstream, clock)
    mcp = make_auth_mcp(stack)
    clock.advance(PAST_EXPIRY)
    first = await _tool(mcp, "get_login_status")
    assert first["logged_in"] is True, "the first renewal was not accepted"

    with pytest.raises(AuthRejected):
        await asyncio.wait_for(
            stack.api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
        )

    clock.advance(HOUR - 200)  # 第一次續期後的到期時間還剩 200 秒，進入續期門檻
    second_grant = {
        **REFRESH_OK,
        "access_token": "FIXTURE-ACCESS-TOKEN-REFRESH-A3",
        "access_token_key": "FIXTURE-SESSION-REFRESH-A3",
        "refresh_token": "FIXTURE-REFRESH-TOKEN-A3",
        "refresh_token_hash": "FIXTURE-REFRESH-HASH-A3",
        # 本文由 REFRESH_OK 衍生、只為換 token 與 hash：效期取送出當下的時鐘加 1 小時。
        "expires_in": renewal_expiry(clock.now()),
    }
    misumi_auth.refresh_body = json.dumps(second_grant).encode()

    second = await _tool(mcp, "get_login_status")

    assert second["logged_in"] is True, "the second renewal was not accepted"
    assert _as_utc(second["expires_at"]) == _renewed_expiry(clock), (
        "the second renewal did not report its own expiry"
    )
    sent = [
        parse_qs(record.body.decode("utf-8"))["refreshTokenHash"][0]
        for record in upstream.requests(REFRESH_PATH)
    ]
    assert sent[-1] == REFRESH_OK["refresh_token_hash"], (
        "the second renewal did not send the hash rotated by the first renewal"
    )
    saved = await _stored(stack)
    assert saved.session_id == second_grant["access_token_key"], (
        "the second renewal's session was not saved"
    )
    assert saved.refresh_token_hash == second_grant["refresh_token_hash"], (
        "the second renewal's rotated hash was not saved"
    )


# ---- T-194 ------------------------------------------------------------------


@pytest.mark.case("T-194")
@pytest.mark.asyncio
async def test_status_far_from_expiry_is_logged_in_from_the_local_file_with_no_request_to_misumi(
    built, data_dir, upstream, misumi_auth, clock
):
    stack = await _logged_in(built, data_dir, upstream, clock)
    saved = await _stored(stack)
    clock.advance(HOUR - 1000)  # 還有 1000 秒，遠大於 300 秒的門檻
    sent_before = upstream.count()

    status = await asyncio.wait_for(stack.auth.status(), WAIT)

    assert status.state == LoginState.LOGGED_IN
    assert status.logged_in is True
    assert status.expires_at == saved.expires_at, "the saved expiry was not reported"
    assert upstream.count() == sent_before, "MISUMI received a request for a login far from expiry"


@pytest.mark.case("T-194")
@pytest.mark.asyncio
async def test_expired_session_used_by_concurrent_calls_is_renewed_by_a_single_request(
    built, data_dir, upstream, misumi_auth, clock
):
    stack = await _logged_in(built, data_dir, upstream, clock)
    clock.advance(PAST_EXPIRY)
    gate = asyncio.Event()
    misumi_auth.refresh_gate = gate  # 續期請求停住，讓第二個呼叫有機會在續期進行中加入

    status_call = asyncio.ensure_future(stack.auth.status())
    session_call = asyncio.ensure_future(stack.auth.valid_session())
    await settle_until(lambda: upstream.count(REFRESH_PATH) >= 1)
    await _yield_to_loop()
    gate.set()
    status, session = await asyncio.wait_for(asyncio.gather(status_call, session_call), WAIT)

    assert upstream.count(REFRESH_PATH) == 1, "the concurrent calls each sent their own renewal"
    assert status.state == LoginState.LOGGED_IN
    assert session is not None, "the call that needed a login did not get a valid session"


@pytest.mark.case("T-194")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        pytest.param(NEAR_EXPIRY, LoginState.LOGGED_IN, id="not-yet-expired"),
        pytest.param(PAST_EXPIRY, LoginState.EXPIRED_UNCONFIRMED, id="expired"),
    ],
)
async def test_a_network_error_during_renewal_does_not_raise_and_reports_the_saved_state(
    built, data_dir, upstream, misumi_auth, clock, elapsed, expected
):
    stack = await _logged_in(built, data_dir, upstream, clock)
    saved = await _stored(stack)
    clock.advance(elapsed)
    offline = _stack(built, data_dir, upstream.url(""), clock, roles=unreachable_roles("mauth"))

    status = await asyncio.wait_for(offline.auth.status(), WAIT)

    assert status.state == expected
    assert status.logged_in is (expected == LoginState.LOGGED_IN)
    assert status.expires_at == saved.expires_at, "the saved expiry was not reported"


@pytest.mark.case("T-194")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        pytest.param(NEAR_EXPIRY, LoginState.LOGGED_IN, id="not-yet-expired"),
        pytest.param(PAST_EXPIRY, LoginState.EXPIRED_UNCONFIRMED, id="expired"),
    ],
)
async def test_an_unrecognized_200_renewal_does_not_raise_and_keeps_the_saved_session(
    built, data_dir, upstream, misumi_auth, clock, elapsed, expected
):
    """續期回應是無法辨識的 200（REFRESH_UNKNOWN_SHAPE_FIXTURE，沒有 session 欄）。"""
    stack = await _logged_in(built, data_dir, upstream, clock)
    saved = await _stored(stack)
    clock.advance(elapsed)
    misumi_auth.refresh_fixture = REFRESH_UNKNOWN_SHAPE_FIXTURE

    status = await asyncio.wait_for(stack.auth.status(), WAIT)

    assert upstream.count(REFRESH_PATH) == 1, "the renewal was not attempted"
    assert status.state == expected
    assert status.logged_in is (expected == LoginState.LOGGED_IN)
    assert status.expires_at == saved.expires_at, "the saved expiry was not reported"
    kept = await _stored(stack)
    assert (kept.session_id, kept.refresh_token_hash, kept.expires_at) == (
        saved.session_id,
        saved.refresh_token_hash,
        saved.expires_at,
    ), "session-us.json changed although MISUMI's answer could not be recognized"


@pytest.mark.case("T-194")
@pytest.mark.asyncio
async def test_a_check_failing_after_a_successful_refresh_reports_logged_in_with_the_renewed_expiry(
    built, data_dir, upstream, misumi_auth, clock
):
    await _logged_in(built, data_dir, upstream, clock)
    clock.advance(NEAR_EXPIRY)
    # refresh 送到替身（MISUMI 接受並輪替），接著的 auth/check 在 catalog 角色上連線失敗。
    broken = _stack(built, data_dir, upstream.url(""), clock, roles=unreachable_roles("catalog"))

    status = await asyncio.wait_for(broken.auth.status(), WAIT)

    assert upstream.count(REFRESH_PATH) == 1
    assert status.state == LoginState.LOGGED_IN
    assert status.expires_at == _renewed_expiry(clock), (
        "the status did not report the expiry granted by the successful refresh"
    )


@pytest.mark.case("T-194")
@pytest.mark.asyncio
async def test_a_check_failing_after_a_refresh_logs_the_fixed_warning_and_no_rotated_values(
    built, data_dir, upstream, misumi_auth, clock, caplog
):
    """auth/check 連線失敗而未經確認寫回：記固定文字的 WARNING；log 中沒有輪替後的 token 或 hash 的值。"""
    await _logged_in(built, data_dir, upstream, clock)
    clock.advance(NEAR_EXPIRY)
    broken = _stack(built, data_dir, upstream.url(""), clock, roles=unreachable_roles("catalog"))
    caplog.set_level(logging.DEBUG)

    await asyncio.wait_for(broken.auth.status(), WAIT)

    assert upstream.count(REFRESH_PATH) == 1
    assert UNCONFIRMED_WARNING in _warnings(caplog), (
        "the unconfirmed write-back was not logged with the fixed WARNING text"
    )
    for value in ROTATED_VALUES:
        assert value not in caplog.text, "a rotated token or refresh hash was written to the log"


@pytest.mark.case("T-194")
@pytest.mark.asyncio
async def test_a_refused_renewal_reports_logged_out(built, data_dir, upstream, misumi_auth, clock):
    stack = await _logged_in(built, data_dir, upstream, clock)
    clock.advance(PAST_EXPIRY)
    misumi_auth.refresh_grants.clear()

    status = await asyncio.wait_for(stack.auth.status(), WAIT)

    assert status.state == LoginState.LOGGED_OUT
    assert status.logged_in is False


@pytest.mark.case("T-194")
@pytest.mark.asyncio
async def test_a_busy_state_file_makes_status_raise_state_busy(built, data_dir, upstream, clock):
    """另一個行程長時間持有資料目錄的狀態鎖（locks/session-us.lock）：狀態鎖逾時後 raise StateBusy。

    鎖由 filelock 的另一個控制代碼持有，效果與另一個 misumi-mcp 行程相同（設計的錯誤情境 17）。
    """
    stack = _stack(
        built,
        data_dir,
        upstream.url(""),
        clock,
        http_total_timeout_seconds=0.5,
        state_lock_timeout_seconds=1.2,  # 大於 2 × (0.5 + 0)，設定檢查會接受
    )
    holder = FileLock(str(data_dir / "locks" / "session-us.lock"))
    holder.acquire()
    try:
        with pytest.raises(StateBusy):
            await asyncio.wait_for(stack.auth.status(), WAIT)
    finally:
        holder.release()


# ---- T-195 ------------------------------------------------------------------


@pytest.mark.case("T-195")
@pytest.mark.asyncio
async def test_a_200_in_the_observed_snake_case_shape_gives_the_grant_from_its_snake_case_keys(
    built, data_dir, upstream, misumi_auth, clock
):
    api = _stack(built, data_dir, upstream.url(""), clock).api

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.session_id == REFRESH_OK["access_token_key"], (
        "the session was not taken from access_token_key"
    )
    assert grant.refresh_token_hash == REFRESH_OK["refresh_token_hash"], (
        "the refresh hash was not taken from refresh_token_hash"
    )
    assert grant.expires_in == HOUR, (
        "MISUMI's expiry timestamp (sent with its Date) was not read as one hour"
    )
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
async def test_a_200_in_the_camel_case_shape_is_accepted_with_the_same_grant(
    built, data_dir, upstream, misumi_auth, clock
):
    misumi_auth.refresh_fixture = REFRESH_CAMEL_FIXTURE
    camel = json.loads(read_fixture(REFRESH_CAMEL_FIXTURE))
    api = _stack(built, data_dir, upstream.url(""), clock).api

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.session_id == camel["accessTokenKey"]
    assert grant.refresh_token_hash == camel["refreshTokenHash"]
    assert grant.expires_in == camel["expiresIn"]
    assert type(grant.expires_in) is int


@pytest.mark.case("T-195")
@pytest.mark.asyncio
async def test_a_200_without_a_session_field_is_an_upstream_error_warned_with_key_names_only(
    built, data_dir, upstream, misumi_auth, clock, caplog
):
    """續期 200 的本文是 REFRESH_UNKNOWN_SHAPE_FIXTURE（虛構的鍵與值，沒有 session 欄）。"""
    misumi_auth.refresh_fixture = REFRESH_UNKNOWN_SHAPE_FIXTURE
    body = json.loads(read_fixture(REFRESH_UNKNOWN_SHAPE_FIXTURE))
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    with pytest.raises(UpstreamError) as caught:
        await asyncio.wait_for(api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT)

    assert not isinstance(caught.value, AuthRejected), (
        "an unrecognized body was treated as MISUMI refusing the login"
    )
    warnings = _warnings(caplog)
    assert len(warnings) == 1, "the unrecognized renewal body was not warned about exactly once"
    for key in body:
        assert key in warnings[0], f"the WARNING does not name the top-level key {key!r}"
    logged = "\n".join(warnings)
    for value in _string_values(body):
        assert value not in logged, "the WARNING leaked a response value"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_value",
    [pytest.param("", id="empty-string"), pytest.param(12345, id="not-a-string")],
)
async def test_an_empty_or_non_string_session_field_counts_as_missing_and_is_an_upstream_error_warned(
    built, data_dir, upstream, clock, caplog, session_value
):
    """session 欄的值是空字串或不是字串時視同沒有：UpstreamError，並記同樣只含頂層鍵名稱的 WARNING。"""
    body = {
        "access_token_key": session_value,
        "refresh_token_hash": "FIXTURE-REFRESH-HASH-EMPTY-KEY",
        "expires_in": 3600,
    }
    upstream.route(
        "POST",
        REFRESH_PATH,
        Reply(status=200, body=json.dumps(body).encode(), headers=JSON_HEADERS),
    )
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    with pytest.raises(UpstreamError) as caught:
        await asyncio.wait_for(
            api.auth_refresh("FIXTURE-REFRESH-HASH-EMPTY-KEY", now=clock.now()), WAIT
        )

    assert not isinstance(caught.value, AuthRejected)
    warnings = _warnings(caplog)
    assert len(warnings) == 1, "the empty or non-string session field was not warned about once"
    for key in body:
        assert key in warnings[0], f"the WARNING does not name the top-level key {key!r}"
    logged = "\n".join(warnings)
    for value in _string_values(body):
        assert value not in logged, "the WARNING leaked a response value or a refresh hash"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            {"access_token_key": "FIXTURE-SESSION-NO-HASH", "expires_in": 3600},
            id="observed-keys",
        ),
        pytest.param(
            {"accessTokenKey": "FIXTURE-SESSION-NO-HASH", "expiresIn": 3600},
            id="camel-keys",
        ),
    ],
)
async def test_an_access_token_without_a_refresh_hash_is_an_upstream_error_warned_with_key_names_only(
    built, data_dir, upstream, clock, caplog, body
):
    """有 session 欄而兩種 refresh hash 欄都沒有：UpstreamError，並記只含頂層鍵名稱的 WARNING（不含值）。"""
    upstream.route(
        "POST",
        REFRESH_PATH,
        Reply(status=200, body=json.dumps(body).encode(), headers=JSON_HEADERS),
    )
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    with pytest.raises(UpstreamError) as caught:
        await asyncio.wait_for(
            api.auth_refresh("FIXTURE-REFRESH-HASH-UNUSED", now=clock.now()), WAIT
        )

    assert not isinstance(caught.value, AuthRejected)
    warnings = _warnings(caplog)
    assert len(warnings) == 1, "the missing refresh hash field was not warned about once"
    for key in body:
        assert key in warnings[0], f"the WARNING does not name the top-level key {key!r}"
    logged = "\n".join(warnings)
    for value in [*_string_values(body), "FIXTURE-REFRESH-HASH-UNUSED"]:
        assert value not in logged, "the WARNING leaked a response value or a refresh hash"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expiry",
    [
        pytest.param(_NO_EXPIRY, id="no-expiry-field"),
        pytest.param(True, id="boolean"),
        pytest.param("soon", id="non-numeric-string"),
        pytest.param(90000, id="over-one-day"),
        pytest.param(86401, id="just-over-one-day"),
        pytest.param(599, id="just-under-ten-minutes"),
        pytest.param(1, id="one-second"),
        pytest.param(0, id="zero"),
        pytest.param(-1, id="negative"),
    ],
)
async def test_an_unusable_or_missing_expiry_is_one_hour_with_one_warning_naming_key_names(
    built, data_dir, upstream, misumi_auth, clock, caplog, expiry
):
    """session 與 refresh hash 都有，效期欄不存在或不能用：效期取 3600 秒，並記一則只含鍵名稱的 WARNING。

    效期超過一天的 90000 是測試內改寫的 REFRESH_OK（expires_in）；沒有效期欄是 REFRESH_NO_EXPIRY_FIXTURE。
    """
    body = _renewal_body(expiry)
    misumi_auth.refresh_body = json.dumps(body).encode()
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.session_id == body["access_token_key"]
    assert grant.refresh_token_hash == body["refresh_token_hash"]
    assert grant.expires_in == 3600, "an unusable expiry was not replaced by one hour"
    assert type(grant.expires_in) is int
    warnings = _warnings(caplog)
    assert len(warnings) == 1, "the unusable expiry was not warned about exactly once"
    for key in body:
        assert key in warnings[0], f"the WARNING does not name the top-level key {key!r}"
    logged = "\n".join(warnings)
    for value in _string_values(body):
        assert value not in logged, "the WARNING leaked a response value"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expiry",
    [
        pytest.param(600, id="lower-bound"),
        pytest.param(3600, id="one-hour"),
        pytest.param(86400, id="upper-bound"),
    ],
)
async def test_a_usable_expiry_at_the_bounds_is_accepted_as_it_is_with_no_warning(
    built, data_dir, upstream, misumi_auth, clock, caplog, expiry
):
    """效期 600 與 86400 秒（範圍的兩端，包含在內；以及 3600）照原值接受，不記 WARNING。
    效期 1 與 599 不在範圍內，見 test_an_unusable_or_missing_expiry_is_one_hour_with_one_warning_naming_key_names。
    """
    misumi_auth.refresh_body = json.dumps(_renewal_body(expiry)).encode()
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.expires_in == expiry, "the usable expiry was not taken as it is"
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"
    assert _warnings(caplog) == [], "a usable expiry was warned about"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
async def test_a_numeric_string_expiry_is_read_as_seconds_and_the_grant_carries_an_integer(
    built, data_dir, upstream, misumi_auth, clock, caplog
):
    """效期是只含數字的字串（"1800"，與預設值不同）時以秒解讀；LoginGrant.expires_in 仍是整數，不記 WARNING。"""
    misumi_auth.refresh_body = json.dumps(_renewal_body("1800")).encode()
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.expires_in == 1800, "the numeric-string expiry was not read as seconds"
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"
    assert _warnings(caplog) == [], "a numeric-string expiry was warned about"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
async def test_a_400_invalid_token_is_still_auth_rejected_with_the_observed_shape_in_place(
    built, data_dir, upstream, misumi_auth, clock
):
    misumi_auth.refresh_grants.clear()  # MISUMI 不接受任何 refresh hash（400 invalid_token）
    api = _stack(built, data_dir, upstream.url(""), clock).api

    with pytest.raises(AuthRejected) as rejected:
        await asyncio.wait_for(api.auth_refresh("FIXTURE-REFRESH-UNKNOWN", now=clock.now()), WAIT)

    assert type(rejected.value) is AuthRejected


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize("as_text", [False, True], ids=["integer", "digit-string"])
async def test_a_timestamp_one_hour_ahead_without_a_date_header_is_one_hour_with_no_warning(
    clock, caplog, as_text
):
    """回應沒有 Date 標頭（經只實作 request 的替身取得）：效期是 now 加 3600 秒的時間戳，整數或只含數字的字串，
    都以傳入的 now 換算成 3600 秒，不記 WARNING。"""
    stamp = renewal_expiry(clock.now())
    api = _dateless_api({**REFRESH_OK, "expires_in": str(stamp) if as_text else stamp})
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.expires_in == HOUR, "a timestamp one hour ahead was not read as one hour"
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"
    assert _warnings(caplog) == [], "a usable timestamp expiry was warned about"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(-60, id="already-passed"),
        pytest.param(300, id="under-ten-minutes"),
        pytest.param(86400 + 1, id="over-one-day"),
    ],
)
async def test_a_timestamp_outside_ten_minutes_to_one_day_without_a_date_header_is_one_hour_with_one_warning(
    clock, caplog, offset
):
    """回應沒有 Date 標頭：已經過去、離 now 不到 600 秒、超過 now 加 86400 秒的時間戳都取 3600 秒，
    並記一則只列回應頂層鍵名稱的 WARNING（不含值，也不含時間戳本身）。"""
    stamp = int(clock.now().timestamp()) + offset
    body = {**REFRESH_OK, "expires_in": stamp}
    api = _dateless_api(body)
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.expires_in == HOUR, "an unusable timestamp was not replaced by one hour"
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"
    _assert_one_warning_naming_keys_only(caplog, body, leaked=(stamp,))


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(600, id="lower-bound"),
        pytest.param(86400, id="upper-bound"),
    ],
)
async def test_a_timestamp_at_ten_minutes_or_one_day_without_a_date_header_is_taken_as_it_is(
    clock, caplog, offset
):
    """範圍兩端（now 加 600 秒與 now 加 86400 秒）的時間戳有效：效期照原值（600 或 86400 秒）接受，不記 WARNING。"""
    api = _dateless_api({**REFRESH_OK, "expires_in": int(clock.now().timestamp()) + offset})
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.expires_in == offset, (
        "a timestamp at the edge of the window was not taken as its seconds"
    )
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"
    assert _warnings(caplog) == [], "a timestamp at the edge of the window was warned about"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "local_offset",
    [
        pytest.param(1800, id="local-clock-ahead"),
        pytest.param(-1800, id="local-clock-behind"),
    ],
)
async def test_a_timestamp_is_counted_from_the_date_header_not_from_the_local_clock(
    built, data_dir, upstream, misumi_auth, clock, caplog, local_offset
):
    """MISUMI 回應的 Date 與時間戳同屬 MISUMI 的時間。傳入的 now（本機時鐘）與 Date 差 1800 秒時，
    效期仍是 Date 加 3600 秒換算的 3600 秒，不記 WARNING。"""
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(
            LOGIN_A["refreshTokenHash"], now=clock.now() + timedelta(seconds=local_offset)
        ),
        WAIT,
    )

    assert grant.expires_in == HOUR, (
        "the expiry was counted from the local clock instead of the Date header"
    )
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"
    assert _warnings(caplog) == [], "a skewed local clock was warned about"


@pytest.mark.case("T-195")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("offset", "local_offset"),
    [
        # 離 Date 已經過去。傳入的 now 比 Date 慢 1800 秒時，以 now 換算會是 1740 秒（有效），以 Date 換算是無效。
        pytest.param(-60, -1800, id="already-passed"),
        # 離 Date 不到 600 秒。now 比 Date 慢 1800 秒時，以 now 換算會是 2100 秒（有效），以 Date 換算是無效。
        pytest.param(300, -1800, id="under-ten-minutes"),
        # 超過 Date 加 86400 秒。now 比 Date 快 1800 秒時，以 now 換算會是 84601 秒（有效），以 Date 換算是無效。
        pytest.param(86400 + 1, 1800, id="over-one-day"),
    ],
)
async def test_a_timestamp_outside_the_window_measured_from_the_date_header_is_one_hour_with_one_warning(
    built, data_dir, upstream, misumi_auth, clock, caplog, offset, local_offset
):
    """MISUMI 回應帶 Date 標頭：範圍以 Date 為基準，不是 now。傳入的 now 與 Date 相差 local_offset 秒，
    所以以 now 換算的話這些時間戳會落在範圍內；實際上它們離 Date 已經過去、不到 600 秒、或超過一天，
    都取 3600 秒，並記一則只列頂層鍵名稱的 WARNING。"""
    date = clock.now()
    stamp = int(date.timestamp()) + offset
    misumi_auth.refresh_body = renewal_body(date, expires_in=stamp)
    body = json.loads(misumi_auth.refresh_body)
    api = _stack(built, data_dir, upstream.url(""), clock).api
    caplog.set_level(logging.WARNING)

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=date + timedelta(seconds=local_offset)),
        WAIT,
    )

    assert grant.expires_in == HOUR, "an unusable timestamp was not replaced by one hour"
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"
    _assert_one_warning_naming_keys_only(caplog, body, leaked=(stamp,))


@pytest.mark.case("T-195")
@pytest.mark.asyncio
async def test_a_timestamp_with_an_unparseable_date_header_is_counted_from_the_local_now(
    built, data_dir, upstream, misumi_auth, clock
):
    """Date 標頭無法解析時退回以傳入的 now 換算：時間戳是 now 加 1800 秒，效期是 1800 秒。
    1800 不是預設的 3600，所以退回的預設值無法通過這個測試。沒有規定這時要不要記 WARNING，這裡不斷言 WARNING。"""
    misumi_auth.refresh_date = "not-a-date"
    stamp = int(clock.now().timestamp()) + 1800
    misumi_auth.refresh_body = renewal_body(clock.now(), expires_in=stamp)
    api = _stack(built, data_dir, upstream.url(""), clock).api

    grant = await asyncio.wait_for(
        api.auth_refresh(LOGIN_A["refreshTokenHash"], now=clock.now()), WAIT
    )

    assert grant.expires_in == 1800, "an unparseable Date did not fall back to the local now"
    assert type(grant.expires_in) is int, "a successful grant carried a non-integer expiry"


# ---- T-196 ------------------------------------------------------------------


@pytest.mark.case("T-196")
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["renewal-rejected", "renewal-unreachable"])
async def test_get_price_with_an_expired_saved_login_never_falls_back_to_an_anonymous_quote(
    built, data_dir, upstream, misumi_auth, clock, failure
):
    PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    stack = _stack(built, data_dir, upstream.url(""), clock)
    await seed_logged_in(stack, clock)
    clock.advance(PAST_EXPIRY)
    if failure == "renewal-rejected":
        misumi_auth.refresh_grants.clear()
    else:
        stack = _stack(built, data_dir, upstream.url(""), clock, roles=unreachable_roles("mauth"))

    result = await _tool(
        make_price_mcp(stack),
        "get_price",
        {"part_number": "SFJ6-100", "quantities": [1], "brand_code": "MSM1"},
    )

    assert "error" in result, "an expired saved login produced a quote instead of an error"
    assert "price_basis" not in result
    anonymous = [
        record for record in price_requests(upstream) if "authorization" not in record.headers
    ]
    assert anonymous == [], "the price host received an anonymous request for a saved login"
    if failure == "renewal-rejected":
        assert "login" in result["error"], "a refused renewal did not ask for login again"
    else:
        assert "host" in result, "an unreachable renewal did not report the upstream failure"


# ---- T-197 ------------------------------------------------------------------


@pytest.mark.case("T-197")
@pytest.mark.asyncio
async def test_login_tool_reports_not_logged_in_when_an_expired_login_could_not_be_renewed(
    built, data_dir, upstream, misumi_auth, clock
):
    await _logged_in(built, data_dir, upstream, clock)
    clock.advance(PAST_EXPIRY)
    offline = _stack(built, data_dir, upstream.url(""), clock, roles=unreachable_roles("mauth"))

    result = await _tool(make_auth_mcp(offline), "login")

    assert result["logged_in"] is False, (
        "the login tool reported an expired, unconfirmed login as logged in"
    )


@pytest.mark.case("T-197")
@pytest.mark.asyncio
async def test_status_with_the_login_port_taken_gives_one_message_expiry_first_then_page_unavailable(
    built, data_dir, upstream, misumi_auth, clock
):
    await _logged_in(built, data_dir, upstream, clock)
    clock.advance(PAST_EXPIRY)
    occupant = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # 另一個程式占用了登入頁要用的埠（並且正在監聽），與 T-129 相同。
        occupant.bind(("127.0.0.1", 0))
        occupant.listen(1)
        port = occupant.getsockname()[1]
        offline = _stack(
            built,
            data_dir,
            upstream.url(""),
            clock,
            roles=unreachable_roles("mauth"),
            auth_bind_port=port,
            auth_base_url="https://relay.example.test",
        )
        status = await _tool(make_auth_mcp(offline), "get_login_status")
    finally:
        occupant.close()

    assert status["logged_in"] is False
    assert status.get("reason") == "expired_unconfirmed", (
        "the expired, unconfirmed login was not reported as such"
    )
    assert status["login_url"] is None, (
        "a login address was returned although the page did not start"
    )
    message = status.get("message")
    assert isinstance(message, str) and message.strip(), "the status did not carry one message"
    expired_at = message.find("session expired")
    unavailable_at = message.find("could not start")
    assert expired_at != -1, "the message does not explain that the login has expired"
    assert unavailable_at != -1, "the message does not explain that the login page did not start"
    assert expired_at < unavailable_at, (
        "the page-unavailable explanation comes before the expiry explanation"
    )


# ---- T-199 ------------------------------------------------------------------


@pytest.mark.case("T-199")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [pytest.param(400, id="400-without-error-list"), pytest.param(401, id="401")],
)
async def test_a_renewed_token_that_auth_check_refuses_clears_the_login_and_asks_for_login_again(
    world, data_dir, refusal
):
    """MISUMI 接受續期，但 auth/check 以續期後的 token 回 400（沒有 errorList）或 401：登入被清除。"""
    misumi = await _world_with_expired_login(world)
    misumi.check_after_refresh_status = refusal
    mcp = _world_mcp(world)

    status = await _tool(mcp, "get_login_status")

    assert status["logged_in"] is False, "the login survived MISUMI refusing the renewed token"
    assert status.get("reason") != "expired_unconfirmed", (
        "a refused renewed token was reported as unconfirmed"
    )
    assert await _stored(world.stack) is None, (
        "the saved login was not cleared after MISUMI refused the renewed token"
    )
    for path in data_dir.rglob("*"):
        if path.is_file() and path.parent.name != "locks":
            assert RENEWED_SESSION.encode("utf-8") not in path.read_bytes(), (
                f"the renewed token was written to the data directory ({path.name})"
            )
    result = await _tool(mcp, "download_cad", {"part_number": "CXSL6-10"})

    assert "error" in result
    assert "login" in result["error"], "the error did not tell the agent to call login again"
