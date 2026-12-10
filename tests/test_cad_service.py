"""CadService：候選的選擇順序、可用性判斷、單一期限、CAD 服務主機的請求間隔，以及續期結果的持久化。

型錄與 CAD 資訊由 catalog 角色的替身回應（tests/fixtures 的錄製檔與 synthetic 衍生檔）。
CAD 服務主機是 site 角色的另一個替身，測試用 provider 在 generate 途中對它送出請求。
AutoClock 讓節流與重試立即完成；期限相關的案例在替身的回應中推進時鐘。
CAD 資訊本文是 tests/fixtures 的 synthetic 檔（形狀依 docs/misumi-site-facts.md（CAD 資訊的回應形狀），值是虛構的）；
固定 3D 檔、只有固定檔與 WEB2CAD 的變體分別是 cad_download_fixed3d_only_synthetic.json 與 cad_download_web2cad_synthetic.json。
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
import pytest_asyncio

from fakes import seed_session
from fakes.archives import PAYLOAD, Entry, write_zip
from fakes.cad_provider import (
    ACCEPTED_AT,
    CAD_DOWNLOAD_PATH,
    CAD_PREVIEW_PATH,
    SFJ6_BRAND,
    SFJ6_PART,
    SFJ6_SERIES,
    AutoClock,
    ScriptedProvider,
    advancing_reply,
    build_rig,
    cad_body,
    read_stored_session,
    serve_catalog_for_sfj6,
    serve_json,
    sign_in,
)
from fakes.catalog import fixture_json, query_is
from fakes.misumi_auth import (
    CHECK_A,
    JSON_HEADERS,
    LOGIN_A,
    REFRESH_OK,
    REFRESH_PATH,
    renewal_reply,
)
from fakes.price import PRICE_PATH
from fakes.processes import Child
from fakes.upstream import FakeUpstream, Reply, read_fixture
from misumi_mcp.api.errors import DeadlineExceeded
from misumi_mcp.api.models import CadRef, CadSiteType
from misumi_mcp.auth.terms import TermId
from misumi_mcp.cad.models import CadFormat, Downloaded, ManualReason, ManualResult

SW = CadFormat.SOLIDWORKS
OLD = b"OLD" * 1024
CAD_LOG_PATH = "/api/v1/cadLog/add"
SESSION_REJECTED_BODY = (
    '{"errorList":[{"errorCode":"API000100","errorMessage":"須符合sessionId",'
    '"errorParameterList":["sessionId"],"fieldList":["sessionId"]}]}'
).encode("utf-8")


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


def sfj6_ref() -> CadRef:
    return CadRef(
        part_number=SFJ6_PART, series_code=SFJ6_SERIES, brand_code=SFJ6_BRAND, cad_id="D2"
    )


async def commit_previous_copy(rig, content: bytes):
    """先前已完成的下載：與 provider 相同的方式放入 zip、stage、commit。"""
    zip_path = write_zip(
        rig.area.work_dir() / "download.zip", [Entry(f"{SFJ6_PART}.sldprt", content)]
    )
    staged = await rig.area.stage(SFJ6_PART, SW, zip_path, None)
    return await rig.area.commit(staged, provider="rapiddesign-test")


# ---- 候選的選擇順序與全部不支援時的手動結果 -----------------------------------


@pytest.mark.case("T-76")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_site_type, expected_cad_id",
    [("4", "D2"), ("7", "D1")],
    ids=["first-unsupported-second-chosen", "both-supported-first-chosen"],
)
async def test_download_takes_the_first_supported_candidate_in_cad_id_order(
    built, data_dir, upstream, site, clock, first_site_type, expected_cad_id
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream, cad_ids=("D1", "D2"))
    serve_json(
        upstream,
        CAD_DOWNLOAD_PATH,
        cad_body(cadSiteType=first_site_type),
        when=query_is("cadId", "D1"),
    )
    await sign_in(rig)

    result = await rig.cad.download(SFJ6_PART, SW, None)

    assert isinstance(result, Downloaded)
    assert [job.ref.cad_id for job in provider.jobs] == [expected_cad_id]


@pytest.mark.case("T-76")
@pytest.mark.asyncio
async def test_when_no_candidate_is_supported_the_first_manual_result_is_returned(
    built, data_dir, upstream, site, clock
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream, cad_ids=("D1", "D2"))
    serve_json(upstream, CAD_DOWNLOAD_PATH, cad_body(cadSiteType="2"), when=query_is("cadId", "D1"))
    serve_json(
        upstream,
        CAD_DOWNLOAD_PATH,
        cad_body("cad_download_no_cad_synthetic.json"),
        when=query_is("cadId", "D2"),
    )
    await sign_in(rig)

    result = await rig.cad.download(SFJ6_PART, SW, None)

    assert isinstance(result, ManualResult)
    assert result.reason is ManualReason.UNSUPPORTED_SITE_TYPE
    assert provider.jobs == []


# ---- 可用性判斷不需要登入，且與 download 選擇的服務一致 ------------------------


@pytest.mark.case("T-77")
@pytest.mark.asyncio
async def test_availability_needs_no_login_and_names_the_provider_download_would_use(
    built, data_dir, upstream, site, clock
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(upstream)

    availability = await rig.cad.availability([sfj6_ref()], True)

    assert availability.auto is True
    assert availability.provider == provider.name
    assert availability.reason is None
    previews = upstream.requests(path=CAD_PREVIEW_PATH)
    assert len(previews) == 1
    assert "sessionId" not in previews[0].query
    assert "authorization" not in previews[0].headers

    await sign_in(rig)
    result = await rig.cad.download(SFJ6_PART, SW, None)
    assert isinstance(result, Downloaded)
    assert result.provider == availability.provider


@pytest.mark.case("T-77")
@pytest.mark.asyncio
async def test_a_fixed_reference_only_model_is_manual_in_availability_and_in_download(
    built, data_dir, upstream, site, clock
):
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    serve_catalog_for_sfj6(
        upstream,
        download="cad_download_fixed3d_only_synthetic.json",
        preview="cad_preview_fixed_only_synthetic.json",
    )

    availability = await rig.cad.availability([sfj6_ref()], True)
    assert availability.auto is False
    assert availability.provider is None
    assert availability.reason is ManualReason.FIXED_REFERENCE_ONLY

    await sign_in(rig)
    result = await rig.cad.download(SFJ6_PART, SW, None)
    assert isinstance(result, ManualResult)
    assert result.reason is ManualReason.FIXED_REFERENCE_ONLY
    assert provider.jobs == []


@pytest.mark.case("T-77")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "has_3d, reason",
    [(False, ManualReason.NO_CAD), (True, ManualReason.FIXED_REFERENCE_ONLY)],
    ids=["no-3d", "has-3d"],
)
async def test_an_empty_candidate_list_sends_no_request_and_follows_has_3d(
    built, data_dir, upstream, site, clock, has_3d, reason
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: rapiddesign_provider()})
    serve_catalog_for_sfj6(upstream)

    availability = await rig.cad.availability([], has_3d)

    assert availability.auto is False
    assert availability.reason is reason
    assert upstream.count(CAD_PREVIEW_PATH) == 0


# ---- 單一期限：各步驟單獨都在期限內、合計超過時逾時並停止送出請求 ------------


@pytest.mark.case("T-109")
@pytest.mark.asyncio
async def test_steps_within_the_limit_that_add_up_past_it_raise_and_stop_sending(
    built, data_dir, upstream, site, clock
):
    """時鐘推進的方式：CAD 資訊的回應花 4 秒、CAD 服務主機的第一個回應花 7 秒，兩者各自都在 10 秒的期限內，
    合計 11 秒超過期限。第二個送往 CAD 服務主機的請求在期限之後，不應該送出。
    工作目錄應該被丟棄，既有的最終目錄應該維持原樣。
    """
    site.route_fn("GET", "/cad/first", advancing_reply(clock, 7, "auth_check_ok.json"))
    site.route("GET", "/cad/second", Reply(status=200, body=b"{}", headers=JSON_HEADERS))
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider}, cad_timeout_seconds=10)
    provider.http = rig.stack.http
    provider.site_urls = (site.url("/cad/first"), site.url("/cad/second"))
    serve_catalog_for_sfj6(upstream)
    upstream.route_fn(
        "GET",
        CAD_DOWNLOAD_PATH,
        advancing_reply(clock, 4, "cad_download_lhfrw4_d1_synthetic.json"),
    )
    await sign_in(rig)
    previous = await commit_previous_copy(rig, OLD)

    with pytest.raises(DeadlineExceeded):
        await rig.cad.download(SFJ6_PART, SW, None)

    assert site.count("/cad/first") == 1
    assert site.count("/cad/second") == 0
    assert not provider.jobs[0].work_dir.exists()
    assert previous.main_file.read_bytes() == OLD


# ---- 續期已被 MISUMI 接受、期限在續期途中到期：新的 session 仍被寫入資料目錄 --------


@pytest.mark.case("T-114")
@pytest.mark.asyncio
async def test_a_refresh_accepted_before_the_deadline_expires_is_kept_for_later_calls_and_other_processes(
    built, data_dir, upstream, site, clock, misumi_auth
):
    """session 在 5 分鐘之內到期，所以 CAD 資訊的呼叫會先續期。續期的回應把時鐘推過 CAD 期限，
    新的 session 必須已經寫入資料目錄：同一個行程之後的呼叫與另一個行程都應該使用新的 token。
    期限到了之後，下一個 CAD 請求在送出前就失敗，CAD 服務主機與 cad/download 都沒有收到請求。
    """
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider}, cad_timeout_seconds=10)
    await seed_session(
        rig.stack.store,
        session_id=LOGIN_A["sessionId"],
        refresh_token_hash=LOGIN_A["refreshTokenHash"],
        expires_at=clock.now() + timedelta(seconds=30),
        user_code=CHECK_A["userCode"],
    )
    await rig.stack.terms.accept(CHECK_A["userCode"], {TermId.MISUMI_CAD}, ACCEPTED_AT)

    def refresh_then_run_out_of_time(_record):
        reply = renewal_reply(upstream.utc_now())
        clock.advance(11)
        return reply

    upstream.route_fn("POST", REFRESH_PATH, refresh_then_run_out_of_time)
    serve_catalog_for_sfj6(upstream)

    with pytest.raises(DeadlineExceeded):
        await rig.cad.download(SFJ6_PART, SW, None)

    assert upstream.count(CAD_DOWNLOAD_PATH) == 0
    assert site.count() == 0
    assert provider.jobs == []
    new_session = (REFRESH_OK["access_token_key"], REFRESH_OK["refresh_token_hash"])
    stored = await rig.stack.store.snapshot()
    assert stored is not None
    assert (stored.session_id, stored.refresh_token_hash) == new_session
    session = await rig.stack.auth.require_session()
    assert session.token == REFRESH_OK["access_token_key"]
    seen = await Child(read_stored_session, str(data_dir)).start().result()
    assert tuple(seen) == new_session


# ---- CAD 服務主機的連續請求之間至少相隔最小間隔 ----------------------------------


@pytest.mark.case("T-122")
@pytest.mark.asyncio
async def test_consecutive_requests_to_the_cad_host_are_spaced_by_the_minimum_interval(
    built, data_dir, upstream, site, clock
):
    site.route(
        "GET",
        "/cad/ping",
        Reply(status=200, body=read_fixture("auth_check_ok.json"), headers=JSON_HEADERS),
    )
    provider = rapiddesign_provider()
    rig = build_rig(
        built,
        data_dir,
        upstream,
        site,
        clock,
        {7: provider},
        min_request_interval_seconds=2.0,
        cad_timeout_seconds=1800,
    )
    provider.http = rig.stack.http
    provider.site_urls = (site.url("/cad/ping"), site.url("/cad/ping"))
    serve_catalog_for_sfj6(upstream)
    await sign_in(rig)

    await rig.cad.download(SFJ6_PART, SW, None)

    arrivals = [record.at for record in site.requests(path="/cad/ping")]
    assert len(arrivals) == 2
    assert arrivals[1] - arrivals[0] >= 2.0


# ---- 續期已被 MISUMI 接受、呼叫者的 task 在續期途中被取消：新的 session 仍被寫入資料目錄 ----


@pytest.mark.case("T-114")
@pytest.mark.asyncio
async def test_a_refresh_still_being_written_when_the_caller_is_cancelled_is_kept_for_later_calls_and_other_processes(
    built, data_dir, upstream, site, clock, misumi_auth
):
    """MISUMI 已接受 refresh，但回應被暫停時取消呼叫者的 task。續期不隨呼叫者結束：放行回應後，
    新的 session 仍寫入資料目錄，之後同一個行程的呼叫與另一個行程都使用新的 token。
    """
    rig = build_rig(
        built, data_dir, upstream, site, clock, {7: rapiddesign_provider()}, cad_timeout_seconds=10
    )
    await seed_session(
        rig.stack.store,
        session_id=LOGIN_A["sessionId"],
        refresh_token_hash=LOGIN_A["refreshTokenHash"],
        expires_at=clock.now() + timedelta(seconds=30),
        user_code=CHECK_A["userCode"],
    )
    await rig.stack.terms.accept(CHECK_A["userCode"], {TermId.MISUMI_CAD}, ACCEPTED_AT)
    refresh_arrived = asyncio.Event()
    release_response = asyncio.Event()

    def refresh_held_until_released(_record):
        refresh_arrived.set()
        return renewal_reply(upstream.utc_now(), gate=release_response)

    upstream.route_fn("POST", REFRESH_PATH, refresh_held_until_released)
    serve_catalog_for_sfj6(upstream)

    caller = asyncio.create_task(rig.cad.download(SFJ6_PART, SW, None))
    await asyncio.wait_for(refresh_arrived.wait(), timeout=30)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    release_response.set()

    session = await asyncio.wait_for(rig.stack.auth.require_session(), timeout=30)

    new_session = (REFRESH_OK["access_token_key"], REFRESH_OK["refresh_token_hash"])
    stored = await rig.stack.store.snapshot()
    assert stored is not None
    assert (stored.session_id, stored.refresh_token_hash) == new_session
    assert session.token == REFRESH_OK["access_token_key"]
    seen = await Child(read_stored_session, str(data_dir)).start().result()
    assert tuple(seen) == new_session


# ---- 續期發生在 CAD 資訊的呼叫時：provider 拿到的是續期後的 session ----------------


@pytest.mark.case("T-76")
@pytest.mark.asyncio
async def test_a_provider_receives_the_session_renewed_during_the_cad_info_call(
    built, data_dir, upstream, site, clock, misumi_auth
):
    """session 在 CAD 資訊的呼叫時被 MISUMI 以 API000100 拒絕，之後以 refresh 續期並重試。
    下載照常完成，provider 收到的 job 帶的是續期後的 token，而不是一開始的那一個。"""
    provider = rapiddesign_provider()
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider})
    await sign_in(rig)
    serve_catalog_for_sfj6(upstream)
    upstream.route(
        "GET",
        CAD_DOWNLOAD_PATH,
        Reply(status=400, body=SESSION_REJECTED_BODY, headers=JSON_HEADERS),
        when=lambda record: record.query.get("sessionId") == LOGIN_A["sessionId"],
    )

    result = await rig.cad.download(SFJ6_PART, SW, None)

    assert isinstance(result, Downloaded)
    assert len(provider.jobs) == 1
    assert provider.jobs[0].session.token == REFRESH_OK["access_token_key"]
    assert provider.jobs[0].session.token != LOGIN_A["sessionId"]


# ---- 下載紀錄：查價失敗或紀錄寫入失敗只記 log，下載結果不變 -------------------------


def logging_provider() -> ScriptedProvider:
    """會寫下載紀錄的測試 provider；紀錄的格式代碼由 provider 的 log_format_code 決定。"""
    provider = rapiddesign_provider()
    provider.logs_download = True
    provider.log_format_code = lambda fmt, info=None: f"provider-{fmt.value}"
    return provider


def single_line_price_answer() -> bytes:
    """價格查詢的回應只留第一筆，與本次查價的一筆相符。"""
    body = fixture_json("price_check_sfj6_100_list.json")
    body["detailList"] = body["detailList"][:1]
    return json.dumps(body).encode()


@pytest.mark.case("T-149")
@pytest.mark.asyncio
async def test_a_failed_price_lookup_leaves_the_download_intact_and_logs_without_price_fields(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: logging_provider()})
    serve_catalog_for_sfj6(upstream)
    upstream.route("POST", PRICE_PATH, Reply(status=500, body=b"fixture price failure", headers={}))
    upstream.route("POST", CAD_LOG_PATH, Reply(status=200, body=b"{}", headers=JSON_HEADERS))
    await sign_in(rig)

    result = await rig.cad.download(SFJ6_PART, SW, None)

    assert isinstance(result, Downloaded)
    assert result.main_file.read_bytes() == PAYLOAD
    assert upstream.count(PRICE_PATH) == 1
    (log_request,) = upstream.requests(path=CAD_LOG_PATH)
    log_body = json.loads(log_request.body)
    assert log_body["unitPrice"] is None
    assert log_body["catalogPrice"] is None
    assert log_body["totalPriceWithTaxes"] is None
    assert log_body["days"] == ""
    assert log_body["partNumber"] == SFJ6_PART


@pytest.mark.case("T-149")
@pytest.mark.asyncio
async def test_a_failed_download_log_write_is_only_logged_and_the_download_still_succeeds(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: logging_provider()})
    serve_catalog_for_sfj6(upstream)
    upstream.route(
        "POST", PRICE_PATH, Reply(status=200, body=single_line_price_answer(), headers=JSON_HEADERS)
    )
    upstream.route("POST", CAD_LOG_PATH, Reply(status=500, body=b"fixture log failure", headers={}))
    await sign_in(rig)

    result = await rig.cad.download(SFJ6_PART, SW, None)

    assert isinstance(result, Downloaded)
    assert result.main_file.read_bytes() == PAYLOAD
    assert upstream.count(CAD_LOG_PATH) == 1


@pytest.mark.case("T-149")
@pytest.mark.asyncio
async def test_the_download_log_carries_the_format_code_the_provider_reports(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: logging_provider()})
    serve_catalog_for_sfj6(upstream)
    upstream.route(
        "POST", PRICE_PATH, Reply(status=200, body=single_line_price_answer(), headers=JSON_HEADERS)
    )
    upstream.route("POST", CAD_LOG_PATH, Reply(status=200, body=b"{}", headers=JSON_HEADERS))
    await sign_in(rig)

    result = await rig.cad.download(SFJ6_PART, SW, None)

    assert isinstance(result, Downloaded)
    (log_request,) = upstream.requests(path=CAD_LOG_PATH)
    body = json.loads(log_request.body)
    assert body["cadFormat"] == "provider-solidworks"


# 網站前端送的 `cadLog/add` 欄位（facts §5.6.5）；少了或多了欄位，網站的下載歷史可能不收。
SITE_CAD_LOG_KEYS = {
    "prjPath", "productId", "productType", "productPageUrl", "productImgUrl", "productName",
    "partNumber", "innerCd", "amount", "unitPrice", "catalogPrice", "totalPriceWithTaxes",
    "stoke", "pack", "currencyCode", "makerCd", "days", "makerName", "campaignEndDate",
    "siteId", "cadFilename", "fileName", "cadType", "cadFormat", "cadSection",
}  # fmt: skip


@pytest.mark.case("T-149")
@pytest.mark.asyncio
async def test_the_download_log_has_the_sites_shape_with_the_quantity_one_price(
    built, data_dir, upstream, site, clock
):
    rig = build_rig(built, data_dir, upstream, site, clock, {7: logging_provider()})
    serve_catalog_for_sfj6(upstream)
    # 登入時的客戶價回應（帶 `customer`），所以不會再確認一次 session。
    price = fixture_json("price_check_sfj6_100_customer_synthetic.json")
    price["detailList"] = price["detailList"][:1]
    upstream.route(
        "POST", PRICE_PATH, Reply(status=200, body=json.dumps(price).encode(), headers=JSON_HEADERS)
    )
    upstream.route("POST", CAD_LOG_PATH, Reply(status=200, body=b"{}", headers=JSON_HEADERS))
    await sign_in(rig)

    result = await rig.cad.download(SFJ6_PART, SW, None)

    assert isinstance(result, Downloaded)
    (log_request,) = upstream.requests(path=CAD_LOG_PATH)
    body = json.loads(log_request.body)
    assert set(body) == SITE_CAD_LOG_KEYS
    detail = price["detailList"][0]
    sales = detail["salesPrice"]
    assert body["partNumber"] == SFJ6_PART
    assert body["amount"] == 1
    assert body["unitPrice"] == float(sales["salesUnitPrice"])
    assert body["catalogPrice"] == float(sales["salesUnitPriceBeforeDiscount"])
    assert body["catalogPrice"] != body["unitPrice"]
    assert body["totalPriceWithTaxes"] == float(sales["salesUnitPriceIncludingTax"])
    assert body["days"] == f"{detail['leadTime']['actualShippingDays']} days"
    assert body["innerCd"] == detail["product"].get("ginnerCode", "")
    assert body["currencyCode"] == price["ccyCode"]
    assert body["siteId"] == "72c49146-6b86-4155-a63c-499b00972294"
    assert body["cadSection"] == "TEST"
    assert body["cadType"] == "3D"
    assert body["fileName"] == result.zip_path.name
    assert body["productPageUrl"].endswith(f"/?ProductCode={SFJ6_PART}")
    assert body["productId"] in body["productPageUrl"]
    assert body["productName"]
    assert body["makerName"]
