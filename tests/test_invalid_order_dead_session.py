"""No creer un «Invalid Order Number» de una sesión muerta o congelada (21 dic 2026, #882580)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

import as400_capture
import auto_scanner
import operator_sentinel
import scanned_store
from as400_capture import (
    KEY_CODES,
    AS400SessionClosed,
    OrderNotFound,
    capture_order,
    is_empty_order_search_screen,
    is_invalid_order_screen,
)

INVALID_ORDER_SCREEN = (
    "                            O R D E R   I N Q U I R Y\n"
    " Order Number:                              Account Number:\n"
    " Alpha Search:                                     Invoice:\n"
    " Invalid Order Number, REENTER"
)

EMPTY_SEARCH = (
    "                            O R D E R   I N Q U I R Y\n\n"
    " Order Number:                              Account Number:\n\n"
    " Alpha Search:                                     Invoice:\n"
)

HEADER_882580 = (
    "                            O R D E R   I N Q U I R Y\n"
    " Order Number: 882580                       Account Number: 0003574 00\n"
    " Bill BIKES AND MORE                   Ship BIKES AND MORE\n"
    "      2133 NW 6TH STREET                    2133 NW 6TH STREET\n"
    " Order Total          453.95\n"
    "                                   Cmd5            Cmd6                 Cmd7"
)

HEADER_882579 = (
    "                            O R D E R   I N Q U I R Y\n"
    " Order Number: 882579                       Account Number: 0003574 00\n"
    " Bill BIKES AND MORE                   Ship BIKES AND MORE\n"
    "      2133 NW 6TH STREET                    2133 NW 6TH STREET\n"
    " Order Total          100.00\n"
    "                                   Cmd5            Cmd6                 Cmd7"
)

ITEMS_END = (
    "                            O R D E R   I N Q U I R Y\n"
    " Order Number: 882580\n"
    " ITEM 1\n"
    " END OF ORDER"
)


class FakeCaptureDriver:
    def __init__(self, screens):
        self.screens = list(screens)
        self.keys = []
        self.typed = None

    def focus(self):
        pass

    def launch(self):
        pass

    def new_window(self):
        pass

    def key(self, name):
        name = name.lower()
        assert name in KEY_CODES
        self.keys.append(name)

    def type_text(self, text):
        self.typed = text

    def copy_screen(self, steps=()):
        if len(self.screens) > 1:
            return self.screens.pop(0)
        return self.screens[0]


class RestartableDriver:
    def new_window(self):
        pass


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("SCANNED_STORE_PATH", str(tmp_path / "scanned.json"))
    monkeypatch.setenv("SCAN_CURSOR_PATH", str(tmp_path / "scan_cursor"))
    monkeypatch.setenv("SCAN_PARKED_PATH", str(tmp_path / "parked.json"))
    as400_capture._reset_restart_backoff_for_tests()
    operator_sentinel._reset_for_tests()
    auto_scanner._reset_not_found_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._request.clear()
    auto_scanner._kick.clear()
    auto_scanner.request_events_ready.clear()
    monkeypatch.setattr(auto_scanner, "_last_operator_input", None)
    monkeypatch.setattr(as400_capture, "_system_idle_seconds", lambda: 120.0)
    monkeypatch.delenv("AS400_AUTO_RESTART", raising=False)
    monkeypatch.delenv("AS400_WAIT_FOR_SETTLED", raising=False)
    yield
    auto_scanner._reset_not_found_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._request.clear()
    auto_scanner._kick.clear()
    auto_scanner.request_events_ready.clear()
    operator_sentinel._reset_for_tests()
    as400_capture._reset_restart_backoff_for_tests()


def _preview(text):
    parts = text.split()
    num = parts[1] if len(parts) > 1 else "882580"
    return {"order_number": num, "customer": "C", "item_count": 1, "total_units": 1}


def _seed_known(number="882579"):
    scanned_store.put(number, f"ORDER {number}", {"order_number": number, "item_count": 1})


def _cursor_text(monkeypatch) -> str:
    import os

    return Path(os.environ["SCAN_CURSOR_PATH"]).read_text()


def _serve(number, cap, restarts, rid=1, attempts=0):
    return auto_scanner.serve_request(
        {"id": rid, "order_number": number, "attempts": attempts},
        RestartableDriver(),
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )


def _step(cap, restarts, start=880112):
    return auto_scanner.run_scan_step(
        RestartableDriver(),
        start=start,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )


# ── capture_order: la pantalla tiene que cambiar ─────────────────────────────


@pytest.mark.parametrize("wait_settled", ["0", "1"])
def test_frozen_invalid_screen_raises_session_closed_not_order_not_found(monkeypatch, wait_settled):
    monkeypatch.setenv("AS400_WAIT_FOR_SETTLED", wait_settled)
    monkeypatch.setenv("AS400_REFRESH_DEADLINE", "0")
    driver = FakeCaptureDriver([INVALID_ORDER_SCREEN, INVALID_ORDER_SCREEN])

    with pytest.raises(AS400SessionClosed) as exc:
        capture_order("882580", driver, page_wait=0)

    assert exc.value.screen == INVALID_ORDER_SCREEN
    assert "f5" not in driver.keys


def test_reuse_header_and_same_order_header_with_reuse_off_still_work():
    driver_reused = FakeCaptureDriver([HEADER_882580, ITEMS_END])
    text = capture_order("882580", driver_reused, page_wait=0, reuse_header=True)
    assert driver_reused.keys == ["f5"]
    assert "END OF ORDER" in text

    driver_no_reuse = FakeCaptureDriver([HEADER_882580, HEADER_882580, ITEMS_END])
    text2 = capture_order("882580", driver_no_reuse, page_wait=0, reuse_header=False)
    assert driver_no_reuse.keys == ["f6", "f5"]
    assert driver_no_reuse.typed == "882580"
    assert "END OF ORDER" in text2


def test_frozen_different_header_or_empty_search_raises_session_closed():
    driver_other = FakeCaptureDriver([HEADER_882579, HEADER_882579])
    with pytest.raises(AS400SessionClosed) as exc_other:
        capture_order("882580", driver_other, page_wait=0)
    assert exc_other.value.screen == HEADER_882579

    driver_empty = FakeCaptureDriver([EMPTY_SEARCH, EMPTY_SEARCH])
    with pytest.raises(AS400SessionClosed) as exc_empty:
        capture_order("882580", driver_empty, page_wait=0)
    assert exc_empty.value.screen == EMPTY_SEARCH


def test_invalid_screen_is_never_classified_as_empty_search():
    assert is_invalid_order_screen(INVALID_ORDER_SCREEN) is True
    assert is_empty_order_search_screen(INVALID_ORDER_SCREEN) is False
    assert is_empty_order_search_screen(EMPTY_SEARCH) is True


# ── serve_request: confirmar Invalid antes de contestar not_in_as400 ─────────


def test_serve_request_invalid_and_known_fails_restarts_without_not_in_as400(caplog, monkeypatch):
    _seed_known("882579")
    before = _cursor_text(monkeypatch)
    asked = []
    restarts = []

    def cap(n, drv):
        asked.append(n)
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        raise AS400SessionClosed("frozen", screen=INVALID_ORDER_SCREEN)

    with caplog.at_level(logging.WARNING, logger="pickd-auto-scanner"):
        r = _serve("882580", cap, restarts)

    assert r == {
        "action": "unavailable",
        "number": "882580",
        "request": "retry",
    }
    assert asked == ["882580", "882579"]
    assert restarts == [INVALID_ORDER_SCREEN]
    assert _cursor_text(monkeypatch) == before
    assert scanned_store.parked() == {}
    assert "#882580 dice Invalid pero #882579 tampoco abre: sesión caída" in caplog.text


def test_serve_request_invalid_and_known_opens_confirms_not_in_as400(caplog, monkeypatch):
    _seed_known("882579")
    before = _cursor_text(monkeypatch)
    asked = []
    restarts = []

    def cap(n, drv):
        asked.append(n)
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        return f"ORDER {n}"

    with caplog.at_level(logging.INFO, logger="pickd-auto-scanner"):
        r = _serve("882580", cap, restarts)

    assert r == {
        "action": "request_closed",
        "number": "882580",
        "request": "not_in_as400",
    }
    assert asked == ["882580", "882579"]
    assert restarts == []
    assert _cursor_text(monkeypatch) == before
    assert "#882580 Invalid confirmado (#882579 abre)" in caplog.text


def test_serve_request_invalid_without_known_order_does_not_say_not_in_as400(caplog):
    restarts = []

    def cap(n, drv):
        raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)

    with caplog.at_level(logging.WARNING, logger="pickd-auto-scanner"):
        r = _serve("882580", cap, restarts)

    assert r["request"] == "retry"
    assert r["action"] == "unavailable"
    assert restarts == [INVALID_ORDER_SCREEN]
    assert "no hay otra orden conocida para confirmar: sesión caída" in caplog.text


def test_serve_request_invalid_same_as_latest_known_does_not_reprobe_itself():
    _seed_known("882580")
    asked = []
    restarts = []

    def cap(n, drv):
        asked.append(n)
        raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)

    r = _serve("882580", cap, restarts)

    assert asked == ["882580"]
    assert r["request"] == "retry"
    assert r["action"] == "unavailable"
    assert restarts == [INVALID_ORDER_SCREEN]


def test_serve_request_frozen_invalid_session_closed_distinguishes_live_vs_dead():
    _seed_known("882579")
    restarts = []

    # Sesión viva: #882579 abre → not_in_as400 (no wont_open), sin reinicio.
    def cap_live(n, drv):
        if n == "882580":
            raise AS400SessionClosed("unchanged", screen=INVALID_ORDER_SCREEN)
        return f"ORDER {n}"

    r_live = _serve("882580", cap_live, restarts)
    assert r_live == {
        "action": "request_closed",
        "number": "882580",
        "request": "not_in_as400",
    }
    assert restarts == []

    # Sesión caída: #882579 tampoco abre → retry/unavailable + reinicio.
    def cap_dead(n, drv):
        raise AS400SessionClosed("unchanged", screen=INVALID_ORDER_SCREEN)

    r_dead = _serve("882580", cap_dead, restarts, rid=2)
    assert r_dead == {
        "action": "unavailable",
        "number": "882580",
        "request": "retry",
    }
    assert restarts == [INVALID_ORDER_SCREEN]


# ── run_scan_step: primer not_found sin prueba, segundo con prueba ───────────


def test_sweep_first_not_found_does_not_probe_second_probes_and_confirms(caplog):
    _seed_known("882579")
    asked = []
    restarts = []

    def cap(n, drv):
        asked.append(n)
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        return f"ORDER {n}"

    r1 = _step(cap, restarts)
    assert r1 == {"action": "not_found", "number": "882580"}
    assert asked == ["882580"]
    assert restarts == []

    with caplog.at_level(logging.INFO, logger="pickd-auto-scanner"):
        r2 = _step(cap, restarts)

    assert r2 == {"action": "not_found", "number": "882580"}
    assert asked == ["882580", "882580", "882579"]
    assert restarts == []
    assert scanned_store.parked() == {}
    assert "#882580 Invalid confirmado (#882579 abre)" in caplog.text


def test_sweep_second_not_found_restarts_when_known_fails_and_captures_on_retry(caplog):
    _seed_known("882579")
    restarts = []
    session_alive = {"ok": False}
    asked = []

    def cap(n, drv):
        asked.append(n)
        if not session_alive["ok"]:
            if n == "882580":
                raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
            raise AS400SessionClosed("frozen", screen=INVALID_ORDER_SCREEN)
        return f"ORDER {n}"

    def fake_restart(drv, dead_screen=None):
        restarts.append(dead_screen)
        session_alive["ok"] = True

    r1 = _step(cap, [])
    assert r1 == {"action": "not_found", "number": "882580"}
    assert asked == ["882580"]

    with caplog.at_level(logging.WARNING, logger="pickd-auto-scanner"):
        r2 = auto_scanner.run_scan_step(
            RestartableDriver(),
            start=880112,
            capture_fn=cap,
            preview_fn=_preview,
            restart_fn=fake_restart,
        )

    assert r2 == {"action": "captured", "number": "882580"}
    assert asked == ["882580", "882580", "882579", "882580"]
    assert restarts == [INVALID_ORDER_SCREEN]
    assert scanned_store.parked() == {}
    assert "#882580 dice Invalid pero #882579 tampoco abre: sesión caída" in caplog.text


def test_sweep_second_not_found_respects_auto_restart_disabled(monkeypatch):
    _seed_known("882579")
    monkeypatch.setenv("AS400_AUTO_RESTART", "0")
    restarts = []

    def cap(n, drv):
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        raise AS400SessionClosed("frozen", screen=INVALID_ORDER_SCREEN)

    assert _step(cap, restarts) == {"action": "not_found", "number": "882580"}
    assert _step(cap, restarts) == {"action": "unavailable", "number": "882580"}
    assert restarts == []
    assert scanned_store.parked() == {}


def test_sweep_frozen_invalid_screen_e2e_restarts_immediately_without_parking():
    _seed_known("882579")
    restarts = []
    state = {"alive": False}

    class E2EDriver(FakeCaptureDriver):
        def copy_screen(self, steps=()):
            if not state["alive"]:
                return INVALID_ORDER_SCREEN
            return super().copy_screen(steps)

    drv = E2EDriver([EMPTY_SEARCH, HEADER_882580, ITEMS_END])

    def cap_e2e(n, d):
        return capture_order(n, d, page_wait=0)

    def fake_restart(d, dead_screen=None):
        restarts.append(dead_screen)
        state["alive"] = True

    r = auto_scanner.run_scan_step(
        drv,
        start=880112,
        capture_fn=cap_e2e,
        preview_fn=lambda text: {
            "order_number": "882580",
            "customer": "BIKES AND MORE",
            "item_count": 1,
            "total_units": 1,
        },
        restart_fn=fake_restart,
    )

    assert r == {"action": "captured", "number": "882580"}
    assert restarts == [INVALID_ORDER_SCREEN]
    assert scanned_store.parked() == {}


def test_sweep_post_restart_retry_order_not_found_confirms_with_known():
    _seed_known("882579")
    restarts = []
    phase = {"step": "dead", "known_opens": True}

    def cap(n, drv):
        if phase["step"] == "dead":
            raise AS400SessionClosed("down", screen=EMPTY_SEARCH)
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        if phase["known_opens"]:
            return f"ORDER {n}"
        raise AS400SessionClosed("still dead", screen=INVALID_ORDER_SCREEN)

    def fake_restart(drv, dead_screen=None):
        restarts.append(dead_screen)
        phase["step"] = "after_restart"

    # Primer not_found previo sobre 882580.
    auto_scanner._remember_not_found("882580")

    r_ok = auto_scanner.run_scan_step(
        RestartableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r_ok == {"action": "not_found", "number": "882580"}
    assert len(restarts) == 1

    # Ahora #882579 también falla en el reintento tras reinicio → unavailable sin 2do reinicio.
    phase["step"] = "dead"
    phase["known_opens"] = False
    r_fail = auto_scanner.run_scan_step(
        RestartableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r_fail == {"action": "unavailable", "number": "882580"}
    assert len(restarts) == 2
