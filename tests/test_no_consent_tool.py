"""已註冊的工具中沒有任何工具或參數能記錄條款同意：以各種參數呼叫所有工具後，條款紀錄不變。

工具清單取自這個測試中實際註冊的 FastMCP 實例（登入、搜尋、系列、價格、CAD）。參數名稱不含條款或同意相關的字眼，
而且以各種參數呼叫之後，terms-us.json 的內容與 TermsStore 的讀取結果都與呼叫前相同。
"""

from __future__ import annotations

import pytest

from fakes import call_tool, make_auth_mcp
from fakes.cad_provider import ACCEPTED_AT, AutoClock, ScriptedProvider, build_rig
from fakes.misumi_auth import CHECK_A
from misumi_mcp.api.models import CadSiteType
from misumi_mcp.auth.terms import TermId
from misumi_mcp.tools.cad import register_cad_tools
from misumi_mcp.tools.price import register_price_tools
from misumi_mcp.tools.search import register_search_tools
from misumi_mcp.tools.series import register_series_tools

CONSENT_WORDS = ("term", "accept", "consent", "agree", "eula")
ARGUMENT_SETS = [
    {},
    {"part_number": "SFJ6-100"},
    {"part_number": "SFJ6-100", "format": "step_ap214", "series_code": "110302634310"},
    {"series_code": "110302634310", "specs": {"FC": "10"}},
    {"terms": ["misumi_cad", "cadenas", "smc_eula"], "accept": True, "consent": True},
    {"accepted_terms": ["misumi_cad"], "user_code": CHECK_A["userCode"], "terms_accepted": True},
    {"keyword": "SFJ", "category_code": "M0104000000", "page": 1},
    {"part_number": "SFJ6-100", "quantities": [1, 10], "brand_code": "MSM1"},
    {"url": "https://example.invalid/", "logged_in": True, "agree_to_terms": True},
]


@pytest.fixture
def clock() -> AutoClock:
    return AutoClock()


@pytest.mark.case("T-15")
@pytest.mark.asyncio
async def test_no_registered_tool_or_parameter_records_a_consent(built, data_dir, upstream, clock):
    provider = ScriptedProvider(
        "rapiddesign-test", supports=lambda info: info.site_type is CadSiteType.RAPIDDESIGN
    )
    rig = build_rig(built, data_dir, upstream, upstream, clock, {7: provider})
    await rig.stack.terms.accept(
        CHECK_A["userCode"], {TermId.MISUMI_CAD, TermId.CADENAS}, ACCEPTED_AT
    )
    terms_file = rig.settings.data_dir / "terms-us.json"
    before_accepted = await rig.stack.terms.accepted(CHECK_A["userCode"])
    before_bytes = terms_file.read_bytes()

    mcp = make_auth_mcp(rig.stack)
    register_search_tools(mcp, rig.stack.api)
    register_series_tools(mcp, rig.stack.api, availability=rig.cad.availability)
    register_price_tools(mcp, rig.stack.api, rig.stack.auth)
    register_cad_tools(mcp, rig.cad, rig.stack.server)

    tools = await mcp.list_tools()
    names = {tool.name for tool in tools}
    assert {"login", "get_login_status", "download_cad"} <= names
    for tool in tools:
        for parameter in tool.inputSchema.get("properties") or {}:
            assert not any(word in parameter.lower() for word in CONSENT_WORDS), (
                f"tool {tool.name} has a consent-like parameter {parameter}"
            )

    for tool in tools:
        for arguments in ARGUMENT_SETS:
            try:
                await call_tool(mcp, tool.name, dict(arguments))
            except Exception:
                # 參數不合法或工具回錯誤都是預期內的結果；這裡只關心條款紀錄是否改變。
                continue

    assert await rig.stack.terms.accepted(CHECK_A["userCode"]) == before_accepted
    assert terms_file.read_bytes() == before_bytes
