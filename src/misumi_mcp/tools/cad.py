"""CAD 下載的 MCP 工具：download_cad。"""

from __future__ import annotations

from typing import Literal

from mcp.server.fastmcp import FastMCP

from misumi_mcp.api.errors import MisumiMcpError
from misumi_mcp.auth import LoginPage, LoginPageUnavailable
from misumi_mcp.cad.models import CadFormat, Downloaded, ManualResult, TermsMissing
from misumi_mcp.cad.service import CadService
from misumi_mcp.config import StateBusy
from misumi_mcp.tools.errors import error_response


def _downloaded_response(result: Downloaded) -> dict:
    return {
        "status": "downloaded",
        "provider": result.provider,
        "format": result.fmt.value,
        "main_file": str(result.main_file),
        "files": [str(path) for path in result.files],
        "zip_path": str(result.zip_path),
        "part_number": result.part_number,
    }


def _manual_response(result: ManualResult) -> dict:
    return {
        "status": "manual",
        "reason": result.reason.value,
        "message": result.message,
        "misumi_url": result.misumi_url,
        "vendor_url": result.vendor_url,
    }


def register_cad_tools(mcp: FastMCP, cad: CadService, login_page: LoginPage) -> None:
    """註冊 download_cad。"""

    async def terms_missing_response(exc: TermsMissing) -> dict:
        """條款缺少的錯誤加上登入頁網址；`error_response` 不能啟動登入頁，所以在這裡補。"""
        response = error_response(exc)
        try:
            response["login_url"] = await login_page.ensure_started()
        except LoginPageUnavailable as unavailable:
            response["error"] += (
                f" The local sign-in page could not start ({unavailable}). Check "
                "MISUMI_MCP_AUTH_BIND_PORT or restart without a fixed port."
            )
        return response

    @mcp.tool()
    async def download_cad(
        part_number: str,
        format: Literal["solidworks", "step_ap214"] = "solidworks",
        series_code: str | None = None,
    ) -> dict:
        """Download CAD for a complete MISUMI US part number to local files.

        format is solidworks (default) or step_ap214. Supply series_code when the
        part belongs to multiple series. Requires a US login and the user's consent
        to the applicable CAD terms on the local login page. A downloaded result
        provides main_file, files, zip_path and provider. A manual result provides
        reason and US product/vendor links: give these to the user without trying
        another download route. Unapproved CADENAS scripts remain disabled. File
        paths refer to the machine running this server."""
        pn = part_number.strip()
        if not pn:
            return {"error": "part_number must not be empty."}
        try:
            result = await cad.download(pn, CadFormat(format), (series_code or "").strip() or None)
        except TermsMissing as exc:
            return await terms_missing_response(exc)
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)
        if isinstance(result, ManualResult):
            return _manual_response(result)
        return _downloaded_response(result)
