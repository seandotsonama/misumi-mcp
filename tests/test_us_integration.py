"""US routing, observed public responses, locale, and regional state isolation."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from fakes import call_tool
from misumi_mcp.api import endpoints as ep
from misumi_mcp.api.client import HttpResponse
from misumi_mcp.api.endpoints import HostTable
from misumi_mcp.api.misumi import MisumiApi
from misumi_mcp.api.models import CadRef, PartNumberQuery, PriceLine, SessionToken
from misumi_mcp.api.parsing import parse_part_number_page
from misumi_mcp.auth.terms import TERMS_CATALOG, TermId
from misumi_mcp.cad.models import misumi_page_url
from misumi_mcp.config import load_settings
from misumi_mcp.main import build_app

FIXTURES = Path(__file__).parent / "fixtures" / "us"
SERIES = "110302634310"
PART = "SFJ6-100"


def observed(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


class PublicResponses:
    def __init__(self):
        self.requests = []

    async def request(self, req):
        self.requests.append(req)
        path = urlsplit(req.url).path
        names = {
            ep.CATEGORY_SEARCH_PATH: "category",
            ep.SUGGEST_PATH: "suggest",
            ep.TYPE_SEARCH_PATH: "type",
            ep.SERIES_SEARCH_PATH: "series",
            ep.PART_NUMBER_SEARCH_PATH: "part",
            ep.PRICE_CHECK_PATH: "price",
            ep.CAD_PREVIEW_PATH: "cad-preview",
        }
        if path in names:
            body = observed(names[path])
        else:
            body = {
                ep.AUTH_LOGIN_PATH: {"sessionId": "synthetic-us", "refreshTokenHash": "fake"},
                ep.AUTH_CHECK_PATH: {"userCode": "synthetic-user"},
                ep.AUTH_REFRESH_PATH: {
                    "access_token_key": "renewed-us",
                    "refresh_token_hash": "rotated-fake",
                    "expires_in": 3600,
                },
                ep.AUTH_LOGOUT_PATH: {},
            }[path]
        return HttpResponse(200, {"Content-Type": "application/json"}, json.dumps(body).encode())


@pytest.mark.asyncio
async def test_us_public_responses_and_production_routing(tmp_path):
    http = PublicResponses()
    api = MisumiApi(http, HostTable.from_settings(load_settings({})))
    categories = await api.category_tree(None)
    assert categories[0].category_name == "Automation Components"
    assert len(categories) == 13
    assert (await api.suggest_part_numbers(PART, 5))[0].part_number == PART
    assert (await api.search_types(PART))[0].series_name == "Linear Shaft - Straight, Precision"
    detail = await api.series_detail(SERIES)
    assert detail.summary.category_name == "Linear Shafts"
    page = await api.search_part_numbers(PartNumberQuery(SERIES, PART, {}), None)
    assert page.complete and page.parts[0].part_number == PART
    length = next(s for s in page.specs if s.spec_code == "00000028943")
    assert length.unit == "mm"
    quote = await api.check_price([PriceLine(PART, 1, "MSM1")], None)
    assert quote.currency == "USD"
    assert str(quote.lines[0].unit_price) == "4.55"  # Captured value, not a live price promise.
    info = await api.cad_preview(CadRef(PART, SERIES, "MSM1", "D2"))
    assert info.site_type.value == 7 and info.has_dynamic_3d
    for req in http.requests:
        if urlsplit(req.url).path == ep.PRICE_CHECK_PATH:
            assert req.url.startswith("https://api-us.misumi-ec.com/")
            assert req.headers["X-Client-Program"] == "US_EC"
            assert req.headers["X-Language-Code"] == "ENG"
            assert "Authorization" not in req.headers
        else:
            assert req.url.startswith("https://api.us.misumi-ec.com/")
            assert req.query["applicationId"] == "72c49146-6b86-4155-a63c-499b00972294"
            assert req.query["lang"] == "ENG"


@pytest.mark.asyncio
async def test_us_authentication_routes_and_client_headers():
    http = PublicResponses()
    api = MisumiApi(http, HostTable.from_settings(load_settings({})))
    token = SessionToken("synthetic-us")
    await api.auth_login("fake-us-account", "fake-password")
    await api.auth_check(token)
    await api.auth_refresh("fake-refresh", now=datetime.now(timezone.utc))
    await api.auth_logout(token)
    assert [urlsplit(r.url).hostname for r in http.requests] == [
        "api.us.misumi-ec.com",
        "api.us.misumi-ec.com",
        "us.mauth.misumi-ec.com",
        "api.us.misumi-ec.com",
    ]
    assert http.requests[0].json == {"loginId": "fake-us-account", "password": "fake-password"}
    assert http.requests[0].query["lang"] == "ENG"
    assert http.requests[2].form == {"refreshTokenHash": "fake-refresh"}
    assert http.requests[3].headers["X-Client-Program"] == "US_EC"


@pytest.mark.asyncio
async def test_legacy_taiwan_credentials_and_consent_are_never_loaded(tmp_path, monkeypatch):
    legacy = {
        "session_id": "synthetic-taiwan-token",
        "refresh_token_hash": "synthetic-taiwan-refresh",
        "user_code": "same-user-code",
        "expires_at": "2099-01-01T00:00:00+00:00",
    }
    old_session = tmp_path / "session.json"
    old_terms = tmp_path / "terms.json"
    old_session.write_text(json.dumps(legacy))
    old_terms.write_text(json.dumps({"same-user-code": {"misumi_cad": "2026-01-01T00:00:00Z"}}))
    original = (old_session.read_bytes(), old_terms.read_bytes())

    async def no_network(*args, **kwargs):
        pytest.fail("A legacy Taiwan session triggered a request from the US server")

    monkeypatch.setattr("misumi_mcp.api.client.HttpClient.request", no_network)
    app = build_app(load_settings({"MISUMI_MCP_DATA_DIR": str(tmp_path)}))
    async with app.settings.lifespan(app):
        status = await call_tool(app, "get_login_status")
        assert status["logged_in"] is False
        assert status["accepted_terms"] == []
        assert status["login_url"].startswith("http://127.0.0.1:")
        assert (await call_tool(app, "logout"))["logged_out"] is True
    assert original == (old_session.read_bytes(), old_terms.read_bytes())


def test_native_units_are_not_converted():
    body = observed("part")
    metric = parse_part_number_page(body)
    # Synthetic inch variant checks parser behavior, not availability of a US part.
    for group in ("specList", "partNumberSpecList"):
        for spec in body[group]:
            if spec["specCode"] == "00000028943":
                spec["specUnit"] = "inch"
    imperial = parse_part_number_page(body)
    mm = next(s for s in metric.specs if s.spec_code == "00000028943")
    inch = next(s for s in imperial.specs if s.spec_code == "00000028943")
    assert (mm.unit, inch.unit) == ("mm", "inch")
    assert mm.numeric == inch.numeric


@pytest.mark.asyncio
async def test_all_nine_tool_descriptions_are_english_and_links_are_us(tmp_path):
    app = build_app(load_settings({"MISUMI_MCP_DATA_DIR": str(tmp_path)}))
    tools = await app.list_tools()
    assert len(tools) == 9
    for tool in tools:
        assert not re.search(r"[\u3400-\u9fff]", tool.description)
        assert "MISUMI US" in tool.description
    assert misumi_page_url(CadRef(PART, SERIES, "MSM1", "D2")).startswith(
        "https://us.misumi-ec.com/"
    )
    assert TERMS_CATALOG[TermId.MISUMI_CAD].url == "https://us.misumi-ec.com/service/info/terms/"
    assert ep.RAPIDDESIGN_CAD_PATH == "/vona2/pc/system/api/cadDownload/"
    assert ep.rapiddesign_headers(SERIES)["Origin"] == "https://us.misumi-ec.com"
