"""MisumiApi.check_price：請求的形狀、回應的解析、計價基礎，以及型號不存在與錯誤回應的分類。

定價回應是匿名錄製的 price_check_*.json（不登入、不帶 Authorization）。客戶價回應都由
price_check_sfj6_100_customer_synthetic.json 衍生，它本身由錄製的定價回應衍生：頂層加上虛構的 customer 區塊，
每筆加上 discountRate 95.00 的 discount 區塊，單價改為定價的 95%（含稅為 5%），折扣前單價保留錄製的定價；
客代碼與客戶名稱都是虛構的。兩個變體：price_check_sfj6_100_customer_line_synthetic.json 把 customer 區塊
移到第一筆 detailList；price_check_sfj6_100_customer_salesprice_discount_synthetic.json 把每筆的 discount
區塊移到 salesPrice 底下（錄製的定價回應在那裡也有 discount 區塊）。
逐筆順序被反轉、頂層 errorMessageList 加上一筆、折扣率來源同時存在兩處的情況，都是在測試內以錄製的回應為底修改後回傳。
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from fakes.misumi_auth import CHECK_PATH, JSON_HEADERS, LOGIN_A
from fakes.price import (
    CUSTOMER_FIXTURE,
    CUSTOMER_LINE_FIXTURE,
    CUSTOMER_SALESPRICE_DISCOUNT_FIXTURE,
    LIST_FIXTURE,
    NO_BRAND_FIXTURE,
    NOT_FOUND_FIXTURE,
    UNAUTHORIZED,
    PriceFake,
    make_price_api,
    ok,
    price_body,
    price_requests,
)
from fakes.upstream import Reply, read_fixture
from misumi_mcp.api.errors import ApiError, AuthRejected, UpstreamError
from misumi_mcp.api.models import PriceBasis, PriceLine

TOKEN = LOGIN_A["sessionId"]

THREE_QUANTITIES = [
    PriceLine(part_number="SFJ6-100", qty=1, brand_code="MSM1"),
    PriceLine(part_number="SFJ6-100", qty=10, brand_code="MSM1"),
    PriceLine(part_number="SFJ6-100", qty=1000, brand_code="MSM1"),
]
ONE_QUANTITY = [PriceLine(part_number="SFJ6-100", qty=1, brand_code="MSM1")]


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_price_request_goes_to_the_price_endpoint_with_client_headers_and_no_query(
    built, data_dir, upstream, clock
):
    PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    api = make_price_api(built, data_dir, upstream, clock)

    await api.check_price(ONE_QUANTITY, None)

    sent = price_requests(upstream)
    assert len(sent) == 1, "the price endpoint was not called exactly once"
    assert sent[0].query == {}, "the price request carried query parameters"
    assert sent[0].headers.get("x-client-program") == "US_EC"
    assert sent[0].headers.get("x-language-code") == "ENG"
    assert "application/json" in sent[0].headers.get("content-type", "")


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_authorization_header_is_bearer_token_only_when_a_session_is_given(
    built, data_dir, upstream, clock
):
    price = PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    price.by_token[TOKEN] = ok(CUSTOMER_FIXTURE)
    api = make_price_api(built, data_dir, upstream, clock)

    await api.check_price(ONE_QUANTITY, None)
    await api.check_price(ONE_QUANTITY, TOKEN)

    anonymous, signed = price_requests(upstream)
    assert "authorization" not in anonymous.headers, "an anonymous request carried a token"
    assert signed.headers.get("authorization") == f"Bearer {TOKEN}"


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_request_body_lists_lines_in_input_order_with_integer_quantities(
    built, data_dir, upstream, clock
):
    PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    api = make_price_api(built, data_dir, upstream, clock)

    await api.check_price(THREE_QUANTITIES, None)

    (sent,) = price_requests(upstream)
    detail = price_body(sent)["detailList"]
    assert [(item["inputProductCode"], item["brandCode"]) for item in detail] == [
        ("SFJ6-100", "MSM1"),
        ("SFJ6-100", "MSM1"),
        ("SFJ6-100", "MSM1"),
    ]
    assert [item["qty"] for item in detail] == [1, 10, 1000]
    assert all(type(item["qty"]) is int for item in detail), "quantities were not JSON integers"


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_line_without_a_brand_code_has_no_brandcode_key_in_the_request(
    built, data_dir, upstream, clock
):
    PriceFake(upstream, anonymous=ok(NO_BRAND_FIXTURE))
    api = make_price_api(built, data_dir, upstream, clock)

    await api.check_price([PriceLine(part_number="SFJ6-100", qty=1, brand_code=None)], None)

    (sent,) = price_requests(upstream)
    (item,) = price_body(sent)["detailList"]
    assert "brandCode" not in item, "a line without a brand code still carried the key"
    assert item["inputProductCode"] == "SFJ6-100"
    assert item["qty"] == 1


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_each_result_is_parsed_into_its_quote_columns_and_the_currency_is_top_level(
    built, data_dir, upstream, clock
):
    PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(THREE_QUANTITIES, None)

    assert quote.currency == "TWD"
    assert quote.basis == PriceBasis.LIST
    assert [line.qty for line in quote.lines] == [1, 10, 1000]
    first, second, third = quote.lines
    assert first.unit_price == Decimal("73")
    assert first.unit_price_incl_tax == Decimal("77")
    assert first.amount == Decimal("73")
    assert first.unit_price_before_discount == Decimal("73")
    assert first.discount_rate is None
    assert first.days_to_ship == 4
    assert first.orderable_qty == 500
    assert list(first.messages) == []
    assert second.unit_price == Decimal("65")
    assert second.unit_price_incl_tax == Decimal("68")
    assert second.amount == Decimal("650")
    assert second.days_to_ship == 4
    assert second.orderable_qty == 500
    assert third.unit_price == Decimal("62")
    assert third.unit_price_incl_tax == Decimal("65")
    assert third.amount == Decimal("62000")
    assert third.days_to_ship is None, "a line without an actual shipping day must not invent one"
    assert third.orderable_qty == 500


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_results_are_matched_to_inputs_by_line_number_not_by_position(
    built, data_dir, upstream, clock
):
    body = json.loads(read_fixture(LIST_FIXTURE))
    body["detailList"].reverse()
    PriceFake(
        upstream,
        anonymous=Reply(status=200, body=json.dumps(body).encode("utf-8"), headers=JSON_HEADERS),
    )
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(THREE_QUANTITIES, None)

    assert [line.qty for line in quote.lines] == [1, 10, 1000]
    assert [line.unit_price for line in quote.lines] == [
        Decimal("73"),
        Decimal("65"),
        Decimal("62"),
    ]


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_a_line_message_stays_on_its_own_line_with_its_code_and_text(
    built, data_dir, upstream, clock
):
    PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(THREE_QUANTITIES, None)

    assert list(quote.lines[0].messages) == []
    assert list(quote.lines[1].messages) == []
    assert len(quote.lines[2].messages) == 1
    (text,) = quote.lines[2].messages
    assert "0523" in text, "the message code was dropped"
    assert "超過可訂購數量" in text, "the message text was dropped"


@pytest.mark.case("T-108")
@pytest.mark.parametrize(
    "response_fixture",
    [CUSTOMER_FIXTURE, CUSTOMER_LINE_FIXTURE],
    ids=["customer-block-top-level", "customer-block-on-line"],
)
@pytest.mark.asyncio
async def test_customer_block_in_the_response_gives_customer_basis(
    response_fixture, built, data_dir, upstream, clock
):
    """The customer block is accepted at the top level and on a detailList line."""
    price = PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    price.by_token[TOKEN] = ok(response_fixture)
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(ONE_QUANTITY, TOKEN)

    assert quote.basis == PriceBasis.CUSTOMER
    assert quote.no_customer_pricing is False
    assert quote.lines[0].unit_price == Decimal("69")
    assert quote.lines[0].unit_price_before_discount == Decimal("73")


@pytest.mark.case("T-108")
@pytest.mark.asyncio
async def test_without_a_session_the_basis_is_list(built, data_dir, upstream, clock):
    PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(ONE_QUANTITY, None)

    assert quote.basis == PriceBasis.LIST
    assert quote.no_customer_pricing is False


@pytest.mark.case("T-108")
@pytest.mark.parametrize("session", [None, TOKEN], ids=["anonymous", "with-session"])
@pytest.mark.asyncio
async def test_price_endpoint_401_raises_auth_rejected_with_or_without_a_session(
    session, built, data_dir, upstream, clock
):
    PriceFake(upstream, anonymous=UNAUTHORIZED)
    api = make_price_api(built, data_dir, upstream, clock)

    with pytest.raises(AuthRejected):
        await api.check_price(ONE_QUANTITY, session)


@pytest.mark.case("T-108")
@pytest.mark.asyncio
async def test_session_without_customer_block_sends_exactly_one_auth_check_and_is_list_basis(
    built, data_dir, upstream, misumi_auth, clock
):
    price = PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    price.by_token[TOKEN] = ok(LIST_FIXTURE)
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(ONE_QUANTITY, TOKEN)

    assert quote.basis == PriceBasis.LIST
    assert quote.no_customer_pricing is True, (
        "a valid session without customer pricing was not flagged"
    )
    assert len(upstream.requests(path=CHECK_PATH)) == 1, "auth check was not sent exactly once"


@pytest.mark.case("T-108")
@pytest.mark.asyncio
async def test_session_without_customer_block_that_auth_check_rejects_raises_auth_rejected(
    built, data_dir, upstream, misumi_auth, clock
):
    price = PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    price.by_token[TOKEN] = ok(LIST_FIXTURE)
    misumi_auth.rejected.add(TOKEN)
    api = make_price_api(built, data_dir, upstream, clock)

    with pytest.raises(AuthRejected):
        await api.check_price(ONE_QUANTITY, TOKEN)


@pytest.mark.case("T-143")
@pytest.mark.parametrize("code", ["2737", "CE7067"])
@pytest.mark.parametrize("position", ["top-level", "per-line"])
@pytest.mark.asyncio
async def test_not_found_code_in_the_response_raises_price_part_not_found(
    code, position, built, data_dir, upstream, clock
):
    """A not-found code (2737 or CE7067) at the top level or on a line fails as price_part_not_found."""
    message = {"code": code, "message": "無此型號規格。"}
    if position == "top-level":
        body = {"ccyCode": "TWD", "errorMessageList": [message], "detailList": []}
    else:
        body = {
            "ccyCode": "TWD",
            "errorMessageList": [],
            "detailList": [
                {
                    "lineNumber": 1,
                    "qty": 1,
                    "salesPrice": {},
                    "leadTime": {},
                    "trade": {},
                    "errorMessageList": [message],
                }
            ],
        }
    PriceFake(
        upstream,
        anonymous=Reply(status=200, body=json.dumps(body).encode("utf-8"), headers=JSON_HEADERS),
    )
    api = make_price_api(built, data_dir, upstream, clock)

    with pytest.raises(ApiError) as caught:
        await api.check_price(
            [PriceLine(part_number="SFJ6-99999X", qty=1, brand_code="MSM1")], None
        )

    assert caught.value.code == "price_part_not_found"


@pytest.mark.case("T-143")
@pytest.mark.asyncio
async def test_not_found_recorded_response_raises_price_part_not_found(
    built, data_dir, upstream, clock
):
    """The recorded not-found response for a part number that does not exist."""
    PriceFake(upstream, anonymous=ok(NOT_FOUND_FIXTURE))
    api = make_price_api(built, data_dir, upstream, clock)

    with pytest.raises(ApiError) as caught:
        await api.check_price(
            [PriceLine(part_number="SFJ6-99999X", qty=1, brand_code="MSM1")], None
        )

    assert caught.value.code == "price_part_not_found"


@pytest.mark.case("T-143")
@pytest.mark.asyncio
async def test_http_500_from_the_price_endpoint_raises_upstream_error(
    built, data_dir, upstream, clock
):
    PriceFake(
        upstream,
        anonymous=Reply(status=500, body=b'{"errorList":[]}', headers=JSON_HEADERS),
    )
    api = make_price_api(built, data_dir, upstream, clock)

    with pytest.raises(UpstreamError):
        await api.check_price(ONE_QUANTITY, None)


@pytest.mark.case("T-142")
@pytest.mark.parametrize(
    "response_fixture",
    [CUSTOMER_FIXTURE, CUSTOMER_SALESPRICE_DISCOUNT_FIXTURE],
    ids=["discount-block-on-line", "discount-block-under-sales-price"],
)
@pytest.mark.asyncio
async def test_discount_rate_is_read_from_either_place_the_discount_block_appears(
    response_fixture, built, data_dir, upstream, clock
):
    """Each customer variant carries discountRate 95.00 in a different discount block."""
    price = PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    price.by_token[TOKEN] = ok(response_fixture)
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(ONE_QUANTITY, TOKEN)

    assert quote.lines[0].discount_rate == Decimal("95.00")


@pytest.mark.case("T-142")
@pytest.mark.asyncio
async def test_sales_price_discount_rate_takes_precedence_over_the_line_discount(
    built, data_dir, upstream, clock
):
    """The customer variant with a line-level discountRate of 95.00 also carries 90.00 under salesPrice.discount."""
    body = json.loads(read_fixture(CUSTOMER_FIXTURE))
    body["detailList"][0]["salesPrice"]["discount"] = {"discountRate": "90.00"}
    price = PriceFake(upstream, anonymous=ok(LIST_FIXTURE))
    price.by_token[TOKEN] = Reply(
        status=200, body=json.dumps(body).encode("utf-8"), headers=JSON_HEADERS
    )
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(ONE_QUANTITY, TOKEN)

    assert quote.lines[0].discount_rate == Decimal("90.00")


@pytest.mark.case("T-144")
@pytest.mark.asyncio
async def test_top_level_notice_is_listed_on_every_line_and_prices_still_parse(
    built, data_dir, upstream, clock
):
    """A top-level notice that is not a not-found code is listed on every line; no error is raised.

    The body is the recorded list response with one top-level errorMessageList entry added
    (code 0552, text 調整庫存數).
    """
    body = json.loads(read_fixture(LIST_FIXTURE))
    body["errorMessageList"] = [{"code": "0552", "message": "調整庫存數。", "origin": "sub1"}]
    PriceFake(
        upstream,
        anonymous=Reply(status=200, body=json.dumps(body).encode("utf-8"), headers=JSON_HEADERS),
    )
    api = make_price_api(built, data_dir, upstream, clock)

    quote = await api.check_price(THREE_QUANTITIES, None)

    for line in quote.lines:
        assert any("0552" in text and "調整庫存數" in text for text in line.messages), (
            "the top-level notice did not reach this line"
        )
    assert len(quote.lines[0].messages) == 1
    assert len(quote.lines[1].messages) == 1
    assert len(quote.lines[2].messages) == 2
    assert any("0523" in text for text in quote.lines[2].messages), "the line's own notice was lost"
    assert [line.unit_price for line in quote.lines] == [
        Decimal("73"),
        Decimal("65"),
        Decimal("62"),
    ]
    assert quote.currency == "TWD"
