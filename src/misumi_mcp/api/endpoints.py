"""對外主機的基底網址表。

各端點的路徑與固定參數集中在這個模組。主機與路徑的事實來源是
`docs/misumi-us-site-facts.md`。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from urllib.parse import quote

from misumi_mcp.api.models import CadLogEntry, CadRef, PriceLine, WebAssistantEndpoint
from misumi_mcp.config import ConfigError, Settings


class Host(str, Enum):
    """對外主機的邏輯名稱；值是 `Settings.host_overrides` 覆寫用的名稱（小寫）。"""

    CATALOG = "catalog"  # 型錄 API、auth/*、cad/*、cadLog/add
    PRICE = "price"  # 價格微服務
    MAUTH = "mauth"  # token 續期
    SITE = "site"  # MISUMI US frontend and same-origin RapidDesign API
    CADENAS = "cadenas"  # CADENAS PARTcommunity（MISUMI 設定器）
    WEBASSISTANTS = "webassistants"  # SMC 等製造商的 webassistant


DEFAULT_HOST_BASES: Mapping[Host, str] = {
    Host.CATALOG: "https://api.us.misumi-ec.com",
    Host.PRICE: "https://api-us.misumi-ec.com",
    Host.MAUTH: "https://us.mauth.misumi-ec.com",
    Host.SITE: "https://us.misumi-ec.com",
    Host.CADENAS: "https://misumi-configurator-jp.partcommunity.com",
    Host.WEBASSISTANTS: "https://webassistants.partcommunity.com",
}


@dataclass(frozen=True)
class HostTable:
    """主機基底網址表；設定中的覆寫（測試用）取代預設值。"""

    bases: Mapping[Host, str]

    @classmethod
    def from_settings(cls, settings: Settings) -> HostTable:
        return cls.from_overrides(settings.host_overrides)

    @classmethod
    def from_overrides(cls, overrides: Mapping[str, str]) -> HostTable:
        known = {host.value: host for host in Host}
        unknown = sorted(set(overrides) - set(known))
        if unknown:
            raise ConfigError(
                f"未知的主機覆寫：{', '.join(unknown)}。可用的名稱：{', '.join(sorted(known))}。"
            )
        for name, base in overrides.items():
            if not base.startswith(("http://", "https://")):
                raise ConfigError(
                    f"主機 {name} 的覆寫值 {base!r} 必須是 http:// 或 https:// 開頭的網址。"
                )
        bases = dict(DEFAULT_HOST_BASES)
        for name, base in overrides.items():
            bases[known[name]] = base.rstrip("/")
        return cls(bases=bases)

    def url(self, host: Host, path: str) -> str:
        """組出完整網址；`path` 以 `/` 開頭。"""
        return self.bases[host] + path


# -- MISUMI 型錄 API 的共用參數與 auth 端點 -----------------------------------------

# 公開、固定、不是密鑰的前端 applicationId。
APPLICATION_ID = "72c49146-6b86-4155-a63c-499b00972294"
LANGUAGE = "ENG"

# 型錄 API 每個請求都帶的 query；登入後另加 sessionId。
CATALOG_BASE_QUERY: Mapping[str, str] = {"applicationId": APPLICATION_ID, "lang": LANGUAGE}

# 登入後的請求另帶的 header（登入、續期與 auth/check 之外的 API 共用）。
CLIENT_HEADERS: Mapping[str, str] = {"X-Client-Program": "US_EC", "X-Language-Code": LANGUAGE}

AUTH_LOGIN_PATH = "/api/v1/auth/login"
AUTH_CHECK_PATH = "/api/v1/auth/check"
AUTH_LOGOUT_PATH = "/api/v1/auth/logout"
AUTH_REFRESH_PATH = "/api-auth-v2/auth/api/token/refresh"


def session_query(session_id: str) -> dict[str, str]:
    """型錄 API 的 query 加上 sessionId。"""
    return {**CATALOG_BASE_QUERY, "sessionId": session_id}


def bearer_headers(session_id: str) -> dict[str, str]:
    """登入後的請求 header：Bearer token 與前端固定帶的 client header。"""
    return {**CLIENT_HEADERS, "Authorization": f"Bearer {session_id}"}


# -- MISUMI 型錄端點：全部是匿名可用的 GET，見 `CATALOG_BASE_QUERY` ------------------------

SUGGEST_PATH = "/api/v1/partNumber/suggest"
TYPE_SEARCH_PATH = "/api/v1/type/search"
SERIES_SEARCH_PATH = "/api/v1/series/search"
CATEGORY_SEARCH_PATH = "/api/v1/category/search"
PART_NUMBER_SEARCH_PATH = "/api/v1/partNumber/search"

# `partNumber/search` 一頁最多的型號數；`totalCount` 才是符合條件的總數。
PART_NUMBER_PAGE_SIZE = 60


def suggest_query(keyword: str, count: int) -> dict[str, str]:
    return {**CATALOG_BASE_QUERY, "keyword": keyword, "count": str(count)}


def type_search_query(part_number: str) -> dict[str, str]:
    return {**CATALOG_BASE_QUERY, "partNumber": part_number}


def series_search_query(
    *,
    keyword: str | None,
    category_code: str | None,
    specs: Mapping[str, tuple[str, ...]],
    page: int,
    page_size: int,
) -> dict[str, str]:
    """系列搜尋；規格篩選是 `<specCode>=<值1,值2>`，同欄多值以逗號表示 OR。"""
    query = {
        **CATALOG_BASE_QUERY,
        "sort": "9",
        "discontinuedProductFlag": "0",
        "brandModeFlag": "0",
        "field": "@search",
        "page": str(page),
        "pageSize": str(page_size),
    }
    if keyword:
        query["keyword"] = keyword
    if category_code:
        query["categoryCode"] = category_code
    for spec_code, values in specs.items():
        if values:
            query[spec_code] = ",".join(values)
    return query


def series_detail_query(series_code: str) -> dict[str, str]:
    return {
        **CATALOG_BASE_QUERY,
        "seriesCode": series_code,
        "pageSize": "1",
        "discontinuedProductFlag": "0",
        "brandModeFlag": "0",
        "field": "@detail",
    }


def category_query(category_code: str | None) -> dict[str, str]:
    """`categoryLevel` 是回傳樹的深度上限：2 = 該節點加上直接子分類。"""
    query = {**CATALOG_BASE_QUERY, "categoryLevel": "2", "brandModeFlag": "0"}
    if category_code:
        query["categoryCode"] = category_code
    return query


def part_number_search_query(
    *,
    series_code: str,
    part_number: str | None,
    specs: Mapping[str, str],
    session_id: str | None,
) -> dict[str, str]:
    """型號展開；規格是 `<specCode>=<值代碼或數值字串>`，`typeCode` 也是一個規格欄。"""
    query = {
        **CATALOG_BASE_QUERY,
        "seriesCode": series_code,
        "pageSize": str(PART_NUMBER_PAGE_SIZE),
        "specSortFlag": "0",
        "allSpecFlag": "1",
        "field": "@search",
    }
    if part_number:
        query["partNumber"] = part_number
    query.update(specs)
    if session_id:
        query["sessionId"] = session_id
    return query


# -- 價格微服務（`Host.PRICE`）---------------------------------------------------------

PRICE_CHECK_PATH = "/price-delivery-calculation/v1/sales-price-delivery/check"

# 網站的價格請求固定帶這個值。
USE_SLIDE_FLAG = "1"


def price_headers(session_id: str | None) -> dict[str, str]:
    """價格請求的 header；只有帶 session 時才送 Authorization。"""
    headers = {"Content-Type": "application/json", **CLIENT_HEADERS}
    if session_id:
        headers["Authorization"] = f"Bearer {session_id}"
    return headers


def price_check_body(lines: Sequence[PriceLine]) -> dict[str, object]:
    """每個 `PriceLine` 依輸入順序一筆；沒有品牌代碼的那一筆不含 `brandCode`。"""
    details: list[dict[str, object]] = []
    for line in lines:
        detail: dict[str, object] = {"inputProductCode": line.part_number, "qty": line.qty}
        if line.brand_code:
            detail["brandCode"] = line.brand_code
        details.append(detail)
    return {"detailList": details, "useSlideFlag": USE_SLIDE_FLAG}


# -- CAD 資訊端點（`Host.CATALOG`）：不送 Authorization header ---------------------------------

CAD_PREVIEW_PATH = "/api/v1/cad/preview"
CAD_DOWNLOAD_PATH = "/api/v1/cad/download"
CAD_LOG_PATH = "/api/v1/cadLog/add"


def cad_ref_query(ref: CadRef, session_id: str | None = None) -> dict[str, str]:
    """CAD 資訊的 query；帶 `session_id` 時是登入身分（`cad/download`），否則是匿名（`cad/preview`）。"""
    query = session_query(session_id) if session_id else dict(CATALOG_BASE_QUERY)
    query.update(
        {"seriesCode": ref.series_code, "partNumber": ref.part_number, "cadId": ref.cad_id}
    )
    return query


def cad_log_body(entry: CadLogEntry) -> dict[str, object]:
    """下載紀錄的 body：照網站前端在下載後送的形狀（facts §5.6.5，2026-11-14 實測會出現在下載歷史）。

    沒有查到價格時，價格欄位送 null（網站送 `NaN`，序列化後也是 null），文字欄位送空字串。
    """
    ref, line = entry.ref, entry.price
    series = quote(ref.series_code, safe="")
    part = quote(ref.part_number, safe="-_.~()")

    def number(value: Decimal | None) -> float | None:
        return float(value) if value is not None else None

    days = line.days_to_ship if line is not None else None
    return {
        "prjPath": entry.prj_path,
        "productId": ref.series_code,
        "productType": "",
        "productPageUrl": f"{SITE_ORIGIN}/vona2/detail/{series}/?ProductCode={part}",
        "productImgUrl": entry.image_url,
        "productName": entry.series_name,
        "partNumber": ref.part_number,
        "innerCd": line.inner_code if line is not None else "",
        "amount": line.qty if line is not None else 1,
        "unitPrice": number(line.unit_price if line is not None else None),
        # 定價的回應沒有折扣前單價，這時單價就是定價。
        "catalogPrice": number(
            (line.unit_price_before_discount or line.unit_price) if line is not None else None
        ),
        "totalPriceWithTaxes": number(line.unit_price_incl_tax if line is not None else None),
        "stoke": "",
        "pack": "",
        "currencyCode": entry.currency,
        "makerCd": ref.brand_code,
        "days": f"{days} days" if days is not None else "",
        "makerName": entry.brand_name,
        "campaignEndDate": "",
        "siteId": APPLICATION_ID,
        "cadFilename": entry.file_name,
        "fileName": entry.file_name,
        "cadType": "3D",
        "cadFormat": entry.fmt_code,
        "cadSection": entry.section,
    }


# -- RapidDesign same-origin API: userId comes from the validated US session. --

# The US frontend's slashless URL redirects with 308. Use the canonical paths
# directly; the HTTP client deliberately never follows arbitrary redirects.
RAPIDDESIGN_CAD_PATH = "/vona2/pc/system/api/cadDownload/"
RAPIDDESIGN_INQUIRY_PATH = "/vona2/pc/system/api/cadSupplyInquiry/"

# 網站自己的來源網址；固定的正式網址，不隨 `host_overrides` 改變（覆寫只作用在請求的網址）。
SITE_ORIGIN = "https://us.misumi-ec.com"


def rapiddesign_headers(series_code: str) -> dict[str, str]:
    """和網站一致的 header；`Referer` 是該系列的商品頁。"""
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": SITE_ORIGIN,
        "Referer": f"{SITE_ORIGIN}/vona2/detail/{quote(series_code, safe='')}/",
    }


def rapiddesign_cad_body(
    brand_code: str, product_code: str, format_type: str, user_id: str
) -> dict[str, str]:
    return {
        "brandCode": brand_code,
        "productCode": product_code,
        "formatType": format_type,
        "userId": user_id,
    }


def rapiddesign_inquiry_body(reception_code: str) -> dict[str, str]:
    return {"request_code": reception_code}


# -- CADENAS（`Host.CADENAS`）：匿名 GET，不送 Authorization、cookie、Origin 或 Referer -------------

CADENAS_VALIDATE_PATH = "/cgi-bin/vbshtmlcgi.cgi"
CADENAS_GENERATE_PATH = "/cgi-bin/cgi2pview.exe"

CADENAS_RULES_ROOT = "/23d-libs/misumi_schematic/vona"
# `?2` 是網站帶的版本參數。
CADENAS_SERVICE_PATH = f"{CADENAS_RULES_ROOT}/find_type/find_type_service.js?2"

_CADENAS_DATA_ROOT = "$CADENAS_DATA/23d-libs/misumi"
_CADENAS_VALIDATE_FIXED: tuple[tuple[str, str], ...] = (
    ("script", "$CADENAS_DATA/23d-libs/misumi_jp/service/v1/vbx/test.vbs"),
    ("catalog", "misumi"),
)
_CADENAS_GENERATE_FIXED: tuple[tuple[str, str], ...] = (
    ("downloadflags", "ZIP"),
    ("firm", "misumi"),
    ("language", "english"),
    (
        "ok_url",
        "https://us.misumi-ec.com/vona2/cad-download/cadenas.html?xmlfile=<%download_xml%>",
    ),
)


def cadenas_lookup_path(type_: str) -> str:
    """lookup 檔以型別第一個字元的小寫命名。"""
    return f"{CADENAS_RULES_ROOT}/lookup/{quote(type_[:1].lower(), safe='')}.js"


def cadenas_rule_path(prj: str, rule_name: str) -> str:
    """規則檔路徑：prj 的前兩段目錄加上規則檔名。

    規則檔名來自外部的 JS，所以每一段都先檢查再編碼；不能用的段落 raise ValueError。
    """
    dirs = prj.split("/")[:2]
    segments = [*dirs, rule_name]
    if len(dirs) < 2 or any(
        segment in ("", ".", "..") or "/" in segment or "\\" in segment for segment in segments
    ):
        raise ValueError("unusable rule path segment")
    directory = "/".join(quote(segment, safe="") for segment in dirs)
    return f"{CADENAS_RULES_ROOT}/rules/{directory}/{quote(rule_name + '.js', safe='')}"


def cadenas_validate_query(prj: str, vars_: Mapping[str, str]) -> list[tuple[str, str]]:
    """`test.vbs` 的 query；`vars` 的每一項是 `vars[<K>]=<V>`，依 `vars_` 的順序。"""
    query = list(_CADENAS_VALIDATE_FIXED)
    query.append(("prj", prj))
    query.extend((f"vars[{key}]", value) for key, value in vars_.items())
    return query


def cadenas_generate_query(part: str, format_code: str) -> list[tuple[str, str]]:
    return [
        ("cgiaction", "download"),
        ("format", format_code),
        ("part", part),
        *_CADENAS_GENERATE_FIXED,
    ]


def cadenas_part_string(prj: str, tbl_vars: Mapping[str, str]) -> str:
    """零件字串：prj 之後依 `tbl_vars` 的順序接 `,{<K>=<V>}`；值是伺服器正規化過的 `tblVars`。"""
    head = "{" + f"{_CADENAS_DATA_ROOT}/{prj}" + "}"
    return head + "".join(f",{{{key}={value}}}" for key, value in tbl_vars.items())


# -- webassistant（`Host.WEBASSISTANTS`）：匿名的 form POST，不送 Authorization、cookie、Origin 或 Referer ---

WEBASSISTANT_RESOLVE_PATH = "/cgi-bin/vbshtmlcgi.exe"
WEBASSISTANT_GENERATE_PATH = "/cgi-bin/cgi2pview.exe"


def webassistant_resolve_form(endpoint: WebAssistantEndpoint, part_number: str) -> dict[str, str]:
    """型號查零件字串；`orderno` 是呼叫端給的型號原文。"""
    return {
        "script": endpoint.entry_script,
        "cname": endpoint.cname,
        "orderno": part_number,
        "language": "english",
        "shortcut": "format",
        "from": "VONA_web",
        "id": "",
        "treeStatus": "",
    }


def webassistant_generate_form(
    endpoint: WebAssistantEndpoint, part: str, format_code: str
) -> dict[str, str]:
    """產生 CAD；`ok_url` 的 `<%download_xml%>` 是伺服器替換的佔位字串，原樣送出。"""
    return {
        "cgiaction": "download",
        "downloadflags": "zip",
        "firm": endpoint.firm,
        "server_type": endpoint.server_type,
        "language": "english",
        "format": format_code,
        "part": part,
        "ok_url": (
            f"/23d-libs/{endpoint.firm}_assistant/webassistant/evalxml.html?xml=<%download_xml%>"
        ),
    }
