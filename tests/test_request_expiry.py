"""Tests for Python 3.9-compatible `requested_at` parsing and expiry in `auto_scanner.py`.

Deliberately imports only `auto_scanner` (not `door`) so pytest runs natively on
Python 3.9.25 as well as Python 3.13 without colliding with stdlib 3.9's `parser`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

import auto_scanner

NOW = datetime(2026, 12, 14, 15, 4, 0, tzinfo=timezone.utc)
FRACTIONS = (
    "",
    ".1",
    ".12",
    ".123",
    ".1234",
    ".12345",
    ".123456",
    ".1234567",
    ".12345678",
    ".123456789",
)
TZ_SPECS = (
    ("+00:00", 14, 1, 14, 59),  # UTC
    ("Z", 14, 1, 14, 59),  # UTC with Z
    ("-05:00", 9, 1, 9, 59),  # EST (-05:00)
)


@pytest.fixture(autouse=True)
def _clean():
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._request.clear()
    yield
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._request.clear()


@pytest.mark.parametrize("frac", FRACTIONS)
@pytest.mark.parametrize(("tz_suffix", "exp_h", "exp_m", "live_h", "live_m"), TZ_SPECS)
def test_parse_and_expiry_all_pg_fraction_lengths_and_timezones(
    frac, tz_suffix, exp_h, exp_m, live_h, live_m
):
    expired_ts = f"2026-12-14T{exp_h:02d}:{exp_m:02d}:00{frac}{tz_suffix}"
    live_ts = f"2026-12-14T{live_h:02d}:{live_m:02d}:00{frac}{tz_suffix}"

    assert auto_scanner._parse_request_timestamp(expired_ts) is not None
    assert auto_scanner._parse_request_timestamp(live_ts) is not None
    assert auto_scanner._is_request_expired({"requested_at": expired_ts}, NOW) is True
    assert auto_scanner._is_request_expired({"requested_at": live_ts}, NOW) is False


def test_exact_60_minute_boundary():
    exact = NOW - timedelta(minutes=60)
    just_expired = exact - timedelta(microseconds=1)
    just_live = exact + timedelta(microseconds=1)

    assert auto_scanner._is_request_expired({"requested_at": just_expired.isoformat()}, NOW) is True
    assert auto_scanner._is_request_expired({"requested_at": exact.isoformat()}, NOW) is False
    assert auto_scanner._is_request_expired({"requested_at": just_live.isoformat()}, NOW) is False


@pytest.mark.parametrize(
    "bad_value",
    [
        None,
        "",
        "not-a-date",
        "2026-13-45T99:99:99Z",
        12345,
    ],
)
def test_unreadable_requested_at_is_skipped_and_logged(bad_value, caplog):
    caplog.set_level(logging.WARNING, logger="pickd-auto-scan")
    auto_scanner.set_request_queue([{"id": 9, "order_number": "880009", "requested_at": bad_value}])

    assert auto_scanner._take_request(now=NOW) is None
    assert auto_scanner._req_current is None
    assert auto_scanner._req_events == []
    assert auto_scanner._request.is_set() is False
    assert "unreadable requested_at" in caplog.text
    if isinstance(bad_value, str) and bad_value:
        assert bad_value not in caplog.text


def test_missing_requested_at_key_is_skipped_and_logged(caplog):
    caplog.set_level(logging.WARNING, logger="pickd-auto-scan")
    auto_scanner.set_request_queue([{"id": 10, "order_number": "880010"}])

    assert auto_scanner._take_request(now=NOW) is None
    assert auto_scanner._req_current is None
    assert auto_scanner._req_events == []
    assert auto_scanner._request.is_set() is False
    assert "unreadable requested_at" in caplog.text
