"""misumi-mcp 的進入點：組裝元件並以 stdio 執行 FastMCP。"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP

from misumi_mcp.api.cadenas import CadenasClient
from misumi_mcp.api.client import HttpClient
from misumi_mcp.api.endpoints import HostTable
from misumi_mcp.api.misumi import MisumiApi
from misumi_mcp.api.models import CadSiteType
from misumi_mcp.api.rapiddesign import RapidDesignClient
from misumi_mcp.api.throttle import Throttle
from misumi_mcp.api.webassistant import WebAssistantClient
from misumi_mcp.auth import AuthSession, TermsStore, TokenStore
from misumi_mcp.cad.archive import DownloadArea
from misumi_mcp.cad.providers.cadenas import CadenasProvider, CadenasRuleCache
from misumi_mcp.cad.providers.rapiddesign import RapidDesignProvider
from misumi_mcp.cad.providers.web2cad import Web2CadProvider
from misumi_mcp.cad.registry import ProviderRegistry
from misumi_mcp.cad.rules import RuleEvaluator
from misumi_mcp.cad.service import CadService
from misumi_mcp.config import (
    ConfigError,
    Settings,
    SharedState,
    SystemClock,
    configure_logging,
    load_settings,
)
from misumi_mcp.config.private_files import private_directory
from misumi_mcp.tools.auth import register_auth_tools
from misumi_mcp.tools.cad import register_cad_tools
from misumi_mcp.tools.price import register_price_tools
from misumi_mcp.tools.search import register_search_tools
from misumi_mcp.tools.series import register_series_tools
from misumi_mcp.web.auth_server import AuthServer

_log = logging.getLogger(__name__)

SERVER_NAME = "misumi-mcp"


def build_app(settings: Settings) -> FastMCP:
    """建立元件、註冊工具，回傳帶 lifespan 的 FastMCP app。

    `HttpClient`、所有 `SharedState` 與 `AuthServer` 由這裡擁有，lifespan 結束時關閉；其他元件
    只持有參照。
    """
    clock = SystemClock()

    def shared_state(path, lock_name: str) -> SharedState:
        return SharedState(
            path, settings.locks_dir / lock_name, settings.state_lock_timeout_seconds
        )

    throttle_state = shared_state(settings.throttle_state_path, "throttle.lock")
    session_state = shared_state(settings.session_path, "session-us.lock")
    terms_state = shared_state(settings.terms_path, "terms-us.lock")
    throttle = Throttle(
        throttle_state,
        settings.min_request_interval_seconds,
        settings.hourly_request_cap,
        clock,
    )
    http = HttpClient(settings, throttle, throttle_state, clock)
    hosts = HostTable.from_settings(settings)
    api = MisumiApi(http, hosts)
    terms = TermsStore(terms_state)
    auth_session = AuthSession(api, TokenStore(session_state), terms, http, settings, clock)
    auth_server = AuthServer(settings, auth_session, terms, clock)
    area = DownloadArea(settings, clock)
    area.sweep_stale_work()
    # 各 CAD 服務的 provider 在這張對應表登記。
    cadenas_client = CadenasClient(http, hosts)
    registry = ProviderRegistry(
        {
            CadSiteType.RAPIDDESIGN: RapidDesignProvider(
                RapidDesignClient(http, hosts), http, clock
            ),
            CadSiteType.CADENAS: CadenasProvider(
                cadenas_client,
                CadenasRuleCache(cadenas_client, clock),
                RuleEvaluator(settings),
                http,
                clock,
            ),
            CadSiteType.WEB2CAD: Web2CadProvider(WebAssistantClient(http, hosts), http, clock),
        }
    )
    cad_service = CadService(api, auth_session, terms, registry, area, http, settings, clock)

    @asynccontextmanager
    async def lifespan(_app: FastMCP) -> AsyncIterator[None]:
        # restore 需要執行中的 event loop，所以在這裡啟動；它在背景進行，不阻塞啟動。
        auth_session.start_restore()
        try:
            yield
        finally:
            await auth_session.close()
            await auth_server.stop()
            await http.close()
            for state in (throttle_state, session_state, terms_state):
                state.close()

    mcp = FastMCP(SERVER_NAME, lifespan=lifespan)
    register_auth_tools(mcp, auth_session, terms, auth_server)
    register_search_tools(mcp, api)
    register_series_tools(mcp, api, availability=cad_service.availability)
    register_price_tools(mcp, api, auth_session)
    register_cad_tools(mcp, cad_service, auth_server)
    return mcp


def run() -> None:
    """console script `misumi-mcp` 的進入點；設定錯誤時以非零狀態結束。"""
    try:
        settings = load_settings(os.environ)
    except ConfigError as exc:
        print(f"{SERVER_NAME}: 設定錯誤：{exc}", file=sys.stderr)
        raise SystemExit(2) from None
    configure_logging(settings)
    try:
        private_directory(settings.data_dir)
    except OSError as exc:
        print(f"{SERVER_NAME}: 無法建立資料目錄 {settings.data_dir}：{exc}", file=sys.stderr)
        raise SystemExit(1) from None
    app = build_app(settings)
    _log.info("Starting %s on stdio", SERVER_NAME)
    app.run(transport="stdio")


if __name__ == "__main__":
    run()
