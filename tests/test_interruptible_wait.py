"""
The scanner's pacing waits wake up early on `_kick` (session_keeper sets it after
relaunching the AS400 session). Kept from test_scan_now.py when the Bay 2 UI and
its "get orders now" button were removed (10 dec 2026).
"""

import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import auto_scanner  # noqa: E402


@pytest.fixture(autouse=True)
def clean_kick():
    auto_scanner._kick.clear()
    yield
    auto_scanner._kick.clear()


def test_interruptible_wait_returns_early_on_kick():
    start = time.monotonic()
    waiter = threading.Thread(target=lambda: auto_scanner._interruptible_wait(10))
    waiter.start()
    auto_scanner._kick.set()
    waiter.join(timeout=3)
    assert not waiter.is_alive()  # woke up, did not sleep the full 10s
    assert time.monotonic() - start < 3
