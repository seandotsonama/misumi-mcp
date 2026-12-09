"""MisumiApi 的型錄方法：以錄製的 fixture 驗證解析成資料模型，以及 errorList 與不存在的代碼的分類。

fixture 是匿名 HTTP 的錄製。partNumberSpecList、specValueList 與子值完整保留；partNumberList 與
seriesList 的陣列只保留需要的項目，所以 partNumberList 的長度不代表 MISUMI 的 totalCount。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from fakes.catalog import (
    APPLICATION_ID,
    CATEGORY_PATH,
    PART_NUMBER_PATH,
    SERIES_PATH,
    SUGGEST_PATH,
    TYPE_SEARCH_PATH,
    fixture_json,
    has,
    make_catalog_api,
    query_is,
    serve,
)
from misumi_mcp.api.errors import ApiError

WAIT = 10  # 單一呼叫的牆鐘上限（秒）；只用來避免測試卡住，不是被測的行為。
LHFRW_SERIES = "110300027150"
DR4_CODE = "mig00000000017876"
JP_NO_LUBE_CODE = "mig00000000000679"


async def _bounded(awaitable: Any) -> Any:
    return await asyncio.wait_for(awaitable, WAIT)


def _spec(page_or_detail: Any, code: str) -> Any:
    return next(spec for spec in page_or_detail.specs if spec.spec_code == code)


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_suggest_returns_each_part_number_hit_with_its_series_and_brand(
    built, data_dir, upstream, clock
):
    serve(upstream, SUGGEST_PATH, "suggest_sfj6_100_hit.json")
    api = make_catalog_api(built, data_dir, upstream, clock)

    hits = await _bounded(api.suggest_part_numbers("SFJ6-100", 5))

    assert [(h.part_number, h.series_code, h.brand_code, h.brand_name) for h in hits] == [
        ("SFJ6-100", "110302634310", "MSM1", "MISUMI")
    ], "the suggestion hit was not parsed into part number, series, and brand"
    sent = upstream.requests(SUGGEST_PATH)[-1].query
    assert sent["keyword"] == "SFJ6-100" and sent["count"] == "5", (
        "the keyword and count were not sent to the suggest endpoint"
    )
    assert sent["applicationId"] == APPLICATION_ID and sent["lang"] == "ENG", (
        "a catalog request did not carry applicationId and lang=ENG"
    )


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_type_search_returns_the_series_summary_with_days_to_ship_and_three_d_flag(
    built, data_dir, upstream, clock
):
    serve(upstream, TYPE_SEARCH_PATH, "type_search_sfj6_100.json")
    api = make_catalog_api(built, data_dir, upstream, clock)

    series = await _bounded(api.search_types("SFJ6-100"))

    assert len(series) == 1
    summary = series[0]
    assert (summary.series_code, summary.brand_code, summary.brand_name) == (
        "110302634310",
        "MSM1",
        "MISUMI",
    )
    assert summary.category_code == "M0101000000"
    assert (summary.min_days_to_ship, summary.max_days_to_ship) == (4, 99)
    assert summary.has_3d_cad is True, "a cadType 2 (3D) entry must set has_3d_cad"


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_series_search_returns_summary_rows_from_the_fixture_in_order(
    built, data_dir, upstream, clock
):
    from misumi_mcp.api.models import SeriesQuery

    fixture = "series_search_linear_keyword_p1.json"
    serve(upstream, SERIES_PATH, fixture, when=query_is("keyword", "線性軸承"))
    api = make_catalog_api(built, data_dir, upstream, clock)
    raw = fixture_json(fixture)

    page = await _bounded(
        api.search_series(
            SeriesQuery(keyword="線性軸承", category_code=None, specs={}, page=1, page_size=20)
        )
    )

    assert page.total_count == raw["totalCount"]
    assert page.page == 1
    assert [s.series_code for s in page.series] == [r["seriesCode"] for r in raw["seriesList"]]
    first, first_raw = page.series[0], raw["seriesList"][0]
    assert (first.series_name, first.brand_code, first.brand_name) == (
        first_raw["seriesName"],
        first_raw["brandCode"],
        first_raw["brandName"],
    )
    assert (first.category_code, first.category_name) == (
        first_raw["categoryCode"],
        first_raw["categoryName"],
    )
    assert first.has_3d_cad == any(c["cadType"] == "2" for c in first_raw["cadTypeList"])


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_category_tree_without_a_code_returns_the_nine_top_categories_with_children(
    built, data_dir, upstream, clock
):
    serve(
        upstream,
        CATEGORY_PATH,
        "category_search_top.json",
        when=lambda r: "categoryCode" not in r.query,
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    nodes = await _bounded(api.category_tree(None))

    assert [n.category_code for n in nodes] == [
        "mech",
        "mech_screw",
        "mech_material",
        "el_wire",
        "el_control",
        "fs_health",
        "press",
        "mold",
        "injection",
    ]
    assert all(n.children for n in nodes), (
        "every top-level category should list its child categories"
    )
    assert all(n.is_leaf is None for n in nodes), (
        "is_leaf is only reported for the node that was queried, not for a listing without a code"
    )


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_category_tree_reports_the_queried_leaf_node_as_leaf_with_no_children(
    built, data_dir, upstream, clock
):
    serve(
        upstream,
        CATEGORY_PATH,
        "category_search_m0104000000.json",
        when=query_is("categoryCode", "M0104000000"),
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    nodes = await _bounded(api.category_tree("M0104000000"))

    assert len(nodes) == 1 and nodes[0].category_code == "M0104000000"
    assert nodes[0].is_leaf is True, "a queried node with no child categories is the bottom level"
    assert not nodes[0].children


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_category_tree_reports_a_node_with_children_as_not_leaf_and_leaves_child_leaf_unlabelled(
    built, data_dir, upstream, clock
):
    # categoryLevel=2 cuts the tree at the direct children, so every child's childCategoryList is empty
    # in this response. The implementation must not read that emptiness as "leaf".
    serve(
        upstream,
        CATEGORY_PATH,
        "category_search_m0100000000.json",
        when=query_is("categoryCode", "M0100000000"),
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    nodes = await _bounded(api.category_tree("M0100000000"))

    queried = nodes[0]
    assert queried.category_code == "M0100000000"
    assert queried.is_leaf is False
    assert "M0107000000" in [c.category_code for c in queried.children]
    assert all(c.is_leaf is None for c in queried.children), (
        "children carry no leaf judgement; is_leaf is only for the queried node"
    )


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_category_tree_for_a_nonexistent_code_raises_category_not_found(
    built, data_dir, upstream, clock
):
    serve(
        upstream,
        CATEGORY_PATH,
        "category_search_nonexistent.json",
        when=query_is("categoryCode", "M0107010000"),
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    with pytest.raises(ApiError) as raised:
        await _bounded(api.category_tree("M0107010000"))

    assert raised.value.code == "category_not_found"


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_error_list_in_a_catalog_response_is_raised_as_api_error_with_the_misumi_code(
    built, data_dir, upstream, clock
):
    serve(upstream, CATEGORY_PATH, "category_search_error_ancester_type.json", status=400)
    api = make_catalog_api(built, data_dir, upstream, clock)

    with pytest.raises(ApiError) as raised:
        await _bounded(api.category_tree(None))

    assert raised.value.code == "API000101", "the errorList code was not carried into ApiError"
    assert "ancesterType" in raised.value.message


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_series_detail_parses_summary_specification_html_and_three_d_flag(
    built, data_dir, upstream, clock
):
    serve(upstream, SERIES_PATH, "series_detail_lhfrw.json", when=query_is("field", "@detail"))
    api = make_catalog_api(built, data_dir, upstream, clock)

    detail = await _bounded(api.series_detail(LHFRW_SERIES))

    assert detail.summary.series_code == LHFRW_SERIES
    assert detail.summary.category_code == "M0104000000"
    assert detail.has_3d_cad is True
    assert detail.specification_html is not None and "規格表" in detail.specification_html


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_series_detail_for_a_nonexistent_series_raises_series_not_found(
    built, data_dir, upstream, clock
):
    # MISUMI answers 200 with an empty seriesList and no totalCount key.
    serve(
        upstream,
        SERIES_PATH,
        "series_detail_nonexistent.json",
        when=query_is("seriesCode", "110399999999"),
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    with pytest.raises(ApiError) as raised:
        await _bounded(api.series_detail("110399999999"))

    assert raised.value.code == "series_not_found"


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_part_number_search_without_specs_reports_total_completeness_and_guide_counts(
    built, data_dir, upstream, clock
):
    from misumi_mcp.api.models import PartNumberQuery

    serve(upstream, PART_NUMBER_PATH, "part_number_search_lhfrw_base.json")
    api = make_catalog_api(built, data_dir, upstream, clock)

    page = await _bounded(
        api.search_part_numbers(
            PartNumberQuery(series_code=LHFRW_SERIES, part_number=None, specs={}), None
        )
    )

    assert page.total_count == 1035
    assert page.complete is False, "completeFlag 0 must parse as not complete"
    assert (page.guide_count, page.max_guide_count) == (0, 13)
    assert {s.spec_code for s in page.specs} == {
        s["specCode"]
        for s in fixture_json("part_number_search_lhfrw_base.json")["partNumberSpecList"]
    }, "every partNumberSpecList field should be parsed into a spec"


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_complete_part_number_search_parses_completeness_guide_counts_and_the_single_part(
    built, data_dir, upstream, clock
):
    from misumi_mcp.api.models import PartNumberQuery

    serve(upstream, PART_NUMBER_PATH, "part_number_search_lhfrw_base.json")
    serve(
        upstream,
        PART_NUMBER_PATH,
        "part_number_search_lhfrw_complete.json",
        when=has("jp000048431"),
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    page = await _bounded(
        api.search_part_numbers(
            PartNumberQuery(
                series_code=LHFRW_SERIES,
                part_number=None,
                specs={
                    "00000004087": DR4_CODE,
                    "typeCode": "LHFRW",
                    "jp000048431": JP_NO_LUBE_CODE,
                },
            ),
            None,
        )
    )

    assert page.complete is True
    assert page.total_count == 1
    assert (page.guide_count, page.max_guide_count) == (13, 13)
    assert [p.part_number for p in page.parts] == ["LHFRW4"]


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_selected_hidden_and_child_values_are_parsed_with_their_raw_labels(
    built, data_dir, upstream, clock
):
    from misumi_mcp.api.models import PartNumberQuery

    serve(upstream, PART_NUMBER_PATH, "part_number_search_lhfrw_base.json")
    serve(
        upstream,
        PART_NUMBER_PATH,
        "part_number_search_lhfrw_dr4.json",
        when=query_is("00000004087", DR4_CODE),
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    page = await _bounded(
        api.search_part_numbers(
            PartNumberQuery(
                series_code=LHFRW_SERIES, part_number=None, specs={"00000004087": DR4_CODE}
            ),
            None,
        )
    )

    dr = _spec(page, "00000004087")
    assert [v.value for v in dr.values if v.selected] == [DR4_CODE], (
        "the chosen dimension value is not flagged selected"
    )
    type_code = _spec(page, "typeCode")
    hidden = {v.value: v.hidden for v in type_code.values}
    assert hidden["LHFRW"] is False and hidden["LHFRW-N"] is True, (
        "hiddenFlag was not parsed per value under the narrowed response"
    )
    surface = _spec(page, "00000145925")
    parent_b = next(v for v in surface.values if v.value == "b")
    assert [c.label for c in parent_b.children] == ["鍍低溫黑色鉻", "鍍無電解鎳"], (
        "child labels must be the site's raw text; the 父值 / 子值 composite is only built by the tools"
    )


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_numeric_fields_report_ranges_and_echoed_value_for_base_and_alteration_options(
    built, data_dir, upstream, clock
):
    from misumi_mcp.api.models import PartNumberQuery

    serve(
        upstream,
        PART_NUMBER_PATH,
        "part_number_search_sfj_base.json",
        when=lambda r: "partNumber" not in r.query,
    )
    serve(
        upstream,
        PART_NUMBER_PATH,
        "part_number_search_sfj6_100_fc10.json",
        when=query_is("00000327985", "10"),
    )
    api = make_catalog_api(built, data_dir, upstream, clock)

    base = await _bounded(
        api.search_part_numbers(
            PartNumberQuery(series_code="110302634310", part_number=None, specs={}), None
        )
    )
    length = _spec(base, "00000004019")
    assert length.numeric is not None
    assert [(r.min, r.max, r.step) for r in length.numeric.ranges] == [(10, 1500, 1)]
    assert length.numeric.echoed_value is None

    narrowed = await _bounded(
        api.search_part_numbers(
            PartNumberQuery(
                series_code="110302634310", part_number="SFJ6-100", specs={"00000327985": "10"}
            ),
            None,
        )
    )
    fc = next(f for f in narrowed.alteration_specs if f.spec_code == "00000327985")
    assert fc.numeric.echoed_value == "10"
    assert [(r.min, r.max) for r in fc.numeric.ranges] == [(2, 30)]
    a_option = next(f for f in narrowed.alteration_specs if f.spec_code == "00000327984")
    assert a_option.numeric.echoed_value is None
    assert [(r.min, r.max) for r in a_option.numeric.ranges] == [(2, 90)], (
        "the A-option range must be the one reported under FC=10, not the unrestricted 2-898"
    )


@pytest.mark.case("T-60")
@pytest.mark.asyncio
async def test_part_number_search_for_a_nonexistent_series_raises_series_not_found(
    built, data_dir, upstream, clock
):
    # This answer has no totalCount key at all (partNumberList and partNumberSpecList are empty).
    # It must still be treated as zero results.
    from misumi_mcp.api.models import PartNumberQuery

    serve(upstream, PART_NUMBER_PATH, "part_number_search_nonexistent_series.json")
    api = make_catalog_api(built, data_dir, upstream, clock)

    with pytest.raises(ApiError) as raised:
        await _bounded(
            api.search_part_numbers(
                PartNumberQuery(series_code="110399999999", part_number=None, specs={}), None
            )
        )

    assert raised.value.code == "series_not_found"
