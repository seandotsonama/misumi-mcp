"""測試共用的建構工具。

正式的類別都在函式內才匯入，所以匯入測試替身時不會依賴正式套件已經完整。
所有「如何組裝正式元件」的地方都集中在這個檔案：建構子或欄位的簽章若被重新決定，
只需要改這裡，不必改每個測試模組。
"""

from __future__ import annotations

import inspect
import json
import socket
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    from misumi_mcp.api.client import HttpClient
    from misumi_mcp.api.throttle import Throttle
    from misumi_mcp.config import Settings, SharedState

# 測試預設關掉節流與長的封鎖冷卻，讓不相關的測試不必推進時鐘。
# 需要節流的測試自己用 overrides 覆寫。
TEST_DEFAULTS: dict[str, object] = {
    "min_request_interval_seconds": 0,
    "hourly_request_cap": 10_000,
    "block_cooldown_seconds": 600,
}


def settings_for(
    data_dir: Path,
    *,
    host_overrides: Mapping[str, str] | None = None,
    **overrides: object,
) -> Settings:
    """經由 load_settings 建立設定，覆寫值以 MISUMI_MCP_<欄位名> 環境變數傳入。

    use_env_proxy 不從環境變數讀取，所以在建立之後設為假：測試的請求一律直連替身伺服器，
    不會因為開發機的 HTTPS_PROXY 等設定被送到別處。host_overrides 同樣不從環境變數讀取，
    只能由這裡注入。conftest 的 settings fixture、make_client 與子行程都經由這裡建立設定，
    所以只需要在這裡設定一次。
    """
    from misumi_mcp.config import load_settings

    values = {**TEST_DEFAULTS, **overrides}
    env = {"MISUMI_MCP_DATA_DIR": str(data_dir)}
    env.update({f"MISUMI_MCP_{name.upper()}": str(value) for name, value in values.items()})
    settings = load_settings(env)
    return replace(
        settings,
        use_env_proxy=False,
        allow_private_network=True,
        trusted_rule_hashes=None,
        host_overrides=dict(host_overrides or {}),
    )


def make_state(
    data_dir: Path,
    name: str,
    lock_name: str,
    timeout: float = 90.0,
) -> SharedState:
    """資料目錄中一個狀態檔與它的跨行程鎖（鎖檔放在 locks/）。"""
    from misumi_mcp.config import SharedState

    (data_dir / "locks").mkdir(parents=True, exist_ok=True)
    return SharedState(
        path=data_dir / name,
        lock_path=data_dir / "locks" / lock_name,
        lock_timeout=timeout,
    )


def make_throttle(
    data_dir: Path,
    clock: Any,
    *,
    min_interval: float,
    hourly_cap: int,
) -> Throttle:
    """直接建立 Throttle（節流狀態放在 throttle_state.json）。"""
    from misumi_mcp.api.throttle import Throttle

    state = make_state(data_dir, "throttle_state.json", "throttle.lock")
    return Throttle(state=state, min_interval=min_interval, hourly_cap=hourly_cap, clock=clock)


def make_http_client(settings: Settings, clock: Any) -> HttpClient:
    """建立唯一的對外 HTTP 出口，並接上與資料目錄共用的節流狀態。

    HttpClient 的建構參數名稱尚未由程式碼固定；這是唯一呼叫它的地方，改動時只需修改這裡。
    """
    from misumi_mcp.api.client import HttpClient
    from misumi_mcp.api.throttle import Throttle

    state = make_state(
        settings.data_dir,
        "throttle_state.json",
        "throttle.lock",
        settings.state_lock_timeout_seconds,
    )
    throttle = Throttle(
        state=state,
        min_interval=settings.min_request_interval_seconds,
        hourly_cap=settings.hourly_request_cap,
        clock=clock,
    )
    return HttpClient(settings=settings, state=state, throttle=throttle, clock=clock)


def http_get(url: str) -> Any:
    """建立一個 GET 的 HttpRequest。只傳 method 與 url，其餘欄位維持預設。"""
    from misumi_mcp.api.client import HttpRequest

    return HttpRequest(method="GET", url=url)


async def attempt(client: HttpClient, url: str) -> tuple[str, Any, Any]:
    """送出一個 GET，把結果化為純資料（可跨行程回傳）。

    回傳 (結果類別名稱, 例外的 kind 或 None, 狀態碼或 None)。
    """
    try:
        response = await client.request(http_get(url))
    except Exception as exc:  # 結果本身就是要比較的資料，不論例外型別為何
        return type(exc).__name__, getattr(exc, "kind", None), None
    return "ok", None, response.status


# ---- 登入、條款、登入頁與登入工具的組裝 ---------------------------------
# 所有「如何組裝正式元件」都在這裡。正式類別在函式內才匯入。


class Built:
    """測試中建立的正式元件登記簿；結束時依登記的反序關閉（同步或非同步的關閉函式皆可）。"""

    def __init__(self) -> None:
        self._closers: list[Callable[[], Any]] = []

    def adopt(self, obj: Any, closer: Callable[[], Any] | None = None) -> Any:
        """登記一個需要關閉的物件；closer 預設是它的 close()。"""
        self._closers.append(closer if closer is not None else obj.close)
        return obj

    async def close(self) -> None:
        for closer in reversed(self._closers):
            result = closer()
            if inspect.isawaitable(result):
                await result
        self._closers.clear()


def make_session_state(built: Built, settings: Settings) -> SharedState:
    """session-us.json 與它的跨行程鎖。"""
    return built.adopt(
        make_state(
            settings.data_dir,
            "session-us.json",
            "session-us.lock",
            settings.state_lock_timeout_seconds,
        )
    )


def make_terms_state(built: Built, settings: Settings) -> SharedState:
    """terms-us.json 與它的跨行程鎖。"""
    return built.adopt(
        make_state(
            settings.data_dir,
            "terms-us.json",
            "terms-us.lock",
            settings.state_lock_timeout_seconds,
        )
    )


def make_token_store(built: Built, settings: Settings) -> Any:
    from misumi_mcp.auth.token_store import TokenStore

    return TokenStore(state=make_session_state(built, settings))


def make_terms_store(built: Built, settings: Settings) -> Any:
    from misumi_mcp.auth.terms import TermsStore

    return TermsStore(state=make_terms_state(built, settings))


@dataclass
class AuthStack:
    """一組完整的登入元件，全部共用同一份設定與同一個時鐘。"""

    settings: Settings
    clock: Any
    http: Any
    api: Any
    store: Any
    terms: Any
    auth: Any
    server: Any


def make_auth_stack(built: Built, settings: Settings, clock: Any) -> AuthStack:
    """依正式的組裝順序建立登入相關元件；主機基底網址由 settings.host_overrides 決定。"""
    from misumi_mcp.api.endpoints import HostTable
    from misumi_mcp.api.misumi import MisumiApi
    from misumi_mcp.auth.session import AuthSession
    from misumi_mcp.web.auth_server import AuthServer

    http = built.adopt(make_http_client(settings, clock))
    api = MisumiApi(http=http, hosts=HostTable.from_settings(settings))
    store = make_token_store(built, settings)
    terms = make_terms_store(built, settings)
    auth = AuthSession(
        api=api,
        store=store,
        terms=terms,
        http=http,
        settings=settings,
        clock=clock,
    )
    server = AuthServer(settings=settings, auth=auth, terms=terms, clock=clock)
    built.adopt(server, server.stop)
    return AuthStack(
        settings=settings,
        clock=clock,
        http=http,
        api=api,
        store=store,
        terms=terms,
        auth=auth,
        server=server,
    )


def make_auth_mcp(stack: AuthStack) -> Any:
    """以正式的 register_auth_tools 註冊登入工具到一個新的 FastMCP 實例。"""
    from mcp.server.fastmcp import FastMCP

    from misumi_mcp.tools.auth import register_auth_tools

    mcp = FastMCP("misumi-mcp-test")
    register_auth_tools(mcp, stack.auth, stack.terms, stack.server)
    return mcp


async def call_tool(mcp: Any, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """呼叫工具並取得它回傳的 dict。FastMCP 對有輸出結構的工具回傳 (文字內容, 結構化結果)。"""
    result = await mcp.call_tool(name, arguments or {})
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    if isinstance(result, dict):
        return result
    return json.loads(result[0].text)


async def seed_session(
    store: Any,
    *,
    session_id: str,
    refresh_token_hash: str,
    expires_at: datetime,
    user_code: str,
) -> None:
    """直接把一筆 session 寫進資料目錄（模擬先前登入留下的狀態，或另一個呼叫的續期結果）。"""
    from misumi_mcp.auth.token_store import StoredSession

    async with store.locked() as txn:
        await txn.save(
            StoredSession(
                session_id=session_id,
                refresh_token_hash=refresh_token_hash,
                expires_at=expires_at,
                user_code=user_code,
            )
        )


def closed_loopback_base() -> str:
    """回傳一個目前沒有任何程式監聽的本機網址，用來模擬無法連線的主機。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}"
