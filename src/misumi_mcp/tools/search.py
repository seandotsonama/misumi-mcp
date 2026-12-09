"""搜尋與分類的 MCP 工具：search_parts、browse_categories。"""

from __future__ import annotations

import unicodedata

from mcp.server.fastmcp import FastMCP

from misumi_mcp.api.errors import MisumiMcpError
from misumi_mcp.api.misumi import MisumiApi
from misumi_mcp.api.models import Category, SeriesPage, SeriesQuery, SeriesSummary
from misumi_mcp.api.spec_choices import spec_filter_entries, validate_filters
from misumi_mcp.config import StateBusy
from misumi_mcp.tools.errors import error_response

# 每頁的系列數；has_next_page = page * SERIES_PAGE_SIZE < total_count。
SERIES_PAGE_SIZE = 20
# 型號建議的數量；只用來找「完全命中」的型號。
SUGGEST_COUNT = 10


def _normalize(text: str) -> str:
    """型號比對用的正規化：全形轉半形、去掉空白、不分大小寫。"""
    return "".join(unicodedata.normalize("NFKC", text).split()).upper()


def _series_dict(series: SeriesSummary) -> dict:
    return {
        "series_code": series.series_code,
        "series_name": series.series_name,
        "brand_code": series.brand_code,
        "brand_name": series.brand_name,
        "category_code": series.category_code,
        "category_name": series.category_name,
        "min_days_to_ship": series.min_days_to_ship,
        "max_days_to_ship": series.max_days_to_ship,
        "has_3d_cad": series.has_3d_cad,
    }


def _child_dict(category: Category) -> dict:
    return {"category_code": category.category_code, "category_name": category.category_name}


def register_search_tools(mcp: FastMCP, api: MisumiApi) -> None:
    """註冊 search_parts 與 browse_categories。"""

    @mcp.tool()
    async def search_parts(
        keyword: str | None = None,
        category_code: str | None = None,
        specs: dict[str, list[str]] | None = None,
        page: int = 1,
    ) -> dict:
        """Search MISUMI US by English keyword, part number or category code.

        Supply keyword and/or category_code from browse_categories. specs maps
        specification codes to lists of values from a previous search_parts
        response's spec_filters (not get_series); values in one field are ORed.
        page starts at 1. An exact part-number match returns part_numbers and its
        series. Other searches return series, pagination and spec_filters. Use
        get_series and resolve_part_number to configure a part. Keep the units
        returned by MISUMI; never silently convert inch and metric specifications."""
        keyword = (keyword or "").strip() or None
        category_code = (category_code or "").strip() or None
        if keyword is None and category_code is None:
            return {"error": "Provide keyword (an English keyword or part number) or category_code."}
        if page < 1:
            return {"error": "page must be an integer of at least 1."}
        filters = {code: tuple(values) for code, values in (specs or {}).items() if values}

        try:
            if keyword is not None:
                hits = await api.suggest_part_numbers(keyword, SUGGEST_COUNT)
                wanted = _normalize(keyword)
                exact = [h for h in hits if _normalize(h.part_number) == wanted]
                if exact:
                    series = await api.search_types(exact[0].part_number)
                    return {
                        "part_numbers": [
                            {
                                "part_number": h.part_number,
                                "series_code": h.series_code,
                                "brand_code": h.brand_code,
                                "brand_name": h.brand_name,
                            }
                            for h in exact
                        ],
                        "series": [_series_dict(s) for s in series],
                    }
            query = SeriesQuery(
                keyword=keyword,
                category_code=category_code,
                specs=filters,
                page=page,
                page_size=SERIES_PAGE_SIZE,
            )
            result = await api.search_series(query)
            if filters:
                await _validate_filters(api, query, result)
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)

        response: dict = {
            "series": [_series_dict(s) for s in result.series],
            "total_count": result.total_count,
            "page": result.page,
            "has_next_page": result.has_next_page,
            "spec_filters": spec_filter_entries(result.spec_filters),
        }
        if not result.series:
            response["suggestion"] = _empty_suggestion(result.total_count, page, bool(filters))
        return response

    @mcp.tool()
    async def browse_categories(category_code: str | None = None) -> dict:
        """Browse the MISUMI US category tree in English.

        With no category_code, return top-level categories and their children.
        With a code, return that category's direct children and is_leaf. A leaf
        category can be passed to search_parts; non-leaf categories also search
        their descendants."""
        category_code = (category_code or "").strip() or None
        try:
            tree = await api.category_tree(category_code)
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)

        if category_code is None:
            return {
                "categories": [
                    {**_child_dict(c), "children": [_child_dict(k) for k in c.children]}
                    for c in tree
                ]
            }
        node = next((c for c in tree if c.category_code == category_code), tree[0])
        if node.is_leaf:
            message = (
                f"{node.category_code} is a leaf category. Use it as category_code in search_parts."
            )
        else:
            message = (
                f"{node.category_code} has subcategories. Call browse_categories with a child code "
                "to inspect it, or search this parent code to include its descendants."
            )
        return {
            "category_code": node.category_code,
            "category_name": node.category_name,
            "is_leaf": node.is_leaf,
            "children": [_child_dict(k) for k in node.children],
            "message": message,
        }


async def _validate_filters(api: MisumiApi, query: SeriesQuery, result: SeriesPage) -> None:
    """篩選的代碼與值要出現在回應的 facet；MISUMI 對未知的篩選不報錯而是忽略。

    篩選後的回應仍帶完整的 facet，所以一般不需要額外請求。有結果卻沒有任何 facet 表示這裡不
    支援規格篩選（例如上層分類），直接回 unknown_spec。只有結果為 0 筆而且回應沒有 facet 時，
    才以同一個關鍵字或分類、不帶篩選再查一次取得 facet 來驗證。
    """
    if result.spec_filters or result.total_count > 0:
        validate_filters(result.spec_filters, query.specs, applied=True)
        return
    unfiltered = await api.search_series(
        SeriesQuery(query.keyword, query.category_code, {}, 1, query.page_size)
    )
    validate_filters(unfiltered.spec_filters, query.specs, applied=False)


def _empty_suggestion(total_count: int, page: int, filtered: bool) -> str:
    if total_count > 0:
        return f"Page {page} is out of range for {total_count} results. Use a smaller page."
    hints = [
        "Try another English keyword or a part-number prefix",
        "or use browse_categories to find a category_code to search",
    ]
    if filtered:
        hints.insert(1, "or broaden the specs filters")
    return "No matching series. " + ", ".join(hints) + "."
