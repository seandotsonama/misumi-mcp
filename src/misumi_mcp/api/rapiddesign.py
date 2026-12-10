"""MISUMI RapidDesign（`cadSiteType` 7）的 HTTP 端點。

See `docs/misumi-us-site-facts.md` for the observed US browser contract. The
request carries the validated session's userId, without exporting browser cookies
or adding an Authorization header. This does not guarantee acceptance by the edge.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from misumi_mcp.api import endpoints as ep
from misumi_mcp.api.client import HttpClient, HttpRequest, HttpResponse
from misumi_mcp.api.endpoints import Host, HostTable
from misumi_mcp.api.errors import UpstreamError
from misumi_mcp.api.models import RdStatus, RdTicket
from misumi_mcp.api.parsing import host_of, json_object
from misumi_mcp.config import register_redaction

_OK = "1"
_PROCESSING_FAILED = "0"


class RapidDesignClient:
    """RapidDesign 的 `cadDownload` 與 `cadSupplyInquiry`。不擁有 `http`。"""

    def __init__(self, http: HttpClient, hosts: HostTable):
        self._http = http
        self._hosts = hosts

    @property
    def host(self) -> str:
        """實際呼叫的主機（含埠），套用 `host_overrides` 之後。"""
        return urlsplit(self._hosts.url(Host.SITE, "/")).netloc.lower()

    async def request_cad(
        self, brand_code: str, product_code: str, series_code: str, format_type: str, user_id: str
    ) -> RdTicket:
        """要求產生 CAD；`outPutPath` 為空表示快取未命中，要以 `inquire` 輪詢。"""
        resp, body = await self._post(
            ep.RAPIDDESIGN_CAD_PATH,
            series_code,
            ep.rapiddesign_cad_body(brand_code, product_code, format_type, user_id),
        )
        reception_code = body.get("receptionCode")
        output_path = _output_path(body)
        if not isinstance(reception_code, str) or not reception_code:
            if output_path is None:
                raise UpstreamError(host_of(resp), resp.status, "response has no receptionCode")
            # The US frontend accepts a ready file without a polling ticket.
            reception_code = ""
        register_redaction(reception_code)
        _register_output_path(output_path)
        return RdTicket(reception_code, output_path)

    async def inquire(self, reception_code: str, series_code: str) -> RdStatus:
        """查詢產生進度；`series_code` 只用來組 `Referer`。"""
        resp, body = await self._post(
            ep.RAPIDDESIGN_INQUIRY_PATH,
            series_code,
            ep.rapiddesign_inquiry_body(reception_code),
        )
        processing = _code(body.get("processing_status"))
        if processing == _OK:
            output_path = _output_path(body)
            if output_path is None:
                raise UpstreamError(host_of(resp), resp.status, "finished without an outPutPath")
            _register_output_path(output_path)
            return RdStatus("1", output_path)
        if processing == _PROCESSING_FAILED:
            return RdStatus("0", None)
        return RdStatus("2", None)

    async def _post(
        self, path: str, series_code: str, body: dict[str, str]
    ) -> tuple[HttpResponse, dict[str, Any]]:
        resp = await self._http.request(
            HttpRequest(
                "POST",
                self._hosts.url(Host.SITE, path),
                json=body,
                headers=ep.rapiddesign_headers(series_code),
            )
        )
        if not 200 <= resp.status < 300:
            raise UpstreamError(host_of(resp), resp.status, "unexpected status")
        parsed = json_object(resp)
        if parsed is None:
            raise UpstreamError(host_of(resp), resp.status, "response is not a JSON object")
        status = _code(parsed.get("status"))
        if status != _OK:
            raise UpstreamError(host_of(resp), resp.status, f"RapidDesign status {status}")
        return resp, parsed


def _code(value: object) -> str | None:
    """狀態欄位是字串（`"1"`）；整數也接受。"""
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _register_output_path(output_path: str | None) -> None:
    """`HttpClient` 的 log 分開記下載的主機與路徑，所以完整網址以外，路徑與 query 也要遮蔽。"""
    if output_path is None:
        return
    parts = urlsplit(output_path)
    register_redaction(output_path, parts.path if parts.path.strip("/") else None, parts.query)


def _output_path(body: dict[str, Any]) -> str | None:
    value = body.get("outPutPath")
    return value if isinstance(value, str) and value else None
