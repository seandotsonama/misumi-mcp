"""所有工具共用的錯誤轉換。

預期內的例外在這裡變成 `{"error": 訊息, ...結構化欄位}`，不傳到 MCP 層；訊息告訴 agent
下一步該做什麼。
"""

from __future__ import annotations

from datetime import datetime, timezone

from misumi_mcp.api.errors import (
    ApiError,
    AuthRejected,
    Blocked,
    DeadlineExceeded,
    MisumiMcpError,
    RateLimited,
    SpecInputError,
    UpstreamError,
)
from misumi_mcp.auth import TERMS_CATALOG, LoginPageUnavailable, NotLoggedIn
from misumi_mcp.cad.models import (
    AmbiguousSeries,
    ArchiveError,
    CadStepFailed,
    DownloadDirUnwritable,
    PartIncomplete,
    PartMismatch,
    PartNotFound,
    RuleEvaluationFailed,
    RulesFormatChanged,
    TargetInUse,
    TermsMissing,
)
from misumi_mcp.config import StateBusy


class AmbiguousBrand(MisumiMcpError):
    """型號屬於不只一個品牌，價格查詢必須由呼叫端指定 `brand_code`。"""

    def __init__(self, part_number: str, brand_codes: list[str]):
        self.part_number = part_number
        self.brand_codes = list(brand_codes)
        super().__init__(f"{part_number} belongs to several brands: {', '.join(brand_codes)}")


def error_response(exc: BaseException) -> dict:
    """把預期內的例外轉成工具的錯誤回應。

    未對應的例外（包括還沒加入對應的 MisumiMcpError 子類別）原樣再拋出，
    不偽裝成預期內的失敗，這樣遺漏的對應會被發現。
    """
    if isinstance(exc, Blocked):
        return {
            "error": (
                f"{exc.host} blocked the request ({exc.kind.value}). Do not retry before {_iso(exc.until)}."
            ),
            "host": exc.host,
            "blocked_until": _iso(exc.until),
        }
    if isinstance(exc, RateLimited):
        return {
            "error": f"The hourly request limit was reached. Retry after {_iso(exc.retry_at)}.",
            "retry_at": _iso(exc.retry_at),
        }
    if isinstance(exc, DeadlineExceeded):
        return {"error": "The operation exceeded its time limit. Try again later."}
    if isinstance(exc, UpstreamError):
        response: dict = {
            "error": f"{exc.host} did not respond normally ({exc.detail}). Try again later.",
            "host": exc.host,
        }
        if exc.status is not None:
            response["status"] = exc.status
        return response
    if isinstance(exc, StateBusy):
        return {
            "error": (
                "Another process is using the data directory or a state file. Try again later."
            )
        }
    if isinstance(exc, SpecInputError):
        return {"error": exc.message, "problem": exc.problem, **exc.fields}
    if isinstance(exc, AmbiguousBrand):
        return {
            "error": (
                f"{exc.part_number} belongs to multiple brands. Select a brand_code from brand_codes and call get_price again."
            ),
            "code": "ambiguous_brand",
            "brand_codes": exc.brand_codes,
        }
    if isinstance(exc, ApiError) and exc.code in _CATALOG_NOT_FOUND:
        return {"error": _CATALOG_NOT_FOUND[exc.code], "code": exc.code}
    if isinstance(exc, ApiError):
        return {
            "error": (
                f"MISUMI US reported {exc.code}: {exc.message}. Check the code or part with search_parts or resolve_part_number."
            ),
            "code": exc.code,
        }
    cad_response = _cad_error_response(exc)
    if cad_response is not None:
        return cad_response
    if isinstance(exc, AuthRejected):
        return {
            "error": "The MISUMI US session expired or was rejected. Call login and ask the user to sign in again."
        }
    if isinstance(exc, NotLoggedIn):
        return {
            "error": "Not signed in to MISUMI US. Call login and ask the user to sign in at the returned local URL."
        }
    if isinstance(exc, LoginPageUnavailable):
        return {
            "error": (
                f"The local sign-in page could not start ({exc}). Check MISUMI_MCP_AUTH_BIND_PORT or restart without a fixed port."
            )
        }
    raise exc


def _cad_error_response(exc: BaseException) -> dict | None:
    """CAD 流程的例外；不是 CAD 的例外回 None。"""
    if isinstance(exc, CadStepFailed):
        response = {**error_response(exc.cause), "misumi_url": exc.misumi_url}
        if isinstance(exc.cause, Blocked):
            response["error"] += (
                " Automatic CAD download was rejected by the site. Open misumi_url "
                "in your signed-in browser to download the CAD manually."
            )
        return response
    if isinstance(exc, TermsMissing):
        titles = ", ".join(TERMS_CATALOG[t].title for t in sorted(exc.missing))
        return {
            "error": (
                f"CAD consent is required for: {titles}. Ask the user to open login_url, sign in with their US account and review these terms before downloading."
            ),
            "missing_terms": sorted(t.value for t in exc.missing),
            # 這裡不能啟動登入頁，由 download_cad 補上網址。
            "login_url": None,
        }
    if isinstance(exc, PartNotFound):
        return {
            "error": (
                f"Part {exc.part_number} was not found. Check it with search_parts or resolve_part_number."
            ),
            "code": "part_not_found",
        }
    if isinstance(exc, PartIncomplete):
        return {
            "error": (
                f"{exc.part_number} is incomplete in series {exc.series_code}. Use resolve_part_number to select the remaining specifications before downloading."
            ),
            "code": "part_incomplete",
            "series_code": exc.series_code,
        }
    if isinstance(exc, AmbiguousSeries):
        return {
            "error": (
                f"{exc.part_number} belongs to multiple series. Choose series_code from series_candidates and call download_cad again."
            ),
            "code": "ambiguous_series",
            "series_candidates": [
                {
                    "series_code": s.series_code,
                    "series_name": s.series_name,
                    "brand_code": s.brand_code,
                    "brand_name": s.brand_name,
                }
                for s in exc.candidates
            ],
        }
    if isinstance(exc, PartMismatch):
        observed = ", ".join(exc.observed) if exc.observed else "no verifiable evidence"
        return {
            "error": (
                f"The generated CAD does not match {exc.requested} (observed: {observed}). Files were discarded. Review and download manually from misumi_url."
            ),
            "requested": exc.requested,
            "observed": list(exc.observed),
            "misumi_url": exc.misumi_url,
        }
    if isinstance(exc, ArchiveError):
        return {
            "error": f"{exc.message} Downloaded files were discarded. Download manually from misumi_url.",
            "misumi_url": exc.misumi_url,
        }
    if isinstance(exc, RuleEvaluationFailed):
        return {
            "error": (
                "CADENAS rule evaluation failed or exceeded its resource limits. No files were produced. Download manually from misumi_url."
            ),
            "misumi_url": exc.misumi_url,
        }
    if isinstance(exc, RulesFormatChanged):
        return {
            "error": (
                "The CADENAS rule format changed. No files were produced. Download manually from misumi_url and report the issue."
            ),
            "misumi_url": exc.misumi_url,
        }
    if isinstance(exc, DownloadDirUnwritable):
        return {
            "error": (
                f"Cannot create or write download directory {exc.path} ({exc.reason}). No files were downloaded. Check MISUMI_MCP_DOWNLOADS_DIR or MISUMI_MCP_DATA_DIR before retrying."
            ),
            "path": str(exc.path),
        }
    if isinstance(exc, TargetInUse):
        return {
            "error": (
                f"Files at {exc.path} are open in another application. Close that application and call download_cad again."
            ),
            "path": str(exc.path),
        }
    return None


# 型錄與價格查不到的對象：訊息指出下一步，而不是 MISUMI 的原始訊息。
_CATALOG_NOT_FOUND = {
    "series_not_found": "Series not found. Use search_parts to find the US series code.",
    "category_not_found": "Category not found. Call browse_categories without arguments to find a US code.",
    "part_number_not_found": (
        "Part not found in this series. Use search_parts to check the US series and part number."
    ),
    "price_part_not_found": (
        "MISUMI US could not price this part. Confirm the complete part number with "
        "resolve_part_number, or use search_parts to find its series."
    ),
}


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()
