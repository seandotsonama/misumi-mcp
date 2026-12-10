"""MISUMI JSON API 的有型別的方法。

回應在這裡解析成本專案的資料形狀（`api.models`）；網址由 `HostTable` 組出，參數形狀在
`api.endpoints`。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from misumi_mcp.api import endpoints as ep
from misumi_mcp.api.client import HttpClient, HttpRequest
from misumi_mcp.api.endpoints import Host, HostTable
from misumi_mcp.api.errors import ApiError, AuthRejected, UpstreamError
from misumi_mcp.api.models import (
    CadInfo,
    CadLogEntry,
    CadRef,
    Category,
    LoginGrant,
    PartNumberHit,
    PartNumberPage,
    PartNumberQuery,
    PriceBasis,
    PriceLine,
    PriceQuote,
    SeriesDetail,
    SeriesPage,
    SeriesQuery,
    SeriesSummary,
    SessionToken,
)
from misumi_mcp.api.parsing import (
    api_json,
    host_of,
    parse_cad_download,
    parse_cad_preview,
    parse_categories,
    parse_login_grant,
    parse_part_number_hits,
    parse_part_number_page,
    parse_price_quote,
    parse_refresh_grant,
    parse_series_detail,
    parse_series_list,
    parse_series_page,
    parse_user_code,
    price_json,
    series_not_found,
)

_log = logging.getLogger(__name__)


class MisumiApi:
    """MISUMI US JSON API。不擁有 `http`：由 `main` 建立與關閉。"""

    def __init__(self, http: HttpClient, hosts: HostTable):
        self._http = http
        self._hosts = hosts

    # -- 型錄（匿名可用）-------------------------------------

    async def _catalog_get(self, path: str, query: Mapping[str, str]) -> dict[str, Any]:
        resp = await self._http.request(
            HttpRequest("GET", self._hosts.url(Host.CATALOG, path), query=query)
        )
        return api_json(resp)

    async def suggest_part_numbers(self, keyword: str, count: int) -> list[PartNumberHit]:
        """型號建議（autocomplete）。"""
        body = await self._catalog_get(ep.SUGGEST_PATH, ep.suggest_query(keyword, count))
        return parse_part_number_hits(body)

    async def search_types(self, part_number: str) -> list[SeriesSummary]:
        """精確型號所屬的系列。"""
        body = await self._catalog_get(ep.TYPE_SEARCH_PATH, ep.type_search_query(part_number))
        return parse_series_list(body)

    async def search_series(self, q: SeriesQuery) -> SeriesPage:
        """以關鍵字或分類搜尋系列，可依規格值篩選。"""
        query = ep.series_search_query(
            keyword=q.keyword,
            category_code=q.category_code,
            specs=q.specs,
            page=q.page,
            page_size=q.page_size,
        )
        body = await self._catalog_get(ep.SERIES_SEARCH_PATH, query)
        return parse_series_page(body, page=q.page, page_size=q.page_size)

    async def category_tree(self, category_code: str | None) -> list[Category]:
        """指定節點加上直接子分類；不帶代碼時是頂層分類各自加上子分類。

        只有被查詢的節點標 `is_leaf`（它的 `childCategoryList` 為空）。不存在的代碼是
        `ApiError("category_not_found")`。
        """
        body = await self._catalog_get(ep.CATEGORY_SEARCH_PATH, ep.category_query(category_code))
        return parse_categories(body, category_code)

    async def series_detail(self, series_code: str) -> SeriesDetail:
        """系列詳情；不存在的系列是 `ApiError("series_not_found")`。"""
        body = await self._catalog_get(ep.SERIES_SEARCH_PATH, ep.series_detail_query(series_code))
        return parse_series_detail(body, series_code)

    async def search_part_numbers(
        self, q: PartNumberQuery, session: SessionToken | None
    ) -> PartNumberPage:
        """型號展開與以規格縮小。

        MISUMI 不驗證輸入：不合法的值得到 `totalCount:0`，所以這裡如實解析，驗證在工具層。
        只有不帶規格的查詢得到 `totalCount:0` 才表示系列不存在（`series_not_found`）；
        帶規格時 `totalCount:0` 是組合沒有型號，由呼叫端判斷。
        """
        query = ep.part_number_search_query(
            series_code=q.series_code,
            part_number=q.part_number,
            specs=q.specs,
            session_id=session,
        )
        body = await self._catalog_get(ep.PART_NUMBER_SEARCH_PATH, query)
        page = parse_part_number_page(body)
        if page.total_count == 0 and not q.specs:
            raise series_not_found(q.series_code)
        return page

    # -- 價格 -----------------------------------------------

    async def check_price(self, lines: list[PriceLine], session: SessionToken | None) -> PriceQuote:
        """查詢每一筆的價格；`PriceQuote.lines` 依輸入順序。

        價格的基礎依回應判斷，不依有沒有帶 session：回應有 `customer` 區塊才是客戶價。帶了
        session 卻沒有 `customer` 區塊時，回應不說明原因（session 無效，或帳號本來就沒有客戶
        價），所以以同一個 session 確認一次：有效是定價加上 `no_customer_pricing`，被拒是
        `AuthRejected`。型號不存在是 `ApiError("price_part_not_found")`。
        """
        resp = await self._http.request(
            HttpRequest(
                "POST",
                self._hosts.url(Host.PRICE, ep.PRICE_CHECK_PATH),
                json=ep.price_check_body(lines),
                headers=ep.price_headers(session),
            )
        )
        quote = parse_price_quote(resp, price_json(resp), lines)
        if quote.basis is PriceBasis.LIST and session is not None:
            await self.auth_check(session)
            return replace(quote, no_customer_pricing=True)
        return quote

    # -- CAD 資訊 --------------------------------------------

    async def cad_preview(self, ref: CadRef) -> CadInfo:
        """匿名的 CAD 資訊：用來判斷型號有沒有 3D CAD 與用哪種 CAD 服務。"""
        resp = await self._http.request(
            HttpRequest(
                "GET",
                self._hosts.url(Host.CATALOG, ep.CAD_PREVIEW_PATH),
                query=ep.cad_ref_query(ref),
            )
        )
        return parse_cad_preview(api_json(resp))

    async def cad_download_info(self, ref: CadRef, session: SessionToken) -> CadInfo:
        """登入後的 CAD 資訊（格式清單、固定 3D 檔、製造商網址）。session 被拒絕是 `AuthRejected`。"""
        resp = await self._http.request(
            HttpRequest(
                "GET",
                self._hosts.url(Host.CATALOG, ep.CAD_DOWNLOAD_PATH),
                query=ep.cad_ref_query(ref, session),
            )
        )
        return parse_cad_download(api_json(resp))

    async def add_cad_log(self, entry: CadLogEntry, session: SessionToken) -> None:
        """寫入 MISUMI 的下載歷史；2xx 視為成功。"""
        resp = await self._http.request(
            HttpRequest(
                "POST",
                self._hosts.url(Host.CATALOG, ep.CAD_LOG_PATH),
                query=ep.session_query(session),
                json=ep.cad_log_body(entry),
            )
        )
        if not 200 <= resp.status < 300:
            api_json(resp)  # errorList 與 401 依共用分類 raise，其他狀態碼是 UpstreamError

    # -- auth -----------------------------------------------

    async def auth_login(self, login_id: str, password: str) -> LoginGrant:
        """以帳密登入。帳密錯誤是 `ApiError`（`API001100` 等），由呼叫端判讀。"""
        resp = await self._http.request(
            HttpRequest(
                "POST",
                self._hosts.url(Host.CATALOG, ep.AUTH_LOGIN_PATH),
                query=ep.CATALOG_BASE_QUERY,
                json={"loginId": login_id, "password": password},
            )
        )
        return parse_login_grant(resp, api_json(resp))

    async def auth_check(self, session: SessionToken) -> str:
        """確認 session 仍有效並回傳 `userCode`；被拒絕 raise `AuthRejected`。

        這個端點只用來確認 session，所以 HTTP 400（未登入時的回應，不論本文）、401 與
        `errorList` 一律是 session 被拒絕。其他非 2xx、不是 JSON 物件的回應是 `UpstreamError`。
        """
        resp = await self._http.request(
            HttpRequest(
                "GET",
                self._hosts.url(Host.CATALOG, ep.AUTH_CHECK_PATH),
                query=ep.session_query(session),
            )
        )
        if resp.status in (400, 401):
            raise AuthRejected()
        try:
            body = api_json(resp)
        except ApiError as exc:
            raise AuthRejected() from exc
        return parse_user_code(body)

    async def auth_refresh(self, refresh_token_hash: str, *, now: datetime) -> LoginGrant:
        """以 refresh hash 換新的 token。

        HTTP 400（`invalid_token`）是 MISUMI 明確拒絕這個 refresh hash：`AuthRejected`。
        HTTP 200 的 JSON 物件中，兩種寫法（snake_case 與 camelCase）的 session 欄都沒有，或有
        session 欄而 refresh hash 欄都沒有，是回應格式改變而不是拒絕：記一則只列頂層鍵名稱
        （排序，不含值）的 WARNING，然後 `UpstreamError`，保存的 session 不動。
        網路錯誤與其他狀態碼同樣是 `UpstreamError`，與明確拒絕不同。

        回應的效期欄可以是到期時刻的 Unix 時間戳；`now` 是換算的備用基準時刻（回應沒有可用的 `Date`
        標頭時使用），由呼叫者從時鐘取得。`LoginGrant.expires_in` 是換算後的剩餘秒數。
        """
        resp = await self._http.request(
            HttpRequest(
                "POST",
                self._hosts.url(Host.MAUTH, ep.AUTH_REFRESH_PATH),
                form={"refreshTokenHash": refresh_token_hash},
            )
        )
        if resp.status == 400:
            raise AuthRejected("the refresh token was rejected by MISUMI")
        if resp.status != 200:
            raise UpstreamError(host_of(resp), resp.status, "unexpected status for token refresh")
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise UpstreamError(host_of(resp), resp.status, "response is not a JSON object")
        try:
            return parse_refresh_grant(resp, body, now)
        except UpstreamError:
            # parse_refresh_grant 只在沒有 session 或 refresh hash 的值時 raise；
            # 只記頂層鍵名稱：值可能是 token 或個資
            _log.warning(
                "Token refresh returned 200 in an unrecognized shape; top-level keys: %s",
                sorted(str(key) for key in body),
            )
            raise

    async def auth_logout(self, session: SessionToken) -> None:
        """通知 MISUMI 登出這個 session。"""
        resp = await self._http.request(
            HttpRequest(
                "POST",
                self._hosts.url(Host.CATALOG, ep.AUTH_LOGOUT_PATH),
                query=ep.session_query(session),
                headers=ep.bearer_headers(session),
            )
        )
        if resp.status == 401:
            return  # 已經不是有效的 session，登出的目的已達成
        if not 200 <= resp.status < 300:
            api_json(resp)
