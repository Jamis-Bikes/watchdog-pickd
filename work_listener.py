"""
work_listener.py — Background Postgres LISTEN on `bay2_work` during NY daytime hours.

Instead of hitting `bay2_poll_work` over PostgREST every 10 s (mostly empty),
this thread holds a single session-mode pooler connection (port 5432, role
`bay2_watcher`) during Mon–Fri 06:00–19:00 New York time and wakes `door.py`
whenever Postgres emits `NOTIFY bay2_work`.

Design notes:
- Outside NY daytime hours the connection is closed; `door.py` keeps its 300 s
  off-hours cadence.
- After `LISTEN bay2_work` is confirmed on a new connection, the listener wakes
  `door.py` once so anything queued while disconnected is drained right away.
- While disconnected or without `BAY2_WATCHER_DB_URL` / `psycopg`, `listening()`
  is False and `door.py` stays on its regular polling interval.
- The URL and password are never written to logs.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger("pickd-work-listener")

CHANNEL = "bay2_work"
DEFAULT_CA_CERT_PATH = Path(__file__).resolve().parent / "certs" / "prod-ca-2021.crt"
BACKOFF_INITIAL_SEC = 1.0
BACKOFF_MAX_SEC = 60.0
BACKOFF_RESET_SEC = 60.0
NOTIFY_TIMEOUT_SEC = 5.0
QUERY_TIMEOUT_SEC = 5.0
KEEPALIVE_PING_SEC = 180.0
OFFHOURS_CHECK_SEC = 60.0
STOP_JOIN_TIMEOUT_SEC = 5.0


def db_url() -> str | None:
    raw = os.getenv("BAY2_WATCHER_DB_URL")
    if not raw:
        return None
    val = raw.strip()
    return val or None


def ca_cert_path() -> Path:
    raw = os.getenv("BAY2_WATCHER_SSLROOTCERT")
    if raw and raw.strip():
        return Path(raw.strip())
    return DEFAULT_CA_CERT_PATH


def ping_sec() -> float:
    return max(30.0, float(os.getenv("BAY2_WATCHER_PING_SEC", str(KEEPALIVE_PING_SEC))))


def query_timeout_sec() -> float:
    return max(1.0, float(os.getenv("BAY2_WATCHER_QUERY_TIMEOUT_SEC", str(QUERY_TIMEOUT_SEC))))


def backoff_delay(attempt: int) -> float:
    """Exponential reconnect backoff: 1, 2, 4, 8, 16, 32, 60, 60... seconds."""
    return min(BACKOFF_MAX_SEC, BACKOFF_INITIAL_SEC * (2 ** max(0, attempt - 1)))


def _import_psycopg():
    try:
        import psycopg

        return psycopg
    except ImportError:
        return None


def _classify_error(exc: Exception) -> str:
    """Return a closed-set safe diagnosis without echoing any libpq or URL text."""
    name = type(exc).__name__
    if isinstance(exc, FileNotFoundError):
        return "missing ca cert"
    if isinstance(exc, TimeoutError) or name == "ConnectionTimeout":
        return "timeout"
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate in ("28P01", "28000"):
        return "auth failed"
    lower = str(exc).lower()
    if "timeout" in lower or "timed out" in lower:
        return "timeout"
    if (
        "password authentication failed" in lower
        or "authentication failed" in lower
        or "no password supplied" in lower
        or "fe_sendauth" in lower
    ):
        return "auth failed"
    if any(tok in lower for tok in ("ssl", "certificate", "tls", "verify")):
        return "tls/ssl error"
    if any(
        tok in lower
        for tok in (
            "could not translate host name",
            "name or service not known",
            "nodename nor servname",
            "temporary failure in name resolution",
            "getaddrinfo",
        )
    ):
        return "dns error"
    if "connection refused" in lower:
        return "connection refused"
    if any(
        tok in lower
        for tok in ("network is unreachable", "no route to host", "host is unreachable")
    ):
        return "network unreachable"
    if name == "ProgrammingError" or any(
        tok in lower
        for tok in (
            "invalid percent-encoded",
            "invalid uri",
            "invalid port",
            "invalid connection option",
            'missing "="',
        )
    ):
        return "invalid connection config"
    if any(
        tok in lower
        for tok in (
            "server closed the connection",
            "connection reset",
            "broken pipe",
            "consuming input failed",
            "closed",
            "eof",
        )
    ):
        return "connection closed"
    return "connection error"


def _safe_error(exc: Exception) -> str:
    """Format an exception using only its class name and a safe category label."""
    return f"{type(exc).__name__} ({_classify_error(exc)})"


def _close_quietly(conn) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def _conn_fileno(conn) -> int | None:
    fileno = getattr(conn, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except Exception:  # noqa: BLE001
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _shutdown_fd(fd: int | None) -> None:
    """Shutdown a duplicated copy of `fd` so any blocked recv/select unblocks immediately."""
    if fd is None or fd < 0:
        return
    dup_fd: int | None = None
    sock: socket.socket | None = None
    try:
        dup_fd = os.dup(fd)
        try:
            sock = socket.socket(fileno=dup_fd)
        except OSError:
            # Some platforms cannot infer address family from a duplicated fd.
            for family in (socket.AF_INET, socket.AF_INET6):
                try:
                    sock = socket.socket(family, socket.SOCK_STREAM, fileno=dup_fd)
                    break
                except OSError:
                    continue
        if sock is not None:
            dup_fd = None  # socket now owns dup_fd
            sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        elif dup_fd is not None:
            try:
                os.close(dup_fd)
            except OSError:
                pass


class _Stopped(Exception):
    """Internal signal when shutdown interrupts a bounded query/wait."""


def _poll_notifies(conn, timeout_sec: float, stop_event: threading.Event) -> bool:
    received = False
    for n in conn.notifies(timeout=timeout_sec, stop_after=1):
        if getattr(n, "channel", CHANNEL) == CHANNEL:
            received = True
        if stop_event.is_set():
            break
    return received


def default_connect(url: str, cert_path: Path):
    if not cert_path.is_file():
        raise FileNotFoundError(f"CA cert not found: {cert_path}")
    pg = _import_psycopg()
    if pg is None:
        raise RuntimeError("psycopg is not installed")
    return pg.connect(
        url,
        autocommit=True,
        prepare_threshold=None,
        sslmode="verify-full",
        sslrootcert=str(cert_path),
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
        connect_timeout=10,
        application_name="watchdog-pickd-bay2",
    )


def _default_is_daytime(now: datetime) -> bool:
    import door

    return door.is_daytime_ny(now)


def _offhours_sleep_sec(now: datetime, max_sec: float) -> float:
    import door

    return max(0.5, min(max_sec, door._until_open(max_sec, now)))


class WorkListener:
    """Manages one LISTEN `bay2_work` connection with NY-hours gating and backoff."""

    def __init__(
        self,
        *,
        url: str,
        cert_path: Path,
        connect_fn: Callable[[str, Path], object] | None = None,
        is_daytime_fn: Callable[[datetime], bool] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        wait_fn: Callable[[float], object] | None = None,
        on_wake: Callable[[], None] | None = None,
        notify_event: threading.Event | None = None,
        notify_timeout_sec: float = NOTIFY_TIMEOUT_SEC,
        query_timeout_sec: float | None = None,
        ping_interval_sec: float | None = None,
        backoff_reset_sec: float = BACKOFF_RESET_SEC,
        offhours_check_sec: float = OFFHOURS_CHECK_SEC,
    ) -> None:
        self._url = url
        self._cert_path = cert_path
        self._connect_fn = connect_fn or default_connect
        self._is_daytime_fn = is_daytime_fn or _default_is_daytime
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._stop = threading.Event()
        self._wait_fn = wait_fn or self._stop.wait
        self._on_wake = on_wake
        self.notify_event = notify_event if notify_event is not None else threading.Event()
        self._notify_lock = threading.Lock()
        self._listening = threading.Event()
        self._notify_timeout_sec = notify_timeout_sec
        self._query_timeout_sec = query_timeout_sec
        self._ping_interval_sec = ping_interval_sec
        self._backoff_reset_sec = backoff_reset_sec
        self._offhours_check_sec = offhours_check_sec
        self._conn_lock = threading.Lock()
        self._active_conn = None
        self._active_fd: int | None = None

    def listening(self) -> bool:
        return self._listening.is_set()

    def wait(self, timeout: float) -> bool:
        return self.notify_event.wait(timeout)

    def has_pending_notify(self) -> bool:
        return self.notify_event.is_set()

    def consume_notify(self) -> bool:
        with self._notify_lock:
            if not self.notify_event.is_set():
                return False
            self.notify_event.clear()
            return True

    def stop(self) -> None:
        self._stop.set()
        self._abort_active_conn()

    def _wake(self) -> None:
        cb = self._on_wake
        if cb is None:
            return
        try:
            cb()
        except Exception:  # noqa: BLE001
            log.debug("work_listener: wake callback failed", exc_info=True)

    def _signal_notify(self) -> None:
        with self._notify_lock:
            self.notify_event.set()
        self._wake()

    def _set_active_conn(self, conn) -> None:
        fd = _conn_fileno(conn)
        with self._conn_lock:
            self._active_conn = conn
            self._active_fd = fd

    def _clear_active_conn(self) -> None:
        with self._conn_lock:
            self._active_conn = None
            self._active_fd = None

    def _abort_active_conn(self) -> None:
        with self._conn_lock:
            conn = self._active_conn
            fd = self._active_fd
        if fd is not None:
            _shutdown_fd(fd)
        elif conn is not None:
            _close_quietly(conn)

    def _run_bounded(self, fn: Callable[[], object], timeout_sec: float):
        """Run a blocking DB call with a real wall-clock deadline and abort on hang."""
        done = threading.Event()
        result: list[object] = []
        error: list[BaseException] = []

        def _worker() -> None:
            try:
                result.append(fn())
            except BaseException as exc:  # noqa: BLE001
                error.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=_worker, daemon=True, name="work-listener-io")
        t.start()

        deadline = time.monotonic() + max(0.01, timeout_sec)
        while not done.is_set():
            if self._stop.is_set():
                self._abort_active_conn()
                done.wait(0.2)
                raise _Stopped()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._abort_active_conn()
                done.wait(0.2)
                if self._stop.is_set():
                    raise _Stopped()
                raise TimeoutError("query timed out")
            done.wait(min(0.05, remaining))

        if error:
            raise error[0]
        return result[0] if result else None

    def _set_listening(self, active: bool, *, wake_on_drop: bool) -> None:
        if active:
            self._listening.set()
            return
        was = self._listening.is_set()
        self._listening.clear()
        if was and wake_on_drop:
            self._wake()

    def run(self, *, max_cycles: int | None = None) -> None:
        attempt = 0
        cycles = 0
        while not self._stop.is_set():
            if max_cycles is not None and cycles >= max_cycles:
                break
            cycles += 1

            now = self._now_fn()
            if not self._is_daytime_fn(now):
                attempt = 0
                self._set_listening(False, wake_on_drop=False)
                self._wait_fn(_offhours_sleep_sec(now, self._offhours_check_sec))
                continue

            conn = None
            was_listening = False
            connected_at: float | None = None
            try:
                conn = self._connect_fn(self._url, self._cert_path)
                self._set_active_conn(conn)
                if self._stop.is_set():
                    break
                q_timeout = (
                    self._query_timeout_sec
                    if self._query_timeout_sec is not None
                    else query_timeout_sec()
                )
                self._run_bounded(lambda: conn.execute(f"LISTEN {CHANNEL}"), q_timeout)
                if self._stop.is_set():
                    break
                was_listening = True
                connected_at = self._monotonic_fn()
                self._set_listening(True, wake_on_drop=False)
                log.info("work_listener: listening on %s", CHANNEL)
                # LISTEN is confirmed: wake the door once to drain anything missed.
                self._signal_notify()
                last_ping = connected_at
                ping_interval = (
                    self._ping_interval_sec if self._ping_interval_sec is not None else ping_sec()
                )

                while not self._stop.is_set():
                    if not self._is_daytime_fn(self._now_fn()):
                        log.info(
                            "work_listener: outside NY daytime hours — closing LISTEN connection"
                        )
                        was_listening = False
                        break

                    received = bool(
                        self._run_bounded(
                            lambda: _poll_notifies(conn, self._notify_timeout_sec, self._stop),
                            self._notify_timeout_sec + q_timeout,
                        )
                    )
                    if self._stop.is_set():
                        was_listening = False
                        break

                    now_mono = self._monotonic_fn()
                    if (
                        attempt > 0
                        and connected_at is not None
                        and (now_mono - connected_at) >= self._backoff_reset_sec
                    ):
                        attempt = 0

                    if received:
                        last_ping = now_mono
                        self._signal_notify()
                        continue

                    if (now_mono - last_ping) >= ping_interval:
                        self._run_bounded(lambda: conn.execute("SELECT 1"), q_timeout)
                        last_ping = now_mono
            except _Stopped:
                was_listening = False
                break
            except Exception as exc:  # noqa: BLE001 — listener outlives any connection error
                if self._stop.is_set():
                    was_listening = False
                    break
                if (
                    connected_at is not None
                    and (self._monotonic_fn() - connected_at) >= self._backoff_reset_sec
                ):
                    attempt = 0
                attempt += 1
                delay = backoff_delay(attempt)
                safe = _safe_error(exc)
                (log.warning if attempt <= 3 else log.error)(
                    "work_listener: connection failed (%s) — retry #%d in %.0fs",
                    safe,
                    attempt,
                    delay,
                )
                self._set_listening(False, wake_on_drop=was_listening)
                was_listening = False
                self._clear_active_conn()
                _close_quietly(conn)
                conn = None
                if not self._stop.is_set():
                    self._wait_fn(delay)
            finally:
                self._set_listening(False, wake_on_drop=was_listening and not self._stop.is_set())
                self._clear_active_conn()
                _close_quietly(conn)


# ── module-level singleton used by door.py ───────────────────────────────────

notify_event = threading.Event()
_listener: WorkListener | None = None
_thread: threading.Thread | None = None
_logged_disabled: str | None = None
_state_lock = threading.Lock()


def listening() -> bool:
    return _listener.listening() if _listener is not None else False


def wait(timeout: float) -> bool:
    return notify_event.wait(timeout)


def has_pending_notify() -> bool:
    return _listener.has_pending_notify() if _listener is not None else notify_event.is_set()


def consume_notify() -> bool:
    if _listener is not None:
        return _listener.consume_notify()
    with _state_lock:
        if not notify_event.is_set():
            return False
        notify_event.clear()
        return True


def _log_disabled_once(reason: str, msg: str, *args) -> None:
    global _logged_disabled
    if _logged_disabled != reason:
        log.info(msg, *args)
        _logged_disabled = reason


def start_listener(*, on_wake: Callable[[], None] | None = None) -> bool:
    """Start the background LISTEN thread if configured and `psycopg` is available."""
    global _listener, _thread, _logged_disabled
    with _state_lock:
        if _thread is not None and _thread.is_alive():
            if _listener is not None and _listener._stop.is_set():
                log.warning("work_listener: previous thread is still stopping — skipping start")
                return False
            if on_wake is not None and _listener is not None:
                _listener._on_wake = on_wake
            return True

        url = db_url()
        if not url:
            _log_disabled_once(
                "missing_url",
                "work_listener: BAY2_WATCHER_DB_URL not set — polling mode unchanged",
            )
            return False

        if _import_psycopg() is None:
            _log_disabled_once(
                "missing_psycopg",
                "work_listener: psycopg not installed — polling mode unchanged",
            )
            return False

        cert = ca_cert_path()
        if not cert.is_file():
            _log_disabled_once(
                "missing_cert",
                "work_listener: CA cert %s missing — polling mode unchanged",
                cert,
            )
            return False

        _logged_disabled = None
        _listener = WorkListener(
            url=url,
            cert_path=cert,
            on_wake=on_wake,
            notify_event=notify_event,
        )
        _thread = threading.Thread(target=_listener.run, daemon=True, name="work-listener")
        _thread.start()
        return True


def stop_listener(*, timeout: float = STOP_JOIN_TIMEOUT_SEC) -> bool:
    """Signal the listener thread to stop and wait up to `timeout` seconds for exit.

    Keeps `_thread` while it is still alive so an immediate `start_listener()` cannot
    open a second concurrent session. Returns True once stopped.
    """
    global _listener, _thread
    with _state_lock:
        listener = _listener
        thread = _thread
    if listener is not None:
        listener.stop()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=timeout)
    with _state_lock:
        stopped = thread is None or not thread.is_alive()
        if stopped:
            if listener is not None:
                listener._listening.clear()
            if _thread is thread:
                _thread = None
            if _listener is listener:
                _listener = None
        else:
            log.warning("work_listener: thread did not stop within %.1fs", timeout)
        return stopped


def _reset_for_tests() -> None:
    global _listener, _thread, _logged_disabled
    stop_listener(timeout=2.0)
    with _state_lock:
        notify_event.clear()
        _listener = None
        _thread = None
        _logged_disabled = None
