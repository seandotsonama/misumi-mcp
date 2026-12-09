"""CADENAS 測試共用的替身與組裝。

cadenas 角色的假服務提供：規則靜態檔（路徑對應 tests/fixtures/cadenas/vona/，回應帶 max-age，
可單獨覆寫）、test.vbs 的驗證回應、產生的 302 重新導向、download.xml 與 zip。所有請求都會被記錄。
規則 JS 不在替身中求值；組裝的 provider 使用正式的 RuleEvaluator（子行程）。
正式類別都在函式內才匯入，與其他 fakes 模組相同。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from fakes import make_auth_stack, settings_for
from fakes.archives import Entry, write_zip
from fakes.cad_provider import CAD_DOWNLOAD_PATH, sign_in
from fakes.cadenas_assets import vona_files, vona_path
from fakes.catalog import PART_NUMBER_PATH, TYPE_SEARCH_PATH, query_is, serve
from fakes.misumi_auth import JSON_HEADERS, misumi_hosts
from fakes.upstream import FakeUpstream, RecordedRequest, Reply, read_fixture

STATIC_PREFIX = "/23d-libs/misumi_schematic/vona/"
SERVICE_PATH = STATIC_PREFIX + "find_type/find_type_service.js?2"
LOOKUP_M_PATH = STATIC_PREFIX + "lookup/m.js"
VALIDATE_PATH = "/cgi-bin/vbshtmlcgi.cgi"
GENERATE_PATH = "/cgi-bin/cgi2pview.exe"
ORDER_NO = "900000001"
ORDER_DIR = f"/partserver/preview/{ORDER_NO}"
XML_PATH = ORDER_DIR + "/download.xml"
ZIP_NAME = f"PARTserver{ORDER_NO}.zip"
ZIP_PATH = f"{ORDER_DIR}/{ZIP_NAME}"
CONFIRM_PAGE = "https://us.misumi-ec.com/vona2/cad-download/cadenas.html"
MAX_AGE_HEADER = "max-age=3600"
XML_HEADERS = {"Content-Type": "application/xml; charset=utf-8"}
ZIP_HEADERS = {"Content-Type": "application/zip"}

PART = "MGCLB12-10"
OTHER_PART = "MGCLF12-10"
SERIES = "110300364370"
BRAND = "MSM1"
PRJ = "/metric/34_cylinders/mgclf_asmtab.prj"
PRJ_BARE = PRJ.lstrip("/")
DETAIL_URL = (
    "https://us.misumi-ec.com/vona2/detail/110300364370/"
    "?ProductCode=MGCLB12-10&HissuCode=MGCLB12-10"
)
PART_STRING = (
    "{$CADENAS_DATA/23d-libs/misumi/"
    + PRJ_BARE
    + "},{TB=12},{TS=1},{TYS=2},{ALT1=},{ALT2=},{STROKE=10}"
)

SW_ENTRIES = (
    Entry("MGCLB12-10.sldasm"),
    Entry("MGCLB12-10_b.sldprt"),
    Entry("MGCLB12-10_s.sldprt"),
    Entry("readme-and-terms-of-use-3d-cad-models.txt"),
)
STEP_ENTRIES = (Entry("MGCLB12-10.stp"),)
OTHER_SW_ENTRIES = (Entry("MGCLF12-10.sldasm"), Entry("MGCLF12-10_b.sldprt"))

XML_SW = "cadenas_download_mgclb12_10_solidworks_synthetic.xml"
XML_STEP = "cadenas_download_mgclb12_10_step_synthetic.xml"
XML_OTHER = "cadenas_download_mgclf12_10_synthetic.xml"
XML_MESSAGE = "cadenas_download_message_synthetic.xml"
XML_NO_ZIP = "cadenas_download_no_zip_synthetic.xml"
VALIDATE_ACCEPTED = "cadenas_validate_mgclb12_10.json"
VALIDATE_PARTIAL = "cadenas_validate_mgclb12_10_partial.json"
VALIDATE_PRJ_REJECTED = "cadenas_validate_prj_rejected_synthetic.json"


def _json_reply(body: bytes) -> Reply:
    return Reply(status=200, body=body, headers=JSON_HEADERS)


class CadenasFake:
    """cadenas 角色的替身路由。測試可以覆寫任何一條路由；後登記的路由先被比對。"""

    def __init__(self, server: FakeUpstream, scratch: Path) -> None:
        self.server = server
        self._scratch = scratch
        self._orders = 0
        self.zip_bytes: bytes | None = None
        for rel, path in sorted(vona_files().items()):
            self.serve_static(rel, path.read_bytes())
        server.route(
            "GET", GENERATE_PATH, Reply(status=302, headers={"Location": self._redirect()})
        )
        server.route("GET", VALIDATE_PATH, _json_reply(read_fixture(VALIDATE_ACCEPTED)))
        self.serve_order(XML_SW, SW_ENTRIES)

    def _redirect(self) -> str:
        return f"{CONFIRM_PAGE}?xmlfile={quote(self.server.url(XML_PATH), safe='')}"

    def serve_static(
        self,
        relative: str,
        body: bytes,
        *,
        cache_control: str | None = MAX_AGE_HEADER,
        gate: Any = None,
    ) -> None:
        """登記 vona 目錄下 relative 路徑的靜態檔；cache_control 為 None 時不附 Cache-Control。"""
        headers = {"Content-Type": "application/javascript"}
        if cache_control is not None:
            headers["Cache-Control"] = cache_control
        self.server.route(
            "GET",
            STATIC_PREFIX + relative,
            Reply(status=200, body=body, headers=headers, gate=gate),
        )

    def answer_validate(self, body: Mapping[str, Any] | bytes) -> None:
        """test.vbs 的回應；物件會以 JSON 送出，位元組原樣送出。"""
        if isinstance(body, bytes):
            self.server.route("GET", VALIDATE_PATH, _json_reply(body))
        else:
            data = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
            self.server.route("GET", VALIDATE_PATH, _json_reply(data))

    def answer_generate(self, reply: Reply) -> None:
        self.server.route("GET", GENERATE_PATH, reply)

    def not_found_first(self, path: str, count: int) -> None:
        """path 的前 count 次 GET 回 404，之後回到原本登記的回應。

        後登記的路由先被比對；謂詞計數，用完後回 False，替身改用原本的路由。
        """
        remaining = [count]

        def first_attempts(_record: RecordedRequest) -> bool:
            if remaining[0] > 0:
                remaining[0] -= 1
                return True
            return False

        self.server.route(
            "GET",
            path,
            Reply(
                status=404,
                body=b"<html>not found</html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            ),
            when=first_attempts,
        )

    def serve_order(self, xml_name: str, zip_entries: Sequence[Entry] | None = SW_ENTRIES) -> None:
        """download.xml 的內容取自 fixture；zip_entries 為 None 時不提供 zip。"""
        self.serve_order_bytes(read_fixture(xml_name), zip_entries)

    def serve_order_bytes(self, xml: bytes, zip_entries: Sequence[Entry] | None = None) -> None:
        self.server.route("GET", XML_PATH, Reply(status=200, body=xml, headers=XML_HEADERS))
        if zip_entries is None:
            return
        self._orders += 1
        zip_file = write_zip(self._scratch / f"order-{self._orders}" / ZIP_NAME, zip_entries)
        self.zip_bytes = zip_file.read_bytes()
        self.server.route(
            "GET", ZIP_PATH, Reply(status=200, body=self.zip_bytes, headers=ZIP_HEADERS)
        )

    def requests(self, path: str | None = None, method: str | None = None) -> list[RecordedRequest]:
        return self.server.requests(path, method)

    def count(self, path: str) -> int:
        return len(self.server.requests(path))

    def static_requests(self) -> list[RecordedRequest]:
        return [
            record for record in self.server.requests() if record.path.startswith(STATIC_PREFIX)
        ]


def cadenas_info(
    prj: str | None = PRJ, format_versions: Mapping[str, tuple[Any, ...]] | None = None
) -> Any:
    """型號的 CAD 資訊：有動態 3D；prj 為 None 時沒有 prj。

    format_versions 是正式形狀：組的 label → FormatOption(label, format) 的 tuple。
    """
    from misumi_mcp.api.models import CadInfo, CadSiteType

    return CadInfo(
        site_type=CadSiteType.CADENAS,
        prj=prj,
        firm="misumi",
        has_dynamic_3d=True,
        vendor_url=None,
        parameter_map={"prj": prj} if prj is not None else {},
        format_versions=dict(format_versions or {}),
        fixed_3d_files=(),
    )


def service_with_find_type(value: str) -> bytes:
    """錄下的 service，但 findType 一律回傳 value（在結尾的自動啟動之前加上一個頂層的 findType）。"""
    source = vona_path("find_type/find_type_service.js").read_bytes().decode("utf-8")
    cut = source.rindex("if(window.HOSTNAME")
    override = "function findType(pn){ return " + json.dumps(value) + "; }\r\n"
    return (source[:cut] + override + source[cut:]).encode("utf-8")


def lookup_m_with(key: str, prj: str, rule_name: str) -> bytes:
    """錄下的 m.js，另加一筆 key 對應 prj 與規則檔名。"""
    source = vona_path("lookup/m.js").read_bytes().decode("utf-8")
    marker = "var LOOKUP = {\r\n"
    entry = json.dumps(key) + ":[" + json.dumps(prj) + "," + json.dumps(rule_name) + "],\r\n"
    return source.replace(marker, marker + entry, 1).encode("utf-8")


def serve_catalog_for_mgclb(upstream: FakeUpstream) -> None:
    """MGCLB12-10 的型錄與 CAD 資訊路由：系列唯一、型號完整、cadId 為 D1、有動態 3D。"""
    serve(
        upstream,
        TYPE_SEARCH_PATH,
        "type_search_mgclb12_10_synthetic.json",
        when=query_is("partNumber", PART),
    )
    serve(
        upstream,
        PART_NUMBER_PATH,
        "part_number_search_mgclb12_10.json",
        when=query_is("partNumber", PART),
    )
    serve(
        upstream,
        CAD_DOWNLOAD_PATH,
        "cad_download_mgclb12_10_synthetic.json",
        when=query_is("cadId", "D1"),
    )


@dataclass
class CadenasRig:
    """CADENAS 的完整組裝：正式的 client、快取、規則沙盒、provider 與下載流程，共用同一份設定與時鐘。"""

    stack: Any
    area: Any
    settings: Any
    clock: Any
    client: Any
    cache: Any
    rules: Any
    provider: Any
    cad: Any
    cadenas: CadenasFake
    upstream: FakeUpstream


def build_cadenas(
    built: Any,
    data_dir: Path,
    upstream: FakeUpstream,
    cadenas: CadenasFake,
    clock: Any,
    *,
    engine_module: str | None = None,
    **overrides: object,
) -> CadenasRig:
    """依正式的組裝順序建立 CADENAS 元件；cadenas 角色指向 cadenas 替身，其餘 MISUMI 角色指向 upstream。"""
    from misumi_mcp.api.cadenas import CadenasClient
    from misumi_mcp.api.endpoints import HostTable
    from misumi_mcp.api.models import CadSiteType
    from misumi_mcp.cad.archive import DownloadArea
    from misumi_mcp.cad.providers.cadenas import CadenasProvider, CadenasRuleCache
    from misumi_mcp.cad.registry import ProviderRegistry
    from misumi_mcp.cad.rules import RuleEvaluator
    from misumi_mcp.cad.service import CadService

    settings = settings_for(
        data_dir,
        host_overrides=misumi_hosts(upstream.url(""), cadenas=cadenas.server.url("")),
        **overrides,
    )
    stack = make_auth_stack(built, settings, clock)
    client = CadenasClient(http=stack.http, hosts=HostTable.from_settings(settings))
    cache = CadenasRuleCache(client, clock)
    if engine_module is None:
        rules = RuleEvaluator(settings)
    else:
        rules = RuleEvaluator(settings, engine_module=engine_module)
    provider = CadenasProvider(client, cache, rules, stack.http, clock)
    area = DownloadArea(settings, clock)
    registry = ProviderRegistry({CadSiteType.CADENAS: provider})
    cad = CadService(
        stack.api, stack.auth, stack.terms, registry, area, stack.http, settings, clock
    )
    return CadenasRig(
        stack=stack,
        area=area,
        settings=settings,
        clock=clock,
        client=client,
        cache=cache,
        rules=rules,
        provider=provider,
        cad=cad,
        cadenas=cadenas,
        upstream=upstream,
    )


async def make_job(
    rig: CadenasRig,
    fmt: Any,
    info: Any,
    *,
    part: str = PART,
    deadline: float | None = None,
) -> Any:
    """以有效的 session 建立 CadJob（session 只能由 AuthSession 取得，所以先登入）。

    deadline 未給時為受控時鐘之後 1000 秒。
    """
    from misumi_mcp.api.models import CadRef
    from misumi_mcp.cad.models import CadJob

    await sign_in(rig, terms=("misumi_cad", "cadenas"))
    session = await rig.stack.auth.require_session()
    work_dir = rig.area.work_dir()
    work_dir.mkdir(parents=True, exist_ok=True)
    return CadJob(
        ref=CadRef(part_number=part, series_code=SERIES, brand_code=BRAND, cad_id="D1"),
        fmt=fmt,
        info=info,
        session=session,
        work_dir=work_dir,
        deadline=deadline if deadline is not None else rig.clock.monotonic() + 1000.0,
    )


def files_under(path: Path) -> list[Path]:
    """路徑之下所有一般檔案；路徑不存在時為空。"""
    if not path.exists():
        return []
    return [entry for entry in path.rglob("*") if entry.is_file()]
