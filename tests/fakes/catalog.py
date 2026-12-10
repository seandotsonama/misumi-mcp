"""型錄測試共用的替身路由與組裝。

回應本文取自 tests/fixtures/ 的錄製檔（匿名 HTTP），或明確標示為 synthetic 的衍生檔。
組裝只使用公開介面：HostTable 的 catalog 角色覆寫、MisumiApi(http, hosts)、
register_search_tools(mcp, api)、register_series_tools(mcp, api)。正式模組一律在函式內匯入。
"""

from __future__ import annotations

import json
from typing import Any, Callable

from fakes import make_http_client, settings_for
from fakes.misumi_auth import JSON_HEADERS, misumi_hosts
from fakes.upstream import FakeUpstream, RecordedRequest, Reply, read_fixture

SUGGEST_PATH = "/api/v1/partNumber/suggest"
TYPE_SEARCH_PATH = "/api/v1/type/search"
SERIES_PATH = "/api/v1/series/search"
CATEGORY_PATH = "/api/v1/category/search"
PART_NUMBER_PATH = "/api/v1/partNumber/search"

APPLICATION_ID = "72c49146-6b86-4155-a63c-499b00972294"

Predicate = Callable[[RecordedRequest], bool]


def fixture_json(name: str) -> Any:
    """讀取 tests/fixtures/ 下的 JSON 檔並解析。"""
    return json.loads(read_fixture(name))


def serve(
    upstream: FakeUpstream,
    path: str,
    fixture: str,
    *,
    when: Predicate | None = None,
    status: int = 200,
) -> None:
    """登記一條 GET 路由，回應本文為指定的 fixture。後登記的路由先被比對。"""
    upstream.route(
        "GET",
        path,
        Reply(status=status, body=read_fixture(fixture), headers=JSON_HEADERS),
        when=when,
    )


def has(key: str) -> Predicate:
    """查詢字串含有此參數名稱（不論值）。"""
    return lambda record: key in record.query


def query_is(key: str, value: str) -> Predicate:
    """查詢字串中此參數的值等於 value。"""
    return lambda record: record.query.get(key) == value


def make_catalog_api(built: Any, data_dir: Any, upstream: FakeUpstream, clock: Any) -> Any:
    """以替身伺服器作為 catalog 角色的 MisumiApi。"""
    from misumi_mcp.api.endpoints import HostTable
    from misumi_mcp.api.misumi import MisumiApi

    settings = settings_for(data_dir, host_overrides=misumi_hosts(upstream.url("")))
    http = built.adopt(make_http_client(settings, clock))
    return MisumiApi(http=http, hosts=HostTable.from_settings(settings))


def make_search_mcp(api: Any) -> Any:
    """以正式的 register_search_tools 註冊搜尋與分類工具到一個新的 FastMCP 實例。"""
    from mcp.server.fastmcp import FastMCP

    from misumi_mcp.tools.search import register_search_tools

    mcp = FastMCP("misumi-mcp-test")
    register_search_tools(mcp, api)
    return mcp


def make_series_mcp(api: Any) -> Any:
    """以正式的 register_series_tools 註冊系列與組型號工具（不注入 availability）。"""
    from mcp.server.fastmcp import FastMCP

    from misumi_mcp.tools.series import register_series_tools

    mcp = FastMCP("misumi-mcp-test")
    register_series_tools(mcp, api)
    return mcp
