"""No creer un «Invalid Order Number» de una sesión muerta o congelada (21 dic 2026, #882580)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

import as400_capture
import auto_scanner
import operator_sentinel
import scanned_store
import session_keeper
from as400_capture import (
    KEY_CODES,
    AS400SessionClosed,
    OrderNotFound,
    _is_invalid_order,
    capture_order,
    is_empty_order_search_screen,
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

SIGN_ON_SCREEN = (
    "                                   Sign On\n"
    "                                               System  . . . . . :   S104DPPM\n"
    "                User  . . . . . . . . . . . . . .\n"
    "                Password  . . . . . . . . . . . .\n"
)

CUSTOMER_DISPLAY_SCREEN = (
    "                           CUSTOMER DISPLAY\n Customer: 0003574 00\n Phone: 555-1234\n"
)


class FakeCaptureDriver:
    def __init__(self, screens):
        self.screens = list(screens)
        self.keys = []
        self.typed = None
        self.typed_history = []
        self.reads = 0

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
        self.typed_history.append(text)

    def copy_screen(self, steps=()):
        self.reads += 1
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
    auto_scanner._as400_health.update({"at": 0.0, "ok": None, "parked": None})
    session_keeper.back()
    session_keeper.known()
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
    session_keeper.back()
    session_keeper.known()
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


# ── is_empty_order_search_screen excluye Invalid ─────────────────────────────


def test_invalid_screen_is_never_classified_as_empty_search():
    assert _is_invalid_order(INVALID_ORDER_SCREEN) is True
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
        "action": "incomplete",
        "number": "882580",
        "request": "retry",
        "as400_ok": True,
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
    assert asked == ["882580", "882579", "882580"]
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
    assert r["action"] == "incomplete"
    assert restarts == []
    assert (
        "no hay otra orden conocida para confirmar — vuelve a la cola sin reinicio" in caplog.text
    )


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
    assert r["action"] == "incomplete"
    assert restarts == []


def test_sweep_without_known_order_never_restarts_on_repeated_invalid():
    """Hallazgo 1 de Codex (caché vacía): sin conocida no se reinicia nunca."""
    restarts = []

    def cap(n, drv):
        raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)

    for _ in range(4):
        r = _step(cap, restarts)
        assert r == {"action": "not_found", "number": "880112"}
    assert restarts == []
    assert scanned_store.parked() == {}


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
    assert _step(cap, restarts) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert restarts == []
    assert scanned_store.parked() == {}


def test_sweep_frozen_invalid_screen_e2e_recovers_on_second_not_found():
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

    def preview(text):
        return {
            "order_number": "882580",
            "customer": "BIKES AND MORE",
            "item_count": 1,
            "total_units": 1,
        }

    # Primer not_found: no prueba ni reinicia.
    r1 = auto_scanner.run_scan_step(
        drv,
        start=880112,
        capture_fn=cap_e2e,
        preview_fn=preview,
        restart_fn=fake_restart,
    )
    assert r1 == {"action": "not_found", "number": "882580"}
    assert restarts == []
    assert scanned_store.parked() == {}

    # Segundo not_found: prueba #882579, detecta sesión caída, reinicia y captura #882580.
    r2 = auto_scanner.run_scan_step(
        drv,
        start=880112,
        capture_fn=cap_e2e,
        preview_fn=preview,
        restart_fn=fake_restart,
    )
    assert r2 == {"action": "captured", "number": "882580"}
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

    # Ahora #882579 también falla en el reintento tras reinicio → incomplete sin 2do reinicio.
    phase["step"] = "dead"
    phase["known_opens"] = False
    r_fail = auto_scanner.run_scan_step(
        RestartableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r_fail == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert len(restarts) == 2


def test_sweep_caches_proven_alive_session_across_subsequent_steps(monkeypatch):
    """Hallazgo 4 (1ra) y 3 (2da revisión de Codex): a ritmo normal de 1201 s,
    una sesión sana prueba #882579 como mucho una vez por hora."""
    _seed_known("882579")
    assert auto_scanner.SESSION_PROVEN_ALIVE_SEC == max(auto_scanner.NOT_FOUND_WAIT_SEC * 3, 3600.0)
    clock = {"now": 0.0}
    monkeypatch.setattr(auto_scanner.time, "monotonic", lambda: clock["now"])
    asked = []
    restarts = []

    def cap(n, drv):
        asked.append(n)
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        return f"ORDER {n}"

    # t=0: 1er not_found, no prueba.
    assert _step(cap, restarts) == {"action": "not_found", "number": "882580"}
    assert asked == ["882580"]

    # t=1201: 2do not_found, prueba #882579 y marca sesión viva por 3600 s.
    clock["now"] += 1201.0
    assert _step(cap, restarts) == {"action": "not_found", "number": "882580"}
    assert asked == ["882580", "882580", "882579"]

    # t=2402 y t=3603: dentro de 3600 s desde t=1201 -> no reproba #882579.
    clock["now"] += 1201.0
    assert _step(cap, restarts) == {"action": "not_found", "number": "882580"}
    clock["now"] += 1201.0
    assert _step(cap, restarts) == {"action": "not_found", "number": "882580"}
    assert asked == ["882580", "882580", "882579", "882580", "882580"]

    # t=4804 (3603 s después de la prueba en t=1201): vencida -> vuelve a probar.
    clock["now"] += 1201.0
    assert _step(cap, restarts) == {"action": "not_found", "number": "882580"}
    assert asked == ["882580", "882580", "882579", "882580", "882580", "882580", "882579"]
    assert restarts == []


def test_serve_request_ignores_proven_alive_cache_and_always_probes_and_retypes():
    """Hallazgo 1 (2da revisión de Codex): la caché es sólo del barrido; serve_request siempre prueba y reteclea."""
    _seed_known("882579")
    auto_scanner._note_session_alive(882579)
    asked = []
    restarts = []

    def cap(n, drv):
        asked.append(n)
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        return f"ORDER {n}"

    r = _serve("882580", cap, restarts, rid=1)
    assert r["request"] == "not_in_as400"
    assert asked == ["882580", "882579", "882580"]
    assert restarts == []

    # Escenario exacto de Codex: el barrido dejó la sesión marcada viva, luego se
    # congela en Invalid y PickD pide la #882580 real -> NO responde not_in_as400.
    auto_scanner._note_session_alive(882579)
    drv_frozen = FakeCaptureDriver([INVALID_ORDER_SCREEN])
    restarts_frozen = []
    r_frozen = auto_scanner.serve_request(
        {"id": 2, "order_number": "882580", "attempts": 0},
        drv_frozen,
        capture_fn=lambda n, d: capture_order(n, d, page_wait=0),
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts_frozen.append(dead_screen),
    )
    assert r_frozen["request"] == "retry"
    assert r_frozen["action"] == "incomplete"
    assert restarts_frozen == [INVALID_ORDER_SCREEN]


def test_serve_request_retypes_once_after_stale_invalid_and_captures_real_order(monkeypatch):
    """Hallazgo 3 de Codex: tras lectura vieja de Invalid y #882579 abierta, reteclea #882580."""
    _seed_known("882579")
    before = _cursor_text(monkeypatch)
    asked = []
    restarts = []

    def cap(n, drv):
        asked.append(n)
        if n == "882580" and len(asked) == 1:
            raise OrderNotFound("stale Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        return f"ORDER {n}"

    r = _serve("882580", cap, restarts)

    assert r == {"action": "captured", "number": "882580", "request": "captured"}
    assert asked == ["882580", "882579", "882580"]
    assert restarts == []
    assert scanned_store.get("882580")["source"] == "pickd_request"
    assert _cursor_text(monkeypatch) == before


def test_serve_request_stale_invalid_real_capture_order_retypes_and_captures(monkeypatch):
    """Igual que el anterior con capture_order real (el driver se recupera tras la 1ra lectura)."""
    _seed_known("882579")
    before = _cursor_text(monkeypatch)
    restarts = []
    drv = FakeCaptureDriver(
        [
            INVALID_ORDER_SCREEN,
            INVALID_ORDER_SCREEN,  # 1er intento #882580: lectura vieja
            EMPTY_SEARCH,
            HEADER_882579,
            "O R D E R   I N Q U I R Y\n Order Number: 882579\n ITEM 1\n END OF ORDER",  # prueba
            EMPTY_SEARCH,
            HEADER_882580,
            ITEMS_END,  # reintento #882580: abre de verdad
        ]
    )

    def cap_real(n, d):
        return capture_order(n, d, page_wait=0)

    r = auto_scanner.serve_request(
        {"id": 42, "order_number": "882580", "attempts": 0},
        drv,
        capture_fn=cap_real,
        preview_fn=lambda text: {
            "order_number": "882580",
            "customer": "BIKES AND MORE",
            "item_count": 1,
            "total_units": 1,
        },
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )

    assert r == {"action": "captured", "number": "882580", "request": "captured"}
    assert restarts == []
    assert scanned_store.get("882580")["source"] == "pickd_request"
    assert _cursor_text(monkeypatch) == before


def test_sweep_and_request_respect_blocks_restart_from_probe_sign_on(monkeypatch):
    """Hallazgo 2 de Codex: si la prueba ve Sign On, blocks_restart ve Sign On (no el Invalid)."""
    _seed_known("882579")
    monkeypatch.setenv("AS400_SESSION_KEEPER", "1")
    monkeypatch.setenv("AS400_RETAKE_WAIT_SEC", "180")
    restarts = []

    drv_sweep = FakeCaptureDriver(
        [
            EMPTY_SEARCH,
            INVALID_ORDER_SCREEN,  # 1er not_found #882580
            EMPTY_SEARCH,
            INVALID_ORDER_SCREEN,  # 2do not_found #882580
            SIGN_ON_SCREEN,  # prueba #882579 cae en Sign On
        ]
    )

    def cap_real(n, d):
        return capture_order(n, d, page_wait=0)

    r1 = auto_scanner.run_scan_step(
        drv_sweep,
        start=880112,
        capture_fn=cap_real,
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )
    assert r1 == {"action": "not_found", "number": "882580"}

    r2 = auto_scanner.run_scan_step(
        drv_sweep,
        start=880112,
        capture_fn=cap_real,
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )
    assert r2 == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "login",
    }
    assert restarts == []

    # Igual en serve_request.
    session_keeper.back()
    drv_req = FakeCaptureDriver([EMPTY_SEARCH, INVALID_ORDER_SCREEN, SIGN_ON_SCREEN])
    r_req = auto_scanner.serve_request(
        {"id": 9, "order_number": "882580", "attempts": 0},
        drv_req,
        capture_fn=cap_real,
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )
    assert r_req["request"] == "retry"
    assert r_req["action"] == "incomplete"
    assert restarts == []


def test_loop_does_not_call_bootstrap_or_run_login_when_probe_blocked_by_grace(monkeypatch):
    """Hallazgos 2, 3, 4 y 5 (3ra revisión de Codex): _loop deja pasar la espera
    inicial y para en la segunda; consume las pantallas previstas; no llama a
    _recover_unavailable/bootstrap_session/run_login/restart_as400_session; y
    deja as400_health() en err con la pantalla real."""
    from datetime import datetime, timezone

    _seed_known("882579")
    monkeypatch.setenv("AS400_SESSION_KEEPER", "1")
    monkeypatch.setenv("AS400_RETAKE_WAIT_SEC", "180")
    monkeypatch.setenv("AS400_PAGE_WAIT", "0")
    monkeypatch.setenv("AS400_POLL_INTERVAL", "0")
    monkeypatch.setenv("AS400_REFRESH_TIMEOUT", "0")
    monkeypatch.setattr(auto_scanner, "SCAN_INITIAL_DELAY_SEC", 0.0)
    monkeypatch.setattr(auto_scanner, "as400_capture_mark_automated", lambda: None)
    monkeypatch.setattr(auto_scanner, "operator_idle_seconds", lambda: 120.0)
    monkeypatch.setattr(auto_scanner, "ignoring_operator", lambda: False)
    monkeypatch.setattr(auto_scanner, "_paced", lambda action, wait, gap_spent=0.0: wait)

    forbidden = []

    def forbid(name):
        def _fn(*a, **kw):
            forbidden.append(name)
            raise AssertionError(f"unexpected call to {name}")

        return _fn

    monkeypatch.setattr(auto_scanner, "_recover_unavailable", forbid("_recover_unavailable"))
    monkeypatch.setattr(as400_capture, "bootstrap_session", forbid("bootstrap_session"))
    monkeypatch.setattr(as400_capture, "run_login", forbid("run_login"))
    monkeypatch.setattr(as400_capture, "restart_as400_session", forbid("restart_as400_session"))

    disconnected_screen = "Cannot connect to host 47.22.32.213 , port 23"
    items_882579_end = (
        "                            O R D E R   I N Q U I R Y\n"
        " Order Number: 882579\n"
        " ITEM 1\n"
        " END OF ORDER"
    )

    def run_one_loop_iteration(driver, *, req=None):
        auto_scanner._req_events.clear()
        auto_scanner._as400_health.update({"at": 0.0, "ok": None, "parked": None})
        auto_scanner._stop.clear()
        monkeypatch.setattr(auto_scanner, "MochaDriver", lambda: driver)
        if req is not None:
            auto_scanner.set_request_queue([req])
        else:
            auto_scanner.set_request_queue([])
        waits = []

        def stop_on_second_wait(seconds, *, wake_on_request=True):
            waits.append((seconds, wake_on_request))
            if len(waits) >= 2:
                auto_scanner._stop.set()

        monkeypatch.setattr(auto_scanner, "_interruptible_wait", stop_on_second_wait)
        auto_scanner._loop()
        auto_scanner._stop.clear()
        assert len(waits) == 2
        assert waits[1] == (auto_scanner.INCOMPLETE_RETRY_SEC, False)
        assert forbidden == []
        return waits

    def make_req(rid):
        return {
            "id": rid,
            "order_number": "882580",
            "attempts": 0,
            "requested_at": datetime.now(timezone.utc).isoformat(),
        }

    # Caso 1a: barrido, Sign On antes de abrir la conocida.
    auto_scanner._reset_not_found_for_tests()
    auto_scanner._remember_not_found("882580")
    session_keeper.back()
    drv1a = FakeCaptureDriver([EMPTY_SEARCH, INVALID_ORDER_SCREEN, SIGN_ON_SCREEN])
    run_one_loop_iteration(drv1a)
    assert drv1a.typed_history == ["882580"]
    assert drv1a.reads == 4
    assert auto_scanner.as400_health()["state"] == "err"
    assert auto_scanner.as400_health()["parked"] == "login"

    # Caso 1b: petición, Sign On antes de abrir la conocida.
    auto_scanner._reset_not_found_for_tests()
    session_keeper.back()
    drv1b = FakeCaptureDriver([EMPTY_SEARCH, INVALID_ORDER_SCREEN, SIGN_ON_SCREEN])
    run_one_loop_iteration(drv1b, req=make_req(101))
    assert drv1b.typed_history == ["882580"]
    assert [e["kind"] for e in auto_scanner._req_events] == ["started", "result"]
    assert auto_scanner._req_events[1]["outcome"] == "retry"
    assert auto_scanner.as400_health()["state"] == "err"
    assert auto_scanner.as400_health()["parked"] == "login"

    # Caso 2: petición, Sign On después de F5 durante la prueba (CaptureError sin .screen).
    auto_scanner._reset_not_found_for_tests()
    session_keeper.back()
    drv2 = FakeCaptureDriver(
        [EMPTY_SEARCH, INVALID_ORDER_SCREEN, EMPTY_SEARCH, HEADER_882579, SIGN_ON_SCREEN]
    )
    run_one_loop_iteration(drv2, req=make_req(102))
    assert drv2.typed_history == ["882580", "882579"]
    assert "f5" in drv2.keys
    assert [e["kind"] for e in auto_scanner._req_events] == ["started", "result"]
    assert auto_scanner._req_events[1]["outcome"] == "retry"
    assert auto_scanner.as400_health()["state"] == "err"
    assert auto_scanner.as400_health()["parked"] == "login"

    # Caso 3: petición, desconexión después de F5 durante la prueba.
    auto_scanner._reset_not_found_for_tests()
    session_keeper.back()
    drv3 = FakeCaptureDriver(
        [EMPTY_SEARCH, INVALID_ORDER_SCREEN, EMPTY_SEARCH, HEADER_882579, disconnected_screen]
    )
    run_one_loop_iteration(drv3, req=make_req(103))
    assert drv3.typed_history == ["882580", "882579"]
    assert "f5" in drv3.keys
    assert [e["kind"] for e in auto_scanner._req_events] == ["started", "result"]
    assert auto_scanner._req_events[1]["outcome"] == "retry"
    assert auto_scanner.as400_health()["state"] == "err"
    assert auto_scanner.as400_health()["parked"] == "disconnected"

    # Caso 4: petición, Customer Display después de F5 con 120 s de inactividad (< 600 s).
    auto_scanner._reset_not_found_for_tests()
    session_keeper.back()
    drv4 = FakeCaptureDriver(
        [EMPTY_SEARCH, INVALID_ORDER_SCREEN, EMPTY_SEARCH, HEADER_882579, CUSTOMER_DISPLAY_SCREEN]
    )
    run_one_loop_iteration(drv4, req=make_req(104))
    assert drv4.typed_history == ["882580", "882579"]
    assert "f5" in drv4.keys
    assert [e["kind"] for e in auto_scanner._req_events] == ["started", "result"]
    assert auto_scanner._req_events[1]["outcome"] == "retry"
    assert auto_scanner.as400_health()["state"] == "err"
    assert auto_scanner.as400_health()["parked"] == "customer_display"

    # Caso 5: petición, Sign On durante el retecleo de la orden solicitada.
    auto_scanner._reset_not_found_for_tests()
    session_keeper.back()
    drv5 = FakeCaptureDriver(
        [
            EMPTY_SEARCH,
            INVALID_ORDER_SCREEN,
            EMPTY_SEARCH,
            HEADER_882579,
            items_882579_end,
            SIGN_ON_SCREEN,
        ]
    )
    run_one_loop_iteration(drv5, req=make_req(105))
    assert drv5.typed_history == ["882580", "882579"]
    assert "f5" in drv5.keys
    assert [e["kind"] for e in auto_scanner._req_events] == ["started", "result"]
    assert auto_scanner._req_events[1]["outcome"] == "retry"
    assert auto_scanner.as400_health()["state"] == "err"
    assert auto_scanner.as400_health()["parked"] == "login"

    # Caso 6: barrido en enfriamiento de 20 min por Invalid.
    auto_scanner._reset_not_found_for_tests()
    session_keeper.back()
    auto_scanner._remember_not_found("882580")
    auto_scanner._record_invalid_restart("882580")
    drv6 = FakeCaptureDriver(
        [EMPTY_SEARCH, INVALID_ORDER_SCREEN, EMPTY_SEARCH, INVALID_ORDER_SCREEN]
    )
    run_one_loop_iteration(drv6)
    assert drv6.typed_history == ["882580", "882579"]
    assert drv6.reads == 5
    assert auto_scanner.as400_health()["state"] == "err"
    assert auto_scanner.as400_health()["parked"] == "order_inquiry"


def test_probe_landing_on_operator_screen_skips_restart(monkeypatch):
    """Un reinicio directo respeta la espera especial de OPERATOR_SCREENS (600 s)."""
    _seed_known("882579")
    monkeypatch.setattr(auto_scanner, "operator_idle_seconds", lambda: 120.0)
    monkeypatch.setattr(auto_scanner, "ignoring_operator", lambda: False)
    restarts = []

    def cap(n, drv):
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        raise AS400SessionClosed("on customer", screen=CUSTOMER_DISPLAY_SCREEN)

    r = _serve("882580", cap, restarts)
    assert r["request"] == "retry"
    assert r["action"] == "incomplete"
    assert restarts == []


def test_sweep_caps_invalid_restarts_to_one_per_number_per_20_min(monkeypatch):
    """Hallazgo 1 de Codex (conocida falla siempre): tope de 1 reinicio por número cada 20 min."""
    _seed_known("882579")
    clock = {"now": 5000.0}
    monkeypatch.setattr(auto_scanner.time, "monotonic", lambda: clock["now"])
    restarts = []

    def cap(n, drv):
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        raise AS400SessionClosed("void or broken known", screen=EMPTY_SEARCH)

    def fake_restart(drv, dead_screen=None):
        restarts.append(dead_screen)

    assert _step(cap, restarts) == {"action": "not_found", "number": "882580"}
    assert _step(cap, restarts) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert len(restarts) == 1

    # Siguientes vueltas dentro de 20 min: no vuelve a reiniciar aunque el reinicio tuvo éxito.
    clock["now"] += 600.0
    assert _step(cap, restarts) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert _step(cap, restarts) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert len(restarts) == 1

    # Pasados los 20 min, se permite un nuevo reinicio.
    clock["now"] += 601.0
    assert _step(cap, restarts) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert len(restarts) == 2


def test_failed_invalid_restart_still_enforces_20_min_cooldown(monkeypatch):
    """Hallazgo 4 (2da revisión de Codex): un reinicio fallido también cuenta
    en el límite de 1 por número cada 20 min, aunque ya venza el backoff de 4 min."""
    _seed_known("882579")
    mono = {"now": 5000.0}
    wall = {"now": 100000.0}
    monkeypatch.setattr(auto_scanner.time, "monotonic", lambda: mono["now"])
    monkeypatch.setattr(as400_capture.time, "time", lambda: wall["now"])
    attempts = []

    def cap(n, drv):
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        raise AS400SessionClosed("still frozen", screen=INVALID_ORDER_SCREEN)

    def failing_restart(drv, dead_screen=None):
        attempts.append(dead_screen)
        raise RuntimeError("Cmd+N failed")

    # 1er not_found: no prueba ni intenta reiniciar.
    assert auto_scanner.run_scan_step(
        RestartableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=failing_restart,
    ) == {"action": "not_found", "number": "882580"}
    assert len(attempts) == 0

    # 2do not_found: intenta reiniciar y falla (1 intento registrado).
    assert auto_scanner.run_scan_step(
        RestartableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=failing_restart,
    ) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert len(attempts) == 1
    assert as400_capture.is_restart_backing_off() is True

    # +241 s: vence el backoff exponencial de 4 min, pero sigue vigente el tope de 20 min.
    mono["now"] += 241.0
    wall["now"] += 241.0
    assert as400_capture.is_restart_backing_off() is False
    assert auto_scanner.run_scan_step(
        RestartableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=failing_restart,
    ) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert len(attempts) == 1

    r_req = auto_scanner.serve_request(
        {"id": 11, "order_number": "882580", "attempts": 0},
        RestartableDriver(),
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=failing_restart,
    )
    assert r_req["request"] == "retry"
    assert r_req["action"] == "incomplete"
    assert r_req["as400_ok"] is False
    assert len(attempts) == 1

    # Pasados los 20 min desde t=5000, se permite el segundo intento.
    mono["now"] = 6201.0
    wall["now"] += 960.0
    assert auto_scanner.run_scan_step(
        RestartableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=failing_restart,
    ) == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": "order_inquiry",
    }
    assert len(attempts) == 2


def test_after_invalid_failure_treats_screen_read_error_as_blocked():
    """Si releer la pantalla actual falla tras un Invalid, se bloquea el reinicio."""
    _seed_known("882579")
    restarts = []

    class UnreadableDriver:
        def new_window(self):
            pass

        def copy_screen(self):
            raise RuntimeError("modal dialog blocked copy")

    def cap(n, drv):
        if n == "882580":
            raise OrderNotFound("Invalid Order Number", screen=INVALID_ORDER_SCREEN)
        raise AS400SessionClosed("still frozen", screen=INVALID_ORDER_SCREEN)

    r_req = auto_scanner.serve_request(
        {"id": 15, "order_number": "882580", "attempts": 0},
        UnreadableDriver(),
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )
    assert r_req["request"] == "retry"
    assert r_req["action"] == "incomplete"
    assert restarts == []

    auto_scanner._remember_not_found("882580")
    r_sweep = auto_scanner.run_scan_step(
        UnreadableDriver(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )
    assert r_sweep == {
        "action": "incomplete",
        "number": "882580",
        "as400_ok": False,
        "as400_parked": None,
    }
    assert restarts == []


def test_invalid_probe_failure_marks_as400_unhealthy_without_recovering(monkeypatch):
    """Hallazgo 5 (3ra revisión de Codex): incomplete tras fallo de prueba reporta
    as400_health() = err con la pantalla real, sin marcar ok."""
    _seed_known("882579")
    monkeypatch.setenv("AS400_SESSION_KEEPER", "1")
    monkeypatch.setenv("AS400_RETAKE_WAIT_SEC", "180")
    monkeypatch.setattr(auto_scanner, "SCAN_INITIAL_DELAY_SEC", 0.0)
    monkeypatch.setattr(auto_scanner, "as400_capture_mark_automated", lambda: None)
    monkeypatch.setattr(auto_scanner, "operator_idle_seconds", lambda: 120.0)
    monkeypatch.setattr(auto_scanner, "_paced", lambda action, wait, gap_spent=0.0: wait)
    waits = []

    def stop_on_second_wait(seconds, *, wake_on_request=True):
        waits.append((seconds, wake_on_request))
        if len(waits) >= 2:
            auto_scanner._stop.set()

    monkeypatch.setattr(auto_scanner, "_interruptible_wait", stop_on_second_wait)
    monkeypatch.setattr(
        auto_scanner,
        "_recover_unavailable",
        lambda d: (_ for _ in ()).throw(AssertionError("unexpected _recover_unavailable")),
    )
    drv = FakeCaptureDriver([EMPTY_SEARCH, INVALID_ORDER_SCREEN, SIGN_ON_SCREEN])
    monkeypatch.setattr(auto_scanner, "MochaDriver", lambda: drv)
    auto_scanner._remember_not_found("882580")

    auto_scanner._stop.clear()
    auto_scanner._loop()
    auto_scanner._stop.clear()

    assert len(waits) == 2
    assert waits[1] == (auto_scanner.INCOMPLETE_RETRY_SEC, False)
    health = auto_scanner.as400_health()
    assert health["state"] == "err"
    assert health["parked"] == "login"


def test_serve_request_empty_search_matches_main_without_direct_restart(monkeypatch):
    """Hallazgo 2 (4ta revisión de Codex): búsqueda vacía en serve_request no
    reinicia directo; queda exactamente como origin/main."""
    _seed_known("882579")
    monkeypatch.setenv("AS400_PAGE_WAIT", "0")
    monkeypatch.setenv("AS400_POLL_INTERVAL", "0")
    monkeypatch.setenv("AS400_REFRESH_TIMEOUT", "0")
    monkeypatch.setattr(auto_scanner, "operator_idle_seconds", lambda: 120.0)
    monkeypatch.setattr(auto_scanner, "ignoring_operator", lambda: False)
    restarts = []
    drv = FakeCaptureDriver(
        [EMPTY_SEARCH, EMPTY_SEARCH, EMPTY_SEARCH, HEADER_882579, CUSTOMER_DISPLAY_SCREEN]
    )

    r = auto_scanner.serve_request(
        {"id": 201, "order_number": "882580", "attempts": 0},
        drv,
        capture_fn=lambda n, d: capture_order(n, d, page_wait=0),
        preview_fn=_preview,
        restart_fn=lambda d, dead_screen=None: restarts.append(dead_screen),
    )

    assert r == {"action": "unavailable", "number": "882580", "request": "retry"}
    assert restarts == []
    assert "f5" in drv.keys


def test_loop_post_invalid_restart_sign_on_does_not_call_bootstrap_or_run_login(monkeypatch):
    """Hallazgo 3 (4ta revisión de Codex): si el reintento tras un reinicio nacido
    de un Invalid falla con Sign On (antes de entrar, al teclear o tras F5), pasa
    por _after_invalid_failure(..., allow_restart=False) sin llamar a
    _recover_unavailable/bootstrap_session/run_login y reporta err/login."""
    _seed_known("882579")
    monkeypatch.setenv("AS400_SESSION_KEEPER", "1")
    monkeypatch.setenv("AS400_RETAKE_WAIT_SEC", "180")
    monkeypatch.setenv("AS400_PAGE_WAIT", "0")
    monkeypatch.setenv("AS400_POLL_INTERVAL", "0")
    monkeypatch.setenv("AS400_REFRESH_TIMEOUT", "0")
    monkeypatch.setattr(auto_scanner, "SCAN_INITIAL_DELAY_SEC", 0.0)
    monkeypatch.setattr(auto_scanner, "as400_capture_mark_automated", lambda: None)
    monkeypatch.setattr(auto_scanner, "operator_idle_seconds", lambda: 120.0)
    monkeypatch.setattr(auto_scanner, "ignoring_operator", lambda: False)
    monkeypatch.setattr(auto_scanner, "_paced", lambda action, wait, gap_spent=0.0: wait)

    forbidden = []

    def forbid(name):
        def _fn(*a, **kw):
            forbidden.append(name)
            raise AssertionError(f"unexpected call to {name}")

        return _fn

    monkeypatch.setattr(auto_scanner, "_recover_unavailable", forbid("_recover_unavailable"))
    monkeypatch.setattr(as400_capture, "bootstrap_session", forbid("bootstrap_session"))
    monkeypatch.setattr(as400_capture, "run_login", forbid("run_login"))

    scenarios = [
        # 1) Pre-check del reintento ve Sign On (AS400ManualLoginRequired).
        (
            "precheck_sign_on",
            [
                EMPTY_SEARCH,
                INVALID_ORDER_SCREEN,
                EMPTY_SEARCH,
                INVALID_ORDER_SCREEN,
                INVALID_ORDER_SCREEN,  # relectura en _after_invalid_failure
                SIGN_ON_SCREEN,
            ],
            False,
        ),
        # 2) Tras teclear #882580 en el reintento aparece Sign On (AS400SessionClosed).
        (
            "after_type_sign_on",
            [
                EMPTY_SEARCH,
                INVALID_ORDER_SCREEN,
                EMPTY_SEARCH,
                INVALID_ORDER_SCREEN,
                INVALID_ORDER_SCREEN,  # relectura en _after_invalid_failure
                EMPTY_SEARCH,
                SIGN_ON_SCREEN,
            ],
            False,
        ),
        # 3) Tras F5 en el reintento aparece Sign On (CaptureError sin .screen).
        (
            "after_f5_sign_on",
            [
                EMPTY_SEARCH,
                INVALID_ORDER_SCREEN,
                EMPTY_SEARCH,
                INVALID_ORDER_SCREEN,
                INVALID_ORDER_SCREEN,  # relectura en _after_invalid_failure
                EMPTY_SEARCH,
                HEADER_882580,
                SIGN_ON_SCREEN,
            ],
            True,
        ),
    ]

    for name, screens, expects_f5 in scenarios:
        auto_scanner._reset_not_found_for_tests()
        auto_scanner._as400_health.update({"at": 0.0, "ok": None, "parked": None})
        auto_scanner._remember_not_found("882580")
        session_keeper.back()
        restarts = []

        monkeypatch.setattr(
            as400_capture,
            "restart_as400_session",
            lambda d, dead_screen=None, _r=restarts: _r.append(dead_screen),
        )
        drv = FakeCaptureDriver(screens)
        monkeypatch.setattr(auto_scanner, "MochaDriver", lambda _d=drv: _d)
        waits = []

        def stop_on_second_wait(seconds, *, wake_on_request=True, _w=waits):
            _w.append((seconds, wake_on_request))
            if len(_w) >= 2:
                auto_scanner._stop.set()

        monkeypatch.setattr(auto_scanner, "_interruptible_wait", stop_on_second_wait)
        auto_scanner._stop.clear()
        auto_scanner._loop()
        auto_scanner._stop.clear()

        assert len(waits) == 2, name
        assert waits[1] == (auto_scanner.INCOMPLETE_RETRY_SEC, False), name
        assert len(restarts) == 1, name
        assert forbidden == [], name
        assert ("f5" in drv.keys) is expects_f5, name
        assert auto_scanner.as400_health()["state"] == "err", name
        assert auto_scanner.as400_health()["parked"] == "login", name
