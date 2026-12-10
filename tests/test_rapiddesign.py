"""RapidDesign 的同源 API 客戶端與 CAD 產生 provider。

請求的路徑、標頭與 body 由替身伺服器的紀錄斷言；輪詢的等待由受控時鐘的紀錄斷言。
fixture 與 zip 都是虛構的，見 fakes.rapiddesign。
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import pytest_asyncio

from fakes.archives import Entry
from fakes.cad_provider import AutoClock, sign_in
from fakes.rapiddesign import (
    CACHE_HIT,
    CACHE_MISS,
    INQUIRY_DONE,
    INQUIRY_FAILED,
    INQUIRY_PROCESSING,
    NO_USER_ID,
    USER_CODE,
    build_rapiddesign,
    commit_previous_copy,
    make_job,
    publish_zip,
    rd_json,
    serve_download_history,
    serve_sfj6_catalog,
)
from fakes.upstream import FakeUpstream
from misumi_mcp.api.errors import DeadlineExceeded, UpstreamError
from misumi_mcp.auth.terms import TermId
from misumi_mcp.cad.models import CadFormat, PartMismatch, part_dir_name

SW = CadFormat.SOLIDWORKS
STEP = CadFormat.STEP_AP214
SFJ6_PART = "SFJ6-100"
SFJ6_SERIES = "110302634310"
ORIGIN = "https://us.misumi-ec.com"
DETAIL_REFERER = f"https://us.misumi-ec.com/vona2/detail/{SFJ6_SERIES}/"
OLD_CONTENT = b"previous copy\n" * 64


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


@pytest_asyncio.fixture
async def zip_host(clock):
    server = FakeUpstream(clock=clock)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


def polling_sleeps(clock: AutoClock) -> list[float]:
    """受控時鐘上實際等待的秒數（節流可能記錄 0 秒的等待，不計入）。"""
    return [seconds for seconds in clock.sleeps if seconds > 0]


# ---- 下載的產生：快取命中、輪詢、失敗與逾時 -------------------------------------


@pytest.mark.case("T-78")
@pytest.mark.asyncio
async def test_a_ticket_with_an_output_path_downloads_the_zip_without_polling(
    built, data_dir, upstream, site, zip_host, clock, tmp_path
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    url = publish_zip(
        zip_host, tmp_path, "SW", "SFJ6-100_SOLIDWORKS.zip", [Entry(f"{SFJ6_PART}.SLDPRT")]
    )
    r.routes.answer_download(rd_json(CACHE_HIT, url))
    job = await make_job(r, SW)

    generated = await r.provider.generate(job)

    assert generated.zip_path.is_relative_to(job.work_dir)
    assert generated.zip_path.name == "SFJ6-100_SOLIDWORKS.zip"
    assert generated.zip_path.read_bytes() == (tmp_path / "SFJ6-100_SOLIDWORKS.zip").read_bytes()
    assert r.routes.inquiry_requests() == []
    assert len(r.routes.download_requests()) == 1


@pytest.mark.case("T-78")
@pytest.mark.asyncio
async def test_a_ticket_without_an_output_path_is_polled_until_the_inquiry_reports_completion(
    built, data_dir, upstream, site, zip_host, clock, tmp_path
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    url = publish_zip(
        zip_host, tmp_path, "SW", "SFJ6-100_SOLIDWORKS.zip", [Entry(f"{SFJ6_PART}.SLDPRT")]
    )
    r.routes.answer_download(rd_json(CACHE_MISS))
    r.routes.answer_inquiries(rd_json(INQUIRY_PROCESSING), rd_json(INQUIRY_DONE, url))
    job = await make_job(r, SW)

    generated = await r.provider.generate(job)

    assert generated.zip_path.is_relative_to(job.work_dir)
    assert generated.zip_path.read_bytes() == (tmp_path / "SFJ6-100_SOLIDWORKS.zip").read_bytes()
    assert len(r.routes.inquiry_requests()) == 2
    assert polling_sleeps(clock) == [5, 2]


@pytest.mark.case("T-78")
@pytest.mark.asyncio
async def test_a_failed_inquiry_is_an_upstream_error_and_nothing_is_downloaded(
    built, data_dir, upstream, site, zip_host, clock
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    r.routes.answer_download(rd_json(CACHE_MISS))
    r.routes.answer_inquiries(rd_json(INQUIRY_FAILED))
    job = await make_job(r, SW)

    with pytest.raises(UpstreamError):
        await r.provider.generate(job)

    assert zip_host.count() == 0


@pytest.mark.case("T-78")
@pytest.mark.asyncio
async def test_polling_stops_before_a_wait_would_pass_the_job_deadline(
    built, data_dir, upstream, site, zip_host, clock
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    r.routes.answer_download(rd_json(CACHE_MISS))
    r.routes.answer_inquiries(rd_json(INQUIRY_PROCESSING))
    job = await make_job(r, SW)
    deadline = clock.monotonic() + 12.0
    job = replace(job, deadline=deadline)

    with pytest.raises(DeadlineExceeded):
        await r.provider.generate(job)

    # 1005, 1007, 1009, 1011 are within the deadline; the next wait would reach 1013.
    assert polling_sleeps(clock) == [5, 2, 2, 2]
    assert clock.monotonic() <= deadline
    assert len(r.routes.inquiry_requests()) == 4
    assert zip_host.count() == 0


# ---- 同源 API 的請求形狀與回應解析 ---------------------------------------------


@pytest.mark.case("T-98")
@pytest.mark.asyncio
async def test_request_cad_posts_the_download_body_with_the_site_origin_and_referer(
    built, data_dir, upstream, site, zip_host, clock
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    r.routes.answer_download(rd_json(CACHE_MISS))

    ticket = await r.client.request_cad(
        brand_code="MSM1",
        product_code=SFJ6_PART,
        series_code=SFJ6_SERIES,
        format_type="SW",
        user_id=USER_CODE,
    )

    (record,) = r.routes.download_requests()
    assert record.method == "POST"
    assert record.headers["accept"] == "application/json, text/plain, */*"
    assert json.loads(record.body) == {
        "brandCode": "MSM1",
        "productCode": SFJ6_PART,
        "formatType": "SW",
        "userId": USER_CODE,
    }
    assert record.headers["origin"] == ORIGIN
    assert record.headers["referer"] == DETAIL_REFERER
    assert ticket.reception_code == rd_json(CACHE_MISS)["receptionCode"]
    assert ticket.output_path is None


@pytest.mark.case("T-98")
@pytest.mark.asyncio
@pytest.mark.parametrize("has_ticket", [True, False])
async def test_request_cad_keeps_the_output_path_when_the_ticket_already_has_one(
    built, data_dir, upstream, site, zip_host, clock, tmp_path, has_ticket
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    url = publish_zip(
        zip_host, tmp_path, "SW", "SFJ6-100_SOLIDWORKS.zip", [Entry(f"{SFJ6_PART}.SLDPRT")]
    )
    body = rd_json(CACHE_HIT, url)
    if not has_ticket:
        body.pop("receptionCode")
    r.routes.answer_download(body)

    ticket = await r.client.request_cad(
        brand_code="MSM1",
        product_code=SFJ6_PART,
        series_code=SFJ6_SERIES,
        format_type="SW",
        user_id=USER_CODE,
    )

    assert ticket.output_path == url
    assert ticket.reception_code == (rd_json(CACHE_HIT, url)["receptionCode"] if has_ticket else "")


@pytest.mark.case("T-98")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture, expects_output_path, expected_status",
    [
        (INQUIRY_DONE, True, "1"),
        (INQUIRY_FAILED, False, "0"),
        (INQUIRY_PROCESSING, False, "2"),
    ],
    ids=["completed", "failed", "processing"],
)
async def test_inquire_posts_the_request_code_and_reports_the_processing_status(
    built,
    data_dir,
    upstream,
    site,
    zip_host,
    clock,
    tmp_path,
    fixture,
    expects_output_path,
    expected_status,
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    url = publish_zip(
        zip_host, tmp_path, "SW", "SFJ6-100_SOLIDWORKS.zip", [Entry(f"{SFJ6_PART}.SLDPRT")]
    )
    reception = rd_json(CACHE_MISS)["receptionCode"]
    r.routes.answer_inquiries(rd_json(fixture, url))

    status = await r.client.inquire(reception_code=reception, series_code=SFJ6_SERIES)

    (record,) = r.routes.inquiry_requests()
    assert record.method == "POST"
    assert json.loads(record.body) == {"request_code": reception}
    assert record.headers["origin"] == ORIGIN
    assert record.headers["referer"] == DETAIL_REFERER
    assert status.processing_status == expected_status
    assert status.output_path == (url if expects_output_path else None)


@pytest.mark.case("T-98")
@pytest.mark.asyncio
async def test_request_cad_with_a_non_success_status_is_an_upstream_error(
    built, data_dir, upstream, site, zip_host, clock
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    r.routes.answer_download(rd_json(NO_USER_ID))

    with pytest.raises(UpstreamError):
        await r.client.request_cad(
            brand_code="MSM1",
            product_code=SFJ6_PART,
            series_code=SFJ6_SERIES,
            format_type="SW",
            user_id=USER_CODE,
        )


@pytest.mark.case("T-98")
@pytest.mark.asyncio
async def test_inquire_with_a_non_success_status_is_an_upstream_error(
    built, data_dir, upstream, site, zip_host, clock
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    r.routes.answer_inquiries(rd_json(NO_USER_ID))

    with pytest.raises(UpstreamError):
        await r.client.inquire(
            reception_code=rd_json(CACHE_MISS)["receptionCode"], series_code=SFJ6_SERIES
        )


@pytest.mark.case("T-98")
@pytest.mark.asyncio
async def test_inquire_reporting_completion_without_an_output_path_is_an_upstream_error(
    built, data_dir, upstream, site, zip_host, clock
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    r.routes.answer_inquiries({"status": "1", "processing_status": "1", "outPutPath": ""})

    with pytest.raises(UpstreamError):
        await r.client.inquire(
            reception_code=rd_json(CACHE_MISS)["receptionCode"], series_code=SFJ6_SERIES
        )


@pytest.mark.case("T-98")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ticket",
    [
        {"status": "1", "outPutPath": ""},
        {"status": "1", "receptionCode": "", "outPutPath": ""},
    ],
    ids=["reception-code-missing", "reception-code-empty"],
)
async def test_request_cad_with_success_status_but_no_reception_code_is_an_upstream_error(
    built, data_dir, upstream, site, zip_host, clock, ticket
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    r.routes.answer_download(ticket)

    with pytest.raises(UpstreamError):
        await r.client.request_cad(
            brand_code="MSM1",
            product_code=SFJ6_PART,
            series_code=SFJ6_SERIES,
            format_type="SW",
            user_id=USER_CODE,
        )


# ---- provider 的宣告、格式代碼、請求內容與證據 --------------------------------


@pytest.mark.case("T-153")
@pytest.mark.asyncio
async def test_provider_requires_misumi_cad_terms_and_logs_downloads_with_the_format_code(
    built, data_dir, upstream, site, zip_host, clock
):
    from misumi_mcp.api.models import CadInfo, CadSiteType

    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    info = CadInfo(
        site_type=CadSiteType.RAPIDDESIGN,
        prj=None,
        firm=None,
        has_dynamic_3d=True,
        vendor_url=None,
        parameter_map={},
        format_versions={},
        fixed_3d_files=(),
    )

    assert r.provider.required_terms(info) == frozenset({TermId.MISUMI_CAD})
    assert r.provider.logs_download is True
    assert r.provider.log_format_code(SW) == "SW"
    assert r.provider.log_format_code(STEP) == "STEP_AP214"


@pytest.mark.case("T-153")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fmt, file_name, entry, zip_dir",
    [
        (SW, "SFJ6-100_SOLIDWORKS.zip", Entry(f"{SFJ6_PART}.SLDPRT"), "SW"),
        (STEP, "SFJ6-100_STEP.zip", Entry(f"{SFJ6_PART}.stp"), "STEP"),
    ],
    ids=["solidworks", "step-ap214"],
)
async def test_the_ticket_carries_the_format_code_and_the_session_user_code(
    built, data_dir, upstream, site, zip_host, clock, tmp_path, fmt, file_name, entry, zip_dir
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    url = publish_zip(zip_host, tmp_path, zip_dir, file_name, [entry])
    r.routes.answer_download(rd_json(CACHE_HIT, url))
    job = await make_job(r, fmt)

    await r.provider.generate(job)

    (record,) = r.routes.download_requests()
    body = json.loads(record.body)
    assert body["formatType"] == r.provider.log_format_code(fmt)
    assert body["userId"] == job.session.user_code
    assert body["productCode"] == SFJ6_PART


@pytest.mark.case("T-153")
@pytest.mark.asyncio
async def test_evidence_is_the_model_in_the_zip_name_and_the_staged_main_file_stem(
    built, data_dir, upstream, site, zip_host, clock, tmp_path
):
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    url = publish_zip(
        zip_host, tmp_path, "SW", "SFJ6-100_SOLIDWORKS.zip", [Entry(f"{SFJ6_PART}.SLDPRT")]
    )
    r.routes.answer_download(rd_json(CACHE_HIT, url))
    job = await make_job(r, SW)
    generated = await r.provider.generate(job)

    staged = await r.rig.area.stage(SFJ6_PART, SW, generated.zip_path, generated.root_hint)

    assert [evidence.part_number for evidence in generated.evidence] == [SFJ6_PART]
    assert [evidence.part_number for evidence in r.provider.file_evidence(staged)] == [
        staged.main_file.stem
    ]
    assert staged.main_file.stem == SFJ6_PART


@pytest.mark.case("T-153")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry_name",
    ["LHFRW4.SLDPRT", f"{SFJ6_PART}.SLDPRT"],
    ids=["entry-names-other-part", "entry-names-requested-part"],
)
async def test_a_zip_named_for_another_part_fails_the_download_and_keeps_the_final_directory(
    built, data_dir, upstream, site, zip_host, clock, tmp_path, entry_name
):
    """壓縮檔名稱的型號是 LHFRW4；內容的項目名稱不影響結果，仍是型號不符。"""
    r = build_rapiddesign(built, data_dir, upstream, site, zip_host, clock)
    serve_sfj6_catalog(upstream)
    serve_download_history(upstream)
    await sign_in(r.rig)
    previous = await commit_previous_copy(r.rig, OLD_CONTENT)
    final_dir = r.rig.settings.downloads_dir / part_dir_name(SFJ6_PART) / SW.value
    before = {
        path.relative_to(final_dir).as_posix(): path.read_bytes()
        for path in sorted(final_dir.rglob("*"))
        if path.is_file()
    }
    url = publish_zip(zip_host, tmp_path, "SW", "LHFRW4_SOLIDWORKS.zip", [Entry(entry_name)])
    r.routes.answer_download(rd_json(CACHE_HIT, url))

    with pytest.raises(PartMismatch) as caught:
        await r.rig.cad.download(SFJ6_PART, SW, None)

    assert caught.value.requested == SFJ6_PART
    assert "LHFRW4" in caught.value.observed
    after = {
        path.relative_to(final_dir).as_posix(): path.read_bytes()
        for path in sorted(final_dir.rglob("*"))
        if path.is_file()
    }
    assert after == before
    assert previous.main_file.read_bytes() == OLD_CONTENT
