"""The frontend translations of the input channel codes stay in step with the backend catalogues.

Reads the English locale of the frontend: a code added or removed on one side without the other fails here.
"""

import json
from pathlib import Path

import pytest
from connectors.core.inbound_types import ConnectionTestStatus
from services.input_channels import api_errors, error_codes

_EN_LOCALE = (
    Path(__file__).resolve().parents[3]
    / "frontend"
    / "src"
    / "i18n"
    / "locales"
    / "en"
    / "common.json"
)
_UNKNOWN = "UNKNOWN"
_WARNING_CODES = {error_codes.BILLING_FALLBACK_OWNER}


@pytest.fixture(scope="module")
def texts() -> dict:
    return json.loads(_EN_LOCALE.read_text(encoding="utf-8"))["inputChannels"]


def test_runtime_error_codes_are_translated(texts: dict) -> None:
    assert set(texts["errors"]) == set(error_codes.ALL_ERROR_CODES) | {_UNKNOWN}


def test_api_error_codes_are_translated(texts: dict) -> None:
    codes = {key for key in texts["apiErrors"] if not key.startswith("rateLimitedRetry")}
    # RATE_LIMITED is raised by the rate limiter (429), so it is not in the error catalogue.
    assert codes == set(api_errors._CATALOGUE) | {api_errors.RATE_LIMITED}


def test_connection_test_statuses_are_translated(texts: dict) -> None:
    assert set(texts["testResult"]) == {s.value.lower() for s in ConnectionTestStatus}


def test_warning_codes_are_translated(texts: dict) -> None:
    assert set(texts["warnings"]) == _WARNING_CODES | {_UNKNOWN}
