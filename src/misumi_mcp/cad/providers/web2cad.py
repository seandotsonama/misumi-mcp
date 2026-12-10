"""製造商 CAD 服務（WEB2CAD，`cadSiteType` 2）：SMC 自動下載，其他製造商回讓真人接手的判定。

HTTP 細節在 `WebAssistantClient`；這裡只負責製造商的判定、順序與型號比對。零件字串與
HTML 不進任何 log，製造商網址的原值也不進 log 或結果（可能帶使用者身分）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from misumi_mcp.api.client import HttpClient
from misumi_mcp.api.download_xml import CadOrder, retry_not_found
from misumi_mcp.api.errors import DeadlineExceeded, UpstreamError
from misumi_mcp.api.models import CadInfo, WebAssistantEndpoint
from misumi_mcp.api.parsing import query_value
from misumi_mcp.api.webassistant import WebAssistantClient
from misumi_mcp.auth import TermId
from misumi_mcp.cad.archive import download_file_name
from misumi_mcp.cad.models import (
    CadFormat,
    CadJob,
    GeneratedCad,
    ManualReason,
    ManualVerdict,
    PartEvidence,
    StagedArchive,
    Supported,
    ensure_same_part,
    vendor_host,
    vendor_url_from,
)
from misumi_mcp.cad.steps import cad_step
from misumi_mcp.config import ZIP_MAX_TOTAL_BYTES, Clock

PROVIDER_NAME = "smc"

# 網站前端輪詢 download.xml 的間隔。
POLL_INTERVAL_SECONDS = 1.0

# SMC 的格式代碼；與 MISUMI 自家 CADENAS 的代碼不同。
SMC_FORMAT_CODES: Mapping[CadFormat, str] = MappingProxyType(
    {
        CadFormat.SOLIDWORKS: "SOLIDWORKS",
        CadFormat.STEP_AP214: "STEP-2.14a",
    }
)

_ALL_TERMS = frozenset({TermId.MISUMI_CAD, TermId.CADENAS, TermId.SMC_EULA})

# 結尾的一組括號字尾，括號內不含括號。
_PAREN_SUFFIX = re.compile(r"\([^()]*\)\Z")

_PORTAL_HOST = "service.web2cad.co.jp"
_PORTAL_HOST_SUFFIX = ".partcommunity.com"
_AUTH_REQUIRED_HOSTS = frozenset({"www3.panasonic.biz", "industry.panasonic.com"})


def smc_part_name(value: str) -> str:
    """SMC 型號字串的正規化：去掉結尾的一組括號字尾；去掉後是空字串時回原值。"""
    match = _PAREN_SUFFIX.search(value)
    name = value[: match.start()] if match else value
    return name or value


@dataclass(frozen=True)
class WebAssistantFirm:
    """一個可以自動下載的製造商。"""

    endpoint: WebAssistantEndpoint
    # 製造商網址的 host 必須等於它（小寫比較）；只用來判斷 `CadInfo`，不用來組請求網址。
    vendor_host: str
    format_codes: Mapping[CadFormat, str]
    terms: frozenset[TermId]


# 以 `CadInfo.firm` 為鍵；加一個製造商就是加一列。
WEBASSISTANT_FIRMS: Mapping[str, WebAssistantFirm] = MappingProxyType(
    {
        "smc_jp": WebAssistantFirm(
            endpoint=WebAssistantEndpoint(
                firm="smc_jp",
                entry_script="$CADENAS_DATA/23d-libs/smc_jp_assistant/entry.vbb",
                cname="smc_jp",
                server_type="SUPPLIER_EXTERNAL_smc_jp",
            ),
            vendor_host="webassistants.partcommunity.com",
            format_codes=SMC_FORMAT_CODES,
            terms=_ALL_TERMS,
        ),
    }
)


class Web2CadProvider:
    """實作 `CadProvider`。"""

    name = PROVIDER_NAME
    # 網站在 WEB2CAD 下載之後會寫下載歷史（網站前端 `web2CadDownload`，facts §5.6.5）。
    logs_download = True
    log_section = "WEB2CAD"

    def __init__(
        self,
        client: WebAssistantClient,
        http: HttpClient,
        clock: Clock,
        *,
        firms: Mapping[str, WebAssistantFirm] = WEBASSISTANT_FIRMS,
    ):
        self._client = client
        self._http = http
        self._clock = clock
        self._firms = firms

    def assess(self, info: CadInfo) -> Supported | ManualVerdict:
        """純函式：只看 `CadInfo` 的 `firm` 與製造商網址的主機。"""
        classified = self._classify(info)
        if isinstance(classified, WebAssistantFirm):
            return Supported(PROVIDER_NAME)
        return classified

    def required_terms(self, info: CadInfo) -> frozenset[TermId]:
        """不在表中時要求全部條款：寧可多要求，不少要求。"""
        firm = self._firms.get(info.firm) if info.firm else None
        return firm.terms if firm is not None else _ALL_TERMS

    def log_format_code(self, fmt: CadFormat, info: CadInfo | None = None) -> str:
        """SMC 的代碼。"""
        return SMC_FORMAT_CODES[fmt]

    def log_prj_path(self, info: CadInfo) -> str:
        return ""

    def file_evidence(self, staged: StagedArchive) -> list[PartEvidence]:
        """組合件的零件檔名不等於型號，所以只看主檔：stem 去掉結尾的一組括號字尾。"""
        return [PartEvidence("main file", smc_part_name(staged.main_file.stem))]

    async def generate(self, job: CadJob) -> GeneratedCad | ManualVerdict:
        pn = job.ref.part_number
        firm = self._classify(job.info)
        if not isinstance(firm, WebAssistantFirm):
            return firm

        with cad_step(self._clock, "validate", PROVIDER_NAME, pn):
            vendor_part = query_value(job.info.vendor_url, "info") if job.info.vendor_url else None
            if vendor_part:
                # 空的 `info` 視同沒有；製造商網址指的是別的型號時，不送任何 webassistant 請求。
                ensure_same_part(pn, [PartEvidence("vendor URL info", vendor_part)])
            part = await self._client.resolve_part(firm.endpoint, pn)
            if part is None:
                raise UpstreamError(
                    self._client.host, None, f"the manufacturer does not know part number {pn}"
                )

        with cad_step(self._clock, "download", PROVIDER_NAME, pn):
            xml_url = await self._client.generate(firm.endpoint, part, firm.format_codes[job.fmt])
            zip_url, order = await self._listed_zip(job, xml_url)
            zip_name = download_file_name(zip_url)
            zip_path = await retry_not_found(
                self._clock,
                zip_url,
                lambda: self._http.download(
                    zip_url, job.work_dir / zip_name, max_bytes=ZIP_MAX_TOTAL_BYTES
                ),
                deadline=job.deadline,
            )

        evidence = tuple(
            PartEvidence("download.xml NB", smc_part_name(part_.nb))
            for part_ in order.parts
            if part_.nb is not None
        )
        root_hint = next(
            (part_.root_file for part_ in order.parts if part_.root_file is not None), None
        )
        return GeneratedCad(zip_path, evidence, root_hint)

    def _classify(self, info: CadInfo) -> WebAssistantFirm | ManualVerdict:
        """支援的製造商，或讓真人接手的原因；`assess` 與 `generate` 共用同一個判斷。"""
        vendor_url = vendor_url_from(info)
        if not info.has_dynamic_3d:
            return ManualVerdict(
                ManualReason.NO_CAD, "No 3D CAD download is available for this part.", vendor_url
            )
        host = vendor_host(info)
        firm = self._firms.get(info.firm) if info.firm else None
        if firm is not None and host == firm.vendor_host.lower():
            return firm
        if host is not None and (
            host == _PORTAL_HOST
            or (
                host.endswith(_PORTAL_HOST_SUFFIX)
                and host not in {f.vendor_host.lower() for f in self._firms.values()}
            )
        ):
            return ManualVerdict(
                ManualReason.CLOUDFLARE_PORTAL,
                "The vendor CAD portal requires a browser challenge. Ask the user to download from vendor_url or the US product page.",
                vendor_url,
            )
        if host in _AUTH_REQUIRED_HOSTS:
            return ManualVerdict(
                ManualReason.VENDOR_AUTH_REQUIRED,
                "The vendor requires its own account and email verification. Ask the user to download from vendor_url or the US product page.",
                vendor_url,
            )
        return ManualVerdict(
            ManualReason.UNSUPPORTED_VENDOR,
            "This vendor is not supported automatically. Ask the user to download from vendor_url or the US product page.",
            vendor_url,
        )

    async def _listed_zip(self, job: CadJob, xml_url: str) -> tuple[str, CadOrder]:
        """取 download.xml 直到它列出 zip；回傳 zip 網址與列出它的那一份 download.xml。

        尚未列出時每 `POLL_INTERVAL_SECONDS` 重抓一次，下一次等待會超過期限時不等待，直接 raise。
        """
        order = await self._fetch_order(job, xml_url)
        zip_url = self._zip_url(order)
        if zip_url is None:
            with cad_step(self._clock, "poll", PROVIDER_NAME, job.ref.part_number):
                while zip_url is None:
                    if self._clock.monotonic() + POLL_INTERVAL_SECONDS > job.deadline:
                        raise DeadlineExceeded("SMC did not list a zip before the deadline")
                    await self._clock.sleep(POLL_INTERVAL_SECONDS)
                    order = await self._fetch_order(job, xml_url)
                    zip_url = self._zip_url(order)
        return zip_url, order

    async def _fetch_order(self, job: CadJob, xml_url: str) -> CadOrder:
        """一次 download.xml 的 GET，404 短暫還沒放上時重試。"""
        return await retry_not_found(
            self._clock,
            xml_url,
            lambda: self._client.download_xml(xml_url),
            deadline=job.deadline,
        )

    def _zip_url(self, order: CadOrder) -> str | None:
        """zip 網址；尚未完成時 None。服務回報失敗時 raise，不再重抓。"""
        if order.message is not None:
            raise UpstreamError(self._client.host, None, "SMC: " + order.message)
        return order.zip_url
