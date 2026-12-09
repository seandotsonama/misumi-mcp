"""MISUMI RapidDesign 的 CAD 產生：要求、輪詢、下載 zip。HTTP 細節在 `RapidDesignClient`。"""

from __future__ import annotations

from misumi_mcp.api.client import HttpClient
from misumi_mcp.api.errors import DeadlineExceeded, UpstreamError
from misumi_mcp.api.models import CadInfo
from misumi_mcp.api.rapiddesign import RapidDesignClient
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
)
from misumi_mcp.cad.steps import cad_step
from misumi_mcp.config import ZIP_MAX_TOTAL_BYTES, Clock

PROVIDER_NAME = "rapiddesign"

# `request_cad` 的 `formatType` 與下載紀錄的 `cadFormat` 共用這一張表。
_FORMAT_CODES = {
    CadFormat.SOLIDWORKS: "SW",
    CadFormat.STEP_AP214: "STEP_AP214",
}

FIRST_POLL_DELAY_SECONDS = 5.0
POLL_INTERVAL_SECONDS = 2.0


class RapidDesignProvider:
    """實作 `CadProvider`。"""

    name = PROVIDER_NAME
    logs_download = True
    log_section = "CPRO"

    def __init__(self, client: RapidDesignClient, http: HttpClient, clock: Clock):
        self._client = client
        self._http = http
        self._clock = clock

    def assess(self, info: CadInfo) -> Supported | ManualVerdict:
        if info.has_dynamic_3d:
            return Supported(PROVIDER_NAME)
        return ManualVerdict(ManualReason.NO_CAD, "No 3D CAD download is available for this part.", None)

    def required_terms(self, info: CadInfo) -> frozenset[TermId]:
        return frozenset({TermId.MISUMI_CAD})

    def log_format_code(self, fmt: CadFormat, info: CadInfo | None = None) -> str:
        return _FORMAT_CODES[fmt]

    def log_prj_path(self, info: CadInfo) -> str:
        return ""

    async def generate(self, job: CadJob) -> GeneratedCad | ManualVerdict:
        ref = job.ref
        ticket = await self._client.request_cad(
            ref.brand_code,
            ref.part_number,
            ref.series_code,
            _FORMAT_CODES[job.fmt],
            job.session.user_code,
        )
        output_path = ticket.output_path
        if output_path is None:
            with cad_step(self._clock, "poll", PROVIDER_NAME, ref.part_number):
                output_path = await self._poll(job, ticket.reception_code)

        name = download_file_name(output_path)
        with cad_step(self._clock, "download", PROVIDER_NAME, ref.part_number):
            zip_path = await self._http.download(
                output_path, job.work_dir / name, max_bytes=ZIP_MAX_TOTAL_BYTES
            )
        return GeneratedCad(zip_path, _zip_name_evidence(name), None)

    def file_evidence(self, staged: StagedArchive) -> list[PartEvidence]:
        return [PartEvidence("main file", staged.main_file.stem)]

    async def _poll(self, job: CadJob, reception_code: str) -> str:
        """首次等 5 秒再查，之後每 2 秒查一次，直到完成或失敗。

        等待之後會超過期限時不等待，直接 raise。
        """
        delay = FIRST_POLL_DELAY_SECONDS
        while True:
            if self._clock.monotonic() + delay > job.deadline:
                raise DeadlineExceeded("RapidDesign did not finish before the deadline")
            await self._clock.sleep(delay)
            delay = POLL_INTERVAL_SECONDS
            status = await self._client.inquire(reception_code, job.ref.series_code)
            if status.processing_status == "1" and status.output_path:
                return status.output_path
            if status.processing_status == "0":
                raise UpstreamError(
                    self._client.host, None, "RapidDesign failed to generate the CAD data"
                )


def _zip_name_evidence(name: str) -> tuple[PartEvidence, ...]:
    """`<型號>_<格式字尾>.zip` 中，最後一個 `_` 之前的部分是型號；檔名不是這個形狀時沒有證據。"""
    if not name.lower().endswith(".zip"):
        return ()
    part_number, sep, _suffix = name[: -len(".zip")].rpartition("_")
    if not sep or not part_number:
        return ()
    return (PartEvidence("zip file name", part_number),)
