"""
auto_scanner.py — Continuously capture new AS400 orders into the local scanned cache.

Design (confirmed with the operator, 2026-06-10):
  - Runs inside the watcher process (app.py), the single owner of Mocha, on a
    background thread. ONE order per step (not a catch-up burst): each captured order
    is stored immediately and the door publishes it to PickD.
  - Pace per step result:
      * captured      → wait FOUND_NEXT_DELAY_SEC (5s), then try the next number.
      * not_found     → the number isn't an order yet. Instead of sleeping twenty
                        minutes, spend that time on the AS400 catalogue and ask
                        again (Rafael, 2026-09-08: "en ningún momento quiero al
                        watchdog lazy"). Only when there is nothing to work on —
                        empty queue, feature off — does it fall back to
                        NOT_FOUND_WAIT_SEC, because otherwise it would ask the
                        AS400 for the same missing order every few seconds.
      * incomplete    → capture stalled (no END OF ORDER, e.g. the operator grabbed
                        the keyboard) → wait INCOMPLETE_RETRY_SEC (5m) and retry the
                        SAME number (the cursor only advances on success).
      * unavailable   → AS400 not connected / not logged in → (re)bootstrap, retry.
  - Pause entirely while the operator is using the computer: if the system has had
    mouse/keyboard input recently (idle < IDLE_THRESHOLD_SEC) we don't scan, so we
    never fight the human for the keyboard. Anything else holding capture_lock
    also pauses us.
  - Cache only: captures go to scanned_store; the door (door.py) sends them.

Only the threaded runner touches macOS/Mocha; `run_scan_step` is pure (injectable
capture/preview fns) and unit-tested with a fake driver.
"""

# PEP 563: defer annotations so "X | None" hints work on Python 3.9 (Bay 2 Mac).
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

import scanned_store
import session_keeper
from as400_capture import (
    STATE_CUSTOMER_DISPLAY,
    STATE_CUSTOMER_INQUIRY,
    STATE_STOCK_INQUIRY,
    AS400Disconnected,
    AS400ManualLoginRequired,
    AS400SessionClosed,
    CaptureError,
    MochaDriver,
    OrderNotFound,
    OrderVoidSkip,
    auto_restart_enabled,
    bootstrap_session,
    capture_order,
    classify_screen,
    is_empty_order_search_screen,
    is_restart_backing_off,
    keep_restart_screen,
    operator_allows_restart,
    record_restart_failure,
    record_restart_success,
    restart_as400_session,
    restart_cooldown_remaining,
    seconds_since_self_input,
)

log = logging.getLogger("pickd-auto-scanner")

# Wait after startup before the first capture, so the rest of the process is up first.
SCAN_INITIAL_DELAY_SEC = float(os.getenv("SCAN_INITIAL_DELAY_SEC", "20"))
# Between two consecutive found orders.
FOUND_NEXT_DELAY_SEC = float(os.getenv("SCAN_FOUND_DELAY_SEC", "5"))
# After the next number doesn't exist yet (not registered in AS400).
NOT_FOUND_WAIT_SEC = float(os.getenv("SCAN_NOT_FOUND_WAIT_SEC", "1200"))  # 20 min
# After a partial/stalled capture — retry the same number.
INCOMPLETE_RETRY_SEC = float(os.getenv("SCAN_INCOMPLETE_RETRY_SEC", "300"))  # 5 min
# After AS400 is unavailable (disconnected / needs login).
UNAVAILABLE_WAIT_SEC = float(os.getenv("SCAN_UNAVAILABLE_WAIT_SEC", "300"))  # 5 min
# Operator is "using the computer" if there was input within this many seconds.
IDLE_THRESHOLD_SEC = float(os.getenv("SCAN_IDLE_THRESHOLD_SEC", "60"))

# ── El día que no hay nadie (Rafael, 12 sep 2026) ────────────────────────────
#
# «No hay nadie hoy, quita ese tipo de paradas con un contador para que se
# vuelva a activar en 24 horas».
#
# Mientras dura, el catálogo NO se aparta por creer que alguien está en el
# teclado. Todo lo demás sigue mandando: el botón de «get orders now» —que es
# una persona pidiendo algo, no una suposición sobre ella—, un deploy
# pendiente, y la negativa a teclear en una pantalla desconocida.
#
# Con FECHA y no con interruptor, por el mismo motivo que el modo catálogo: un
# permiso excepcional que depende de que alguien lo apague sigue puesto el
# martes, y este en concreto le quita el teclado a quien llegue el lunes.
IGNORE_OPERATOR_UNTIL_DEFAULT = "2026-09-14T03:00:00Z"  # 24 h desde que se pidió


def ignoring_operator() -> bool:
    raw = os.getenv("SCAN_IGNORE_OPERATOR_UNTIL", IGNORE_OPERATOR_UNTIL_DEFAULT).strip()
    try:
        until = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        # Una fecha ilegible no puede significar «ignora al operario para
        # siempre». El valor que no se entiende cae del lado seguro.
        log.warning("SCAN_IGNORE_OPERATOR_UNTIL no es una fecha (%r) — modo normal", raw)
        return False
    return datetime.now(timezone.utc) < until


# Una orden que el AS400 no abre se aparta y se repasa cada tanto (ver
# scanned_store.park): cada cuánto, y cuánto tiempo antes de soltarla.
PARKED_REVISIT_SEC = float(os.getenv("SCAN_PARKED_REVISIT_SEC", "900"))  # 15 min
PARKED_MAX_AGE_SEC = float(os.getenv("SCAN_PARKED_MAX_AGE_SEC", str(3 * 86400)))

# How often to re-check while paused (operator active / manual capture running).
IDLE_POLL_SEC = float(os.getenv("SCAN_IDLE_POLL_SEC", "15"))
# Most already-cached numbers a single scan step will skip past (without driving
# AS400) before capturing anyway — guards a pathologically large run of cached
# orders from spinning one step forever.
MAX_SKIP_CACHED_PER_STEP = int(os.getenv("SCAN_MAX_SKIP_CACHED", "500"))
# How long the AS400 may be unreachable before the log stops being polite about
# it. Ten minutes is longer than any normal hiccup and far shorter than the 36
# that went unnoticed on 2026-09-08.
UNAVAILABLE_LOUD_SEC = float(os.getenv("SCAN_UNAVAILABLE_LOUD_SEC", "600"))
# A screen the operator went to on purpose is not a stuck terminal, and the
# difference matters: bootstrap_session unsticks with F6·F6·F7, which yanks
# somebody out of what they were reading, and then retries five seconds later.
# From the operator's seat that is the watcher stealing the terminal in a loop
# (Rafael, 11 sep 2026: "cuando tomo control al watcher no le importa"). These
# are screens a person navigates to; UNKNOWN, LOGIN and MESSAGE are not.
OPERATOR_SCREENS = (STATE_CUSTOMER_DISPLAY, STATE_CUSTOMER_INQUIRY, STATE_STOCK_INQUIRY)
# How long the terminal is left alone once it looks like somebody is using it,
# before assuming they walked away and forgot.
OPERATOR_HOLD_SEC = float(os.getenv("SCAN_OPERATOR_HOLD_SEC", "600"))
# The stock search is the exception (Rafael, 3 dic 2026: «ponle solo 30 segundos»): a blank search
# left open is not somebody reading, and with the full ten minutes the watcher stood down —
# screen, pause, screen, pause — for as long as it took, writing nothing. Thirty seconds without a
# key or a mouse move and it takes the terminal back.
STOCK_INQUIRY_HOLD_SEC = float(os.getenv("SCAN_STOCK_INQUIRY_HOLD_SEC", "30"))


def operator_hold_sec(parked) -> float:
    """How long the terminal is left alone on `parked` after the last person's input."""
    return STOCK_INQUIRY_HOLD_SEC if parked == STATE_STOCK_INQUIRY else OPERATOR_HOLD_SEC


# Catalogue work long enough to count as "the wait already happened". Below this
# there was nothing to do — an empty queue, the feature off, the operator on the
# keyboard — and asking the AS400 for the same missing order every few seconds
# would be worse than sleeping.
MIN_WORK_TO_SKIP_WAIT_SEC = float(os.getenv("SCAN_MIN_WORK_TO_SKIP_WAIT_SEC", "20"))
# El techo de la espera mientras el catálogo es el único trabajo. Las esperas de
# este bucle existen para las ÓRDENES: veinte minutos para no preguntarle al
# AS400 por el mismo número inexistente, cinco para no insistir sobre un
# terminal caído. En modo catálogo no hay órdenes que esperar y sí 1.400 SKUs en
# cola, así que esa misma pausa es el terminal parado. Medido el 13 sep entre
# las 04:00 y las 08:30: ráfagas de dos a tres minutos separadas por paradas de
# 25, o sea tres cuartos del reloj sin tocar el AS400 (Rafael: «otras
# estrategias de pisar el acelerador, porque no estamos siendo eficientes»).
#
# Caduca sola: va atada a `catalogue_first()`, que ya tiene fecha de final.
CATALOGUE_MAX_WAIT_SEC = float(os.getenv("SCAN_CATALOGUE_MAX_WAIT_SEC", "30"))

# Serializes all AS400/Mocha access between the auto-scanner and manual captures.
capture_lock = threading.Lock()

_stop = threading.Event()
_thread: threading.Thread | None = None

# Wakes the loop from any pacing wait AND bypasses the operator-activity gate for
# one pass. Bay 2's "get orders now" button set it until the UI was removed (10 dec
# 2026); session_keeper still sets it after relaunching the session. Consumed right
# before the scan step runs.
_kick = threading.Event()

# ── Peticiones de PickD (5 nov 2026, PR 2 de docs/prds/ask-as400-from-search.md) ─
#
# Rafael: «si no encuentra una orden, la manda a pedir al AS400 para traerla a
# PickD». La búsqueda del board deja una fila `queued` en as400_order_requests;
# la puerta (door.py) la lee cada tick y la deja aquí. El escáner la teclea
# ANTES que el barrido y le cuenta a la puerta cómo fue por `_req_events`: el
# escáner no toca la BD, igual que no publica desde `run_scan_step`.
#
# `_request` despierta las esperas (los 20 min de not_found, las ráfagas de
# catálogo) igual que `_kick`, pero NO salta la compuerta del operario: `_kick`
# lo pulsa alguien sentado en Bay 2; una petición viene de un teléfono.
_request = threading.Event()
_req_lock = threading.Lock()
_req_queue: list[dict] = []  # {id, order_number, attempts, started_at}, en orden
_req_current: dict | None = None  # la que se está tecleando
_req_events: list[dict] = []  # lo que la puerta tiene que escribir, en orden
# La puerta espera en este evento entre ticks: el resultado de una petición se
# escribe en menos de un segundo, sin esperar a los 10 s del sondeo.
request_events_ready = threading.Event()

# ── AS400 health beacon ──────────────────────────────────────────────────────
# The UI status dot used to turn green ONLY after a manual Connect/Check click —
# it stayed gray while the auto-scanner was happily capturing orders. Every AS400
# interaction (scanner step, manual capture, connect) now records whether the
# host responded; the UI polls this instead of requiring a manual check.
# A signal older than the max age (default 30 min — the scanner can legitimately
# sit 20 min between not-found retries) degrades to "unknown" (gray).
AS400_HEALTH_MAX_AGE_SEC = float(os.getenv("AS400_HEALTH_MAX_AGE_SEC", "1800"))
_as400_health = {"at": 0.0, "ok": None, "parked": None}


def note_as400(ok: bool, parked: str | None = None) -> None:
    """Record the outcome of the latest AS400 interaction (thread-safe enough:
    two atomic dict writes; readers tolerate either ordering).

    `parked` is the screen the terminal was left on when it went wrong, and it
    is the difference between "the AS400 is unreachable" and "we left it on a
    stock screen and cannot get off it" — two problems with different answers.
    """
    import time

    _as400_health["ok"] = ok
    _as400_health["at"] = time.time()
    if not ok:
        _as400_health["parked"] = parked
    else:
        _as400_health["parked"] = None


def as400_health() -> dict:
    """{"state": "ok"|"err"|"unknown", "age_sec": float|None} for the UI dot."""
    import time

    if _as400_health["ok"] is None:
        return {"state": "unknown", "age_sec": None, "parked": None}
    age = time.time() - _as400_health["at"]
    if age > AS400_HEALTH_MAX_AGE_SEC:
        return {"state": "unknown", "age_sec": age, "parked": _as400_health["parked"]}
    return {
        "state": "ok" if _as400_health["ok"] else "err",
        "age_sec": age,
        "parked": _as400_health["parked"],
    }


def system_idle_seconds() -> float:
    """Seconds since the last mouse/keyboard input (macOS HIDIdleTime).

    Uses `ioreg` (no special permissions). Returns a very large number if it can't
    be determined (non-macOS / parse failure) so scanning isn't blocked there.
    """
    try:
        out = subprocess.run(
            ["ioreg", "-c", "IOHIDSystem"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
        m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        if m:
            return int(m.group(1)) / 1_000_000_000  # nanoseconds → seconds
    except Exception as e:
        log.debug("could not read HIDIdleTime: %s", e)
    return 1e9


# ── staying awake for the catalogue ──────────────────────────────────────────
#
# The queue only runs while the Mac is awake, and there is nobody there at the
# weekend to keep it so (Rafael, 11 sep 2026: "ya no estoy allá, tenemos que
# hacer que se active solo").
#
# `caffeinate -s` asserts sleep prevention **only on AC power** — on battery the
# Mac still sleeps, which is the whole reason the lid gets closed at night. And
# `-w <our pid>` ties the assertion to this process: it dies when we do, so an
# update restart or a crash cannot leave the machine pinned awake for ever.
#
# It is held only while there is catalogue work, and dropped the moment the
# queue empties. A machine kept awake for nothing is a machine somebody has to
# remember to fix.
_awake_proc = None


def hold_awake() -> None:
    """Keep the Mac awake on AC while the queue has work. Idempotent."""
    global _awake_proc
    if os.getenv("SCAN_HOLD_AWAKE", "1") not in ("1", "true", "True", "yes"):
        return
    if _awake_proc is not None and _awake_proc.poll() is None:
        return
    try:
        _awake_proc = subprocess.Popen(
            ["caffeinate", "-s", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info("auto-scan: holding the Mac awake (on AC) while the catalogue has work")
    except Exception as e:  # noqa: BLE001 — never worth taking the scanner down
        log.warning("auto-scan: could not hold the Mac awake (%s)", e)


def let_sleep() -> None:
    """Release it. Called when the queue is empty or the step is switched off."""
    global _awake_proc
    if _awake_proc is not None and _awake_proc.poll() is None:
        try:
            _awake_proc.terminate()
            log.info("auto-scan: nothing left in the queue — the Mac may sleep again")
        except Exception:  # noqa: BLE001
            pass
    _awake_proc = None


# The last HID event we are confident came from a PERSON. Everything the
# watchdog types is ours, so the operator's idle has to be measured from here
# and not from the raw clock — which our own keystrokes reset several times a
# minute (11 sep 2026).
_last_operator_input: float | None = None


def operator_idle_seconds() -> float:
    """Seconds since the OPERATOR last touched the Mac. Ours do not count.

    `system_idle_seconds` reads macOS's HIDIdleTime: time since the LAST input
    event of any kind. The driver types with `System Events keystroke`, and
    those are real events, so every key and every screen read resets that clock.
    Reading it directly, the watchdog saw its own typing as somebody at the
    keyboard and stood down for itself — for eight hours on 11 sep, at three in
    the morning, with nobody in the building.

    Comparing the two clocks identifies a foreign event exactly: HIDIdleTime is
    time since the last one, so if it is meaningfully SMALLER than the time
    since our own last keystroke, something newer happened and it was not us.
    What it CANNOT do is answer "how long since a person" on its own — right
    after we type, both clocks read zero. So the foreign events are what gets
    remembered, and the answer is measured from the most recent of those.

    Before we have driven anything, the current HID event is somebody else's by
    default: one cautious minute after a restart, then the gate opens.
    """
    global _last_operator_input
    now = time.monotonic()
    idle = system_idle_seconds()
    since_self = seconds_since_self_input()

    # A second of slack: the event lands a moment after the osascript asks.
    if _last_operator_input is None or idle < since_self - 1.0:
        _last_operator_input = now - idle

    # What the clocks cannot see while we type several times a second, the
    # sentinel can: a mouse move or a Delete is a person, full stop (29 sep 2026).
    import operator_sentinel

    seen = operator_sentinel.last_operator_at()
    if seen is not None and seen > _last_operator_input:
        _last_operator_input = seen
    if operator_sentinel.emergency_remaining() > 0:
        return 0.0  # Delete ×2: nobody is idle until the stop runs out

    return now - _last_operator_input


def operator_seen_at() -> str | None:
    """La última vez que una PERSONA tocó Bay 2, en ISO UTC, para el latido
    (`as400_watcher_heartbeat.operator_seen_at`). Con ella el board dice «Bay 2
    is in use» mientras una petición espera la compuerta.

    Lee lo que `operator_idle_seconds` ya recordó (el escáner lo pregunta cada
    vuelta) y el centinela; no lanza `ioreg` desde el hilo de la puerta. None si
    no se sabe: fuera de macOS el reloj dice «hace mil millones de segundos»."""
    import operator_sentinel

    seen = [
        t for t in (_last_operator_input, operator_sentinel.last_operator_at()) if t is not None
    ]
    if not seen:
        return None
    ago = time.monotonic() - max(seen)
    if ago < 0 or ago > 30 * 86400:
        return None
    return datetime.fromtimestamp(time.time() - ago, tz=timezone.utc).isoformat()


def _meta_from_preview(preview: dict) -> dict:
    """The light summary we keep alongside the raw capture (for display/lookup)."""
    return {
        "order_number": preview.get("order_number"),
        "customer": preview.get("customer"),
        "ship_to": preview.get("ship_to"),
        "item_count": preview.get("item_count"),
        "total_units": preview.get("total_units"),
        "subtotal": preview.get("subtotal"),
        "parsed_total": preview.get("parsed_total"),
        "total_mismatch": preview.get("total_mismatch", False),
    }


# Cuánto dura la marca «sesión comprobada viva» tras abrir la última orden
# conocida (sólo barrido): con la espera normal de 20 min, evita reprobar en
# cada vuelta y como mucho prueba la conocida una vez por hora.
SESSION_PROVEN_ALIVE_SEC = float(
    os.getenv("SCAN_SESSION_PROVEN_ALIVE_SEC", str(max(NOT_FOUND_WAIT_SEC * 3, 3600.0)))
)

# Tope de reinicios disparados por un Invalid sin confirmar: como mucho uno por
# número cada 20 min, aunque el reinicio anterior saliera bien (el backoff se
# borra con un éxito).
INVALID_RESTART_COOLDOWN_SEC = float(os.getenv("SCAN_INVALID_RESTART_COOLDOWN_SEC", "1200"))

# Último número que el barrido vio como not_found, atado al archivo de cursor
# (así dos tmp_path distintos en tests no se mezclan y en Bay 2 es una sola ruta).
_last_not_found: tuple[str, str] | None = None
# (cursor_path, monotonic_ts, known_order_number)
_session_alive: tuple[str, float, int] | None = None
# {(cursor_path, order_number): monotonic_ts del último reinicio por Invalid}
_invalid_restarts: dict[tuple[str, str], float] = {}


def _not_found_key(n) -> tuple[str, str]:
    return (str(scanned_store._cursor_path()), str(n))


def _had_prior_not_found(n) -> bool:
    return _last_not_found == _not_found_key(n)


def _remember_not_found(n) -> None:
    global _last_not_found
    _last_not_found = _not_found_key(n)


def _clear_not_found() -> None:
    global _last_not_found
    _last_not_found = None


def _note_session_alive(known: int, now: float | None = None) -> None:
    global _session_alive
    ts = time.monotonic() if now is None else now
    _session_alive = (str(scanned_store._cursor_path()), ts, known)


def _session_proven_alive(now: float | None = None) -> int | None:
    if _session_alive is None:
        return None
    path, ts, known = _session_alive
    if path != str(scanned_store._cursor_path()):
        return None
    cur = time.monotonic() if now is None else now
    if (cur - ts) < SESSION_PROVEN_ALIVE_SEC:
        return known
    return None


def _clear_session_alive() -> None:
    global _session_alive
    _session_alive = None


def _invalid_restart_remaining(n, now: float | None = None) -> float:
    ts = _invalid_restarts.get(_not_found_key(n))
    if ts is None:
        return 0.0
    cur = time.monotonic() if now is None else now
    return max(0.0, INVALID_RESTART_COOLDOWN_SEC - (cur - ts))


def _record_invalid_restart(n, now: float | None = None) -> None:
    _invalid_restarts[_not_found_key(n)] = time.monotonic() if now is None else now


def _reset_not_found_for_tests() -> None:
    _clear_not_found()
    _clear_session_alive()
    _invalid_restarts.clear()


def _screen_blocks_restart(dead_screen: str | None, label=None) -> bool:
    """True si la pantalla o el backoff impiden reiniciar ahora."""
    screen_state = classify_screen(dead_screen) if dead_screen else None
    if (
        screen_state in OPERATOR_SCREENS
        and not ignoring_operator()
        and operator_idle_seconds() < operator_hold_sec(screen_state)
    ):
        if label is not None:
            log.info("auto-scan: somebody is on %s — skipping Cmd+N for #%s", screen_state, label)
        return True
    if session_keeper.blocks_restart(dead_screen):
        return True
    if is_restart_backing_off():
        if label is not None:
            log.info(
                "auto-scan: restart backing off (%.0fs remaining) — skipping Cmd+N for #%s",
                restart_cooldown_remaining(),
                label,
            )
        return True
    return False


def _read_current_screen(driver, err: Exception | None) -> tuple[str | None, bool]:
    """Relee la pantalla actual del terminal antes de decidir un reinicio.

    Devuelve `(pantalla, fallo_lectura)`. Si el driver expone `copy_screen` y
    falla al leer, se devuelve `(None, True)` para tratarlo como bloqueado (no
    reiniciar a ciegas). Los stubs mínimos sin `copy_screen` caen en
    `err.screen`."""
    reader = getattr(driver, "copy_screen", None)
    if callable(reader):
        try:
            return reader(), False
        except Exception as read_err:  # noqa: BLE001 — lectura fallida = bloqueado
            log.warning(
                "auto-scan: could not re-read AS400 screen after Invalid failure (%s) — blocked",
                read_err,
            )
            return None, True
    return getattr(err, "screen", None), False


def _after_invalid_failure(
    driver,
    err: Exception,
    number,
    kind: str,
    *,
    restart_fn=None,
    allow_restart: bool = True,
) -> tuple[str, str | None]:
    """Punto único de decisión para cualquier fallo posterior a un Invalid.

    Relee la pantalla actual del terminal (si la lectura falla, bloquea), aplica
    `blocks_restart`, espera de operario, backoff y tope por número (1 intento
    cada 20 min, salga bien o mal). Nunca deja salir `unavailable`."""
    _clear_session_alive()
    screen, read_failed = _read_current_screen(driver, err)
    parked = classify_screen(screen) if screen else None
    if read_failed:
        return ("blocked", None)
    if not allow_restart:
        return ("blocked", parked)
    rem = _invalid_restart_remaining(number)
    if rem > 0:
        log.info(
            "auto-scan: invalid restart cooldown active (%.0fs remaining) — "
            "skipping Cmd+N for #%s (%s)",
            rem,
            number,
            kind,
        )
        return ("blocked", parked)
    outcome = _restart_dead_session(number, driver, screen, restart_fn, err)
    if outcome in ("restarted", "failed"):
        _record_invalid_restart(number)
    if outcome == "restarted":
        return ("restarted", None)
    if outcome == "failed":
        return ("failed", parked)
    return ("blocked", parked)


def _restart_dead_session(label, driver, dead_screen, restart_fn, reason) -> str:
    """Reinicia la sesión con Cmd+N si todos los frenos lo permiten.

    Devuelve uno de: "restarted", "failed", "blocked", "skipped"."""
    _clear_session_alive()
    if _screen_blocks_restart(dead_screen, label=label):
        return "blocked"
    can_restart = (
        driver is not None
        and hasattr(driver, "new_window")
        and auto_restart_enabled()
        and operator_allows_restart()
    )
    if not can_restart:
        return "skipped"

    log.warning(
        "auto-scan: AS400 session closed or unavailable for #%s (%s) — restarting session with new window (Cmd+N)",
        label,
        reason,
    )
    try:
        restart_fn(driver, dead_screen=dead_screen)
    except Exception as restart_err:
        record_restart_failure()
        keep_restart_screen(str(label), f"fail: {restart_err}", raw=dead_screen)
        log.warning("auto-scan: session restart failed for #%s (%s)", label, restart_err)
        return "failed"

    record_restart_success()
    keep_restart_screen(str(label), "ok", raw=dead_screen)
    return "restarted"


def _finish_scan_capture(n: int, text: str, preview_fn) -> dict:
    preview = preview_fn(text)
    meta = _meta_from_preview(preview)
    # VOID/empty order: a COMPLETE screen (END OF ORDER reached) with a real order
    # number but ZERO items — e.g. an order voided in AS400 ('Account Number: VOID').
    # It will never gain items, so retrying is useless: advance the cursor past it
    # (caching nothing) and move on to the next number. Without this the scanner
    # treated it as not_found and retried the SAME number forever.
    # ...but ONLY when the header agrees that the order is empty. Pressing ENTER
    # past the last items page redraws the SAME screen with no lines and the
    # END OF ORDER row still showing (real order 880996, Rafael 2026-09-01) — a
    # screen indistinguishable from a VOID one by "number + zero items + last
    # page". The header's Sub-Total tells them apart: a VOID order has none, a
    # real order still shows its total, so the parse mismatches. Skipping on that
    # would advance the cursor past a REAL order, forever, in silence. The loop
    # stops at the first END OF ORDER so it shouldn't land there — but a half-
    # painted items page reads the same way, and that gets likelier the faster
    # the capture reads (see docs/capture-speed-plan.md, F4).
    if (
        meta.get("order_number")
        and not (meta.get("item_count") or 0)
        and preview.get("is_last_page")
        and not meta.get("total_mismatch")
    ):
        scanned_store.skip(n)
        _clear_not_found()
        log.info("auto-scan: #%s is VOID/empty (no items) — skipped past it", n)
        return {"action": "empty_skipped", "number": str(n)}
    # Never cache junk: a real capture must parse to an order with items. The
    # 'Invalid Order Number, REENTER' screen (and any other non-order text) parses
    # to no number / no items — caching it floods the UI with empty 'Order #—'
    # cards. Treat it as not_found so the same number is retried later.
    if not meta.get("order_number") or not (meta.get("item_count") or 0):
        _remember_not_found(n)
        return {"action": "not_found", "number": str(n)}
    scanned_store.put(n, text, meta, source="auto_scan")
    _clear_not_found()
    return {"action": "captured", "number": str(n)}


def run_scan_step(
    driver,
    *,
    start: int = scanned_store.SCAN_START,
    capture_fn=capture_order,
    preview_fn=None,
    restart_fn=None,
) -> dict:
    """Capture the single next unscanned order. Returns {"action", "number"}.

    action ∈ {captured, empty_skipped, not_found, incomplete, unavailable}. A
    successful capture stores to the cache (advancing the cursor); a VOID/empty
    order only advances the cursor (nothing cached); the rest leave the cursor so
    the same number is retried.
    """
    if preview_fn is None:
        from pipeline import preview_order as preview_fn  # local import: avoids DB deps at import
    if restart_fn is None:
        from as400_capture import restart_as400_session as restart_fn

    due = scanned_store.due_parked(PARKED_REVISIT_SEC, PARKED_MAX_AGE_SEC)
    if due is not None:
        return _revisit_parked(due, driver, capture_fn, preview_fn)

    n = scanned_store.next_scan_number(start)
    # Don't re-pull an order we already have. The scan position can legitimately
    # land on a number that's already cached — most often when the operator
    # manually captured the very next order (a manual capture deliberately doesn't
    # advance the cursor, so the scanner still backfills the gap below an order
    # grabbed a few ahead). Re-driving AS400 for an order already in the list is
    # wasted work and steals the operator's keyboard, so advance past any cached
    # numbers and land on the first one we don't have yet.
    skipped = 0
    while scanned_store.get(n) is not None and skipped < MAX_SKIP_CACHED_PER_STEP:
        scanned_store.skip(n)  # advance the cursor past the already-cached number
        nxt = scanned_store.next_scan_number(start)
        if nxt == n:  # cursor couldn't advance (e.g. n below SCAN_START) — don't spin
            break
        n = nxt
        skipped += 1

    session_err = None
    dead_screen = None
    restarted_from_invalid = False
    try:
        text = capture_fn(str(n), driver)
    except OrderVoidSkip:
        # VOID order dead-ended on the message screen; capture pressed F6 to recover.
        # Advance past it (like an empty order) instead of retrying forever.
        scanned_store.skip(n)
        _clear_not_found()
        log.info("auto-scan: #%s routed to AS400 message screen (VOID) — skipped past it", n)
        return {"action": "empty_skipped", "number": str(n)}
    except OrderNotFound as e:
        if not _had_prior_not_found(n):
            _remember_not_found(n)
            return {"action": "not_found", "number": str(n)}
        alive = _session_proven_alive()
        if alive is not None:
            log.info("auto-scan: #%s Invalid aceptado (sesión probada viva con #%s)", n, alive)
            return {"action": "not_found", "number": str(n)}
        status, known, probe_err = _probe_known_order(n, driver, capture_fn, start=start)
        if status == "no_known":
            log.info(
                "auto-scan: #%s dice Invalid pero no hay otra orden conocida para confirmar — "
                "not_found sin reinicio",
                n,
            )
            return {"action": "not_found", "number": str(n)}
        if status == "alive":
            _note_session_alive(known)
            log.info("auto-scan: #%s Invalid confirmado (#%s abre)", n, known)
            return {"action": "not_found", "number": str(n)}
        log.warning(
            "auto-scan: #%s dice Invalid pero #%s tampoco abre: sesión caída (%s)",
            n,
            known,
            probe_err,
        )
        outcome, parked = _after_invalid_failure(
            driver, probe_err or e, n, "sweep", restart_fn=restart_fn
        )
        if outcome != "restarted":
            return {
                "action": "incomplete",
                "number": str(n),
                "as400_ok": False,
                "as400_parked": parked,
            }
        restarted_from_invalid = True
    except AS400ManualLoginRequired:
        _clear_session_alive()
        return {"action": "unavailable", "number": str(n)}
    except (AS400Disconnected, AS400SessionClosed) as e:
        _clear_session_alive()
        dead_screen = getattr(e, "screen", None)
        if isinstance(e, AS400SessionClosed) and is_empty_order_search_screen(dead_screen or ""):
            status, known, probe_err = _probe_known_order(n, driver, capture_fn, start=start)
            if status == "alive":
                _note_session_alive(known)
                _clear_not_found()
                return _park_order(n, known)
            if status == "failed":
                log.info(
                    "auto-scan: #%s did not open and neither did #%s (%s)", n, known, probe_err
                )
                dead_screen = getattr(probe_err, "screen", None) or dead_screen
        session_err = e
    except CaptureError:
        # Partial / stalled capture (no END OF ORDER) — retry the same number later.
        return {"action": "incomplete", "number": str(n)}
    else:
        return _finish_scan_capture(n, text, preview_fn)

    if (
        session_err is not None
        and _restart_dead_session(n, driver, dead_screen, restart_fn, session_err) != "restarted"
    ):
        return {"action": "unavailable", "number": str(n)}

    try:
        text = capture_fn(str(n), driver)
    except OrderVoidSkip:
        scanned_store.skip(n)
        _clear_not_found()
        log.info("auto-scan: #%s routed to AS400 message screen (VOID) — skipped past it", n)
        return {"action": "empty_skipped", "number": str(n)}
    except OrderNotFound as e2:
        if not _had_prior_not_found(n):
            _remember_not_found(n)
            return {"action": "not_found", "number": str(n)}
        alive = _session_proven_alive()
        if alive is not None:
            log.info("auto-scan: #%s Invalid aceptado (sesión probada viva con #%s)", n, alive)
            return {"action": "not_found", "number": str(n)}
        status, known, probe_err = _probe_known_order(n, driver, capture_fn, start=start)
        if status == "no_known":
            log.info(
                "auto-scan: #%s dice Invalid pero no hay otra orden conocida para confirmar — "
                "not_found sin reinicio",
                n,
            )
            return {"action": "not_found", "number": str(n)}
        if status == "alive":
            _note_session_alive(known)
            log.info("auto-scan: #%s Invalid confirmado (#%s abre)", n, known)
            return {"action": "not_found", "number": str(n)}
        log.warning(
            "auto-scan: #%s dice Invalid pero #%s tampoco abre: sesión caída (%s)",
            n,
            known,
            probe_err,
        )
        _, parked = _after_invalid_failure(
            driver, probe_err or e2, n, "sweep", restart_fn=restart_fn, allow_restart=False
        )
        return {
            "action": "incomplete",
            "number": str(n),
            "as400_ok": False,
            "as400_parked": parked,
        }
    except AS400SessionClosed as e2:
        if restarted_from_invalid:
            _, parked = _after_invalid_failure(
                driver, e2, n, "sweep", restart_fn=restart_fn, allow_restart=False
            )
            return {
                "action": "incomplete",
                "number": str(n),
                "as400_ok": False,
                "as400_parked": parked,
            }
        _clear_session_alive()
        parked = _park_if_session_fine(n, e2, driver, capture_fn, start=start)
        if parked is not None:
            _clear_not_found()
            return parked
        return {"action": "unavailable", "number": str(n)}
    except (AS400Disconnected, AS400ManualLoginRequired) as e2:
        if restarted_from_invalid:
            _, parked = _after_invalid_failure(
                driver, e2, n, "sweep", restart_fn=restart_fn, allow_restart=False
            )
            return {
                "action": "incomplete",
                "number": str(n),
                "as400_ok": False,
                "as400_parked": parked,
            }
        _clear_session_alive()
        return {"action": "unavailable", "number": str(n)}
    except CaptureError as e2:
        if restarted_from_invalid:
            _, parked = _after_invalid_failure(
                driver, e2, n, "sweep", restart_fn=restart_fn, allow_restart=False
            )
            return {
                "action": "incomplete",
                "number": str(n),
                "as400_ok": False,
                "as400_parked": parked,
            }
        return {"action": "incomplete", "number": str(n)}

    return _finish_scan_capture(n, text, preview_fn)


def _park_order(n: int, known: int) -> dict:
    entry = scanned_store.park(n)
    log.warning(
        "auto-scan: #%s does not open in the AS400 but #%s does — parked it and moving on "
        "(retry every %.0f min, attempt %d)",
        n,
        known,
        PARKED_REVISIT_SEC / 60,
        entry["tries"],
    )
    return {"action": "parked", "number": str(n)}


def _park_if_session_fine(
    n: int,
    err: Exception,
    driver,
    capture_fn,
    *,
    start: int = scanned_store.SCAN_START,
) -> dict | None:
    """¿Es la sesión o es esta orden? (28 oct 2026, #882082)

    La búsqueda que vuelve vacía tras teclear un número es lo que se ve con una
    sesión muerta… y también con una orden que existe y el AS400 no abre. La
    882082 lo hizo: 50 reinicios de ventana en una hora y el cursor parado, sin
    que entrara ninguna orden posterior. Para distinguirlas se le pregunta al
    AS400 por la última orden que sí capturamos: si ésa abre, la sesión está
    bien y el problema es este número, que se aparta (sin reinicio) para que el
    cursor siga. Si tampoco abre, es la sesión, y sigue el camino de siempre.

    Nunca aparta una pantalla 'Invalid Order Number'. Devuelve el resultado del
    paso cuando la aparta, o None.
    """
    if not isinstance(err, AS400SessionClosed):
        return None
    if not is_empty_order_search_screen(getattr(err, "screen", None) or ""):
        return None
    known = _another_order_opens(n, err, driver, capture_fn, start=start)
    if known is None:
        return None
    return _park_order(n, known)


def _probe_known_order(
    n,
    driver,
    capture_fn,
    *,
    start: int = scanned_store.SCAN_START,
) -> tuple[str, int | None, Exception | None]:
    """Prueba la última orden capturada distinta de `n`.

    Devuelve `(estado, known, error)` con `estado ∈ {"no_known", "alive", "failed"}`."""
    known = scanned_store.latest_number(start)
    if str(known) == str(n) or scanned_store.get(known) is None:
        return ("no_known", None, None)
    try:
        capture_fn(str(known), driver)
    except Exception as probe_err:  # noqa: BLE001 — cualquier fallo = no está probado
        return ("failed", known, probe_err)
    return ("alive", known, None)


def _another_order_opens(
    n,
    err: Exception,
    driver,
    capture_fn,
    *,
    start: int = scanned_store.SCAN_START,
) -> int | None:
    """La prueba de b108f36: tras una búsqueda vacía al teclear `n`, ¿abre la
    última orden que sí capturamos? Devuelve ese número si abre (la sesión está
    bien), o None si no se puede saber o tampoco abre.

    No aparta nada ni mueve el cursor: eso lo decide quien pregunta. El barrido
    aparta sólo búsquedas vacías (`_park_if_session_fine`); una petición de
    PickD nunca aparta, porque apartar adelanta el cursor más allá del número
    (`serve_request`)."""
    screen = getattr(err, "screen", None) or ""
    if not isinstance(err, AS400SessionClosed):
        return None
    if not is_empty_order_search_screen(screen):
        return None
    status, known, probe_err = _probe_known_order(n, driver, capture_fn, start=start)
    if status == "no_known":
        return None
    if status == "failed":
        _clear_session_alive()
        log.info("auto-scan: #%s did not open and neither did #%s (%s)", n, known, probe_err)
        return None
    _note_session_alive(known)
    return known


# ── Peticiones de PickD: la cola y quién la atiende ──────────────────────────


REQUEST_EXPIRE_SEC = 3600.0
_ISO_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,9}))?"
    r"(?:([Zz])|([+-])(\d{2})(?::?(\d{2}))?)?$"
)


def _parse_request_timestamp(raw) -> datetime | None:
    """Parse PostgreSQL ISO-8601 timestamps on Python 3.9+ (1–9 fractional digits, Z, ±HH:MM)."""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str):
        return None
    m = _ISO_TS_RE.match(raw.strip())
    if not m:
        return None
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7)
    micro = int(frac[:6].ljust(6, "0")) if frac else 0
    if m.group(8) or m.group(9) is None:
        tz = timezone.utc
    else:
        sign = 1 if m.group(9) == "+" else -1
        tz_h = int(m.group(10))
        tz_m = int(m.group(11) or "0")
        if tz_h > 23 or tz_m > 59:
            return None
        tz = timezone(timedelta(hours=sign * tz_h, minutes=sign * tz_m))
    try:
        return datetime(year, month, day, hour, minute, second, micro, tzinfo=tz)
    except ValueError:
        return None


def _request_skip_reason(req: dict, now: datetime) -> str | None:
    """Return why a queued request must not be typed, or None if it is still valid."""
    ts = _parse_request_timestamp(req.get("requested_at"))
    if ts is None:
        return "unreadable_timestamp"
    cutoff = datetime.fromtimestamp(now.timestamp() - REQUEST_EXPIRE_SEC, tz=timezone.utc)
    return "expired" if ts < cutoff else None


def _is_request_expired(req: dict, now: datetime) -> bool:
    """True when `requested_at` is older than 60 min or cannot be parsed safely."""
    return _request_skip_reason(req, now) is not None


def set_request_queue(rows: list[dict]) -> int:
    """La puerta deja aquí las peticiones `queued` que acaba de leer, en orden.

    Sustituye la cola entera: una petición que caducó o que otro cerró en la BD
    desaparece de aquí también, y así no se teclea algo que el board ya da por
    muerto. La que se está tecleando, y las que tienen un resultado aún sin
    escribir, no se vuelven a encolar. Devuelve cuántas quedan en cola."""
    with _req_lock:
        held = {e["id"] for e in _req_events}
        if _req_current is not None:
            held.add(_req_current["id"])
        _req_queue[:] = [
            {
                "id": r["id"],
                "order_number": str(r["order_number"]),
                "attempts": int(r.get("attempts") or 0),
                "started_at": r.get("started_at"),
                "requested_at": r.get("requested_at"),
            }
            for r in rows
            if r.get("id") is not None and r["id"] not in held
        ]
        if _req_queue:
            _request.set()
        else:
            _request.clear()
        return len(_req_queue)


def _take_request(*, now: datetime | None = None) -> dict | None:
    """La siguiente petición vigente (< 60 min), que pasa a ser la que se teclea."""
    global _req_current
    check_now = now or datetime.now(timezone.utc)
    with _req_lock:
        while _req_queue:
            candidate = _req_queue.pop(0)
            reason = _request_skip_reason(candidate, check_now)
            if reason == "unreadable_timestamp":
                raw = candidate.get("requested_at")
                log.warning(
                    "auto-scan: request %s (#%s) has unreadable requested_at "
                    "(type=%s, len=%d) — skipped",
                    candidate.get("id"),
                    candidate.get("order_number"),
                    type(raw).__name__,
                    len(raw) if isinstance(raw, str) else -1,
                )
                continue
            if reason == "expired":
                log.info(
                    "auto-scan: request %s (#%s) expired in queue — skipped",
                    candidate.get("id"),
                    candidate.get("order_number"),
                )
                continue
            _req_current = candidate
            if not _req_queue:
                _request.clear()
            return dict(_req_current)
        _request.clear()
        return None


def _post_request_event(event: dict) -> None:
    with _req_lock:
        _req_events.append(event)
    request_events_ready.set()


def _request_done() -> None:
    global _req_current
    with _req_lock:
        _req_current = None


def peek_request_event() -> dict | None:
    """El primer resultado sin escribir. La puerta lo quita con
    `pop_request_event` sólo después de escribirlo: un fallo de red no lo pierde."""
    with _req_lock:
        return dict(_req_events[0]) if _req_events else None


def pop_request_event() -> None:
    with _req_lock:
        if _req_events:
            _req_events.pop(0)


def requests_held() -> set:
    """Ids que este proceso tiene entre manos (tecleando o con resultado sin
    escribir). La puerta no devuelve a `queued` una `opening` de éstas."""
    with _req_lock:
        held = {e["id"] for e in _req_events}
        if _req_current is not None:
            held.add(_req_current["id"])
        return held


def serve_request(
    req: dict,
    driver,
    *,
    capture_fn=capture_order,
    preview_fn=None,
    restart_fn=None,
) -> dict:
    """Teclea una orden pedida desde PickD. NUNCA mueve el cursor del barrido.

    Nada de `scanned_store.park`, `skip` ni `put(source="auto_scan")`: los tres
    adelantan el cursor más allá del número, y un error de dedo (892090)
    saltaría unas diez mil órdenes. La captura buena entra al caché como
    `pickd_request`, que el cursor no cuenta.

    Lo que pasó viaja a la puerta en dos eventos — `started` antes de teclear y
    `result` después — y la puerta lo escribe en `as400_order_requests`. Devuelve
    el resultado del paso para el bucle: `captured`, `request_closed` (no existe,
    VOID, no abre), `incomplete` o `unavailable` (tras intentar reiniciar la
    sesión caída si los frenos lo permiten).
    """
    if preview_fn is None:
        from pipeline import preview_order as preview_fn
    if restart_fn is None:
        from as400_capture import restart_as400_session as restart_fn

    number = str(req["order_number"])
    rid = req["id"]
    attempts = int(req.get("attempts") or 0) + 1
    _post_request_event(
        {
            "kind": "started",
            "id": rid,
            "order_number": number,
            "attempts": attempts,
            "started_at": req.get("started_at"),
        }
    )

    def result(
        outcome: str,
        action: str,
        detail: str | None = None,
        *,
        as400_ok: bool | None = None,
        as400_parked: str | None = None,
    ) -> dict:
        _post_request_event(
            {
                "kind": "result",
                "id": rid,
                "order_number": number,
                "attempts": attempts,
                "outcome": outcome,
                "detail": detail,
            }
        )
        log.info("auto-scan: PickD asked for #%s — %s", number, outcome)
        res = {"action": action, "number": number, "request": outcome}
        if as400_ok is not None:
            res["as400_ok"] = as400_ok
            if not as400_ok:
                res["as400_parked"] = as400_parked
        return res

    try:
        try:
            text = capture_fn(number, driver)
        except OrderVoidSkip:
            return result("void", "request_closed")
        except OrderNotFound as e:
            # La caché de «sesión probada viva» es sólo para el barrido: una
            # petición de PickD siempre confirma con la conocida y reteclea antes
            # de contestar not_in_as400 (hallazgo 1 de la segunda revisión).
            status, known, probe_err = _probe_known_order(number, driver, capture_fn)
            if status == "no_known":
                log.warning(
                    "auto-scan: #%s dice Invalid pero no hay otra orden conocida para confirmar "
                    "— vuelve a la cola sin reinicio",
                    number,
                )
                return result("retry", "incomplete", "no known order to confirm Invalid")
            if status == "alive":
                _note_session_alive(known)
                # Abrir la conocida sólo prueba que el terminal responde ahora, no
                # que procesó la consulta anterior (hallazgo 3 de Codex): retecleamos
                # una vez antes de cerrar como not_in_as400.
                log.info(
                    "auto-scan: #%s sesión viva (#%s abre) — reintentando #%s antes de descartar",
                    number,
                    known,
                    number,
                )
                try:
                    text = capture_fn(number, driver)
                except OrderNotFound:
                    log.info("auto-scan: #%s Invalid confirmado (#%s abre)", number, known)
                    return result("not_in_as400", "request_closed", f"#{known} opens")
                except OrderVoidSkip:
                    return result("void", "request_closed")
                except CaptureError as e2:
                    outcome, parked = _after_invalid_failure(
                        driver, e2, number, "request", restart_fn=restart_fn
                    )
                    return result(
                        "retry",
                        "incomplete",
                        f"{type(e2).__name__}: {e2}"[:300],
                        as400_ok=(outcome == "restarted"),
                        as400_parked=parked,
                    )
            else:
                log.warning(
                    "auto-scan: #%s dice Invalid pero #%s tampoco abre: sesión caída (%s)",
                    number,
                    known,
                    probe_err,
                )
                outcome, parked = _after_invalid_failure(
                    driver, probe_err or e, number, "request", restart_fn=restart_fn
                )
                return result(
                    "retry",
                    "incomplete",
                    f"session: {e}"[:300],
                    as400_ok=(outcome == "restarted"),
                    as400_parked=parked,
                )
        except AS400SessionClosed as e:
            _clear_session_alive()
            known = _another_order_opens(number, e, driver, capture_fn)
            if known is not None:
                return result("wont_open", "request_closed", f"#{known} opens")
            # Ni ésta ni la última: es la sesión. Vuelve a la cola y el bucle
            # sigue el camino de reinicio de siempre.
            return result("retry", "unavailable", f"session: {e}"[:300])
        except (AS400Disconnected, AS400ManualLoginRequired) as e:
            _clear_session_alive()
            return result("retry", "unavailable", f"{type(e).__name__}: {e}"[:300])
        except CaptureError as e:
            # A medias (sin END OF ORDER, el operario tomó el teclado…).
            return result("retry", "incomplete", f"{type(e).__name__}: {e}"[:300])

        preview = preview_fn(text)
        meta = _meta_from_preview(preview)
        # La misma regla que el barrido: cabecera completa, cero líneas y el
        # total cuadra ⇒ VOID. Si no cuadra es una página a medio pintar.
        if (
            meta.get("order_number")
            and not (meta.get("item_count") or 0)
            and preview.get("is_last_page")
            and not meta.get("total_mismatch")
        ):
            return result("void", "request_closed")
        if not meta.get("order_number") or not (meta.get("item_count") or 0):
            return result("retry", "incomplete", "the capture parsed to no order")
        scanned_store.put(number, text, meta, source="pickd_request")
        return result("captured", "captured")
    finally:
        _request_done()


def _revisit_parked(number: str, driver, capture_fn, preview_fn) -> dict:
    """Otro intento con una orden apartada. Sin reinicios: ya sabemos que la
    búsqueda vacía es de ella, y si la sesión se cayó de verdad el siguiente
    paso normal lo verá."""
    try:
        text = capture_fn(str(number), driver)
    except OrderVoidSkip:
        scanned_store.unpark(number)
        log.info("auto-scan: parked #%s turned out VOID — dropped", number)
        return {"action": "empty_skipped", "number": str(number)}
    except (AS400Disconnected, AS400ManualLoginRequired):
        return {"action": "unavailable", "number": str(number)}
    except CaptureError:
        # Incluye AS400SessionClosed (la búsqueda vacía de siempre) y OrderNotFound.
        entry = scanned_store.park(number)
        log.info("auto-scan: parked #%s still does not open (attempt %d)", number, entry["tries"])
        return {"action": "parked", "number": str(number)}
    meta = _meta_from_preview(preview_fn(text))
    if not meta.get("order_number") or not (meta.get("item_count") or 0):
        scanned_store.park(number)
        return {"action": "parked", "number": str(number)}
    scanned_store.put(number, text, meta, source="auto_scan")
    log.info("auto-scan: parked #%s opened at last — cached", number)
    return {"action": "captured", "number": str(number)}


def _wait_for(action: str) -> float:
    return {
        "captured": FOUND_NEXT_DELAY_SEC,
        # La orden apartada no frena a las siguientes.
        "parked": FOUND_NEXT_DELAY_SEC,
        # A skipped VOID/empty order is progress — move to the next number quickly.
        "empty_skipped": FOUND_NEXT_DELAY_SEC,
        "not_found": NOT_FOUND_WAIT_SEC,
        "incomplete": INCOMPLETE_RETRY_SEC,
        "unavailable": UNAVAILABLE_WAIT_SEC,
        # Una petición de PickD que ya tiene respuesta: a la siguiente.
        "request_closed": FOUND_NEXT_DELAY_SEC,
    }.get(action, NOT_FOUND_WAIT_SEC)


# Cada cuánto mira una espera larga si PickD dejó una lista de relectura nueva:
# 15 s de 6:00 a 19:00 hora NY (Rafael, 17 nov 2026: «inmediata») y 300 s fuera.
REREAD_POLL_SEC: float | None = None


def _reread_poll_sec(now: datetime | None = None) -> float:
    from door import ny_poll_interval

    return ny_poll_interval(
        15.0, 300.0, override=REREAD_POLL_SEC, env_var="SCAN_REREAD_POLL_SEC", min_sec=0.1, now=now
    )


def _reread_waiting() -> bool:
    """¿Hay códigos de la lista de relectura de PickD sin leer? La fila se lee
    con la caché de `stock_reread` (15 o 300 s), no en cada vuelta."""
    try:
        import stock_reread

        return stock_reread.next_code() is not None
    except Exception:  # noqa: BLE001 — mirar la lista es un lujo, la espera no
        log.debug("auto-scan: no se pudo mirar la lista de relectura", exc_info=True)
        return False


def _interruptible_wait(seconds: float, *, wake_on_request: bool = True) -> None:
    """Sleep up to `seconds`, returning early on shutdown, a manual kick, a
    request from PickD, or a stock reread list PickD left meanwhile.

    `wake_on_request=False` donde despertar no serviría de nada: la compuerta
    del operario (la petición tampoco puede teclear con alguien en Bay 2, y
    despertar cada medio segundo sería leer `ioreg` en bucle) y las esperas de
    un terminal caído o a medias (aporrear un AS400 que no contesta es como se
    atasca una sesión).

    La lista de relectura (Rafael, 17 nov 2026: «si se corta un escaneo por una
    orden que se pide escanear, después de entregar la orden debe seguir el
    escaneo»): los 20 min de un not_found se recortaban sólo si la lista ya
    tenía códigos al empezar a esperar, así que una lista que PickD dejaba
    durante la espera (las relecturas de las 10:00, 12:00, 2:00 y 3:45) se leía
    hasta 20 min tarde. Ahora la espera mira cada `REREAD_POLL_SEC` y despierta
    en cuanto hay algo que leer."""
    poll = _reread_poll_sec()
    started = time.monotonic()
    deadline = started + seconds
    next_look = started + poll
    while not _stop.is_set():
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0 or _kick.is_set() or (wake_on_request and _request.is_set()):
            return
        if wake_on_request and now >= next_look:
            next_look = now + poll
            if _reread_waiting():
                log.info("auto-scan: PickD left a stock reread list — the wait ends")
                return
        _kick.wait(min(0.5, remaining))


# What the catalogue step last decided, and when. The door's heartbeat carries
# it to Supabase so the answer to "why is it doing nothing" does not require
# typing on Bay 2 — which is itself the operator coming back, and the operator
# coming back is one of the reasons it stops (Rafael, 10 sep 2026).
_gap_state: dict = {"reason": None, "at": None, "read": 0}


def gap_state() -> dict:
    """The last decision of the catalogue step. Pure read, for the heartbeat."""
    return dict(_gap_state)


def _note_gap(reason: str, read: int = 0) -> None:
    _gap_state["reason"] = reason
    _gap_state["at"] = datetime.now(timezone.utc).isoformat()
    _gap_state["read"] += read


def _run_sku_gap() -> float:
    """Spend the gap on the AS400 catalogue, if that is switched on.

    The gap is TWENTY MINUTES long and one lookup uses seconds of it. With a
    queue of 745 bikes, one per gap is 28 business days — which is why Rafael's
    original ask (2026-09-02: "que dedique unos 5 minutos") is back, and why the
    one-per-gap rule of 2026-06-10 does not carry over here unchanged.

    What that rule was actually protecting is the operator's keyboard, and this
    protects it BETTER than one-per-gap did: the idle gate used to be checked
    once, before the gap, so a burst could have run straight through the moment
    somebody sat down. Now it is re-checked before EVERY lookup, and the step
    that is already running always returns the terminal to the order search
    before we stop. Two limits, whichever comes first: a wall-clock budget and a
    count, both read from .env at call time.

    The orders are untouched by any of this — the search for the next order has
    already run, and this only fills the sleep that followed it.

    Wrapped whole: a side errand may not take the scanner down with it.
    """
    started = time.monotonic()
    done = 0
    on_search = False  # the first lookup of a gap navigates the verified way
    try:
        import auto_update
        import sku_enrichment
        import stock_reread

        if not sku_enrichment.enabled():
            _note_gap("switched off (SKU_ENRICH)")
            let_sleep()
            return 0.0

        # Una sola vez por proceso, antes de barrer: mapear las pantallas. Sale
        # de que tres intentos de acelerar hoy se revirtieron por suponer dónde
        # quedaba el terminal, y de que nadie va a estar en Bay 2 hasta el lunes
        # (Rafael, 12 sep 2026). Va envuelta: no puede costarle las órdenes.
        sku_enrichment.explore_once(_driver_for_sku_step())
        # Y el volcado de la lista de excluidos, también una vez por proceso:
        # no toca el terminal, así que va antes de pedir la primera pantalla.
        sku_enrichment.backfill_absent_once()

        # Una relectura de stock pedida desde PickD va delante del catálogo y trae
        # su propio presupuesto (Rafael, 9 nov 2026: «quiero una lectura de hoy»).
        rereading = stock_reread.active()
        budget = sku_enrichment.gap_budget_sec()
        cap = sku_enrichment.max_per_gap()
        if rereading:
            budget = stock_reread.gap_budget_sec(budget)
            cap = stock_reread.max_per_gap(cap)
        deadline = started + budget
        for _ in range(cap):
            if time.monotonic() >= deadline:
                _note_gap("budget spent")
                log.info("auto-scan: SKU budget spent after %d lookup(s)", done)
                return time.monotonic() - started
            # A manual "get orders now" siempre gana: eso es una persona
            # PIDIENDO algo, no una suposición sobre ella, y por eso no caduca.
            if _kick.is_set():
                _note_gap("orders requested")
                log.info("auto-scan: orders requested — SKU queue yields after %d", done)
                return time.monotonic() - started
            # Una orden pedida desde PickD también: alguien la espera en el board.
            if _request.is_set():
                _note_gap("an order was asked for in PickD")
                log.info(
                    "auto-scan: an order was asked for in PickD — SKU queue yields after %d", done
                )
                return time.monotonic() - started
            # La lista prioritaria de PickD corre de corrido hasta acabarse (Rafael,
            # 13 nov 2026: «que corra sin parar hasta terminar la lista prioritaria,
            # a menos que se le pida explícitamente jalar una orden desde pickd»).
            # Mientras quede algo en ella sólo ceden las dos de arriba, que son una
            # persona pidiendo órdenes; el operario y una actualización esperan.
            priority = rereading and stock_reread.next_code() is not None
            # El teclado del operario gana también, comprobado antes de CADA
            # consulta… salvo mientras dure el permiso de «hoy no hay nadie».
            if (
                not priority
                and not ignoring_operator()
                and operator_idle_seconds() < IDLE_THRESHOLD_SEC
            ):
                _note_gap("the operator is back")
                log.info("auto-scan: the operator is back — SKU queue yields after %d", done)
                return time.monotonic() - started
            # A pending update wins as well. This burst holds capture_lock for up
            # to five minutes and the updater refuses to restart during a
            # capture, so without standing down the two would block each other
            # for hours: the lock would be free about five seconds in every three
            # hundred. Catalogue work is the lowest-priority thing here — it
            # yields to the operator, to the orders, and to a deploy.
            if not priority and auto_update.update_pending.is_set():
                _note_gap("an update is waiting")
                log.info("auto-scan: an update is waiting — SKU queue yields after %d", done)
                return time.monotonic() - started
            hold_awake()
            code = stock_reread.next_code() if rereading else None
            if code:
                res = stock_reread.run_step(
                    _driver_for_sku_step(), code, on_search_screen=on_search
                )
                done += 1
                good = res.get("action") in ("read", "unknown")
                n, total = stock_reread.progress()
                _note_gap(
                    f"working (stock reread {n}/{total})"
                    if good
                    else f"stock reread {res.get('action')}: {res.get('why') or code}",
                    read=1 if res.get("action") == "read" else 0,
                )
                if res["action"] == "unavailable":
                    return time.monotonic() - started
                if res.get("returned") is False:
                    _note_gap(f"didn't get home after {code}")
                    return time.monotonic() - started
                if res.get("on_search"):
                    on_search = True
                else:
                    on_search = False
                    try:
                        from as400_capture import return_to_menu

                        return_to_menu(_driver_for_sku_step())
                    except Exception as e:  # noqa: BLE001
                        _note_gap(f"lost the terminal after a {res['action']}: {e}")
                        return time.monotonic() - started
                continue
            row = sku_enrichment.next_sku()
            if not row:
                _note_gap("the queue is empty")
                let_sleep()
                log.info("auto-scan: the SKU queue is empty — nothing to look up")
                return time.monotonic() - started
            # Optimistic from the second lookup on, as the manual run did (it was
            # removed with the Bay 2 UI, 10 dec 2026): Cmd7 lands on the search form with the
            # fields blank, so the next SKU is typed where we stand — no read, no
            # menu, no option 2. This loop was still going back to the MENU
            # between lookups, which is ~27 s per SKU against ~7 s measured on
            # the manual path (11 sep 2026, 03:49–03:51 on Bay 2). The automatic
            # burst is the one with a whole weekend, and it was the slow one.
            #
            # The rule: stay
            # optimistic while the lookups come back clean, and the moment one
            # does not we no longer know what is on the screen — walk the
            # verified way home and verify the next one.
            res = sku_enrichment.run_sku_step(
                _driver_for_sku_step(), row, home="search", on_search_screen=on_search
            )
            done += 1
            # "registered" is the discovery queue's own success: a SKU AS400
            # knows and the catalogue didn't, now a row at UNKNOWN.
            good = res.get("action") in ("read", "written", "registered")
            # The reason carries the STEP's own answer, not just "working", and
            # that is the whole point of this field. On 11 sep the heartbeat said
            # `working` for hours while the counter sat at 17: a step was running
            # and failing before it read anything, and the only place that said
            # which of the four ways it failed was a log file on a Mac in Bay 2
            # with nobody in front of it. A number that does not move is not a
            # diagnosis.
            _note_gap(
                "working" if good else f"{res.get('action')}: {res.get('why') or res.get('sku')}",
                read=1 if good else 0,
            )
            # `is False` y no `not ...`: None significa «no se intentó el viaje
            # porque el paso salió mal, y el camino verificado de aquí abajo ES
            # el viaje». Tratarlo como fallo terminaría el hueco en cada
            # tropiezo, que es justo lo que esto viene a evitar.
            if res.get("returned") is False:
                # The terminal isn't back on the order search. Stop touching it;
                # the next cycle's bootstrap is what recovers.
                log.warning("auto-scan: SKU step didn't get home — pausing the SKU queue")
                _note_gap(f"didn't get home after {res.get('sku')}")
                return time.monotonic() - started
            if res["action"] in ("unavailable", "error"):
                return time.monotonic() - started
            # Un SKU que AS400 no tiene deja el terminal en el formulario de
            # búsqueda —su propia respuesta es esa pantalla— así que la
            # siguiente consulta sigue el camino rápido. Caminar al menú y
            # volver costaba 29 s por número muerto, y son un tercio.
            if good or res.get("on_search"):
                on_search = True
            else:
                # An `unknown` or a `mismatch` leaves us unsure of the screen.
                # One Cmd7 is not enough to trust it: walk the verified way home
                # before the next lookup, and verify that one.
                #
                # Al MENÚ, no a la búsqueda de órdenes. Lo siguiente es otro SKU
                # y `capture_stock_inquiry` entra desde el menú con un `2`;
                # caminar hasta Order Inquiry obligaba a teclear 3 para entrar y
                # F7 para salir otra vez — sale del menú para volver a entrar, y
                # cada paso de esos es una lectura de pantalla por AppleScript,
                # que es donde de verdad se va el tiempo (Rafael, 12 sep 2026:
                # «por qué retrasa tanto»). El viaje completo a casa sigue
                # siendo uno por hueco, en el `finally`.
                on_search = False
                try:
                    from as400_capture import return_to_menu

                    return_to_menu(_driver_for_sku_step())
                except Exception as e:  # noqa: BLE001
                    log.warning("auto-scan: could not recover after a %s (%s)", res["action"], e)
                    # The exception text carries the screens it saw; dropping it
                    # left the heartbeat saying the same sentence for three
                    # different jams.
                    _note_gap(f"lost the terminal after a {res['action']}: {e}")
                    return time.monotonic() - started
        log.info("auto-scan: SKU count cap reached after %d lookup(s)", done)
    except Exception:
        log.exception("auto-scan: SKU step crashed — the orders keep going")
    finally:
        # The full trip home, ONCE per gap. Each lookup only comes back to the
        # SEARCH form (home="search"), because the next one is typed there — but
        # the gap ends by handing the terminal back to the orders, and that is
        # the screen the scanner expects to find.
        if done:
            try:
                from as400_capture import return_to_order_search

                return_to_order_search(_driver_for_sku_step())
            except Exception as e:  # noqa: BLE001
                log.warning("auto-scan: the terminal didn't get home after the gap (%s)", e)
    return time.monotonic() - started


def _run_customer_gap() -> float:
    """Spend what is left of the gap on the dealers' records (customer_enrichment).

    After the catalogue, never instead of it (sku_enrichment.py: «bikes before
    customers»): it runs only when the SKU queue had nothing to do. Same gates,
    re-checked before EVERY account — the operator's keyboard, a manual «get
    orders now», a pending deploy — and the gap ends by walking the terminal
    back to the order search, whatever happened.

    Wrapped whole: a side errand may not take the scanner down with it.
    """
    started = time.monotonic()
    done = 0
    touched = False
    try:
        import auto_update
        import customer_enrichment as ce

        if not ce.enabled():
            return 0.0
        driver = _driver_for_sku_step()

        def someone_else_first() -> bool:
            # Checked before EVERY account.
            if not ce.enabled():
                _note_gap("customers: switched off")
                return True
            if _kick.is_set():
                _note_gap("orders requested")
                return True
            if _request.is_set():
                _note_gap("an order was asked for in PickD")
                return True
            if not ignoring_operator() and operator_idle_seconds() < IDLE_THRESHOLD_SEC:
                _note_gap("the operator is back")
                return True
            if auto_update.update_pending.is_set():
                _note_gap("an update is waiting")
                return True
            return False

        deadline = started + ce.gap_budget_sec()
        queue = None
        for _ in range(ce.max_per_gap()):
            if time.monotonic() >= deadline:
                _note_gap(f"customers: budget spent after {done}")
                break
            if someone_else_first():
                break
            if queue is None:
                queue = ce.fetch_queue()
            if not queue:
                _note_gap("customers: the queue is empty")
                break
            row = queue.pop(0)
            hold_awake()
            touched = True
            res = ce.run_customer_step(driver, row)
            done += 1
            good = res.get("action") in ("read", "written")
            _note_gap(
                f"customers: {res.get('action')} {res.get('account')}"
                + ("" if good else f" ({res.get('why')})"),
                read=1 if good else 0,
            )
            if res.get("action") in ("unavailable", "error"):
                break
    except Exception:
        log.exception("auto-scan: customer step crashed — the orders keep going")
    finally:
        if touched:
            try:
                from as400_capture import return_to_order_search

                return_to_order_search(_driver_for_sku_step())
            except Exception as e:  # noqa: BLE001
                log.warning("auto-scan: the terminal didn't get home after customers (%s)", e)
        let_sleep()
    return time.monotonic() - started


def as400_capture_mark_automated() -> None:
    import as400_capture
    import operator_sentinel

    as400_capture.mark_automated_thread()
    # A kicked pass is a person asking for it — the same person whose mouse just
    # clicked the button — so the brake yields to it.
    as400_capture.set_hands_off_check(
        lambda: operator_sentinel.hands_off() and not _manual_pass.is_set()
    )


_manual_pass = threading.Event()
_sku_driver = None


def _driver_for_sku_step():
    """The same kind of driver the captures use. Kept module-level so the step
    doesn't pay for a new one every gap."""
    global _sku_driver
    if _sku_driver is None:
        _sku_driver = MochaDriver()
    return _sku_driver


def _recover_unavailable(
    driver,
    *,
    bootstrap_fn=bootstrap_session,
    restart_fn=restart_as400_session,
    operator_allows_restart_fn=operator_allows_restart,
) -> None:
    """Attempt session recovery when scanner encounters 'unavailable'.

    First tries bootstrap_session(driver) as in main. Only if that fails with
    AS400Disconnected or AS400SessionClosed (truly dead session) and auto-restart
    conditions are met, attempts restart_as400_session(driver).
    Any other exception from bootstrap_session raises directly without Cmd+N.
    Rafael, 11 oct 2026.
    """
    try:
        bootstrap_fn(driver)
    except (AS400Disconnected, AS400SessionClosed) as boot_err:
        dead_screen = getattr(boot_err, "screen", None)
        can_restart = (
            auto_restart_enabled()
            and driver is not None
            and hasattr(driver, "new_window")
            and not is_restart_backing_off()
            and not session_keeper.blocks_restart(dead_screen)
            and operator_allows_restart_fn()
        )
        if can_restart:
            try:
                restart_fn(driver, dead_screen=dead_screen)
                record_restart_success()
                keep_restart_screen("loop", "ok", raw=dead_screen)
            except Exception as restart_err:
                record_restart_failure()
                keep_restart_screen("loop", f"fail: {restart_err}", raw=dead_screen)
                raise restart_err from boot_err
        else:
            if is_restart_backing_off():
                log.info(
                    "auto-scan: restart backing off (%.0fs remaining) — skipping Cmd+N",
                    restart_cooldown_remaining(),
                )
            elif not operator_allows_restart_fn():
                log.info("auto-scan: operator active on Mac — skipping Cmd+N")
            raise


def _loop() -> None:
    # The brake in as400_capture only applies to the thread that marks itself.
    as400_capture_mark_automated()
    log.info(
        "auto-scanner started (from #%s) — first capture in %.0fs",
        scanned_store.next_scan_number(),
        SCAN_INITIAL_DELAY_SEC,
    )
    _interruptible_wait(SCAN_INITIAL_DELAY_SEC, wake_on_request=False)
    driver = None
    paused_since = None
    # How long the AS400 has been unreachable, and whether we've said so loudly.
    _unavailable_since = None
    _unavailable_shouted = False
    _operator_since = None
    while not _stop.is_set():
        # Pause while the operator is actively using the computer, or while a manual
        # capture holds the lock — never fight the human for the keyboard. A manual
        # kick skips the activity gate: the operator asked for this pass explicitly.
        if operator_idle_seconds() < IDLE_THRESHOLD_SEC and not _kick.is_set():
            if paused_since is None:
                paused_since = time.monotonic()
            import operator_sentinel

            left = operator_sentinel.emergency_remaining()
            if left > 0:
                _note_gap(
                    "stopped by the operator (Delete ×2) — "
                    + (f"{left:.0f} s left" if left < 120 else f"{left / 60:.0f} min left")
                )
            # Una petición de PickD tampoco teclea con alguien en Bay 2: espera,
            # y el board lo dice con `operator_seen_at` del latido.
            _interruptible_wait(IDLE_POLL_SEC, wake_on_request=False)
            continue
        if paused_since is not None:
            # Measurement (plan F0): how much of the day the scanner spends yielding
            # the keyboard is the other half of "why did that order take so long to
            # show up". One line per pause, not one per poll.
            log.info(
                "auto-scan: resumed after %.0fs paused (the operator was on the keyboard)",
                time.monotonic() - paused_since,
            )
            paused_since = None
        if not capture_lock.acquire(blocking=False):
            # Keep a pending kick armed while the manual capture finishes, but
            # poll faster so the kicked pass starts right after it.
            _stop.wait(0.5 if _kick.is_set() else IDLE_POLL_SEC)
            continue
        manual = _kick.is_set()
        _kick.clear()  # this pass consumes the manual trigger
        # Una petición de PickD va antes que el barrido (antes que las apartadas
        # y que el cursor). Un «get orders now» de Bay 2 va antes que ella: es
        # alguien sentado ahí pidiendo el barrido, y la petición sigue en cola.
        req = None if manual else _take_request()

        wait = NOT_FOUND_WAIT_SEC
        # Ligada ANTES del try: `_paced` la lee fuera de el, y si
        # `run_scan_step` revienta en la primera vuelta un NameError ahi
        # no seria una espera larga sino el hilo del escaner muerto.
        action = "error"
        gap_spent = 0.0
        try:
            if driver is None:
                driver = MochaDriver()
            if manual:
                _manual_pass.set()
            try:
                res = serve_request(req, driver) if req is not None else run_scan_step(driver)
            finally:
                _manual_pass.clear()
            action = res["action"]
            wait = _wait_for(action)
            # Health beacon: separated from automatic recovery so a post-Invalid
            # blocked/failed step (action="incomplete", as400_ok=False) still marks
            # the AS400 unhealthy instead of resetting the outage beacon.
            as400_ok = res.get("as400_ok", action != "unavailable")
            note_as400(as400_ok, res.get("as400_parked") if not as400_ok else None)
            if as400_ok:
                _unavailable_since = None
                _unavailable_shouted = False
                _operator_since = None
            if action == "unavailable":
                # Is somebody using it, or is it stuck? Unsticking a person's
                # screen is how the watcher ends up taking the terminal back
                # every few seconds; waiting out a real jam costs nothing but
                # time. Ask the screen before reaching for F6·F6·F7.
                parked = None
                try:
                    parked = classify_screen(driver.copy_screen())
                except Exception:  # noqa: BLE001 — can't read it, treat as stuck
                    parked = None
                note_as400(False, parked)
                # …pero sólo si hay alguien. El cronómetro contaba desde que
                # NOSOTROS vimos la pantalla, y la ráfaga del catálogo termina
                # justamente en una pantalla de stock — así que el watchdog se
                # apartaba diez minutos por su propio trabajo. Medido el 12 sep:
                # 33 SKUs en siete minutos (283/hora) y después 26 minutos de
                # nada, una y otra vez.
                #
                # La pregunta no es «cuánto lleva ahí esa pantalla» sino «¿tocó
                # alguien el teclado?», y esa ya tiene respuesta:
                # `operator_idle_seconds` recuerda el último evento que NO fue
                # nuestro. Es la cuarta casa de la misma lección.
                idle_now = operator_idle_seconds()
                if (
                    parked in OPERATOR_SCREENS
                    and idle_now < operator_hold_sec(parked)
                    and not ignoring_operator()
                ):
                    if _operator_since is None:
                        _operator_since = time.monotonic()
                        log.info(
                            "auto-scan: somebody is on %s (idle %.0fs) — standing down",
                            parked,
                            idle_now,
                        )
                    _kick.clear()
                    _interruptible_wait(IDLE_POLL_SEC, wake_on_request=False)
                    continue
                if _operator_since is not None:
                    log.info("auto-scan: taking the terminal back (idle %.0fs)", idle_now)
                _operator_since = None
                # Try to (re)connect; if it works, retry promptly next iteration.
                try:
                    _recover_unavailable(driver)
                    wait = FOUND_NEXT_DELAY_SEC
                    note_as400(True)
                    _unavailable_since = None
                except Exception as e:
                    # A stuck terminal used to log at INFO — the same level as
                    # "that order doesn't exist yet" — every five minutes, for
                    # as long as it took somebody to notice. On 2026-09-08 that
                    # was 36 minutes of a working day, and on a Friday evening
                    # it would have been the weekend. After UNAVAILABLE_LOUD_SEC
                    # it says so at ERROR, once, naming what a person has to do.
                    if _unavailable_since is None:
                        _unavailable_since = time.monotonic()
                        log.info("auto-scan: AS400 not ready (%s)", e)
                    else:
                        stuck = time.monotonic() - _unavailable_since
                        if stuck >= UNAVAILABLE_LOUD_SEC and not _unavailable_shouted:
                            _unavailable_shouted = True
                            log.error(
                                "auto-scan: the AS400 has been unreachable for %.0f min and "
                                "nothing has been captured in that time. A person has to open "
                                "the session in Mocha. (%s)",
                                stuck / 60,
                                e,
                            )
                        else:
                            log.info("auto-scan: AS400 not ready for %.0f min (%s)", stuck / 60, e)
            elif action == "not_found":
                # No order yet. Instead of sleeping twenty minutes, spend that
                # time on the catalogue and then ASK AGAIN (Rafael, 2026-09-08:
                # "en ningún momento quiero al watchdog lazy, aprovechemos el
                # acceso al AS400").
                #
                # The work REPLACES the wait rather than fitting inside it: the
                # scanner used to work five minutes and then sleep fifteen more
                # for nothing. Now the loop is work → check for orders → if none,
                # work again; and when an order does turn up it captures orders
                # at the usual pace until they run out, then comes back here.
                #
                # A side effect worth having: orders are found four times sooner,
                # because the terminal is asked every budget instead of every
                # twenty minutes.
                spent = gap_spent = _run_sku_gap()
                if spent < MIN_WORK_TO_SKIP_WAIT_SEC:
                    # Nothing for the catalogue: the dealers' records get the gap.
                    spent = gap_spent = spent + _run_customer_gap()
                if spent >= MIN_WORK_TO_SKIP_WAIT_SEC:
                    wait = FOUND_NEXT_DELAY_SEC  # the waiting already happened, usefully
                    log.info(
                        "auto-scan: not_found on #%s — spent %.0fs on the catalogue, "
                        "asking again now",
                        res["number"],
                        spent,
                    )
                else:
                    # Nothing to work on (queue empty, or the feature is off):
                    # the old pacing is still the right one, or we would ask the
                    # AS400 for the same missing order every few seconds.
                    log.info("auto-scan: %s on #%s (waiting %.0fs)", action, res["number"], wait)
            elif action == "captured":
                log.info("auto-scan: cached order #%s", res["number"])
            else:
                log.info("auto-scan: %s on #%s (waiting %.0fs)", action, res["number"], wait)
        except Exception:
            log.exception("auto-scan step crashed")
            wait = UNAVAILABLE_WAIT_SEC
        finally:
            capture_lock.release()

        wait = _paced(action, wait, gap_spent)
        # Una petición nueva despierta la espera de un not_found o de una orden
        # capturada; la de un terminal caído o a medias, no.
        _interruptible_wait(
            wait, wake_on_request=action not in ("unavailable", "incomplete", "error")
        )


def _paced(action: str, wait: float, gap_spent: float = 0.0) -> float:
    """Recorta la espera del bucle de órdenes mientras el catálogo es el trabajo,
    y —pase lo que pase— deja dicho en el latido por qué no se está leyendo.

    Lo segundo es la mitad importante. `_note_gap` sólo se llamaba desde dentro
    de la ráfaga, así que una parada FUERA de ella dejaba el latido diciendo
    «working» durante veinticinco minutos: el 13 sep tuve que deducir de las
    marcas de tiempo de `sku_metadata` lo que este campo existe para decir. Una
    espera es un motivo tan válido como un fallo.
    """
    try:
        import sku_enrichment

        # `gap_spent`: el recorte se gano porque habia 1.400 SKUs en cola. Cuando
        # la cola se vacia esa razon desaparece y lo unico que queda es
        # preguntarle al AS400 por el mismo numero inexistente cada treinta
        # segundos — cuarenta veces mas a menudo que antes, para nada. El mismo
        # umbral que ya usa el bucle para decidir si «la espera ya ocurrio».
        worked = gap_spent >= MIN_WORK_TO_SKIP_WAIT_SEC
        if worked and sku_enrichment.catalogue_first() and wait > CATALOGUE_MAX_WAIT_SEC:
            log.info(
                "auto-scan: %s — %.0fs recortados a %.0fs (modo catálogo)",
                action,
                wait,
                CATALOGUE_MAX_WAIT_SEC,
            )
            wait = CATALOGUE_MAX_WAIT_SEC
        # Una relectura pedida desde PickD con códigos pendientes tampoco espera
        # los veinte minutos de «not_found» (Rafael, 9 nov 2026: 19 S/D perdidas
        # en cola y el hueco siguiente a 20 min). Se apaga sola: cada código
        # termina en MAX_TRIES y `next_code()` vuelve None. Sólo «not_found»: un
        # AS400 caído o una captura a medias conservan su pausa.
        if action == "not_found" and wait > CATALOGUE_MAX_WAIT_SEC:
            import stock_reread

            if stock_reread.next_code():
                log.info(
                    "auto-scan: %s — %.0fs recortados a %.0fs (relectura pendiente)",
                    action,
                    wait,
                    CATALOGUE_MAX_WAIT_SEC,
                )
                wait = CATALOGUE_MAX_WAIT_SEC
    except Exception:  # noqa: BLE001 — el recorte es un lujo, la espera no
        log.exception("auto-scan: no se pudo recortar la espera")
    if wait > FOUND_NEXT_DELAY_SEC:
        # Sin pisar lo que dijo la rafaga. La primera version escribia solo la
        # espera, y a las tres horas el latido repetia «not_found: esperando 30s»
        # mientras la cola llevaba media hora vacia y el campo no lo decia: el
        # mismo agujero que este cambio venia a tapar, movido un metro.
        base = (_gap_state.get("reason") or "").split(" · ")[0]
        _note_gap(
            f"{base} · {action}: esperando {wait:.0f}s"
            if base
            else f"{action}: esperando {wait:.0f}s"
        )
    return wait


def start_auto_scanner() -> None:
    """Start the background auto-scanner thread (idempotent). Gated by AUTO_SCAN."""
    global _thread
    if os.getenv("AUTO_SCAN", "1") not in ("1", "true", "True", "yes"):
        log.info("auto-scanner disabled (AUTO_SCAN is off)")
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    import operator_sentinel

    operator_sentinel.start()
    _thread = threading.Thread(target=_loop, daemon=True, name="auto-scanner")
    _thread.start()

    from as400_capture import MochaDriver

    session_keeper.start(
        _stop,
        capture_lock,
        operator_present=lambda: (
            not ignoring_operator() and operator_idle_seconds() < IDLE_THRESHOLD_SEC
        ),
        make_driver=MochaDriver,
        hooks={
            "mark_automated": as400_capture_mark_automated,
            "note_gap": _note_gap,
            "note_as400": note_as400,
            # A session taken back is work waiting: wake the loop from its
            # «unavailable» wait instead of leaving PickD's requests for 5 min.
            "wake": _kick.set,
        },
    )


def stop_auto_scanner() -> None:
    _stop.set()
