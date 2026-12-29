"""``parse_retry_after`` never yields a non-finite, negative or unbounded delay."""

import math
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from connectors.core.http import MAX_RETRY_AFTER_S, parse_retry_after


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("9", 9.0),
        ("0", 0.0),
        ("-5", 0.0),
        ("inf", None),
        ("-inf", None),
        ("nan", None),
        ("999999999", MAX_RETRY_AFTER_S),
        ("not a date", None),
    ],
)
def test_parse_retry_after_bounds(value: str | None, expected: float | None) -> None:
    assert parse_retry_after(value) == expected


def test_parse_retry_after_http_date_is_bounded() -> None:
    soon = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
    far = format_datetime(datetime.now(UTC) + timedelta(days=30), usegmt=True)
    past = format_datetime(datetime.now(UTC) - timedelta(days=1), usegmt=True)
    near = parse_retry_after(soon)
    assert near is not None and math.isfinite(near) and 100 <= near <= 120
    assert parse_retry_after(far) == MAX_RETRY_AFTER_S
    assert parse_retry_after(past) == 0.0
