"""登入網頁的狀態、密碼說明、成功後的關閉，以及伺服器端的契約（T-183 至 T-187）。

以 aiohttp 的 client 扮演真人的瀏覽器：讀 HTML 的標記（body 的 data-state 與 data-auto-close-ms、login-result 的
data-outcome、terms-result、password-notice、plain-http-warning、relogin），依表單與連結送出或前往。
relogin 控制以它的 href（相對於目前頁面的網址）前往，不依賴字面的查詢字串。
page.js 只驗證它的提供方式與 header，不在瀏覽器中執行；它的行為在 Phase 10 由真人確認。
MISUMI 登入替身（misumi_auth fixture）回應帳密與 session；條款紀錄寫入失敗與讀不到登入狀態，都以另一個行程持有
狀態檔的鎖造成，並把鎖的逾時設得很小。
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, AsyncIterator, Mapping
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import aiohttp
import pytest

from fakes import closed_loopback_base, make_auth_stack, settings_for
from fakes.misumi_auth import (
    ACCOUNT_A_ID,
    ACCOUNT_A_PASSWORD,
    CHECK_A,
    JSON_HEADERS,
    LOGIN_PATH,
    WRONG_PASSWORD,
    misumi_hosts,
)
from fakes.price import seed_logged_in
from fakes.processes import Child, new_event, wait_for_event
from fakes.upstream import Reply
from misumi_mcp.auth.terms import TERMS_CATALOG

WAIT = 10  # 單一呼叫的牆鐘上限（秒）；只用來避免測試卡住，不是被測的行為。
# 設定要求 state_lock_timeout 大於 2 × (HTTP 總逾時 + 請求間隔)；HTTP 總逾時縮小後，鎖的逾時仍能很短。
SHORT_LOCK_OVERRIDES = {"state_lock_timeout_seconds": 4.5, "http_total_timeout_seconds": 2.0}
SESSION_LOCK = ("session-us.lock", "session-us.json")
TERMS_LOCK = ("terms-us.lock", "terms-us.json")
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "source",
        "track",
        "wbr",
    }
)


# ---- 頁面的讀取（模擬瀏覽器看到的結構） ------------------------------------------


class _Dom(HTMLParser):
    """body 的屬性、有 id 的元素（屬性與文字）、表單、輸入欄位、所有標籤與可見文字。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.body: dict[str, str] = {}
        self.ids: dict[str, dict[str, Any]] = {}
        self.forms: list[dict[str, str]] = []
        self.inputs: list[dict[str, str]] = []
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.text = ""
        self._texts: list[str] = []
        self._open: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        self.tags.append((tag, values))
        if tag == "body":
            self.body = values
        elif tag == "form":
            self.forms.append(values)
        elif tag == "input":
            self.inputs.append(values)
        if tag in _VOID_TAGS:
            self._remember(tag, values, "")
        else:
            self._open.append({"tag": tag, "attrs": values, "text": []})

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index]["tag"] == tag:
                closed = self._open[index:]
                del self._open[index:]
                for element in closed:
                    self._remember(element["tag"], element["attrs"], "".join(element["text"]))
                return

    def handle_data(self, data: str) -> None:
        self._texts.append(data)
        for element in self._open:
            element["text"].append(data)

    def _remember(self, tag: str, attrs: dict[str, str], text: str) -> None:
        element_id = attrs.get("id")
        if element_id:
            self.ids[element_id] = {
                "tag": tag,
                "attrs": attrs,
                "text": " ".join(text.split()),
            }

    def close(self) -> None:
        super().close()
        self.text = " ".join("".join(self._texts).split())


@dataclass
class Page:
    url: str
    status: int
    headers: Mapping[str, str]
    body: str
    dom: _Dom

    @property
    def state(self) -> str | None:
        return self.dom.body.get("data-state")

    @property
    def auto_close_ms(self) -> str | None:
        return self.dom.body.get("data-auto-close-ms")

    @property
    def has_password_field(self) -> bool:
        return any(field.get("type", "").lower() == "password" for field in self.dom.inputs)

    def has(self, element_id: str) -> bool:
        return element_id in self.dom.ids

    def attr(self, element_id: str, name: str) -> str | None:
        return self.dom.ids.get(element_id, {}).get("attrs", {}).get(name)

    def text_of(self, element_id: str) -> str:
        return self.dom.ids.get(element_id, {}).get("text", "")

    def outcome(self) -> str | None:
        return self.attr("login-result", "data-outcome")

    def checkbox_values(self) -> list[str]:
        return [
            field.get("value") or "on"
            for field in self.dom.inputs
            if field.get("type", "").lower() == "checkbox" and field.get("name") == "terms"
        ]

    def input_value(self, name: str) -> str | None:
        for field in self.dom.inputs:
            if field.get("name") == name:
                return field.get("value", "")
        return None


def _page(url: str, status: int, headers: Mapping[str, str], body: str) -> Page:
    dom = _Dom()
    dom.feed(body)
    dom.close()
    return Page(url=url, status=status, headers=headers, body=body, dom=dom)


async def _bounded(awaitable: Any) -> Any:
    return await asyncio.wait_for(awaitable, WAIT)


@contextlib.asynccontextmanager
async def _client() -> AsyncIterator[aiohttp.ClientSession]:
    # trust_env=False：不讓開發機的 proxy 環境變數把請求送到別處。
    async with aiohttp.ClientSession(trust_env=False) as session:
        yield session


async def _request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    pairs: list[tuple[str, str]] | None = None,
    headers: Mapping[str, str] | None = None,
) -> Page:
    kwargs: dict[str, Any] = {"headers": dict(headers or {}), "allow_redirects": False}
    if pairs is not None:
        kwargs["data"] = urlencode(pairs)
        kwargs["headers"]["Content-Type"] = "application/x-www-form-urlencoded"
    async with session.request(method, url, **kwargs) as response:
        body = await response.text()
        return _page(url, response.status, response.headers, body)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _fetch_headers(origin: str) -> dict[str, str]:
    """瀏覽器的 fetch 送出的 header（同源、CORS 模式的 POST）。"""
    return {"Origin": origin, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"}


async def _submit(
    session: aiohttp.ClientSession,
    page: Page,
    *,
    login_id: str | None,
    password: str | None,
    tick_terms: bool,
    via_fetch_from: str | None = None,
) -> Page:
    """依頁面上的表單送出：login_id 與 password 由測試填入（None 表示不送出該欄位），terms 全部勾選或都不勾。

    via_fetch_from 不為 None 時，送出時附上瀏覽器 fetch 會送的 header，origin 為這個值。
    """
    action = page.dom.forms[0].get("action", "login") if page.dom.forms else "login"
    pairs: list[tuple[str, str]] = []
    if login_id is not None:
        pairs.append(("login_id", login_id))
    if password is not None:
        pairs.append(("password", password))
    if tick_terms:
        pairs.extend(("terms", value) for value in page.checkbox_values())
    headers = _fetch_headers(via_fetch_from) if via_fetch_from is not None else None
    return await _request(session, "POST", urljoin(page.url, action), pairs=pairs, headers=headers)


async def _follow_relogin(session: aiohttp.ClientSession, page: Page) -> Page:
    """依 id="relogin" 連結的 href（相對於目前頁面的網址）前往。"""
    href = page.attr("relogin", "href")
    assert href is not None, f"no relogin control on the {page.state!r} page"
    return await _request(session, "GET", urljoin(page.url, href))


def _local(page_url: str, port: int | None) -> str:
    """登入網頁在本機的網址：同一個一次性識別路徑。port 為 None（沒有綁定埠的設定）時就是 page_url 本身。"""
    if port is None:
        return page_url if page_url.endswith("/") else page_url + "/"
    path = urlsplit(page_url).path
    if not path.endswith("/"):
        path += "/"
    return f"http://127.0.0.1:{port}{path}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _stack(
    built: Any,
    data_dir: Path,
    upstream: Any,
    clock: Any,
    *,
    port: int | None,
    misumi_base: str | None = None,
    **overrides: object,
) -> Any:
    """依正式的組裝順序建立登入元件。

    port 不為 None 時綁定那個埠；auth_base_url 未另外指定時用它的 loopback 網址（設定要求兩者一起出現）。
    port 為 None 時沒有綁定埠也沒有 base URL，登入網頁的網址由 ensure_started 決定。
    MISUMI 角色指向 misumi_base（預設是替身伺服器）。
    """
    values: dict[str, object] = {
        name: value for name, value in overrides.items() if value is not None
    }
    if port is not None:
        values["auth_bind_port"] = port
        values.setdefault("auth_base_url", f"http://127.0.0.1:{port}")
    settings = settings_for(
        data_dir,
        host_overrides=misumi_hosts(misumi_base or upstream.url("")),
        **values,
    )
    return make_auth_stack(built, settings, clock)


async def _open(session: aiohttp.ClientSession, page_url: str, port: int) -> Page:
    return await _request(session, "GET", _local(page_url, port))


# ---- 狀態檔的鎖被另一個行程占住 -------------------------------------------------


async def _hold_state_lock(
    data_dir: str, lock_name: str, state_name: str, ready: Any, release: Any
) -> str:
    """子行程：取得狀態檔的鎖並持有，直到父行程設定 release。"""
    from fakes import make_state

    state = make_state(Path(data_dir), state_name, lock_name, 60.0)
    async with state.locked():
        ready.set()
        await wait_for_event(release, 60.0)
    return "released"


@contextlib.asynccontextmanager
async def _state_held_by_another_process(
    data_dir: Path, lock_name: str, state_name: str
) -> AsyncIterator[None]:
    ready, release = new_event(), new_event()
    holder = Child(_hold_state_lock, str(data_dir), lock_name, state_name, ready, release).start()
    try:
        await wait_for_event(ready)
        yield
    finally:
        release.set()
        assert await holder.result() == "released"


# ---- T-183：已登入時的頁面與補同意條款 --------------------------------------------


@pytest.mark.case("T-183")
@pytest.mark.asyncio
async def test_a_logged_in_page_shows_expiry_and_no_password_form_until_relogin_is_followed(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    await seed_logged_in(stack, clock)

    async with _client() as session:
        logged_in = await _open(session, page_url, port)
        assert logged_in.state == "logged-in"
        assert not logged_in.has_password_field, "a logged-in page offered the password form"
        assert "Signed in" in logged_in.dom.text and "expires" in logged_in.dom.text
        relogin = await _follow_relogin(session, logged_in)
        assert relogin.state == "relogin"
        assert relogin.has_password_field, "the relogin control did not reveal the password form"

        wrong = await _submit(
            session, relogin, login_id=ACCOUNT_A_ID, password=WRONG_PASSWORD, tick_terms=True
        )
        assert wrong.state == "login-failed"
        assert await _bounded(stack.terms.accepted(CHECK_A["userCode"])) == frozenset(), (
            "a wrong password with ticked terms recorded consent"
        )

        logins_before = upstream.count(LOGIN_PATH)
        missing = await _submit(
            session, wrong, login_id=ACCOUNT_A_ID, password=None, tick_terms=True
        )
        assert missing.state == "login-failed"
        assert upstream.count(LOGIN_PATH) == logins_before, (
            "a submission without a password reached MISUMI"
        )
        assert await _bounded(stack.terms.accepted(CHECK_A["userCode"])) == frozenset(), (
            "a submission without a password recorded consent"
        )

        ok = await _submit(
            session, missing, login_id=ACCOUNT_A_ID, password=ACCOUNT_A_PASSWORD, tick_terms=True
        )
        assert ok.state == "login-ok"

    assert await _bounded(stack.terms.accepted(CHECK_A["userCode"])) == frozenset(TERMS_CATALOG), (
        "the correct password with ticked terms did not record consent"
    )


# ---- T-184：登入網頁的狀態 --------------------------------------------------------


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_a_logged_out_page_shows_the_login_form_and_the_not_logged_in_status(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        page = await _open(session, page_url, port)

    assert page.state == "logged-out"
    assert page.has_password_field
    assert "Not signed in" in page.dom.text


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_a_correct_password_shows_logged_in_with_expiry_and_no_password_field(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        result = await _submit(
            session, form, login_id=ACCOUNT_A_ID, password=ACCOUNT_A_PASSWORD, tick_terms=False
        )

    assert result.status == 200
    assert result.state == "login-ok"
    assert result.outcome() == "ok"
    assert not result.has_password_field
    assert "Signed in" in result.dom.text and "expires" in result.dom.text


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_a_wrong_password_is_invalid_credentials_keeps_the_account_and_blanks_the_password(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        logins_before = upstream.count(LOGIN_PATH)
        result = await _submit(
            session, form, login_id=ACCOUNT_A_ID, password=WRONG_PASSWORD, tick_terms=False
        )

    assert upstream.count(LOGIN_PATH) == logins_before + 1
    assert result.state == "login-failed"
    assert result.outcome() == "invalid_credentials"
    assert "login ID or password was not accepted" in result.text_of("login-result")
    assert result.input_value("login_id") == ACCOUNT_A_ID, "the account was not kept"
    assert (result.input_value("password") or "") == "", "the password field was not blank"
    assert result.has_password_field


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_a_misumi_error_is_failed_with_the_reason_and_differs_from_a_wrong_password(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    upstream.route(
        "POST",
        LOGIN_PATH,
        Reply(
            status=500,
            body=b'{"errorList":[{"errorCode":"FIXTURE-500","errorMessage":"fixture"}]}',
            headers=JSON_HEADERS,
        ),
    )
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        result = await _submit(
            session, form, login_id=ACCOUNT_A_ID, password=ACCOUNT_A_PASSWORD, tick_terms=False
        )

    assert result.state == "login-failed"
    assert result.outcome() == "failed"
    assert "Sign-in did not complete" in result.text_of("login-result")
    assert "login ID or password was not accepted" not in result.text_of("login-result")


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_a_connection_failure_to_misumi_is_failed_too(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port, misumi_base=closed_loopback_base())
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        result = await _submit(
            session, form, login_id=ACCOUNT_A_ID, password=ACCOUNT_A_PASSWORD, tick_terms=False
        )

    assert result.state == "login-failed"
    assert result.outcome() == "failed"
    assert "login ID or password was not accepted" not in result.text_of("login-result")


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_a_failed_login_while_logged_in_keeps_the_saved_login_and_its_status(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    await seed_logged_in(stack, clock)
    saved_before = await _bounded(stack.store.snapshot())

    async with _client() as session:
        form = await _open(session, page_url, port)
        result = await _submit(
            session, form, login_id=ACCOUNT_A_ID, password=WRONG_PASSWORD, tick_terms=False
        )

    assert result.state == "login-failed"
    assert "Signed in" in result.dom.text and "expires" in result.dom.text
    assert "Not signed in" not in result.dom.text
    saved_after = await _bounded(stack.store.snapshot())
    assert saved_after is not None and saved_before is not None
    assert saved_after.session_id == saved_before.session_id, "the saved login changed"


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_a_failed_login_while_logged_out_says_not_logged_in(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        result = await _submit(
            session, form, login_id=ACCOUNT_A_ID, password=WRONG_PASSWORD, tick_terms=False
        )

    assert "Not signed in" in result.dom.text


@pytest.mark.case("T-184")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "login_id, password",
    [
        pytest.param("", ACCOUNT_A_PASSWORD, id="empty-account"),
        pytest.param("   ", ACCOUNT_A_PASSWORD, id="blank-account"),
        pytest.param(ACCOUNT_A_ID, None, id="no-password"),
    ],
)
async def test_missing_account_or_password_is_rejected_input_and_never_reaches_misumi(
    built, data_dir, upstream, misumi_auth, clock, login_id, password
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        logins_before = upstream.count(LOGIN_PATH)
        result = await _submit(
            session, form, login_id=login_id, password=password, tick_terms=False
        )

    assert result.status == 400
    assert result.headers.get("Content-Type", "").startswith("text/html")
    assert result.state == "login-failed"
    assert result.outcome() == "rejected_input"
    assert "Enter your MISUMI US login ID and password" in result.text_of("login-result")
    assert result.has_password_field
    assert upstream.count(LOGIN_PATH) == logins_before, "a rejected submission reached MISUMI"


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_an_account_or_password_over_128_characters_is_rejected_as_too_long(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        logins_before = upstream.count(LOGIN_PATH)
        long_account = await _submit(
            session, form, login_id="A" * 129, password=ACCOUNT_A_PASSWORD, tick_terms=False
        )
        long_password = await _submit(
            session, long_account, login_id=ACCOUNT_A_ID, password="p" * 129, tick_terms=False
        )

    for result in (long_account, long_password):
        assert result.status == 400
        assert result.outcome() == "rejected_input"
        assert "too long" in result.text_of("login-result")
    assert upstream.count(LOGIN_PATH) == logins_before, "an over-long submission reached MISUMI"


@pytest.mark.case("T-184")
@pytest.mark.asyncio
async def test_an_unreadable_login_state_says_so_and_offers_the_form(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port, **SHORT_LOCK_OVERRIDES)
    page_url = await _bounded(stack.server.ensure_started())

    async with _state_held_by_another_process(data_dir, *SESSION_LOCK):
        async with _client() as session:
            page = await _open(session, page_url, port)

    assert page.state == "logged-out"
    assert "Unable to read the sign-in status" in page.dom.text
    assert page.has_password_field


# ---- T-185：密碼說明與明文轉接的警告 ----------------------------------------------


@pytest.mark.case("T-185")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_template, expects_warning",
    [
        pytest.param(None, False, id="no-base-loopback"),
        pytest.param("https://relay.example.test", False, id="https-base"),
        pytest.param("http://127.0.0.1:{port}", False, id="http-loopback-base"),
        pytest.param("http://relay.example.test", True, id="plain-http-remote-base"),
    ],
)
async def test_every_page_with_a_form_has_the_password_notice_and_the_warning_only_for_plain_http(
    built, data_dir, upstream, misumi_auth, clock, base_template, expects_warning
):
    port = _free_port() if base_template is not None else None
    base = base_template.format(port=port) if base_template is not None else None
    stack = _stack(built, data_dir, upstream, clock, port=port, auth_base_url=base)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        logged_out = await _open(session, page_url, port)
        failed = await _submit(
            session, logged_out, login_id=ACCOUNT_A_ID, password=WRONG_PASSWORD, tick_terms=False
        )

    for page in (logged_out, failed):
        assert page.has("password-notice"), f"no password notice on the {page.state!r} page"
        notice = page.text_of("password-notice")
        assert "MISUMI" in notice and "once" in notice, (
            "the notice does not say the password goes to MISUMI once"
        )
        assert "token" in notice, "the notice does not say that only the MISUMI token is kept"
        assert page.has("plain-http-warning") is expects_warning, (
            f"plain-http-warning presence was wrong for base {base!r} on the {page.state!r} page"
        )


# ---- T-186：成功後的關閉、fetch 的等價、page.js 與伺服器契約 ----------------------


@pytest.mark.case("T-186")
@pytest.mark.asyncio
@pytest.mark.parametrize("tick_terms", [False, True], ids=["no-terms", "terms-recorded"])
async def test_a_successful_login_says_it_can_be_closed_and_carries_an_auto_close_delay(
    built, data_dir, upstream, misumi_auth, clock, tick_terms
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        result = await _submit(
            session,
            form,
            login_id=ACCOUNT_A_ID,
            password=ACCOUNT_A_PASSWORD,
            tick_terms=tick_terms,
        )

    assert result.state == "login-ok"
    assert "You can close this page" in result.dom.text
    assert result.auto_close_ms is not None
    assert 2000 <= int(result.auto_close_ms) <= 3000
    if tick_terms:
        assert await _bounded(stack.terms.accepted(CHECK_A["userCode"])) == frozenset(TERMS_CATALOG)


@pytest.mark.case("T-186")
@pytest.mark.asyncio
async def test_a_fetch_style_post_gets_the_same_result_and_reaches_misumi_exactly_once(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    origin = f"http://127.0.0.1:{port}"

    async with _client() as session:
        form = await _open(session, page_url, port)
        logins_before_form = upstream.count(LOGIN_PATH)
        via_form = await _submit(
            session, form, login_id=ACCOUNT_A_ID, password=ACCOUNT_A_PASSWORD, tick_terms=False
        )
        logins_before_fetch = upstream.count(LOGIN_PATH)
        via_fetch = await _submit(
            session,
            form,
            login_id=ACCOUNT_A_ID,
            password=ACCOUNT_A_PASSWORD,
            tick_terms=False,
            via_fetch_from=origin,
        )
        logins_after_fetch = upstream.count(LOGIN_PATH)

    assert logins_before_fetch - logins_before_form == 1, "the form POST did not reach MISUMI once"
    assert logins_after_fetch - logins_before_fetch == 1, "the fetch POST did not reach MISUMI once"
    assert (via_fetch.status, via_fetch.state, via_fetch.outcome()) == (
        via_form.status,
        via_form.state,
        via_form.outcome(),
    )


@pytest.mark.case("T-186")
@pytest.mark.asyncio
async def test_page_js_is_javascript_with_the_same_security_headers_and_loads_once_in_the_head(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    script_url = urljoin(_local(page_url, port), "page.js")

    async with _client() as session:
        page = await _open(session, page_url, port)
        script = await _request(session, "GET", script_url)

    scripts = [
        attrs
        for tag, attrs in page.dom.tags
        if tag == "script" and attrs.get("src", "").endswith("page.js")
    ]
    assert len(scripts) == 1, "page.js is not loaded exactly once"
    assert "defer" in scripts[0], "page.js is not loaded with defer"
    assert urljoin(page.url, scripts[0]["src"]) == script_url
    assert page.body.index("page.js") < page.body.index("</head>"), "page.js is not in the head"
    assert script.status == 200
    assert script.headers.get("Content-Type", "").lower().startswith("application/javascript")
    for name, value in SECURITY_HEADERS.items():
        assert script.headers.get(name, "").lower() == value.lower(), f"{name} missing on page.js"
    assert "frame-ancestors 'none'" in script.headers.get("Content-Security-Policy", "")


@pytest.mark.case("T-186")
@pytest.mark.asyncio
async def test_a_wrong_identifier_is_a_404_with_one_body_that_names_no_identifier(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    correct = urlsplit(_local(page_url, port)).path.strip("/")
    origin = f"http://127.0.0.1:{port}"

    async with _client() as session:
        wrong_a = await _request(session, "GET", f"{origin}/aaaa-wrong-identifier/")
        wrong_b = await _request(session, "GET", f"{origin}/bbbb-another-wrong/")
        wrong_script = await _request(session, "GET", f"{origin}/cccc-wrong/page.js")
        missing_path = await _request(session, "GET", f"{origin}/{correct}/no-such-path")

    for response in (wrong_a, wrong_b, wrong_script, missing_path):
        assert response.status == 404
        assert "call login again" in response.body and "login" in response.body
        assert "text/html" in response.headers.get("Content-Type", "")
        assert correct not in response.body, "the 404 body names the correct identifier"
    assert wrong_a.body == wrong_b.body, "two different wrong identifiers got different bodies"
    assert wrong_a.body == missing_path.body, "a correct identifier with a missing path differs"
    assert "aaaa-wrong-identifier" not in wrong_a.body


@pytest.mark.case("T-186")
@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_the_bare_nonce_redirects_with_a_relative_location_that_keeps_the_query(
    built, data_dir, upstream, misumi_auth, clock, method
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    await seed_logged_in(stack, clock)
    bare = _local(page_url, port).rstrip("/")

    async with _client() as session:
        redirect = await _request(session, method, f"{bare}?relogin=1")
        location = redirect.headers.get("Location", "")
        followed = await _request(session, "GET", urljoin(redirect.url, location))

    assert redirect.status == 302
    parts = urlsplit(location)
    assert not parts.scheme and not parts.netloc and not location.startswith("/"), (
        f"the redirect Location is not a relative address: {location!r}"
    )
    nonce = urlsplit(bare).path.lstrip("/")
    assert parts.path == f"{nonce}/", f"the redirect does not go to the nonce page: {location!r}"
    assert parse_qs(parts.query) == {"relogin": ["1"]}, "the redirect did not keep the query"
    assert followed.state == "relogin", "following the redirect did not reach the login page"
    assert followed.has_password_field


@pytest.mark.case("T-186")
@pytest.mark.asyncio
async def test_a_post_to_the_bare_nonce_is_the_fixed_404_and_never_reaches_misumi(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    origin = f"http://127.0.0.1:{port}"
    bare = _local(page_url, port).rstrip("/")

    async with _client() as session:
        reference = await _request(session, "GET", f"{origin}/aaaa-wrong-identifier/")
        logins_before = upstream.count(LOGIN_PATH)
        posted = await _request(
            session,
            "POST",
            bare,
            pairs=[("login_id", ACCOUNT_A_ID), ("password", ACCOUNT_A_PASSWORD)],
        )

    assert reference.status == 404
    assert posted.status == 404
    assert "text/html" in posted.headers.get("Content-Type", "")
    assert posted.headers.get("Location") is None, "a POST to the bare nonce was redirected"
    assert posted.body == reference.body, "a POST to the bare nonce is not the fixed 404 body"
    assert upstream.count(LOGIN_PATH) == logins_before, "a POST to the bare nonce reached MISUMI"


@pytest.mark.case("T-186")
@pytest.mark.asyncio
async def test_a_wrong_identifier_without_a_trailing_slash_is_the_same_fixed_404(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    await _bounded(stack.server.ensure_started())
    origin = f"http://127.0.0.1:{port}"

    async with _client() as session:
        reference = await _request(session, "GET", f"{origin}/aaaa-wrong-identifier/")
        bare_wrong = await _request(session, "GET", f"{origin}/bbbb-another-wrong")

    assert reference.status == 404
    assert bare_wrong.status == 404
    assert bare_wrong.headers.get("Location") is None, "a wrong identifier was redirected"
    assert bare_wrong.body == reference.body, (
        "a wrong identifier without a trailing slash got a different body"
    )


@pytest.mark.case("T-186")
@pytest.mark.asyncio
async def test_without_a_base_url_a_foreign_host_header_on_the_bare_nonce_is_403(
    built, data_dir, upstream, misumi_auth, clock
):
    stack = _stack(built, data_dir, upstream, clock, port=None)
    page_url = await _bounded(stack.server.ensure_started())
    bare = _local(page_url, None).rstrip("/")

    async with _client() as session:
        control = await _request(session, "GET", bare)
        foreign = await _request(session, "GET", bare, headers={"Host": "evil.example.test"})

    assert control.status == 302, "the control request with the loopback Host was not redirected"
    assert foreign.status == 403, "a foreign Host header on the bare nonce was not refused"
    assert foreign.headers.get("Location") is None


@pytest.mark.case("T-186")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "via_fetch",
    [pytest.param(False, id="form"), pytest.param(True, id="fetch")],
)
async def test_missing_fields_return_the_full_result_page_as_a_400_for_form_and_fetch(
    built, data_dir, upstream, misumi_auth, clock, via_fetch
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())
    origin = f"http://127.0.0.1:{port}"

    async with _client() as session:
        form = await _open(session, page_url, port)
        logins_before = upstream.count(LOGIN_PATH)
        result = await _submit(
            session,
            form,
            login_id=ACCOUNT_A_ID,
            password=None,
            tick_terms=False,
            via_fetch_from=origin if via_fetch else None,
        )

    assert result.status == 400
    assert result.headers.get("Content-Type", "").startswith("text/html")
    assert result.state == "login-failed"
    assert result.outcome() == "rejected_input"
    assert result.has_password_field
    assert upstream.count(LOGIN_PATH) == logins_before


def _inline_or_external_problems(page: Page) -> list[str]:
    problems: list[str] = []
    for tag, attrs in page.dom.tags:
        if tag == "script" and not attrs.get("src"):
            problems.append(f"inline <script> on the {page.state!r} page")
        for name, value in attrs.items():
            if name.startswith("on"):
                problems.append(f"inline handler {name} on <{tag}> on the {page.state!r} page")
            if name == "style":
                problems.append(f"style attribute on <{tag}> on the {page.state!r} page")
        if tag in ("script", "link", "img", "iframe", "source"):
            for name in ("src", "href"):
                if attrs.get(name, "").startswith(("http://", "https://", "//")):
                    problems.append(f"external {name} on <{tag}> on the {page.state!r} page")
    return problems


@pytest.mark.case("T-186")
@pytest.mark.asyncio
async def test_no_page_has_an_inline_script_handler_or_an_external_resource(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        logged_out = await _open(session, page_url, port)
        failed = await _submit(
            session, logged_out, login_id=ACCOUNT_A_ID, password=WRONG_PASSWORD, tick_terms=False
        )
        ok = await _submit(
            session, failed, login_id=ACCOUNT_A_ID, password=ACCOUNT_A_PASSWORD, tick_terms=False
        )
        logged_in = await _open(session, page_url, port)
        relogin = await _follow_relogin(session, logged_in)

    problems: list[str] = []
    for page in (logged_out, failed, ok, logged_in, relogin):
        problems.extend(_inline_or_external_problems(page))
    assert problems == []


# ---- T-187：條款紀錄寫入失敗 ------------------------------------------------------


@pytest.mark.case("T-187")
@pytest.mark.asyncio
async def test_a_terms_record_that_cannot_be_written_leaves_login_ok_without_auto_close_or_consent(
    built, data_dir, upstream, misumi_auth, clock
):
    port = _free_port()
    stack = _stack(built, data_dir, upstream, clock, port=port, **SHORT_LOCK_OVERRIDES)
    page_url = await _bounded(stack.server.ensure_started())

    async with _client() as session:
        form = await _open(session, page_url, port)
        async with _state_held_by_another_process(data_dir, *TERMS_LOCK):
            result = await _submit(
                session,
                form,
                login_id=ACCOUNT_A_ID,
                password=ACCOUNT_A_PASSWORD,
                tick_terms=True,
            )

    # 條款記錄失敗的結果頁（無腳本的 POST 結果）上的補同意條款控制，也必須能前往重新輸入帳密的狀態。
    async with _client() as session:
        relogin = await _follow_relogin(session, result)
    assert relogin.state == "relogin", (
        "the relogin control on the POST result page did not reach relogin"
    )
    assert relogin.has_password_field
    assert result.state == "login-ok"
    assert result.outcome() == "ok"
    assert "Review CAD terms" in result.text_of("terms-result"), (
        "the terms result does not point at re-entering the password to record the terms"
    )
    assert result.has("relogin"), "the failed terms record offers no relogin control"
    assert result.auto_close_ms is None, "a failed terms record still auto-closes the page"
    assert "Signed in" in result.dom.text and "expires" not in result.dom.text, (
        "the status line after a failed terms record is not 已登入 without an expiry time"
    )
    assert await _bounded(stack.terms.accepted(CHECK_A["userCode"])) == frozenset(), (
        "a terms record that could not be written was counted as consent"
    )
