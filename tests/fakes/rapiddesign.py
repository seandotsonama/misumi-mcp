"""RapidDesign 測試共用的替身與組裝。

`site` 角色的假路由（同源 API）與 zip 的假服務（代替 CAD 資料主機）都是替身伺服器，所有請求都會被記錄。
回應本文取自 tests/fixtures/rapiddesign_*_synthetic.json：欄位形狀與真實回應相同，值是虛構的。
fixture 的 outPutPath 以 `__ZIP_URL__` 表示，由 rd_json 替換成 zip 假服務上的網址。
zip 由 fakes.archives.write_zip 在測試時產生，不提交 .zip 檔。
正式類別都在函式內才匯入，與其他 fakes 模組相同。
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from fakes import make_http_client, settings_for
from fakes.archives import Entry, write_zip
from fakes.cad_provider import (
    SFJ6_BRAND,
    SFJ6_PART,
    SFJ6_SERIES,
    CadRig,
    build_rig,
    serve_catalog_for_sfj6,
    sign_in,
)
from fakes.misumi_auth import CHECK_A, JSON_HEADERS, misumi_hosts
from fakes.price import LIST_FIXTURE, PRICE_PATH, ok
from fakes.upstream import FakeUpstream, RecordedRequest, Reply, read_fixture

USER_CODE = CHECK_A["userCode"]
DOWNLOAD_PATH = "/vona2/pc/system/api/cadDownload/"
INQUIRY_PATH = "/vona2/pc/system/api/cadSupplyInquiry/"
CAD_LOG_PATH = "/api/v1/cadLog/add"
ZIP_PLACEHOLDER = "__ZIP_URL__"
JOB_SECONDS = 1000.0

CACHE_HIT = "rapiddesign_download_cache_hit_synthetic.json"
CACHE_MISS = "rapiddesign_download_cache_miss_synthetic.json"
INQUIRY_PROCESSING = "rapiddesign_inquiry_processing_synthetic.json"
INQUIRY_DONE = "rapiddesign_inquiry_done_synthetic.json"
INQUIRY_FAILED = "rapiddesign_inquiry_failed_synthetic.json"
NO_USER_ID = "rapiddesign_no_user_id_synthetic.json"


def rd_json(name: str, output_path: str | None = None) -> dict[str, Any]:
    """讀取 RapidDesign 的 fixture；佔位的 outPutPath 替換成 output_path。"""
    return _fill(json.loads(read_fixture(name)), output_path)


def _fill(value: Any, output_path: str | None) -> Any:
    if isinstance(value, dict):
        return {key: _fill(item, output_path) for key, item in value.items()}
    if value == ZIP_PLACEHOLDER:
        if output_path is None:
            raise AssertionError(f"the fixture needs an output path for {ZIP_PLACEHOLDER}")
        return output_path
    return value


def json_reply(body: dict[str, Any]) -> Reply:
    return Reply(
        status=200, body=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=JSON_HEADERS
    )


def zip_path(fmt_dir: str, file_name: str) -> str:
    """zip 假服務上的路徑：<序號>/<型號的 base64>/<格式>/<型號>_<格式字尾>.zip，不含使用者代碼。"""
    part_number = file_name.rsplit("_", 1)[0]
    encoded = base64.b64encode(part_number.encode("ascii")).decode("ascii")
    return f"/prod/CadSupplyGC/MSM1/1/{encoded}/{fmt_dir}/{file_name}"


def publish_zip(
    zip_host: FakeUpstream,
    directory: Path,
    fmt_dir: str,
    file_name: str,
    entries: Sequence[Entry],
    *,
    status: int = 200,
) -> str:
    """在 directory 寫出 zip，登記成 zip 假服務上的 GET 路由，回傳指向它的網址。

    status 不是 200 時，路由仍回傳同一份 zip 的位元組，模擬 CAD 資料主機拒絕下載。
    """
    path = zip_path(fmt_dir, file_name)
    data = write_zip(directory / file_name, entries).read_bytes()
    zip_host.route(
        "GET", path, Reply(status=status, body=data, headers={"Content-Type": "application/zip"})
    )
    return zip_host.url(path)


class RapidDesignRoutes:
    """`site` 角色的 RapidDesign 假路由。

    cadDownload 每次回應同一份本文；cadSupplyInquiry 依序回應設定的本文，最後一筆重複。
    """

    def __init__(self, site: FakeUpstream) -> None:
        self._site = site
        self._download: Reply | None = None
        self._inquiries: list[Reply] = []
        site.route_fn("POST", DOWNLOAD_PATH, self._answer_download)
        site.route_fn("POST", INQUIRY_PATH, self._answer_inquiry)

    def answer_download(self, body: dict[str, Any]) -> None:
        self._download = json_reply(body)

    def answer_inquiries(self, *bodies: dict[str, Any]) -> None:
        self._inquiries = [json_reply(body) for body in bodies]

    def download_requests(self) -> list[RecordedRequest]:
        return self._site.requests(DOWNLOAD_PATH, "POST")

    def inquiry_requests(self) -> list[RecordedRequest]:
        return self._site.requests(INQUIRY_PATH, "POST")

    def _answer_download(self, _record: RecordedRequest) -> Reply:
        if self._download is None:
            return _unconfigured()
        return self._download

    def _answer_inquiry(self, _record: RecordedRequest) -> Reply:
        if not self._inquiries:
            return _unconfigured()
        if len(self._inquiries) > 1:
            return self._inquiries.pop(0)
        return self._inquiries[0]


def _unconfigured() -> Reply:
    return Reply(status=500, body=b"no reply is configured for this route in the fake")


@dataclass
class RapidDesignRig:
    """RapidDesign 的完整測試組裝：CAD 流程（rig）、正式的 provider 與 client，以及假路由。"""

    rig: CadRig
    provider: Any
    client: Any
    routes: RapidDesignRoutes
    zip_host: FakeUpstream


def build_rapiddesign(
    built: Any,
    data_dir: Path,
    upstream: FakeUpstream,
    site: FakeUpstream,
    zip_host: FakeUpstream,
    clock: Any,
    **overrides: object,
) -> RapidDesignRig:
    """以正式的類別組裝 RapidDesign：client 與 provider 的 site 角色指向 site 假服務。

    upstream 是 catalog 與登入端點的假服務；zip_host 只提供 outPutPath 指向的 zip，
    不經 host_overrides，與正式的 CAD 資料主機一樣照原網址請求。
    """
    from misumi_mcp.api.endpoints import HostTable
    from misumi_mcp.api.rapiddesign import RapidDesignClient
    from misumi_mcp.cad.providers.rapiddesign import RapidDesignProvider

    settings = settings_for(
        data_dir,
        host_overrides=misumi_hosts(upstream.url(""), site=site.url("")),
        **overrides,
    )
    http = built.adopt(make_http_client(settings, clock))
    client = RapidDesignClient(http=http, hosts=HostTable.from_settings(settings))
    provider = RapidDesignProvider(client, http, clock)
    rig = build_rig(built, data_dir, upstream, site, clock, {7: provider}, **overrides)
    return RapidDesignRig(
        rig=rig,
        provider=provider,
        client=client,
        routes=RapidDesignRoutes(site),
        zip_host=zip_host,
    )


async def make_job(r: RapidDesignRig, fmt: Any, *, part_number: str = SFJ6_PART) -> Any:
    """以有效的 session 建立 CadJob。session 只能由 AuthSession 取得，所以先登入（寫入資料目錄）。"""
    from misumi_mcp.api.models import CadInfo, CadRef, CadSiteType
    from misumi_mcp.cad.models import CadJob

    await sign_in(r.rig)
    session = await r.rig.stack.auth.require_session()
    work_dir = r.rig.area.work_dir()
    work_dir.mkdir(parents=True, exist_ok=True)
    return CadJob(
        ref=CadRef(
            part_number=part_number,
            series_code=SFJ6_SERIES,
            brand_code=SFJ6_BRAND,
            cad_id="D2",
        ),
        fmt=fmt,
        info=CadInfo(
            site_type=CadSiteType.RAPIDDESIGN,
            prj=None,
            firm=None,
            has_dynamic_3d=True,
            vendor_url=None,
            parameter_map={},
            format_versions={},
            fixed_3d_files=(),
        ),
        session=session,
        work_dir=work_dir,
        deadline=r.rig.clock.monotonic() + JOB_SECONDS,
    )


def serve_sfj6_catalog(upstream: FakeUpstream) -> None:
    """SFJ6-100 的型錄與 CAD 資訊路由（cadSiteType 7，有動態 3D）。"""
    serve_catalog_for_sfj6(upstream)


def serve_download_history(upstream: FakeUpstream, *, cad_log_status: int = 200) -> None:
    """下載紀錄需要的路由：查價（不含客戶價）與 cadLog/add。"""
    upstream.route("POST", PRICE_PATH, ok(LIST_FIXTURE))
    upstream.route(
        "POST",
        CAD_LOG_PATH,
        Reply(status=cad_log_status, body=b"{}", headers=JSON_HEADERS),
    )


async def commit_previous_copy(rig: CadRig, content: bytes) -> Any:
    """先前已完成的 SOLIDWORKS 下載：以與 provider 相同的方式 stage 與 commit。"""
    from misumi_mcp.cad.models import CadFormat

    zip_file = write_zip(
        rig.area.work_dir() / "previous.zip",
        [Entry(f"{SFJ6_PART}.SLDPRT", content)],
    )
    staged = await rig.area.stage(SFJ6_PART, CadFormat.SOLIDWORKS, zip_file, None)
    return await rig.area.commit(staged, provider="rapiddesign")
