"""價格的 MCP 工具：get_price。"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import StrictInt, ValidatorFunctionWrapHandler, WrapValidator

from misumi_mcp.api.errors import ApiError, MisumiMcpError
from misumi_mcp.api.misumi import MisumiApi
from misumi_mcp.api.models import PriceLine, PriceLineResult, PriceQuote
from misumi_mcp.auth import AuthSession
from misumi_mcp.config import StateBusy
from misumi_mcp.tools.errors import AmbiguousBrand, error_response

NO_CUSTOMER_PRICING_MESSAGE = (
    "No customer-specific price is available for this account; these are list prices."
)


def _strict_quantity(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """數量要是真正的整數：pydantic 會把 JSON 的 true 轉成 1，所以 bool 原樣交給工具，由工具回
    錯誤結果；其他型別（字串、小數）由 `StrictInt` 在邊界拒絕。"""
    return value if isinstance(value, bool) else handler(value)


Quantity = Annotated[StrictInt, WrapValidator(_strict_quantity)]


def _line_dict(line: PriceLineResult) -> dict:
    def money(value) -> str | None:
        return None if value is None else str(value)

    return {
        "qty": line.qty,
        "unit_price": money(line.unit_price),
        "unit_price_incl_tax": money(line.unit_price_incl_tax),
        "amount": money(line.amount),
        "unit_price_before_discount": money(line.unit_price_before_discount),
        "discount_rate": money(line.discount_rate),
        "days_to_ship": line.days_to_ship,
        "orderable_qty": line.orderable_qty,
        "messages": list(line.messages),
    }


def _response(part_number: str, brand_code: str | None, quote: PriceQuote) -> dict:
    response: dict = {
        "part_number": part_number,
        "brand_code": brand_code,
        "price_basis": quote.basis.value,
        "currency": quote.currency,
        "lines": [_line_dict(line) for line in quote.lines],
    }
    if quote.no_customer_pricing:
        response["message"] = NO_CUSTOMER_PRICING_MESSAGE
    return response


def register_price_tools(mcp: FastMCP, api: MisumiApi, auth: AuthSession) -> None:
    """註冊 get_price。"""

    async def brand_of(part_number: str) -> str | None:
        """型號所屬系列的品牌代碼；查不到型號或有多個品牌時 raise。"""
        series = await api.search_types(part_number)
        if not series:
            raise ApiError("price_part_not_found", f"no series found for {part_number}")
        brands = list(dict.fromkeys(s.brand_code for s in series if s.brand_code))
        if len(brands) > 1:
            raise AmbiguousBrand(part_number, brands)
        return brands[0] if brands else None

    @mcp.tool()
    async def get_price(
        part_number: str, quantities: list[Quantity], brand_code: str | None = None
    ) -> dict:
        """Query MISUMI US prices, availability and shipping days for a complete part.

        quantities is a nonempty list of positive integers. brand_code is optional
        unless the part belongs to multiple brands. price_basis is customer or list;
        currency is returned explicitly (US prices use USD). Monetary values and
        rates are decimal strings. Each line includes unit price, tax-inclusive
        price, amount, days_to_ship, orderable_qty and MISUMI messages. An expired
        stored session must be refreshed or reauthenticated; it does not silently
        fall back to anonymous pricing. Prices and availability can change."""
        part_number = part_number.strip()
        if not part_number:
            return {"error": "part_number must not be empty."}
        if not quantities:
            return {"error": "quantities must contain at least one quantity."}
        if any(isinstance(q, bool) or q < 1 for q in quantities):
            return {"error": "Each quantity must be an integer of at least 1."}
        brand = (brand_code or "").strip() or None

        try:
            if brand is None:
                brand = await brand_of(part_number)
            lines = [PriceLine(part_number, qty, brand) for qty in quantities]
            # 以本機的 session 檔判斷是否登入，不連線也不續期；有保存的 session 就一律經
            # with_session：到期、被拒時由它續期，續期失敗是錯誤，不退回匿名查價。
            if await auth.has_stored_session():
                quote = await auth.with_session(lambda s: api.check_price(lines, s.token))
            else:
                quote = await api.check_price(lines, None)
        except (MisumiMcpError, StateBusy) as exc:
            return error_response(exc)
        return _response(part_number, brand, quote)
