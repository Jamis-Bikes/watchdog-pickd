"""Tests for AS400 auto-restart policies, backoff series, and operator guards.

Rafael, 11 oct 2026.
"""

import time

import pytest

import as400_capture
import auto_scanner
import operator_sentinel
import scanned_store
from as400_capture import (
    AS400Disconnected,
    AS400ManualLoginRequired,
    AS400SessionClosed,
    OrderNotFound,
    auto_restart_enabled,
    hard_restart,
    is_restart_backing_off,
    keep_restart_screen,
    operator_allows_restart,
    record_restart_failure,
    record_restart_success,
    restart_backoff_sec,
    restart_cooldown_remaining,
)


@pytest.fixture(autouse=True)
def _reset_state(tmp_path, monkeypatch):
    monkeypatch.setenv("SCANNED_STORE_PATH", str(tmp_path / "scanned.json"))
    monkeypatch.setenv("SCAN_CURSOR_PATH", str(tmp_path / "scan_cursor"))
    as400_capture._reset_restart_backoff_for_tests()
    operator_sentinel._reset_for_tests()
    monkeypatch.setattr(auto_scanner, "_last_operator_input", None)
    monkeypatch.setattr(as400_capture, "_system_idle_seconds", lambda: 120.0)
    monkeypatch.setattr(as400_capture, "_last_hard_restart", 0.0)
    monkeypatch.delenv("AS400_AUTO_RESTART", raising=False)
    monkeypatch.delenv("AS400_RESTART_IDLE_SEC", raising=False)
    monkeypatch.delenv("AS400_HARD_RESTART_IDLE_SEC", raising=False)
    yield
    operator_sentinel._reset_for_tests()
    as400_capture._reset_restart_backoff_for_tests()


def _preview(text):
    parts = text.split()
    num = parts[1] if len(parts) > 1 else "880112"
    return {
        "order_number": num,
        "customer": "C",
        "item_count": 1,
        "total_units": 1,
        "subtotal": None,
        "parsed_total": 0.0,
        "total_mismatch": False,
    }


class FakeDriverWithRestart:
    def new_window(self):
        pass


# ── Backoff Series ────────────────────────────────────────────────────────────


def test_restart_backoff_series():
    # 0 fallos → sin espera
    assert restart_backoff_sec(0) == 0.0
    assert restart_backoff_sec(-1) == 0.0

    # 1 → 4 min (240s)
    assert restart_backoff_sec(1) == 4 * 60.0
    # 2 → 8 min (480s)
    assert restart_backoff_sec(2) == 8 * 60.0
    # 3 → 16 min (960s)
    assert restart_backoff_sec(3) == 16 * 60.0
    # 4 → 32 min (1920s)
    assert restart_backoff_sec(4) == 32 * 60.0
    # 5 → 64 min (3840s, tope)
    assert restart_backoff_sec(5) == 64 * 60.0
    # 9 → 64 min (3840s, sigue en tope)
    assert restart_backoff_sec(9) == 64 * 60.0


def test_restart_backoff_success_resets_to_4_min():
    # Record failures advancing to 16 min (3 failures)
    record_restart_failure(now=1000.0)  # 1 -> 4m
    record_restart_failure(now=1000.0)  # 2 -> 8m
    delay3 = record_restart_failure(now=1000.0)  # 3 -> 16m
    assert delay3 == 16 * 60.0

    # Un reinicio que sale bien vuelve la cuenta a 4
    record_restart_success()
    assert is_restart_backing_off(now=1000.0) is False

    # The next failure starts fresh at 4 minutes (240s)
    delay_after_success = record_restart_failure(now=1000.0)
    assert delay_after_success == 4 * 60.0


def test_step_skips_restart_during_backoff():
    # Put the system in backoff (1st failure = 240s backoff)
    now = time.time()
    record_restart_failure(now=now)
    assert is_restart_backing_off(now=now) is True
    assert restart_cooldown_remaining(now=now) > 0.0

    restarted = []

    def fake_restart(drv, dead_screen=None):
        restarted.append(True)

    def cap(n, drv):
        raise AS400SessionClosed("Session closed")

    r = auto_scanner.run_scan_step(
        FakeDriverWithRestart(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    # During backoff, no Cmd+N is attempted; step yields unavailable
    assert r == {"action": "unavailable", "number": "880112"}
    assert len(restarted) == 0


# ── Inactivity & Operator Sentinel Guard (60s) ────────────────────────────────


def test_inactivity_guard_thresholds():
    # 59 s → no reinicia
    assert operator_allows_restart(idle_fn=lambda: 59.0) is False

    # 60 s → sí reinicia
    assert operator_allows_restart(idle_fn=lambda: 60.0) is True

    # 120 s → sí reinicia
    assert operator_allows_restart(idle_fn=lambda: 120.0) is True


def test_inactivity_guard_sentinel_blocks():
    # Even if idle is large (1000s), if operator sentinel is active (hands off), no restart
    operator_sentinel.on_signal("MOUSE")
    try:
        assert operator_sentinel.hands_off() is True
        assert operator_allows_restart(idle_fn=lambda: 1000.0) is False
    finally:
        operator_sentinel._reset_for_tests()


def test_step_respects_inactivity_guard(monkeypatch):
    restarted = []

    def fake_restart(drv, dead_screen=None):
        restarted.append(True)

    def cap(n, drv):
        raise AS400SessionClosed("Session closed")

    # When someone was active 59s ago:
    monkeypatch.setattr(as400_capture, "_system_idle_seconds", lambda: 59.0)
    r = auto_scanner.run_scan_step(
        FakeDriverWithRestart(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r == {"action": "unavailable", "number": "880112"}
    assert len(restarted) == 0

    # When untouched for 60s:
    monkeypatch.setattr(as400_capture, "_system_idle_seconds", lambda: 60.0)
    # capture succeeds on second try
    calls = []

    def cap_recover(n, drv):
        calls.append(n)
        if len(calls) == 1:
            raise AS400SessionClosed("Session closed")
        return f"ORDER {n} END OF ORDER"

    r2 = auto_scanner.run_scan_step(
        FakeDriverWithRestart(),
        start=880112,
        capture_fn=cap_recover,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r2 == {"action": "captured", "number": "880112"}
    assert len(restarted) == 1


# ── Flag AS400_AUTO_RESTART=0 ────────────────────────────────────────────────


def test_auto_restart_disabled_flag(monkeypatch):
    monkeypatch.setenv("AS400_AUTO_RESTART", "0")
    assert auto_restart_enabled() is False

    restarted = []

    def fake_restart(drv, dead_screen=None):
        restarted.append(True)

    def cap(n, drv):
        raise AS400SessionClosed("Session closed")

    r = auto_scanner.run_scan_step(
        FakeDriverWithRestart(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r == {"action": "unavailable", "number": "880112"}
    assert len(restarted) == 0


def test_auto_restart_enabled_by_default(monkeypatch):
    monkeypatch.delenv("AS400_AUTO_RESTART", raising=False)
    assert auto_restart_enabled() is True


# ── Hard restart uses same 60s rule ──────────────────────────────────────────


def test_hard_restart_uses_unified_60s_rule(monkeypatch):
    monkeypatch.setenv("AS400_HARD_RESTART", "1")
    monkeypatch.setenv("AS400_NEW_WINDOW_WAIT", "0")
    monkeypatch.setenv("AS400_CLOSE_WINDOW_WAIT", "0")

    class FakeEmulator:
        def __init__(self):
            self.events = []

        def new_window(self):
            self.events.append("cmd+n")

        def previous_window(self):
            self.events.append("ctrl+shift+tab")

        def copy_screen(self):
            return "ADDITIONAL MESSAGE INFORMATION\n BAS-1234 No matching key\n Option:"

        def close_window(self):
            self.events.append("cmd+w+enter")

    d = FakeEmulator()
    # 59s → no reinicia
    assert hard_restart(d, idle_fn=lambda: 59.0) is False
    assert d.events == []

    # 60s → sí reinicia
    assert hard_restart(d, idle_fn=lambda: 60.0) is True
    assert "cmd+n" in d.events

    # Sentinel activo → no reinicia
    monkeypatch.setattr(as400_capture, "_last_hard_restart", 0.0)
    operator_sentinel.on_signal("MOUSE")
    try:
        assert hard_restart(d, idle_fn=lambda: 100.0) is False
    finally:
        operator_sentinel._reset_for_tests()


# ── Registration of session_restart (local log only) ──────────────────────────


def test_keep_restart_screen_logs_locally_without_touching_supabase(caplog):
    import logging

    class SpyClient:
        def table(self, name):
            raise AssertionError(f"unexpected Supabase call to {name}")

    with caplog.at_level(logging.INFO, logger="pickd-as400"):
        ok = keep_restart_screen(
            label="880112",
            after="ok",
            raw="DEAD SCREEN TEXT",
            client=SpyClient(),
        )
    assert ok is False
    assert "session_restart" in caplog.text
    assert "880112" in caplog.text
    assert "ok" in caplog.text
    assert "DEAD SCREEN TEXT" in caplog.text


def test_keep_restart_screen_swallows_db_errors():
    calls = []

    class FailingClient:
        def table(self, name):
            calls.append(name)
            raise RuntimeError("Database connection timed out")

    # Never touches Supabase or raises
    ok = keep_restart_screen(
        label="880112",
        after="fail: error",
        raw="SCREEN",
        client=FailingClient(),
    )
    assert ok is False
    assert calls == []


def test_step_continues_if_screen_registration_fails(monkeypatch):
    # Mock keep_restart_screen to fail (e.g. database error)
    monkeypatch.setattr(as400_capture, "keep_restart_screen", lambda *a, **kw: False)

    restarted = []

    def fake_restart(drv, dead_screen=None):
        restarted.append(True)

    calls = []

    def cap(n, drv):
        calls.append(n)
        if len(calls) == 1:
            raise AS400SessionClosed("Session died")
        return f"ORDER {n} END OF ORDER"

    r = auto_scanner.run_scan_step(
        FakeDriverWithRestart(),
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r == {"action": "captured", "number": "880112"}
    assert len(restarted) == 1
    assert scanned_store.get("880112") is not None


# ── Defectos 1 y 2: Recuperación en bucle (_recover_unavailable) ───────────────


def test_unavailable_recovery_prefers_bootstrap_before_restart():
    """Defecto 1: en 'unavailable', intenta primero bootstrap_session.
    Si tiene éxito, NO debe abrir ventana nueva con restart_as400_session (Cmd+N)."""

    class FakeDriverWithNewWindow:
        def new_window(self):
            pass

    bootstrap_called = []
    restart_called = []

    def fake_bootstrap(drv):
        bootstrap_called.append(drv)

    def fake_restart(drv, dead_screen=None):
        restart_called.append(drv)

    drv = FakeDriverWithNewWindow()
    auto_scanner._recover_unavailable(
        drv,
        bootstrap_fn=fake_bootstrap,
        restart_fn=fake_restart,
    )
    assert len(bootstrap_called) == 1
    assert len(restart_called) == 0


def test_unavailable_recovery_restarts_on_disconnect():
    """Defecto 1: sólo si bootstrap_session falla con AS400Disconnected o AS400SessionClosed,
    se intenta restart_as400_session."""

    class FakeDriverWithNewWindow:
        def new_window(self):
            pass

    restart_called = []

    def failing_bootstrap(drv):
        raise AS400Disconnected("dropped connection")

    def fake_restart(drv, dead_screen=None):
        restart_called.append(drv)

    drv = FakeDriverWithNewWindow()
    auto_scanner._recover_unavailable(
        drv,
        bootstrap_fn=failing_bootstrap,
        restart_fn=fake_restart,
    )
    assert len(restart_called) == 1


def test_unavailable_recovery_manual_login_does_not_restart():
    """Defecto 1: cualquier otra excepción de bootstrap_session (p. ej. AS400ManualLoginRequired)
    sigue el camino de main, sin Cmd+N."""

    class FakeDriverWithNewWindow:
        def new_window(self):
            pass

    restart_called = []

    def manual_login_bootstrap(drv):
        raise AS400ManualLoginRequired("manual login needed")

    def fake_restart(drv, dead_screen=None):
        restart_called.append(drv)

    drv = FakeDriverWithNewWindow()
    with pytest.raises(AS400ManualLoginRequired):
        auto_scanner._recover_unavailable(
            drv,
            bootstrap_fn=manual_login_bootstrap,
            restart_fn=fake_restart,
        )
    assert len(restart_called) == 0


def test_restart_failure_not_recorded_if_restart_was_not_attempted():
    """Defecto 2: si bootstrap_session falla pero NO se intentó reinicio (p. ej. operador activo),
    NO debe registrarse fallo de reinicio ni activar backoff."""

    class FakeDriverWithNewWindow:
        def new_window(self):
            pass

    def failing_bootstrap(drv):
        raise AS400Disconnected("dropped connection")

    def fake_restart(drv, dead_screen=None):
        raise RuntimeError("should not be called")

    drv = FakeDriverWithNewWindow()
    with pytest.raises(AS400Disconnected):
        auto_scanner._recover_unavailable(
            drv,
            bootstrap_fn=failing_bootstrap,
            restart_fn=fake_restart,
            operator_allows_restart_fn=lambda: False,
        )

    # El fallo de bootstrap con operador activo NO debe registrar fallo de reinicio
    assert is_restart_backing_off() is False


def test_restart_failure_recorded_when_restart_actually_fails():
    """Defecto 2: record_restart_failure sólo cuando restart_as400_session se llamó y falló."""

    class FakeDriverWithNewWindow:
        def new_window(self):
            pass

    def failing_bootstrap(drv):
        raise AS400Disconnected("dropped connection")

    def failing_restart(drv, dead_screen=None):
        raise RuntimeError("Cmd+N failed")

    drv = FakeDriverWithNewWindow()
    with pytest.raises(RuntimeError):
        auto_scanner._recover_unavailable(
            drv,
            bootstrap_fn=failing_bootstrap,
            restart_fn=failing_restart,
            operator_allows_restart_fn=lambda: True,
        )

    # Aquí sí se llamó a restart y falló -> backoff activo
    assert is_restart_backing_off() is True


# ── Defecto 3: Parseo no entendible da not_found sin Cmd+N ────────────────────


def test_step_unparseable_capture_yields_not_found_without_restart():
    """Defecto 3: captura sin excepción pero con parse sin orden o sin líneas da not_found sin Cmd+N."""

    class FakeDriverWithRestart:
        def new_window(self):
            pass

    restarted = []

    def fake_restart(drv, dead_screen=None):
        restarted.append(True)

    def cap(n, drv):
        return "GARBLED TEXT WITHOUT ORDER"

    def stub_preview(text):
        return {
            "order_number": None,
            "item_count": 0,
            "is_last_page": False,
            "total_mismatch": False,
        }

    drv = FakeDriverWithRestart()
    r = auto_scanner.run_scan_step(
        drv,
        start=880112,
        capture_fn=cap,
        preview_fn=stub_preview,
        restart_fn=fake_restart,
    )
    assert r == {"action": "not_found", "number": "880112"}
    assert len(restarted) == 0


# ── Defecto 4: Separación de reinicio y reintento / Exclusión de login manual ─


def test_step_restart_success_separated_from_retry_failure():
    """Defecto 4: si el reinicio sale bien pero el reintento de captura da OrderNotFound,
    el resultado es not_found, el reinicio cuenta como éxito y NO se registra fallo de reinicio."""

    class FakeDriverWithRestart:
        def new_window(self):
            pass

    restarted = []

    def fake_restart(drv, dead_screen=None):
        restarted.append(True)

    calls = []

    def cap(n, drv):
        calls.append(n)
        if len(calls) == 1:
            raise AS400SessionClosed("Session closed")
        raise OrderNotFound("Order does not exist")

    drv = FakeDriverWithRestart()
    r = auto_scanner.run_scan_step(
        drv,
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r == {"action": "not_found", "number": "880112"}
    assert len(restarted) == 1
    # El reinicio fue un éxito, no debe haber backoff activo
    assert is_restart_backing_off() is False


def test_step_manual_login_does_not_trigger_restart():
    """Defecto 4: AS400ManualLoginRequired no debe disparar Cmd+N en run_scan_step."""

    class FakeDriverWithRestart:
        def new_window(self):
            pass

    restarted = []

    def fake_restart(drv, dead_screen=None):
        restarted.append(True)

    def cap(n, drv):
        raise AS400ManualLoginRequired("A person must log in")

    drv = FakeDriverWithRestart()
    r = auto_scanner.run_scan_step(
        drv,
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=fake_restart,
    )
    assert r == {"action": "unavailable", "number": "880112"}
    assert len(restarted) == 0


# ── TypeError interno en restart_fn no se reintenta ──────────────────────────


def test_step_restart_type_error_called_only_once(monkeypatch):
    """Un restart_fn que lanza TypeError internamente se llama una sola vez
    (sin reintentar sin dead_screen) y el paso queda unavailable con el fallo registrado."""

    class FakeDriverWithRestart:
        def new_window(self):
            pass

    recorded_screens = []
    monkeypatch.setattr(
        auto_scanner,
        "keep_restart_screen",
        lambda label, after, raw=None: recorded_screens.append((label, after, raw)),
    )

    calls = []

    def broken_restart(drv, dead_screen=None):
        calls.append(True)
        raise TypeError("internal bug inside restart_as400_session")

    def cap(n, drv):
        err = AS400SessionClosed("Session died")
        err.screen = "DEAD SCREEN BUFFER"
        raise err

    drv = FakeDriverWithRestart()
    r = auto_scanner.run_scan_step(
        drv,
        start=880112,
        capture_fn=cap,
        preview_fn=_preview,
        restart_fn=broken_restart,
    )
    assert r == {"action": "unavailable", "number": "880112"}
    assert len(calls) == 1
    assert is_restart_backing_off() is True
    assert len(recorded_screens) == 1
    assert recorded_screens[0][0] == "880112"
    assert "fail: internal bug inside restart_as400_session" in recorded_screens[0][1]
    assert recorded_screens[0][2] == "DEAD SCREEN BUFFER"


def test_unavailable_recovery_restart_type_error_called_only_once(monkeypatch):
    """En _recover_unavailable, un restart_fn que lanza TypeError se llama una sola vez
    y propaga el error registrando el fallo."""

    class FakeDriverWithRestart:
        def new_window(self):
            pass

    recorded_screens = []
    monkeypatch.setattr(
        auto_scanner,
        "keep_restart_screen",
        lambda label, after, raw=None: recorded_screens.append((label, after, raw)),
    )

    calls = []

    def failing_bootstrap(drv):
        err = AS400Disconnected("disconnected")
        err.screen = "BOOTSTRAP DEAD SCREEN"
        raise err

    def broken_restart(drv, dead_screen=None):
        calls.append(True)
        raise TypeError("internal bug inside restart_as400_session")

    drv = FakeDriverWithRestart()
    with pytest.raises(TypeError, match="internal bug inside restart_as400_session"):
        auto_scanner._recover_unavailable(
            drv,
            bootstrap_fn=failing_bootstrap,
            restart_fn=broken_restart,
            operator_allows_restart_fn=lambda: True,
        )
    assert len(calls) == 1
    assert is_restart_backing_off() is True
    assert len(recorded_screens) == 1
    assert recorded_screens[0][0] == "loop"
    assert "fail: internal bug inside restart_as400_session" in recorded_screens[0][1]
    assert recorded_screens[0][2] == "BOOTSTRAP DEAD SCREEN"
