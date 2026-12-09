"""MISUMI 自家 CADENAS 的 CAD 產生：在規則 JS 沙盒中算 vars、伺服器驗證、產生並下載 zip。

HTTP 細節在 `CadenasClient`，規則 JS 在 `RuleEvaluator`；這裡只負責順序與型號比對。vars、
`tblVars`、零件字串與規則檔內容不進任何 log。
"""

from __future__ import annotations

import asyncio
import re

from misumi_mcp.api import endpoints as ep
from misumi_mcp.api.cadenas import CadenasClient
from misumi_mcp.api.client import HttpClient
from misumi_mcp.api.download_xml import retry_not_found
from misumi_mcp.api.errors import UpstreamError
from misumi_mcp.api.models import CadInfo
from misumi_mcp.auth import TermId
from misumi_mcp.cad.archive import download_file_name
from misumi_mcp.cad.models import (
    CadFormat,
    CadJob,
    GeneratedCad,
    ManualReason,
    ManualVerdict,
    PartEvidence,
    RuleEngineUnavailable,
    StagedArchive,
    Supported,
    ensure_same_part,
)
from misumi_mcp.cad.rules import RuleEvaluator
from misumi_mcp.cad.steps import cad_step
from misumi_mcp.config import ZIP_MAX_TOTAL_BYTES, Clock

PROVIDER_NAME = "cadenas"

_STEP_AP214_CODE = "STEP-AP214"
_SOLIDWORKS_DEFAULT_CODE = "SOLIDWORKS-NATIVE"
# SolidWorks 的格式代碼：`SOLIDWORKS` 或 `SOLIDWORKS-<字尾>`。伺服器不驗證字尾，所以只在網站明確把
# 選項標為 Native 時才採用網站給的字串。
_SOLIDWORKS_CODE = re.compile(r"SOLIDWORKS(-.*)?", re.IGNORECASE | re.DOTALL)


class CadenasRuleCache:
    """規則靜態檔的行程內快取：以 `path` 為鍵，依 `max-age` 過期，不寫磁碟。

    404 與沒有 `max-age` 的回應不快取。同一個 `path` 的並行未命中只發一次請求。快取命中不經過
    `HttpClient`，所以不計入節流。
    """

    def __init__(self, client: CadenasClient, clock: Clock):
        self._client = client
        self._clock = clock
        self._entries: dict[str, tuple[str, float]] = {}
        # path -> (鎖, 持有與等待它的人數)；沒人用了就移除。
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def get(self, path: str) -> str | None:
        """檔案內容；404 回 None。命中且未過 `max-age` 時不發請求。"""
        text = self._hit(path)
        if text is not None:
            return text
        lock, users = self._locks.get(path) or (asyncio.Lock(), 0)
        self._locks[path] = (lock, users + 1)
        try:
            async with lock:
                text = self._hit(path)
                if text is not None:
                    return text
                static = await self._client.fetch_static(path)
                if static is None:
                    return None
                if static.max_age_seconds is not None:
                    self._store(path, static.text, self._clock.monotonic() + static.max_age_seconds)
                return static.text
        finally:
            lock, users = self._locks[path]
            if users <= 1:
                del self._locks[path]
            else:
                self._locks[path] = (lock, users - 1)

    def _hit(self, path: str) -> str | None:
        entry = self._entries.get(path)
        if entry is not None and self._clock.monotonic() < entry[1]:
            return entry[0]
        return None

    def _store(self, path: str, text: str, expires_at: float) -> None:
        """寫入時順便移除已過期的項目，所以記憶體中只留最近一個 `max-age` 內用過的檔案。"""
        now = self._clock.monotonic()
        self._entries = {p: e for p, e in self._entries.items() if now < e[1]}
        self._entries[path] = (text, expires_at)


class CadenasProvider:
    """實作 `CadProvider`。"""

    name = PROVIDER_NAME
    # 網站在 CADENAS 下載之後會寫下載歷史（facts §5.6.5，2026-11-14 觀察到）。
    logs_download = True
    log_section = "PT"

    def __init__(
        self,
        client: CadenasClient,
        cache: CadenasRuleCache,
        rules: RuleEvaluator,
        http: HttpClient,
        clock: Clock,
    ):
        self._client = client
        self._cache = cache
        self._rules = rules
        self._http = http
        self._clock = clock

    def assess(self, info: CadInfo) -> Supported | ManualVerdict:
        """純函式：規則檔存不存在、JS 引擎能不能載入要到 `generate` 才知道。"""
        if not info.has_dynamic_3d:
            return ManualVerdict(ManualReason.NO_CAD, "No 3D CAD download is available for this part.", None)
        if _rule_prj(info) is None:
            return _no_rule_file()
        if not self._rules.enabled:
            return ManualVerdict(
                ManualReason.UNAPPROVED_RULES,
                "Automatic CADENAS downloads require reviewed rule hashes. Download manually.",
                None,
            )
        return Supported(PROVIDER_NAME)

    def required_terms(self, info: CadInfo) -> frozenset[TermId]:
        return frozenset({TermId.MISUMI_CAD, TermId.CADENAS})

    def log_format_code(self, fmt: CadFormat, info: CadInfo | None = None) -> str:
        """與 `generate` 送出的代碼相同；沒有 `CadInfo` 時回預設代碼。"""
        return _format_code(fmt, info)

    def log_prj_path(self, info: CadInfo) -> str:
        """網站送 `/` 開頭的 prj 路徑。"""
        prj = _rule_prj(info)
        return f"/{prj}" if prj else ""

    def file_evidence(self, staged: StagedArchive) -> list[PartEvidence]:
        """型號的證據來自 `LINA` 與 download.xml 的 `NB`；STEP 的檔名是否等於型號沒有確認。"""
        return []

    async def generate(self, job: CadJob) -> GeneratedCad | ManualVerdict:
        pn = job.ref.part_number
        prj = _rule_prj(job.info)
        if prj is None:
            return _no_rule_file()

        with cad_step(self._clock, "rules", PROVIDER_NAME, pn):
            computed = await self._compute_vars(pn, prj)
        if isinstance(computed, ManualVerdict):
            return computed

        with cad_step(self._clock, "validate", PROVIDER_NAME, pn):
            validation = await self._client.validate_vars(prj, computed)
            if not validation.prj_ok:
                raise UpstreamError(
                    self._client.host, None, "CADENAS rejected the computed vars (prjOK != 1)"
                )
            if validation.lina is None:
                raise UpstreamError(self._client.host, None, "test.vbs returned no LINA")
            # vars 不完整時 CADENAS 不報錯，會以預設列產生另一個型號：產生之前先確認 LINA。
            ensure_same_part(pn, [PartEvidence("test.vbs LINA", validation.lina)])

        # 一律用伺服器正規化過的 `tblVars`，不用算出的 vars。
        part = ep.cadenas_part_string(prj, validation.tbl_vars)
        with cad_step(self._clock, "download", PROVIDER_NAME, pn):
            xml_url = await self._client.generate(part, _format_code(job.fmt, job.info))
            order = await retry_not_found(
                self._clock,
                xml_url,
                lambda: self._client.download_xml(xml_url),
                deadline=job.deadline,
            )
            if order.message is not None:
                raise UpstreamError(self._client.host, None, "CADENAS: " + order.message)
            if order.zip_url is None:
                # CADENAS 在 302 時已經產生完成，不輪詢。
                raise UpstreamError(self._client.host, None, "download.xml lists no zip")
            name = download_file_name(order.zip_url)
            zip_url = order.zip_url
            zip_path = await retry_not_found(
                self._clock,
                zip_url,
                lambda: self._http.download(
                    zip_url, job.work_dir / name, max_bytes=ZIP_MAX_TOTAL_BYTES
                ),
                deadline=job.deadline,
            )

        evidence = tuple(
            PartEvidence("download.xml NB", part_.nb)
            for part_ in order.parts
            if part_.nb is not None
        )
        root_hint = next(
            (part_.root_file for part_ in order.parts if part_.root_file is not None), None
        )
        return GeneratedCad(zip_path, evidence, root_hint)

    async def _compute_vars(self, pn: str, prj: str) -> dict[str, str] | ManualVerdict:
        """在規則沙盒中算 vars；這一步不送驗證或產生請求。session 在這一步結束時關閉。"""
        try:
            async with self._rules.session() as session:
                service = await self._cache.get(ep.CADENAS_SERVICE_PATH)
                if service is None:
                    # 網站結構改了，不是這個型號的問題。
                    raise UpstreamError(
                        self._client.host, None, "CADENAS find_type_service.js not found"
                    )
                await session.load_service(service)
                type_ = await session.find_type(pn)
                if type_ is None:
                    return _no_rule_file()
                lookup_source = await self._cache.get(ep.cadenas_lookup_path(type_))
                if lookup_source is None:
                    return _no_rule_file()
                entry = await session.lookup(lookup_source, type_)
                if entry is None:
                    return _no_rule_file()
                lookup_prj, rule_name = entry
                if _strip_slash(lookup_prj) != prj:
                    # 不改用任一方猜測；在取規則檔之前判斷。
                    raise UpstreamError(
                        self._client.host, None, "CADENAS rules disagree with MISUMI prj"
                    )
                try:
                    rule_path = ep.cadenas_rule_path(prj, rule_name)
                except ValueError:
                    raise UpstreamError(
                        self._client.host, None, "CADENAS rules returned an unusable path"
                    ) from None
                rule_source = await self._cache.get(rule_path)
                if rule_source is None:
                    return _no_rule_file()
                return await session.run_rule(rule_source, pn, type_, lookup_prj)
        except RuleEngineUnavailable:
            return ManualVerdict(
                ManualReason.JS_ENGINE_UNAVAILABLE,
                "CADENAS rules are disabled unless reviewed hashes are configured and the JS engine is available. Please download manually from the product page.",
                None,
            )


def _format_code(fmt: CadFormat, info: CadInfo | None) -> str:
    """`generate` 送出的 `format` 與下載紀錄的 `cadFormat` 共用這一個函式。"""
    if fmt is CadFormat.STEP_AP214:
        return _STEP_AP214_CODE
    if info is not None:
        for group, options in info.format_versions.items():
            if group.replace("®", "").strip().casefold() != "solidworks":
                continue
            native = next((o for o in options if "native" in o.label.casefold()), None)
            if native is not None and _SOLIDWORKS_CODE.fullmatch(native.format.strip()):
                return native.format
            break
    return _SOLIDWORKS_DEFAULT_CODE


def _strip_slash(prj: str) -> str:
    return prj[1:] if prj.startswith("/") else prj


def _rule_prj(info: CadInfo) -> str | None:
    """去掉開頭 `/` 的 prj；缺少或少於三段（兩段目錄加檔名）時 None。"""
    if not info.prj:
        return None
    prj = _strip_slash(info.prj)
    return prj if len(prj.split("/")) >= 3 else None


def _no_rule_file() -> ManualVerdict:
    return ManualVerdict(
        ManualReason.NO_RULE_FILE,
        "No supported CADENAS rule is available for this part. Download from the US product page.",
        None,
    )
