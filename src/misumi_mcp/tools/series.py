"""系列與完整型號的 MCP 工具：get_series、resolve_part_number。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from mcp.server.fastmcp import FastMCP

from misumi_mcp.api.errors import ApiError, MisumiMcpError
from misumi_mcp.api.misumi import MisumiApi
from misumi_mcp.api.models import CadRef, PartNumberPage, PartNumberQuery
from misumi_mcp.api.spec_choices import (
    SpecTable,
    build_spec_table,
    can_eliminate,
    check_applied,
    check_elimination,
    check_options_applied,
    dependent_specs,
    is_complete,
    leaves,
    needs_elimination,
    no_match_error,
    numeric_inputs,
    numeric_of,
    numeric_specs,
    option_inputs,
    option_specs,
    range_dicts,
    split_deferred,
    summarize_choices,
    unaccepted_hint,
    validate_specs,
    value_dicts,
)
from misumi_mcp.config import StateBusy
from misumi_mcp.tools.errors import error_response

if TYPE_CHECKING:
    from misumi_mcp.cad.models import CadAvailability

_log = logging.getLogger(__name__)

AvailabilityFn = Callable[[Sequence[CadRef], bool], "Awaitable[CadAvailability]"]

# 規格表摘要的長度上限（字元）。
SPEC_SUMMARY_LIMIT = 2000

_SKIPPED_TAGS = {"script", "style"}
_LINE_TAGS = {"p", "div", "br", "li", "tr", "table", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6"}
_CELL_SEPARATOR = " | "


class _TextExtractor(HTMLParser):
    """HTML 轉純文字：表格每列一行，儲存格以 | 分隔。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._pieces: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _SKIPPED_TAGS:
            self._skipping += 1
        elif tag in ("td", "th"):
            self._pieces.append(_CELL_SEPARATOR)
        elif tag in _LINE_TAGS:
            self._pieces.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED_TAGS:
            self._skipping = max(0, self._skipping - 1)
        elif tag in _LINE_TAGS:
            self._pieces.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self._pieces.append(data)

    def text(self) -> str:
        lines = []
        for raw in "".join(self._pieces).split("\n"):
            line = " ".join(raw.split())
            line = line.strip(" |").strip()
            if line:
                lines.append(line)
        return "\n".join(lines)


def html_to_text(html: str) -> str | None:
    """規格表的 HTML 轉成精簡的純文字；沒有內容時回傳 None。"""
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    text = extractor.text()
    if not text:
        return None
    if len(text) > SPEC_SUMMARY_LIMIT:
        text = text[:SPEC_SUMMARY_LIMIT].rstrip() + "…"
    return text


def register_series_tools(
    mcp: FastMCP,
    api: MisumiApi,
    availability: AvailabilityFn | None = None,
) -> None:
    """註冊 get_series 與 resolve_part_number。

    `availability` 是 `CadService.availability` 的簽名；沒有注入時，完整型號的回應不含 `cad`。
    """

    async def part_numbers(
        series_code: str, part_number: str | None, specs: Mapping[str, str]
    ) -> PartNumberPage:
        return await api.search_part_numbers(PartNumberQuery(series_code, part_number, specs), None)

    async def base_page(series_code: str, part_number: str | None) -> PartNumberPage:
        """不帶規格的基礎回應；帶了型號卻沒有結果時，分辨是系列不存在還是型號不存在。"""
        try:
            return await part_numbers(series_code, part_number, {})
        except ApiError as exc:
            if exc.code != "series_not_found" or not part_number:
                raise
            await api.series_detail(series_code)  # 系列也不存在時 raise series_not_found
            raise ApiError(
                "part_number_not_found", f"part number {part_number} not in {series_code}"
            ) from exc

    async def leave_one_out(
        series_code: str,
        part_number: str | None,
        base: PartNumberPage | None,
        resolved: Mapping[str, str],
        inputs: Mapping[str, str],
    ) -> dict[str, PartNumberPage]:
        """對每個數值輸入，拿掉它、保留其他輸入再查一次，用該回應的範圍檢查它。

        數值的範圍會隨其他輸入改變，單看縮小後的回應攔不到依賴其他輸入的值。
        """
        pages: dict[str, PartNumberPage] = {}
        for spec_code, value in inputs.items():
            rest = {k: v for k, v in resolved.items() if k != spec_code}
            if rest or base is None:
                page = await part_numbers(series_code, part_number, rest)
            else:
                page = base
            check_elimination(spec_code, value, page, list(rest))
            pages[spec_code] = page
        return pages

    async def narrow(
        series_code: str,
        part_number: str | None,
        base: PartNumberPage | None,
        table: SpecTable,
        resolved: Mapping[str, str],
        wanted: Mapping[str, Any],
    ) -> PartNumberPage:
        """以轉好的輸入縮小；沒有結果時分辨是數值超出範圍還是組合沒有型號。"""
        if not resolved:
            return base if base is not None else await part_numbers(series_code, part_number, {})
        page = await part_numbers(series_code, part_number, resolved)
        inputs = numeric_inputs(table, resolved)
        if page.total_count == 0:
            if can_eliminate(inputs):
                await leave_one_out(series_code, part_number, base, resolved, inputs)
            raise no_match_error(table, wanted)
        check_applied(page, inputs)
        check_options_applied(page, option_inputs(table, resolved))
        return page

    async def cad_availability(refs: Sequence[CadRef], has_3d: bool) -> dict:
        """CAD 可用性；查不到時降級，完整型號照常回傳。"""
        try:
            cad = await availability(refs, has_3d)
        except MisumiMcpError as exc:
            _log.warning("Could not tell whether the CAD can be downloaded: %s", type(exc).__name__)
            return {
                "auto": None,
                "reason": "unknown",
                "message": "CAD availability could not be determined. Try download_cad, or check again later.",
            }
        if cad.auto:
            return {"auto": True, "provider": cad.provider}
        return {"auto": False, "reason": cad.reason.value}

    async def complete_response(series_code: str, page: PartNumberPage) -> dict:
        part = page.parts[0]
        brand_code = part.brand_code
        if not brand_code:
            brand_code = (await api.series_detail(series_code)).summary.brand_code
        response: dict = {
            "complete": True,
            "part_number": part.part_number,
            "brand_code": brand_code,
            "numeric_specs": numeric_specs(page),
        }
        options = option_specs(page)
        if options:
            response["option_specs"] = options
        if availability is not None:
            refs = [CadRef(part.part_number, series_code, brand_code, c) for c in page.cad_ids]
            response["cad"] = await cad_availability(refs, part.has_3d)
        return response

    async def incomplete_response(
        series_code: str,
        part_number: str | None,
        base: PartNumberPage | None,
        table: SpecTable,
        page: PartNumberPage,
        resolved: Mapping[str, str],
    ) -> dict:
        inputs = numeric_inputs(table, resolved)
        dependents: list[dict[str, Any]] = []
        hint: str | None = None
        if inputs and needs_elimination(page):
            if can_eliminate(inputs):
                eliminated = await leave_one_out(series_code, part_number, base, resolved, inputs)
                dependents = dependent_specs(page, eliminated, set(resolved))
            else:
                hint = unaccepted_hint(page, inputs)
        response = {
            "complete": False,
            **summarize_choices(page, table, resolved),
            "dependent_specs": dependents,
            "unaccepted_hint": hint,
            "total_count": page.total_count,
        }
        options = option_specs(page)
        if options:
            response["option_specs"] = options
        return response

    @mcp.tool()
    async def get_series(series_code: str) -> dict:
        """Read a MISUMI US series, its specifications and CAD availability.

        series_code comes from search_parts. Returns the English series name,
        brand, category, has_3d_cad, specification codes, native units, available
        values and numeric min/max/step ranges, plus spec_summary text. Child
        values may be labeled parent / child. Use resolve_part_number to select
        specifications and obtain a complete part number."""
        series_code = series_code.strip()
        try:
            detail = await api.series_detail(series_code)
            base = await api.search_part_numbers(PartNumberQuery(series_code, None, {}), None)
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)
        summary = detail.summary
        return {
            "series_code": summary.series_code,
            "series_name": summary.series_name,
            "brand_code": summary.brand_code,
            "brand_name": summary.brand_name,
            "category_code": summary.category_code,
            "category_name": summary.category_name,
            "has_3d_cad": detail.has_3d_cad,
            "specs": [
                {
                    "spec_code": field.spec_code,
                    "name": field.name,
                    "unit": field.unit,
                    "values": value_dicts(leaves(field)),
                    "numeric": (
                        {"ranges": range_dicts(numeric_of(field))}
                        if numeric_of(field) is not None
                        else None
                    ),
                }
                for field in base.specs
            ],
            "spec_summary": (
                html_to_text(detail.specification_html) if detail.specification_html else None
            ),
        }

    @mcp.tool()
    async def resolve_part_number(
        series_code: str,
        specs: dict[str, str | int | float] | None = None,
        part_number: str | None = None,
    ) -> dict:
        """Configure a MISUMI US series to obtain a complete part number.

        Supply series_code and optionally an incomplete part_number. specs maps
        codes to discrete value codes or exact labels, or numeric dimensions in
        the returned native units and allowed ranges/steps. Do not convert inch
        and metric values implicitly. Machining options may be deferred until the
        base part is complete. A complete result includes part_number, brand_code,
        numeric_specs, option_specs and CAD availability. Otherwise use selected,
        open, fixed and dependent specifications and candidates to refine the
        selection. Invalid inputs report error/problem and permitted values."""
        series_code = series_code.strip()
        wanted = dict(specs or {})
        part_number = (part_number or "").strip() or None
        try:
            base = await base_page(series_code, part_number)
            table = build_spec_table(base)
            known, deferred = split_deferred(table, base, wanted)
            resolved = validate_specs(table, known)
            page = await narrow(series_code, part_number, base, table, resolved, wanted)

            # 目前查詢用的型號與對應的「不帶規格」回應；加工選項的第二階段會換成完整型號。
            query_part, query_base = part_number, base
            if deferred and is_complete(page):
                # 完整的回應帶出這個型號的加工選項（空表示沒有），型號已決定其他輸入，所以
                # 只用完整型號加上這些加工選項輸入再查一次。
                query_part, query_base = page.parts[0].part_number, None
                table = build_spec_table(page)
                resolved = validate_specs(table, deferred)
                page = await narrow(series_code, query_part, query_base, table, resolved, wanted)
                deferred = {}

            if is_complete(page):
                return await complete_response(series_code, page)
            response = await incomplete_response(
                series_code, query_part, query_base, table, page, resolved
            )
            if deferred:
                response["deferred_specs"] = list(deferred)
            return response
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)
