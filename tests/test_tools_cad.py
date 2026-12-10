"""download_cad 與 resolve_part_number 的 CAD 欄位：前置條件、錯誤對應、回應形狀，以及與 download 選擇的服務一致。

工具經由正式的 register_cad_tools 與 register_series_tools 註冊，呼叫結果是工具回傳的 dict。
型錄與 CAD 資訊由 catalog 替身回應；CAD 服務主機是另一個替身（site 角色）。
CAD 資訊的本文取自 tests/fixtures 的 synthetic 檔（cad_download_*_synthetic.json）：其形狀依
docs/misumi-site-facts.md（CAD 資訊的回應形狀），cadSiteType 與 parameterMap 與錄製的 cad_preview 一致，其餘值是虛構的。
cad_download_web2cad_synthetic.json 的 web2cadUrl 同時放在頂層與 parameterMap 中，帶有虛構的 vonaid 與 LogID。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import pytest_asyncio
from mcp.server.fastmcp import FastMCP

from fakes import call_tool, closed_loopback_base
from fakes.archives import Entry, fail_swaps, same_path
from fakes.cad_provider import (
    CAD_DOWNLOAD_PATH,
    SFJ6_PART,
    SFJ6_SERIES,
    AutoClock,
    ScriptedProvider,
    build_rig,
    serve_catalog_for_sfj6,
    serve_json,
    serve_series_detail_for_sfj6,
    sign_in,
)
from fakes.catalog import PART_NUMBER_PATH, TYPE_SEARCH_PATH, fixture_json, query_is, serve
from fakes.misumi_auth import CHECK_A, LOGIN_A
from fakes.upstream import FakeUpstream, Reply
from misumi_mcp.api.models import CadSiteType
from misumi_mcp.auth.terms import TermId
from misumi_mcp.cad.models import part_dir_name
from misumi_mcp.tools.cad import register_cad_tools
from misumi_mcp.tools.series import register_series_tools

WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32",
    reason="an open handle makes os.replace fail only on Windows",
)


@pytest.fixture
def clock() -> AutoClock:
    return AutoClock()


@pytest_asyncio.fixture
async def site(clock):
    server = FakeUpstream(clock=clock)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


def rapiddesign_provider(**kwargs) -> ScriptedProvider:
    return ScriptedProvider(
        "rapiddesign-test",
        supports=lambda info: info.site_type is CadSiteType.RAPIDDESIGN,
        **kwargs,
    )


def make_cad_mcp(rig) -> FastMCP:
    mcp = FastMCP("misumi-mcp-test")
    register_cad_tools(mcp, rig.cad, rig.stack.server)
    return mcp


def final_dir(settings, part_number: str = SFJ6_PART) -> Path:
    return settings.downloads_dir / part_dir_name(part_number) / "solidworks"


# ---- 缺少必要條款：列出條款、附上登入網址，CAD 服務主機沒有收到請求 -----------------


@pytest.mark.case("T-16")
@pytest.mark.asyncio
async def test_missing_terms_are_listed_with_a_login_url_and_no_cad_host_is_contacted(
    built, data_dir, upstream, site, clock
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig, terms=())

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "error" in result
    assert result["missing_terms"] == ["misumi_cad"]
    assert isinstance(result["login_url"], str) and result["login_url"].startswith("http")
    assert site.requests() == []
    assert upstream.count(CAD_DOWNLOAD_PATH) == 0
    assert provider.jobs == []


@pytest.mark.case("T-16")
@pytest.mark.asyncio
async def test_a_required_term_not_yet_accepted_is_listed_and_no_cad_host_is_contacted(
    built, data_dir, upstream, site, clock
):
    provider = rapiddesign_provider(terms=[TermId.CADENAS])
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "error" in result
    assert result["missing_terms"] == [TermId.CADENAS.value]
    assert isinstance(result["login_url"], str) and result["login_url"].startswith("http")
    assert site.requests() == []
    assert provider.jobs == []


# ---- 未登入：要求先 login，CAD 服務主機與 cad/download 都沒有收到請求 ---------------


@pytest.mark.case("T-41")
@pytest.mark.asyncio
async def test_not_logged_in_asks_for_login_and_no_cad_host_is_contacted(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "login" in result["error"]
    assert site.requests() == []
    assert upstream.requests() == []


# ---- 不完整的型號回錯誤並建議 resolve_part_number ----------------------------------


@pytest.mark.case("T-42")
@pytest.mark.asyncio
async def test_incomplete_part_number_fails_and_recommends_resolve_part_number(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream, part_search="part_number_search_sfj6_100_fc10.json")
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert result["code"] == "part_incomplete"
    assert "resolve_part_number" in result["error"]
    assert site.requests() == []
    assert upstream.count(CAD_DOWNLOAD_PATH) == 0


# ---- 型號屬於多個系列：列出候選；指定系列後成功 ----------------------------------


@pytest.mark.case("T-43")
@pytest.mark.asyncio
async def test_a_part_in_several_series_lists_candidates_until_a_series_is_given(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream, type_search="type_search_two_brands_synthetic.json")
    await sign_in(rig)
    mcp = make_cad_mcp(rig)

    ambiguous = await call_tool(mcp, "download_cad", {"part_number": SFJ6_PART})

    assert ambiguous["code"] == "ambiguous_series"
    candidates = ambiguous["series_candidates"]
    assert {candidate["series_code"] for candidate in candidates} == {
        SFJ6_SERIES,
        "SYNTH-SERIES-0002",
    }
    for candidate in candidates:
        assert {"series_code", "series_name", "brand_code", "brand_name"} <= candidate.keys()

    chosen = await call_tool(
        mcp, "download_cad", {"part_number": SFJ6_PART, "series_code": SFJ6_SERIES}
    )
    assert chosen["status"] == "downloaded"


# ---- 手動結果的網址不含使用者代碼、vonaid、LogID 或 token ----------------------


@pytest.mark.case("T-49")
@pytest.mark.asyncio
async def test_manual_result_urls_contain_no_user_code_vonaid_logid_or_token(
    built, data_dir, upstream, site, clock
):
    """WEB2CAD 的 CAD 資訊同時把 web2cadUrl 放在頂層與 parameterMap 中，值都帶有虛構的 vonaid、LogID 與使用者代碼。
    它們的位置不影響這個案例：無論回應用哪一處，回傳的網址都不應帶出這些值。
    """
    web2cad = ScriptedProvider(
        "web2cad-test", supports=lambda info: False, manual_reason="unsupported_vendor"
    )
    rig = build_rig(built, data_dir, upstream, site, clock, {2: web2cad})
    serve_catalog_for_sfj6(upstream, download="cad_download_web2cad_synthetic.json")
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert result["status"] == "manual"
    assert result["vendor_url"]
    text = f"{result['misumi_url']} {result['vendor_url']}"
    for forbidden in (CHECK_A["userCode"], "vonaid", "LogID", LOGIN_A["sessionId"], "token"):
        assert forbidden not in text


# ---- resolve_part_number 的 CAD 欄位與 download_cad 走同一個服務 ---------------


@pytest.mark.case("T-33")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preview, download, automatic",
    [
        ("cad_preview_sfj6_100_d2.json", "cad_download_lhfrw4_d1_synthetic.json", True),
        (
            "cad_preview_fixed_only_synthetic.json",
            "cad_download_fixed3d_only_synthetic.json",
            False,
        ),
    ],
    ids=["automatic", "fixed-reference-only"],
)
async def test_resolve_part_number_reports_the_cad_service_download_uses(
    built, data_dir, upstream, site, clock, preview, download, automatic
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream, preview=preview, download=download)
    serve_series_detail_for_sfj6(upstream)
    series_mcp = FastMCP("misumi-mcp-test")
    register_series_tools(series_mcp, rig.stack.api, availability=rig.cad.availability)

    resolved = await call_tool(
        series_mcp, "resolve_part_number", {"series_code": SFJ6_SERIES, "part_number": SFJ6_PART}
    )

    assert resolved["complete"] is True
    cad = resolved["cad"]
    await sign_in(rig)
    downloaded = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})
    if automatic:
        assert cad == {"auto": True, "provider": provider.name}
        assert downloaded["status"] == "downloaded"
        assert downloaded["provider"] == cad["provider"]
    else:
        assert cad["auto"] is False
        assert downloaded["status"] == "manual"
        assert downloaded["reason"] == cad["reason"]


# ---- download_cad 的回應形狀與錯誤對應 -----------------------------------------


@pytest.mark.case("T-147")
@pytest.mark.asyncio
async def test_downloaded_response_has_absolute_paths_with_the_main_file_listed_and_no_zip(
    built, data_dir, upstream, site, clock
):
    provider = rapiddesign_provider(entries=[Entry(f"{SFJ6_PART}.sldprt"), Entry("notes.txt")])
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert result["status"] == "downloaded"
    assert result["provider"] == provider.name
    assert result["format"] == "solidworks"
    assert result["part_number"] == SFJ6_PART
    main_file = Path(result["main_file"])
    files = [Path(item) for item in result["files"]]
    zip_path = Path(result["zip_path"])
    assert main_file.is_absolute() and main_file.exists()
    assert all(item.is_absolute() and item.exists() for item in files)
    assert main_file in files
    assert zip_path.is_absolute() and zip_path.exists()
    assert zip_path not in files
    assert not any(item.suffix == ".zip" for item in files)
    directory = final_dir(rig.settings)
    relative = [item.relative_to(directory).as_posix() for item in files]
    assert relative == sorted(relative, key=lambda name: (name.casefold(), name))


@pytest.mark.case("T-147")
@pytest.mark.asyncio
async def test_manual_response_carries_reason_message_misumi_url_and_vendor_url(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(
        upstream,
        download="cad_download_fixed3d_only_synthetic.json",
    )
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert result["status"] == "manual"
    assert result["reason"] == "fixed_reference_only"
    assert isinstance(result["message"], str) and result["message"]
    assert result["misumi_url"].startswith("https://us.misumi-ec.com/vona2/detail/")
    assert result["vendor_url"] is None


@pytest.mark.case("T-147")
@pytest.mark.asyncio
async def test_part_mismatch_response_lists_requested_and_observed_with_misumi_url(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(
        built,
        data_dir,
        upstream,
        site,
        clock,
        {7: rapiddesign_provider(entries=[Entry("SFJ6-101.sldprt")])},
    )
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert isinstance(result["error"], str)
    assert result["requested"] == SFJ6_PART
    assert result["observed"] == ["SFJ6-101"]
    assert "ProductCode=SFJ6-100" in result["misumi_url"]


@pytest.mark.case("T-147")
@pytest.mark.asyncio
async def test_archive_error_response_carries_misumi_url(built, data_dir, upstream, site, clock):
    rig = build_rig(
        built,
        data_dir,
        upstream,
        site,
        clock,
        {7: rapiddesign_provider(entries=[Entry("../escape.sldprt")])},
    )
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert isinstance(result["error"], str)
    assert "ProductCode=SFJ6-100" in result["misumi_url"]


@pytest.mark.case("T-147")
@pytest.mark.asyncio
async def test_target_in_use_response_carries_the_locked_path(
    built, data_dir, upstream, site, clock, monkeypatch
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)
    mcp = make_cad_mcp(rig)
    first = await call_tool(mcp, "download_cad", {"part_number": SFJ6_PART})
    assert first["status"] == "downloaded"
    directory = final_dir(rig.settings)
    fail_swaps(monkeypatch, lambda src, dst: same_path(src, directory))

    result = await call_tool(mcp, "download_cad", {"part_number": SFJ6_PART})

    assert isinstance(result["error"], str)
    assert Path(result["path"]).resolve() == directory.resolve()


@WINDOWS_ONLY
@pytest.mark.case("T-147")
@pytest.mark.asyncio
async def test_target_in_use_on_windows_with_a_file_held_open_reports_the_locked_path(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)
    mcp = make_cad_mcp(rig)
    first = await call_tool(mcp, "download_cad", {"part_number": SFJ6_PART})
    assert first["status"] == "downloaded"
    held = Path(first["main_file"]).open("rb")
    try:
        result = await call_tool(mcp, "download_cad", {"part_number": SFJ6_PART})
    finally:
        held.close()

    assert isinstance(result["error"], str)
    assert Path(result["path"]).resolve() == final_dir(rig.settings).resolve()


@pytest.mark.case("T-147")
@pytest.mark.asyncio
async def test_part_not_found_response_has_the_part_not_found_code(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream, type_search="type_search_not_found.json")
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert result["code"] == "part_not_found"
    assert isinstance(result["error"], str)


# ---- 型號在型錄中查無結果（系列不存在，或完整型號的筆數為 0）：part_not_found，CAD 端沒有收到請求 ----


def _serve_series_missing(upstream: FakeUpstream) -> None:
    serve(
        upstream,
        PART_NUMBER_PATH,
        "part_number_search_nonexistent_series.json",
        when=query_is("partNumber", SFJ6_PART),
    )


def _serve_zero_total_count(upstream: FakeUpstream) -> None:
    body = fixture_json("part_number_search_sfj6_100.json")
    body["totalCount"] = 0
    body["partNumberList"] = []
    serve_json(upstream, PART_NUMBER_PATH, body, when=query_is("partNumber", SFJ6_PART))


@pytest.mark.case("T-148")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "serve_part_search",
    [_serve_series_missing, _serve_zero_total_count],
    ids=["series-missing", "total-count-zero"],
)
async def test_a_part_number_with_no_catalog_hit_is_part_not_found_and_no_cad_request_is_sent(
    built, data_dir, upstream, site, clock, serve_part_search
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream)
    serve_part_search(upstream)
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert result["code"] == "part_not_found"
    assert isinstance(result["error"], str)
    assert upstream.count(PART_NUMBER_PATH) == 1
    assert upstream.count(CAD_DOWNLOAD_PATH) == 0
    assert site.requests() == []
    assert provider.jobs == []


# ---- CAD 步驟中的對外失敗附上商品頁網址；型號解析時的失敗不附 ---------------------


BLOCKED_HTML = Reply(
    status=403,
    body=b"<!doctype html><html><body>blocked</body></html>",
    headers={"Content-Type": "text/html; charset=utf-8"},
)


def assert_product_page_url(result: dict) -> None:
    assert result["misumi_url"].startswith("https://us.misumi-ec.com/vona2/detail/")
    assert "ProductCode=SFJ6-100" in result["misumi_url"]


@pytest.mark.case("T-150")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked_path",
    [TYPE_SEARCH_PATH, PART_NUMBER_PATH],
    ids=["type-search", "part-number-search"],
)
async def test_a_block_while_the_part_is_still_being_resolved_has_no_product_page_url(
    built, data_dir, upstream, site, clock, blocked_path
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream)
    upstream.route("GET", blocked_path, BLOCKED_HTML, when=query_is("partNumber", SFJ6_PART))
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "error" in result
    assert result["host"]
    assert isinstance(result["blocked_until"], str)
    assert "misumi_url" not in result


@pytest.mark.case("T-150")
@pytest.mark.asyncio
async def test_a_block_on_the_cad_download_request_carries_host_blocked_until_and_the_product_page_url(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream)
    upstream.route("GET", CAD_DOWNLOAD_PATH, BLOCKED_HTML, when=query_is("cadId", "D2"))
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "error" in result
    assert result["host"]
    assert isinstance(result["blocked_until"], str)
    assert_product_page_url(result)


@pytest.mark.case("T-150")
@pytest.mark.asyncio
async def test_an_error_status_from_the_cad_download_request_carries_host_status_and_the_product_page_url(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream)
    upstream.route(
        "GET",
        CAD_DOWNLOAD_PATH,
        Reply(status=500, body=b"fixture server error"),
        when=query_is("cadId", "D2"),
    )
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "error" in result
    assert result["host"]
    assert result["status"] == 500
    assert_product_page_url(result)


@pytest.mark.case("T-150")
@pytest.mark.asyncio
@pytest.mark.parametrize("edge_json", [False, True])
async def test_a_block_on_the_provider_request_carries_host_blocked_until_and_the_product_page_url(
    built, data_dir, upstream, site, clock, edge_json
):
    reply = (
        Reply(
            status=200,
            body=b'{"status":"not_processed","http_status":200,"reference":"synthetic"}',
            headers={"Server": "AkamaiGHost", "Content-Type": "application/json"},
        )
        if edge_json
        else BLOCKED_HTML
    )
    site.route("GET", "/cad/blocked", reply)
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    provider.http = rig.stack.http
    provider.site_urls = (site.url("/cad/blocked"),)
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "error" in result
    assert result["host"]
    assert isinstance(result["blocked_until"], str)
    assert_product_page_url(result)
    assert "signed-in browser" in result["error"]
    assert "main_file" not in result


@pytest.mark.case("T-150")
@pytest.mark.asyncio
async def test_an_unreachable_provider_host_carries_host_without_status_and_the_product_page_url(
    built, data_dir, upstream, site, clock
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    provider.http = rig.stack.http
    provider.site_urls = (closed_loopback_base() + "/cad/unreachable",)
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)

    result = await call_tool(make_cad_mcp(rig), "download_cad", {"part_number": SFJ6_PART})

    assert "error" in result
    assert result["host"]
    assert "status" not in result
    assert_product_page_url(result)
