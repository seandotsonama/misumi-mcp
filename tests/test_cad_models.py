"""cad.models 的比對與命名規則：型號比對、目錄名、製造商網址的參數允許清單、手動結果的商品頁網址。"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest

from misumi_mcp.api.models import CadInfo, CadRef, CadSiteType
from misumi_mcp.cad.models import (
    ManualReason,
    ManualVerdict,
    PartEvidence,
    PartMismatch,
    ensure_same_part,
    manual_result,
    part_dir_name,
    vendor_url_from,
)

WINDOWS_RESERVED = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
)
ALLOWED_CHARS = re.compile(r"[A-Z0-9._+()-]*")


def _info(vendor_url: str | None) -> CadInfo:
    return CadInfo(
        site_type=CadSiteType.WEB2CAD,
        prj=None,
        firm="thk",
        has_dynamic_3d=True,
        vendor_url=vendor_url,
        parameter_map={},
        format_versions={},
        fixed_3d_files=(),
    )


@pytest.mark.case("T-66")
def test_evidence_that_all_equals_the_requested_part_passes():
    ensure_same_part(
        "SFJ6-100",
        [
            PartEvidence(source="download.xml NB", part_number="SFJ6-100"),
            PartEvidence(source="main file", part_number="SFJ6-100"),
        ],
    )


@pytest.mark.case("T-66")
def test_a_differing_evidence_raises_with_the_requested_and_observed_values():
    with pytest.raises(PartMismatch) as caught:
        ensure_same_part(
            "SFJ6-100",
            [
                PartEvidence(source="download.xml NB", part_number="SFJ6-100"),
                PartEvidence(source="main file", part_number="SFJ6-101"),
            ],
        )
    assert caught.value.requested == "SFJ6-100"
    assert caught.value.observed == ("SFJ6-101",)


@pytest.mark.case("T-66")
def test_observed_lists_each_differing_value_once_in_order_of_appearance():
    with pytest.raises(PartMismatch) as caught:
        ensure_same_part(
            "SFJ6-100",
            [
                PartEvidence(source="a", part_number="SFJ6-101"),
                PartEvidence(source="b", part_number="SFJ6-102"),
                PartEvidence(source="c", part_number="SFJ6-101"),
            ],
        )
    assert caught.value.observed == ("SFJ6-101", "SFJ6-102")


@pytest.mark.case("T-66")
def test_surrounding_whitespace_is_ignored_but_letter_case_is_not():
    ensure_same_part("SFJ6-100", [PartEvidence(source="x", part_number=" SFJ6-100 ")])
    with pytest.raises(PartMismatch):
        ensure_same_part("SFJ6-100", [PartEvidence(source="x", part_number="sfj6-100")])


@pytest.mark.case("T-66")
def test_empty_evidence_cannot_be_verified_and_raises():
    with pytest.raises(PartMismatch) as caught:
        ensure_same_part("SFJ6-100", [])
    assert caught.value.observed == ()


@pytest.mark.case("T-67")
@pytest.mark.parametrize(
    "part_number",
    [
        "SFJ6-100",
        "SFJ6-100.",
        "SFJ6-100 ",
        "a/b",
        "a:b",
        "a\\b",
        "CON",
        "NUL",
        "nul",
        "COM1",
        "x.y+z(1)",
    ],
)
def test_directory_name_decodes_back_to_the_part_number_and_is_windows_legal(part_number):
    name = part_dir_name(part_number)

    # A reserved stem written in uppercase gets a leading "_". Lowercase letters are percent-encoded,
    # so a lowercase reserved stem is not a reserved name on disk and gets no prefix.
    expected = "_" + part_number if part_number.split(".")[0] in WINDOWS_RESERVED else part_number
    assert unquote(name) == expected
    literal_chars = re.sub(r"%[0-9A-Fa-f]{2}", "", name)
    assert ALLOWED_CHARS.fullmatch(literal_chars), name
    assert not name.endswith((".", " "))
    assert name.split(".")[0].upper() not in WINDOWS_RESERVED


@pytest.mark.case("T-67")
@pytest.mark.parametrize(
    "part_number, directory",
    [("NUL", "_NUL"), ("nul", "%6E%75%6C")],
    ids=["uppercase-reserved", "lowercase-reserved"],
)
def test_reserved_names_get_the_directory_spelling_the_spec_gives(part_number, directory):
    assert part_dir_name(part_number) == directory


@pytest.mark.case("T-67")
def test_part_numbers_that_differ_only_in_letter_case_get_different_directories():
    assert part_dir_name("SFJ6-100").casefold() != part_dir_name("sfj6-100").casefold()
    assert part_dir_name("Ab-1").casefold() != part_dir_name("aB-1").casefold()


@pytest.mark.case("T-67")
def test_vendor_url_keeps_only_the_allowlisted_query_parameters():
    info = _info(
        "https://service.example.invalid/pcom/?Maker=THK&info=PART-1&language=ja"
        "&vonaid=FIXUSRA&LogID=FIXTURE-LOG&token=FIXTURE-TOKEN&unknown_param=1"
        "&part_no=P1&series_cd=S1&operation=op&from=f"
    )

    url = vendor_url_from(info)

    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "service.example.invalid",
        "/pcom/",
    )
    assert dict(parse_qsl(parts.query)) == {
        "Maker": "THK",
        "info": "PART-1",
        "language": "ja",
        "part_no": "P1",
        "series_cd": "S1",
        "operation": "op",
        "from": "f",
    }
    for forbidden in (
        "vonaid",
        "FIXUSRA",
        "LogID",
        "FIXTURE-LOG",
        "token",
        "FIXTURE-TOKEN",
        "unknown_param",
    ):
        assert forbidden not in url


@pytest.mark.case("T-67")
def test_manual_result_points_to_the_misumi_product_page_for_the_part():
    ref = CadRef(part_number="SFJ6-100", series_code="110302634310", brand_code="MSM1", cad_id="D2")
    verdict = ManualVerdict(
        reason=ManualReason.VENDOR_AUTH_REQUIRED,
        message="vendor login needed",
        vendor_url="https://vendor.example.invalid/item",
    )

    result = manual_result(ref, verdict)

    assert result.misumi_url == (
        "https://us.misumi-ec.com/vona2/detail/110302634310/?ProductCode=SFJ6-100&HissuCode=SFJ6-100"
    )
    assert result.reason is ManualReason.VENDOR_AUTH_REQUIRED
    assert result.message == "vendor login needed"
    assert result.vendor_url == "https://vendor.example.invalid/item"
