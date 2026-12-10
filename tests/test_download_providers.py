"""三個 CAD 服務的下載與 manual 行為，經由正式的 CadService（RapidDesign、CADENAS、SMC 共用一份設定）。

替身：catalog、CAD 服務主機（site、cadenas、webassistants）與 zip 主機。CADENAS 的規則計算使用真的
RuleEvaluator（子行程）；引擎無法載入以不存在的模組名模擬。所有斷言以回傳值與替身收到的請求為準。
"""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from fakes import cadenas as cadenas_fake
from fakes.archives import Entry
from fakes.cad_provider import ACCEPTED_AT, serve_catalog_for_sfj6, serve_json
from fakes.cadenas import serve_catalog_for_mgclb, service_with_find_type
from fakes.catalog import PART_NUMBER_PATH, TYPE_SEARCH_PATH, fixture_json, query_is
from fakes.misumi_auth import CHECK_A
from fakes.rapiddesign import CACHE_HIT, publish_zip, rd_json, serve_download_history
from fakes.upstream import read_fixture
from fakes.webassistant import (
    GENERATE_PATH,
    KQ2_SW_ENTRIES,
    SERIES_BY_PART,
    close_world,
    open_world,
    override_cad_download,
    serve_smc_catalog,
    sign_in,
    smc_cad_body,
    vendor_url_for,
    world_fixture,  # noqa: F401  (pytest fixture registered as "world")
)
from misumi_mcp.auth.terms import TermId
from misumi_mcp.cad.models import (
    CadFormat,
    Downloaded,
    ManualReason,
    ManualResult,
    PartMismatch,
    TermsMissing,
    part_dir_name,
)

SW = CadFormat.SOLIDWORKS
SMC_PART = "CXSL6-10"
CADENAS_PART = "MGCLB12-10"
CADENAS_SERIES = "110300364370"
SMC_SW_XML = "webassistant_download_cxsl6_10_solidworks_synthetic.xml"
SMC_NAMES = {
    "CXSL6-10(0_0_0).sldasm",
    "CXSL610-10(0_0)_BODY.sldprt",
    "CXSL610-10(0_0)_ROD.sldprt",
    "readme-and-terms-of-use-3d-cad-models.txt",
}
CADENAS_NAMES = {
    "MGCLB12-10.sldasm",
    "MGCLB12-10_b.sldprt",
    "MGCLB12-10_s.sldprt",
    "readme-and-terms-of-use-3d-cad-models.txt",
}
README = "readme-and-terms-of-use-3d-cad-models.txt"


def product_page(part: str, series: str) -> str:
    return f"https://us.misumi-ec.com/vona2/detail/{series}/?ProductCode={part}&HissuCode={part}"


def _names(paths) -> set[str]:
    return {path.name for path in paths}


def _assert_delivered(world, result: Downloaded) -> None:
    assert result.main_file.is_absolute() and result.main_file.is_file()
    assert result.zip_path.is_absolute() and result.zip_path.is_file()
    assert result.main_file in result.files
    assert result.zip_path not in result.files
    assert all(path.is_file() for path in result.files)
    downloads = world.settings.downloads_dir.resolve()
    assert downloads in result.main_file.resolve().parents


def _no_web_request(world) -> None:
    assert world.cad_service_request_total() == 0


async def _accept(world, terms: list[TermId]) -> None:
    await world.stack.terms.accept(CHECK_A["userCode"], set(terms), ACCEPTED_AT)


def _web_body_without_url() -> dict:
    body = smc_cad_body(SMC_PART)
    body.pop("web2cadUrl", None)
    for info in body["dynamic3DCadList"]:
        info["parameterMap"]["prj"] = ""
        info["parameterMap"].pop("web2cadUrl", None)
    return body


def _with_site_type(site_type: str) -> dict:
    body = smc_cad_body(SMC_PART)
    body["cadSiteType"] = site_type
    return body


# (reason, 製造商網址的主機或 None, cad/download 的本文)：這些都在型號解析之後被判定為 manual。
MANUAL_SCENARIOS = [
    pytest.param(
        ManualReason.CLOUDFLARE_PORTAL,
        "thk-guest.partcommunity.com",
        lambda: smc_cad_body(
            SMC_PART, vendor_url=vendor_url_for("thk-guest.partcommunity.com"), firm="thk"
        ),
        id="thk-entry",
    ),
    pytest.param(
        ManualReason.CLOUDFLARE_PORTAL,
        "chelic2.partcommunity.com",
        lambda: smc_cad_body(
            SMC_PART, vendor_url=vendor_url_for("chelic2.partcommunity.com"), firm="chelic"
        ),
        id="chelic-entry",
    ),
    pytest.param(
        ManualReason.CLOUDFLARE_PORTAL,
        "service.web2cad.co.jp",
        lambda: smc_cad_body(
            SMC_PART, vendor_url=vendor_url_for("service.web2cad.co.jp"), firm="thk"
        ),
        id="web2cad-service-entry",
    ),
    pytest.param(
        ManualReason.VENDOR_AUTH_REQUIRED,
        "www3.panasonic.biz",
        lambda: smc_cad_body(SMC_PART, vendor_url=vendor_url_for("www3.panasonic.biz"), firm=""),
        id="panasonic-www3",
    ),
    pytest.param(
        ManualReason.VENDOR_AUTH_REQUIRED,
        "industry.panasonic.com",
        lambda: smc_cad_body(
            SMC_PART, vendor_url=vendor_url_for("industry.panasonic.com"), firm=""
        ),
        id="panasonic-industry",
    ),
    pytest.param(
        ManualReason.UNSUPPORTED_VENDOR,
        "vendor.example.invalid",
        lambda: smc_cad_body(
            SMC_PART, vendor_url=vendor_url_for("vendor.example.invalid"), firm="smc_jp"
        ),
        id="unsupported-vendor",
    ),
    pytest.param(
        ManualReason.UNSUPPORTED_VENDOR, None, _web_body_without_url, id="no-manufacturer-url"
    ),
    pytest.param(
        ManualReason.UNSUPPORTED_SITE_TYPE, None, lambda: _with_site_type("4"), id="sinus"
    ),
    pytest.param(
        ManualReason.UNSUPPORTED_SITE_TYPE, None, lambda: _with_site_type("5"), id="cadenas-tcr"
    ),
    pytest.param(ManualReason.UNSUPPORTED_SITE_TYPE, None, lambda: _with_site_type("3"), id="mex"),
    pytest.param(
        ManualReason.UNSUPPORTED_SITE_TYPE, None, lambda: _with_site_type("6"), id="cimsource"
    ),
    pytest.param(
        ManualReason.UNSUPPORTED_SITE_TYPE, None, lambda: _with_site_type("99"), id="unknown-type"
    ),
    pytest.param(
        ManualReason.FIXED_REFERENCE_ONLY,
        None,
        lambda: fixture_json("cad_download_fixed3d_only_synthetic.json"),
        id="fixed-3d-only",
    ),
]


# ---- T-17 -------------------------------------------------------------------


@pytest.mark.case("T-17")
@pytest.mark.asyncio
async def test_rapiddesign_downloads_with_only_the_misumi_term(world):
    await sign_in(world, ["misumi_cad"])
    serve_catalog_for_sfj6(world.catalog)
    serve_download_history(world.catalog)
    url = publish_zip(
        world.zip_host,
        world.scratch,
        "SW",
        "SFJ6-100_SOLIDWORKS.zip",
        [Entry("SFJ6-100.sldprt"), Entry("notes.txt")],
    )
    world.rd_routes.answer_download(rd_json(CACHE_HIT, url))

    result = await world.cad.download("SFJ6-100", SW, None)

    assert isinstance(result, Downloaded)
    assert result.provider == "rapiddesign"


@pytest.mark.case("T-17")
@pytest.mark.asyncio
async def test_cadenas_requires_the_cadenas_term_before_any_cad_service_request(world):
    await sign_in(world, ["misumi_cad"])
    serve_catalog_for_mgclb(world.catalog)

    with pytest.raises(TermsMissing) as caught:
        await world.cad.download(CADENAS_PART, SW, None)

    assert caught.value.missing == frozenset({TermId.CADENAS})
    _no_web_request(world)
    assert world.cadenas.count(cadenas_fake.VALIDATE_PATH) == 0
    assert world.cadenas.count(cadenas_fake.GENERATE_PATH) == 0


@pytest.mark.case("T-17")
@pytest.mark.asyncio
async def test_cadenas_downloads_once_the_cadenas_term_is_accepted(world):
    await sign_in(world, ["misumi_cad", "cadenas"])
    serve_catalog_for_mgclb(world.catalog)

    result = await world.cad.download(CADENAS_PART, SW, None)

    assert isinstance(result, Downloaded)
    assert result.provider == "cadenas"


@pytest.mark.case("T-17")
@pytest.mark.asyncio
async def test_smc_requires_the_cadenas_and_smc_terms_before_any_webassistant_request(world):
    await sign_in(world, ["misumi_cad"])
    serve_smc_catalog(world.catalog, SMC_PART)

    with pytest.raises(TermsMissing) as both_missing:
        await world.cad.download(SMC_PART, SW, None)
    assert both_missing.value.missing == frozenset({TermId.CADENAS, TermId.SMC_EULA})
    _no_web_request(world)

    await _accept(world, [TermId.CADENAS])
    with pytest.raises(TermsMissing) as smc_missing:
        await world.cad.download(SMC_PART, SW, None)
    assert smc_missing.value.missing == frozenset({TermId.SMC_EULA})
    _no_web_request(world)

    await _accept(world, [TermId.SMC_EULA])
    result = await world.cad.download(SMC_PART, SW, None)
    assert isinstance(result, Downloaded)
    assert result.provider == "smc"


# ---- T-38 -------------------------------------------------------------------


@pytest.mark.case("T-38")
@pytest.mark.asyncio
async def test_rapiddesign_single_part_is_delivered_with_its_sldprt_as_the_main_file(world):
    await sign_in(world, ["misumi_cad"])
    serve_catalog_for_sfj6(world.catalog)
    serve_download_history(world.catalog)
    url = publish_zip(
        world.zip_host,
        world.scratch,
        "SW",
        "SFJ6-100_SOLIDWORKS.zip",
        [Entry("SFJ6-100.sldprt"), Entry("notes.txt")],
    )
    world.rd_routes.answer_download(rd_json(CACHE_HIT, url))

    result = await world.cad.download("SFJ6-100", SW, None)

    assert isinstance(result, Downloaded)
    assert result.provider == "rapiddesign"
    assert result.main_file.name == "SFJ6-100.sldprt"
    assert _names(result.files) == {"SFJ6-100.sldprt", "notes.txt"}
    _assert_delivered(world, result)


@pytest.mark.case("T-38")
@pytest.mark.asyncio
async def test_cadenas_assembly_is_delivered_with_its_sldasm_as_the_main_file(world):
    await sign_in(world, ["misumi_cad", "cadenas"])
    serve_catalog_for_mgclb(world.catalog)

    result = await world.cad.download(CADENAS_PART, SW, None)

    assert isinstance(result, Downloaded)
    assert result.provider == "cadenas"
    assert result.main_file.name == "MGCLB12-10.sldasm"
    assert _names(result.files) == CADENAS_NAMES
    _assert_delivered(world, result)


@pytest.mark.case("T-38")
@pytest.mark.asyncio
async def test_smc_assembly_is_delivered_with_its_bracket_suffixed_sldasm_as_the_main_file(world):
    await sign_in(world, ["misumi_cad", "cadenas", "smc_eula"])
    serve_smc_catalog(world.catalog, SMC_PART)

    result = await world.cad.download(SMC_PART, SW, None)

    assert isinstance(result, Downloaded)
    assert result.provider == "smc"
    assert result.main_file.name == "CXSL6-10(0_0_0).sldasm"
    assert _names(result.files) == SMC_NAMES
    _assert_delivered(world, result)
    assert world.wa.forms(GENERATE_PATH)[0]["format"] == "SOLIDWORKS"


@pytest.mark.case("T-38")
@pytest.mark.asyncio
async def test_smc_single_part_is_delivered_with_its_sldprt_as_the_main_file(world):
    await sign_in(world, ["misumi_cad", "cadenas", "smc_eula"])
    serve_smc_catalog(world.catalog, "KQ2L01-34AP")
    world.wa.serve_order(
        read_fixture("webassistant_download_kq2l01_34ap_solidworks_synthetic.xml"), KQ2_SW_ENTRIES
    )

    result = await world.cad.download("KQ2L01-34AP", SW, None)

    assert isinstance(result, Downloaded)
    assert result.provider == "smc"
    assert result.main_file.name == "KQ2L01-34AP.sldprt"
    assert _names(result.files) == {"KQ2L01-34AP.sldprt", README}
    _assert_delivered(world, result)


# ---- T-46 -------------------------------------------------------------------


@pytest.mark.case("T-46")
@pytest.mark.asyncio
async def test_rapiddesign_zip_named_for_another_part_is_a_part_mismatch_with_no_final_directory(
    world,
):
    await sign_in(world, ["misumi_cad"])
    serve_catalog_for_sfj6(world.catalog)
    serve_download_history(world.catalog)
    url = publish_zip(
        world.zip_host, world.scratch, "SW", "LHFRW3_SOLIDWORKS.zip", [Entry("LHFRW3.SLDPRT")]
    )
    world.rd_routes.answer_download(rd_json(CACHE_HIT, url))

    with pytest.raises(PartMismatch) as caught:
        await world.cad.download("SFJ6-100", SW, None)

    assert caught.value.requested == "SFJ6-100"
    assert tuple(caught.value.observed) == ("LHFRW3",)
    assert not (world.settings.downloads_dir / part_dir_name("SFJ6-100")).exists()


@pytest.mark.case("T-46")
@pytest.mark.asyncio
async def test_smc_main_file_naming_another_part_is_a_part_mismatch_with_no_final_directory(world):
    await sign_in(world, ["misumi_cad", "cadenas", "smc_eula"])
    serve_smc_catalog(world.catalog, SMC_PART)
    world.wa.serve_order(
        read_fixture(SMC_SW_XML),
        [
            Entry("SOLIDWORKS/CXSL6-20(0_0_0).sldasm"),
            Entry("SOLIDWORKS/CXSL610-20(0_0)_BODY.sldprt"),
            Entry(README),
        ],
    )

    with pytest.raises(PartMismatch) as caught:
        await world.cad.download(SMC_PART, SW, None)

    assert caught.value.requested == SMC_PART
    assert tuple(caught.value.observed) == ("CXSL6-20",)
    assert not (world.settings.downloads_dir / part_dir_name(SMC_PART)).exists()


# ---- T-48 -------------------------------------------------------------------


@pytest.mark.case("T-48")
@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "host", "body"), MANUAL_SCENARIOS)
async def test_a_manual_case_returns_its_reason_vendor_url_and_the_product_page(
    world, reason, host, body
):
    await sign_in(world, ["misumi_cad"])
    serve_smc_catalog(world.catalog, SMC_PART)
    override_cad_download(world.catalog, SMC_PART, body())

    result = await world.cad.download(SMC_PART, SW, None)

    assert isinstance(result, ManualResult)
    assert result.reason == reason
    assert result.message
    assert result.misumi_url == product_page(SMC_PART, SERIES_BY_PART[SMC_PART])
    if host is not None:
        assert result.vendor_url is not None
        assert urlsplit(result.vendor_url).hostname == host


@pytest.mark.case("T-48")
@pytest.mark.asyncio
async def test_cadenas_without_a_rule_file_is_a_no_rule_file_manual_result(world):
    await sign_in(world, ["misumi_cad", "cadenas"])
    serve_catalog_for_mgclb(world.catalog)
    world.cadenas.serve_static("find_type/find_type_service.js", service_with_find_type(""))

    result = await world.cad.download(CADENAS_PART, SW, None)

    assert isinstance(result, ManualResult)
    assert result.reason == ManualReason.NO_RULE_FILE
    assert result.misumi_url == product_page(CADENAS_PART, CADENAS_SERIES)


@pytest.mark.case("T-48")
@pytest.mark.asyncio
async def test_cadenas_without_a_js_engine_is_a_js_engine_unavailable_manual_result(
    built, data_dir, tmp_path
):
    engine_world = await open_world(
        built, data_dir, tmp_path / "scratch", engine_module="misumi_mcp_no_such_js_engine"
    )
    try:
        await sign_in(engine_world, ["misumi_cad", "cadenas"])
        serve_catalog_for_mgclb(engine_world.catalog)

        result = await engine_world.cad.download(CADENAS_PART, SW, None)

        assert isinstance(result, ManualResult)
        assert result.reason == ManualReason.JS_ENGINE_UNAVAILABLE
        assert result.misumi_url == product_page(CADENAS_PART, CADENAS_SERIES)
    finally:
        await close_world(engine_world)


def _serve_part_without_3d(world) -> None:
    """型號沒有 3D CAD：cadIdList 為空；回應頂層的 cadTypeList、partNumberList 每一列的 cadTypeList，
    以及 seriesList 每一列的 cadTypeList 都是空陣列，所以沒有任何 cadType。"""
    type_body = fixture_json("type_search_cxsl6_10_synthetic.json")
    for row in type_body["seriesList"]:
        row["cadTypeList"] = []
    serve_json(world.catalog, TYPE_SEARCH_PATH, type_body, when=query_is("partNumber", SMC_PART))
    body = fixture_json("part_number_search_cxsl6_10_synthetic.json")
    body["cadIdList"] = []
    body["cadTypeList"] = []
    for row in body["partNumberList"]:
        row["cadTypeList"] = []
    serve_json(world.catalog, PART_NUMBER_PATH, body, when=query_is("partNumber", SMC_PART))


@pytest.mark.case("T-48")
@pytest.mark.asyncio
async def test_a_part_without_3d_cad_is_a_no_cad_manual_result(world):
    await sign_in(world, ["misumi_cad"])
    serve_smc_catalog(world.catalog, SMC_PART)
    _serve_part_without_3d(world)

    result = await world.cad.download(SMC_PART, SW, None)

    assert isinstance(result, ManualResult)
    assert result.reason == ManualReason.NO_CAD
    assert result.misumi_url == product_page(SMC_PART, SERIES_BY_PART[SMC_PART])


@pytest.mark.case("T-50")
@pytest.mark.asyncio
async def test_a_part_without_3d_cad_sends_no_request_to_a_cad_service_host(world):
    await sign_in(world, ["misumi_cad"])
    serve_smc_catalog(world.catalog, SMC_PART)
    _serve_part_without_3d(world)

    first = await world.cad.download(SMC_PART, SW, None)
    second = await world.cad.download(SMC_PART, SW, None)

    assert isinstance(first, ManualResult) and isinstance(second, ManualResult)
    assert first.reason == ManualReason.NO_CAD
    assert second.reason == ManualReason.NO_CAD
    _no_web_request(world)


# ---- T-50-------------------------------------------------------------------


@pytest.mark.case("T-50")
@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "host", "body"), MANUAL_SCENARIOS)
async def test_after_a_manual_verdict_no_cad_service_host_receives_any_request(
    world, reason, host, body
):
    await sign_in(world, ["misumi_cad"])
    serve_smc_catalog(world.catalog, SMC_PART)
    override_cad_download(world.catalog, SMC_PART, body())

    first = await world.cad.download(SMC_PART, SW, None)
    assert isinstance(first, ManualResult)
    _no_web_request(world)

    second = await world.cad.download(SMC_PART, SW, None)
    assert isinstance(second, ManualResult)
    _no_web_request(world)


@pytest.mark.case("T-50")
@pytest.mark.asyncio
async def test_a_no_rule_file_verdict_sends_no_validation_generation_or_order_request(world):
    await sign_in(world, ["misumi_cad", "cadenas"])
    serve_catalog_for_mgclb(world.catalog)
    world.cadenas.serve_static("find_type/find_type_service.js", service_with_find_type(""))

    result = await world.cad.download(CADENAS_PART, SW, None)

    assert isinstance(result, ManualResult)
    assert world.cadenas.count(cadenas_fake.VALIDATE_PATH) == 0
    assert world.cadenas.count(cadenas_fake.GENERATE_PATH) == 0
    assert world.cadenas.count(cadenas_fake.XML_PATH) == 0
    assert world.cadenas.count(cadenas_fake.ZIP_PATH) == 0
    assert world.wa.count() == 0


@pytest.mark.case("T-50")
@pytest.mark.asyncio
async def test_a_missing_js_engine_sends_no_request_to_cadenas_at_all(built, data_dir, tmp_path):
    engine_world = await open_world(
        built, data_dir, tmp_path / "scratch", engine_module="misumi_mcp_no_such_js_engine"
    )
    try:
        await sign_in(engine_world, ["misumi_cad", "cadenas"])
        serve_catalog_for_mgclb(engine_world.catalog)

        first = await engine_world.cad.download(CADENAS_PART, SW, None)
        second = await engine_world.cad.download(CADENAS_PART, SW, None)

        assert isinstance(first, ManualResult) and isinstance(second, ManualResult)
        assert engine_world.cadenas_server.count() == 0
    finally:
        await close_world(engine_world)
