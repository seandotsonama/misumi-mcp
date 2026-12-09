"""CAD 服務的 provider 介面與依服務類型的分派。

對應表在建構時注入，registry 不 import 任何 provider：新增一個 CAD 服務是新增 provider 模組並
在 `main` 登記一行，不改既有 provider。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from misumi_mcp.api.models import CadInfo, CadSiteType
from misumi_mcp.auth import TermId
from misumi_mcp.cad.models import (
    CadFormat,
    CadJob,
    GeneratedCad,
    ManualReason,
    ManualVerdict,
    PartEvidence,
    StagedArchive,
    Supported,
    vendor_url_from,
)


class CadProvider(Protocol):
    """一個 CAD 服務的流程。HTTP 細節在 `api` 的 client，provider 只負責順序。"""

    name: str  # "rapiddesign" / "cadenas" / "smc"
    logs_download: bool  # 下載後是否寫 MISUMI 下載歷史
    log_section: str  # 下載紀錄的 `cadSection`（網站對每種 CAD 服務用的固定值）

    def assess(self, info: CadInfo) -> Supported | ManualVerdict:
        """這份 CAD 資訊能不能自動下載。純函式，不發請求。"""
        ...

    def required_terms(self, info: CadInfo) -> frozenset[TermId]: ...

    async def generate(self, job: CadJob) -> GeneratedCad | ManualVerdict: ...

    def file_evidence(self, staged: StagedArchive) -> list[PartEvidence]: ...

    def log_format_code(self, fmt: CadFormat, info: CadInfo | None = None) -> str:
        """下載紀錄的 `cadFormat` 值；只在 `logs_download` 為真時被呼叫。"""
        ...

    def log_prj_path(self, info: CadInfo) -> str:
        """下載紀錄的 `prjPath`；只有 CADENAS 有，其他回空字串。"""
        ...


@dataclass(frozen=True)
class Chosen:
    """選中的候選：用這個 `cad_id` 的 CAD 資訊與 provider 下載。"""

    cad_id: str
    info: CadInfo
    provider: CadProvider


CadChoice = Chosen | ManualVerdict


class ProviderRegistry:
    """依 `CadInfo.site_type` 選 provider。"""

    def __init__(self, by_site_type: Mapping[CadSiteType, CadProvider]):
        self._by_site_type = dict(by_site_type)

    def assess(self, info: CadInfo) -> tuple[CadProvider, Supported] | ManualVerdict:
        """登記的 provider 回 `(provider, Supported)`，或 provider 自己的 `ManualVerdict`。

        `NONE`、或沒有動態 3D 資訊是 `no_cad`；其他沒有登記的服務類型（含服務類型未知而有動態
        3D 資訊）是 `unsupported_site_type`。
        """
        if info.site_type is CadSiteType.NONE or not info.has_dynamic_3d:
            return _no_cad()
        provider = self._by_site_type.get(info.site_type) if info.site_type is not None else None
        if provider is None:
            return ManualVerdict(
                ManualReason.UNSUPPORTED_SITE_TYPE,
                "This US CAD provider is not supported automatically. Download from the US product page.",
                vendor_url_from(info),
            )
        result = provider.assess(info)
        return (provider, result) if isinstance(result, Supported) else result

    def choose(self, candidates: Sequence[tuple[str, CadInfo]], has_3d: bool) -> CadChoice:
        """從 `cadIdList` 順序的候選 `(cad_id, info)` 選出要用的 CAD 資訊。

        純函式；`download_cad` 與 `resolve_part_number` 的可用性判斷都只呼叫它，所以兩者對同一
        型號的選擇一致。

        1. 第一個判定為支援的候選。
        2. 沒有支援的候選、但有候選帶動態 3D 資訊：第一個帶動態 3D 資訊的候選的判定。
        3. 沒有任何動態 3D 資訊（含候選為空），但有固定 3D 檔或 `has_3d`：`fixed_reference_only`。
           固定檔可能是系列層級的代表模型，檔名不含型號，無法通過型號比對，所以不自動下載。
        4. 其他：`no_cad`。
        """
        first_verdict: ManualVerdict | None = None
        for cad_id, info in candidates:
            result = self.assess(info)
            if not isinstance(result, ManualVerdict):
                provider, _ = result
                return Chosen(cad_id, info, provider)
            if first_verdict is None and info.has_dynamic_3d:
                first_verdict = result
        if first_verdict is not None:
            return first_verdict
        if has_3d or any(info.fixed_3d_files for _, info in candidates):
            return ManualVerdict(
                ManualReason.FIXED_REFERENCE_ONLY,
                "Only a fixed 3D reference is available; its exact part number cannot be verified. "
                "Review and download it from the US product page.",
                None,
            )
        return _no_cad()


def _no_cad() -> ManualVerdict:
    return ManualVerdict(ManualReason.NO_CAD, "No 3D CAD download is available for this part.", None)
