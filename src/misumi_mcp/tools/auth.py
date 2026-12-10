"""登入相關的 MCP 工具：login、logout、get_login_status。

agent 看不到密碼：`login` 只回傳本機登入頁的網址，帳密由真人在該頁輸入。也沒有任何工具
可以同意條款，條款只能由真人在登入頁勾選。
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from misumi_mcp.api.errors import MisumiMcpError
from misumi_mcp.auth import AuthSession, LoginPage, LoginPageUnavailable, LoginState, TermsStore
from misumi_mcp.config import StateBusy
from misumi_mcp.tools.errors import error_response

EXPIRED_UNCONFIRMED_MESSAGE = (
    "The US session expired and refresh could not be confirmed. Try get_login_status later, "
    "or ask the user to sign in again at login_url."
)


def register_auth_tools(
    mcp: FastMCP, auth: AuthSession, terms: TermsStore, login_page: LoginPage
) -> None:
    """註冊 login、logout、get_login_status。

    條款的已同意與缺少清單由 `AuthSession.status()` 讀取 `terms`；工具本身不寫入條款。
    """

    @mcp.tool()
    async def login() -> dict:
        """Open the local sign-in page for a MISUMI US account.

        Give the returned URL to the user. They enter their credentials and review
        applicable CAD terms in their browser; never request credentials in chat.
        To record additional consent, use the page's Review CAD terms link and sign
        in again. Confirm completion with get_login_status."""
        try:
            url = await login_page.ensure_started()
            status = await auth.status()
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)
        if status.logged_in:
            message = (
                "Already signed in to MISUMI US. To record more CAD consent, ask the user to "
                "open this URL, choose Review CAD terms and sign in again. Confirm with "
                "get_login_status."
            )
        else:
            message = (
                "Ask the user to open this local URL and sign in with their MISUMI US account. "
                "They can review and accept the applicable CAD terms there. Confirm with "
                "get_login_status. Never request their password in chat."
            )
        return {"url": url, "message": message, "logged_in": status.logged_in}

    @mcp.tool()
    async def logout() -> dict:
        """Sign out of MISUMI US and delete the locally stored US session.

        Catalog queries then run anonymously with list prices. Previously recorded
        US CAD consent remains associated with the account that accepted it."""
        try:
            await auth.logout()
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)
        return {"logged_out": True}

    @mcp.tool()
    async def get_login_status() -> dict:
        """Check the MISUMI US session and accepted CAD terms.

        Reports logged_in, expiration, accepted_terms and missing_terms. Expiring
        sessions may require a network refresh. An unconfirmed expired session is
        reported as expired_unconfirmed; retry later or ask the user to sign in
        at login_url. The local sign-in page is provided when needed."""
        try:
            status = await auth.status()
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)
        response: dict = {
            "logged_in": status.logged_in,
            "expires_at": status.expires_at.isoformat() if status.expires_at else None,
            "accepted_terms": sorted(t.value for t in status.accepted_terms),
            "missing_terms": sorted(t.value for t in status.missing_terms),
            "login_url": None,
        }
        if status.state is LoginState.EXPIRED_UNCONFIRMED:
            response["reason"] = "expired_unconfirmed"
            response["message"] = EXPIRED_UNCONFIRMED_MESSAGE
        if status.logged_in and not status.missing_terms:
            return response
        # 登入頁起不來時，狀態照樣回傳；錯誤只附在 message，不蓋掉狀態。
        try:
            response["login_url"] = await login_page.ensure_started()
        except LoginPageUnavailable as exc:
            response["message"] = response.get("message", "") + (
                f"The local sign-in page could not start: {exc}. Check that "
                "MISUMI_MCP_AUTH_BIND_PORT is not occupied by another process."
            )
        return response
