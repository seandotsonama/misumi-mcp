"""error_response：每一種例外對應的回應鍵與值（工具層的錯誤對應表）。

訊息文字不是契約，所以只斷言 error 是非空字串，以及表中要求的鍵與值。
表中沒有的例外原樣再 raise。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from misumi_mcp.api.errors import (
    ApiError,
    AuthRejected,
    Blocked,
    DeadlineExceeded,
    RateLimited,
    SpecInputError,
    UpstreamError,
)
from misumi_mcp.api.models import SeriesSummary
from misumi_mcp.auth.session import NotLoggedIn
from misumi_mcp.auth.terms import TermId
from misumi_mcp.cad.models import (
    AmbiguousSeries,
    ArchiveError,
    CadStepFailed,
    DownloadDirUnwritable,
    PartIncomplete,
    PartMismatch,
    PartNotFound,
    RuleEngineUnavailable,
    RuleEvaluationFailed,
    RulesFormatChanged,
    TargetInUse,
    TermsMissing,
)
from misumi_mcp.config import ConfigError, StateBusy
from misumi_mcp.tools.errors import error_response

UNTIL = datetime(2026, 11, 13, 1, 30, tzinfo=timezone.utc)
RETRY_AT = datetime(2026, 11, 13, 2, 0, tzinfo=timezone.utc)
PAGE = "https://us.misumi-ec.com/vona2/detail/110300900101/?ProductCode=CXSL6-10&HissuCode=CXSL6-10"


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _only_error(resp: dict, _exc=None) -> None:
    assert set(resp) == {"error"}


def _check_terms_missing(resp, _exc) -> None:
    assert resp["missing_terms"] == ["cadenas", "smc_eula"]
    assert "login_url" in resp and resp["login_url"] is None


def _check_blocked(resp, _exc) -> None:
    assert resp["host"] == "us.misumi-ec.com"
    assert _instant(resp["blocked_until"]) == UNTIL


def _check_rate_limited(resp, _exc) -> None:
    assert _instant(resp["retry_at"]) == RETRY_AT


def _check_part_not_found(resp, _exc) -> None:
    assert resp["code"] == "part_not_found"


def _check_part_incomplete(resp, _exc) -> None:
    assert resp["code"] == "part_incomplete"
    assert resp["series_code"] == "110300900101"


def _check_ambiguous_series(resp, _exc) -> None:
    assert resp["code"] == "ambiguous_series"
    (candidate,) = resp["series_candidates"]
    assert candidate["series_code"] == "110300900101"
    assert candidate["series_name"] == "synthetic series"
    assert candidate["brand_code"] == "MSM1"
    assert candidate["brand_name"] == "MISUMI"


def _check_spec_input_error(resp, _exc) -> None:
    assert resp["problem"] == "unknown_spec"
    assert resp["error"] == "synthetic spec message"
    assert list(resp["spec_codes"]) == ["SPEC-A"]


def _check_ambiguous_brand(resp, _exc) -> None:
    assert resp["code"] == "ambiguous_brand"
    assert list(resp["brand_codes"]) == ["MSM1", "BRAND-2"]


def _check_part_mismatch(resp, _exc) -> None:
    assert resp["requested"] == "CXSL6-10"
    assert list(resp["observed"]) == ["CXSL6-20"]
    assert resp["misumi_url"] == PAGE


def _check_upstream_without_status(resp, _exc) -> None:
    assert resp["host"] == "us.misumi-ec.com"
    assert "status" not in resp


def _check_upstream_with_status(resp, _exc) -> None:
    assert resp["host"] == "cadenas.example.invalid"
    assert resp["status"] == 502


def _check_cad_step_failed_blocked(resp, exc) -> None:
    cause = error_response(exc.cause)
    for key, value in cause.items():
        if key != "error":
            assert resp[key] == value
    assert resp["misumi_url"] == PAGE


def _check_cad_step_failed_upstream(resp, exc) -> None:
    assert resp["status"] == 503
    assert resp["host"] == "cadenas.example.invalid"
    assert resp["misumi_url"] == PAGE


def _check_misumi_url_key(resp, _exc) -> None:
    assert resp["misumi_url"] == PAGE


def _check_target_in_use(resp, exc) -> None:
    assert resp["path"] == str(exc.path)


def _check_download_dir_unwritable(resp, exc) -> None:
    assert resp["path"] == str(exc.path)
    assert "MISUMI_MCP_DOWNLOADS_DIR" in resp["error"]


ERROR_ROWS = [
    pytest.param(lambda: NotLoggedIn(), _only_error, id="not-logged-in"),
    pytest.param(lambda: AuthRejected(), _only_error, id="auth-rejected"),
    pytest.param(
        lambda: TermsMissing(missing=frozenset({TermId.SMC_EULA, TermId.CADENAS})),
        _check_terms_missing,
        id="terms-missing",
    ),
    pytest.param(
        lambda: Blocked("us.misumi-ec.com", "akamai", UNTIL), _check_blocked, id="blocked"
    ),
    pytest.param(lambda: RateLimited(RETRY_AT), _check_rate_limited, id="rate-limited"),
    pytest.param(
        lambda: ApiError("series_not_found", "synthetic"),
        lambda resp, _exc: _assert_code(resp, "series_not_found"),
        id="api-error-series-not-found",
    ),
    pytest.param(
        lambda: ApiError("cad_preview_failed", "synthetic"),
        lambda resp, _exc: _assert_code(resp, "cad_preview_failed"),
        id="api-error-other-code",
    ),
    pytest.param(
        lambda: PartNotFound(part_number="NO-SUCH-PART"), _check_part_not_found, id="part-not-found"
    ),
    pytest.param(
        lambda: PartIncomplete(part_number="CXSL6", series_code="110300900101"),
        _check_part_incomplete,
        id="part-incomplete",
    ),
    pytest.param(
        lambda: AmbiguousSeries(
            part_number="CXSL6-10",
            candidates=(
                SeriesSummary(
                    series_code="110300900101",
                    series_name="synthetic series",
                    brand_code="MSM1",
                    brand_name="MISUMI",
                    category_code="M0101000000",
                    category_name="synthetic category",
                    min_days_to_ship=4,
                    max_days_to_ship=99,
                    has_3d_cad=True,
                ),
            ),
        ),
        _check_ambiguous_series,
        id="ambiguous-series",
    ),
    pytest.param(
        lambda: SpecInputError(
            "unknown_spec", "synthetic spec message", {"spec_codes": ["SPEC-A"]}
        ),
        _check_spec_input_error,
        id="spec-input-error",
    ),
    pytest.param(lambda: _ambiguous_brand(), _check_ambiguous_brand, id="ambiguous-brand"),
    pytest.param(
        lambda: PartMismatch(requested="CXSL6-10", observed=("CXSL6-20",), misumi_url=PAGE),
        _check_part_mismatch,
        id="part-mismatch",
    ),
    pytest.param(
        lambda: UpstreamError("us.misumi-ec.com", None, "synthetic"),
        _check_upstream_without_status,
        id="upstream-without-status",
    ),
    pytest.param(
        lambda: UpstreamError("cadenas.example.invalid", 502, "synthetic"),
        _check_upstream_with_status,
        id="upstream-with-status",
    ),
    pytest.param(
        lambda: CadStepFailed(cause=Blocked("us.misumi-ec.com", "akamai", UNTIL), misumi_url=PAGE),
        _check_cad_step_failed_blocked,
        id="cad-step-failed-blocked",
    ),
    pytest.param(
        lambda: CadStepFailed(
            cause=UpstreamError("cadenas.example.invalid", 503, "synthetic"), misumi_url=PAGE
        ),
        _check_cad_step_failed_upstream,
        id="cad-step-failed-upstream",
    ),
    pytest.param(lambda: DeadlineExceeded(), _only_error, id="deadline-exceeded"),
    pytest.param(
        lambda: RuleEvaluationFailed(reason="timeout", misumi_url=PAGE),
        _check_misumi_url_key,
        id="rule-evaluation-failed",
    ),
    pytest.param(
        lambda: RulesFormatChanged(marker="lookup", misumi_url=PAGE),
        _check_misumi_url_key,
        id="rules-format-changed",
    ),
    pytest.param(
        lambda: ArchiveError(message="synthetic archive problem", misumi_url=PAGE),
        _check_misumi_url_key,
        id="archive-error",
    ),
    pytest.param(
        lambda: TargetInUse(path=Path("downloads/CXSL6-10")),
        _check_target_in_use,
        id="target-in-use",
    ),
    pytest.param(
        lambda: DownloadDirUnwritable(Path("/data/workspace/output/misumi"), "Permission denied"),
        _check_download_dir_unwritable,
        id="download-dir-unwritable",
    ),
    pytest.param(lambda: StateBusy(), _only_error, id="state-busy"),
    pytest.param(lambda: _login_page_unavailable(), _only_error, id="login-page-unavailable"),
]


def _assert_code(resp, code) -> None:
    assert resp["code"] == code


def _ambiguous_brand():
    from misumi_mcp.tools.errors import AmbiguousBrand

    return AmbiguousBrand(part_number="CXSL6-10", brand_codes=("MSM1", "BRAND-2"))


def _login_page_unavailable():
    from misumi_mcp.auth import LoginPageUnavailable

    return LoginPageUnavailable()


@pytest.mark.case("T-80")
@pytest.mark.parametrize(("make", "check"), ERROR_ROWS)
def test_each_mapped_exception_gives_a_non_empty_error_and_its_required_keys(make, check):
    exc = make()

    resp = error_response(exc)

    assert isinstance(resp.get("error"), str) and resp["error"]
    check(resp, exc)


@pytest.mark.case("T-80")
@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(
            ConfigError("MISUMI_MCP_AUTH_BASE_URL is set without its partner"), id="config-error"
        ),
        pytest.param(RuleEngineUnavailable(), id="rule-engine-unavailable"),
        pytest.param(ValueError("programming error"), id="value-error"),
    ],
)
def test_an_exception_outside_the_table_is_raised_again_unchanged(exc):
    with pytest.raises(type(exc)) as caught:
        error_response(exc)

    assert caught.value is exc
