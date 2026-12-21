"""Tests for `work_listener.py` (no network or real Postgres)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import work_listener
from work_listener import WorkListener

NY = ZoneInfo("America/New_York")
DAY_UTC = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)  # Mon 10:00 NY
FAKE_URL = (
    "postgresql://bay2_watcher:s3cr3t-pw-987@aws-0-us-east-1.pooler.supabase.com:5432/postgres"
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    work_listener._reset_for_tests()
    monkeypatch.delenv("BAY2_WATCHER_DB_URL", raising=False)
    monkeypatch.delenv("BAY2_WATCHER_SSLROOTCERT", raising=False)
    monkeypatch.delenv("BAY2_WATCHER_PING_SEC", raising=False)
    yield
    work_listener._reset_for_tests()


class FakeConn:
    def __init__(self, *, events=None, execute_fn=None, notifies_fn=None, on_close=None):
        self.events = events if events is not None else []
        self._execute_fn = execute_fn
        self._notifies_fn = notifies_fn
        self._on_close = on_close
        self.executed: list[str] = []
        self.closed = False

    def execute(self, sql: str):
        self.executed.append(sql)
        self.events.append(sql)
        if self._execute_fn is not None:
            return self._execute_fn(sql)
        return None

    def notifies(self, *, timeout=None, stop_after=None):
        if self._notifies_fn is not None:
            return self._notifies_fn(timeout=timeout, stop_after=stop_after)
        return iter(())

    def close(self):
        self.closed = True
        self.events.append("close")
        if self._on_close is not None:
            self._on_close()


def test_does_not_start_without_db_url_and_logs_once(caplog):
    caplog.set_level(logging.INFO, logger="pickd-work-listener")

    assert work_listener.start_listener() is False
    assert work_listener.start_listener() is False
    assert work_listener.listening() is False

    msgs = [r.message for r in caplog.records if "BAY2_WATCHER_DB_URL" in r.message]
    assert len(msgs) == 1


def test_does_not_start_without_psycopg_and_logs_once(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pickd-work-listener")
    monkeypatch.setenv("BAY2_WATCHER_DB_URL", FAKE_URL)
    monkeypatch.setattr(work_listener, "_import_psycopg", lambda: None)

    assert work_listener.start_listener() is False
    assert work_listener.start_listener() is False
    assert work_listener.listening() is False

    msgs = [r.message for r in caplog.records if "psycopg not installed" in r.message]
    assert len(msgs) == 1


def test_does_not_start_when_ca_cert_missing(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="pickd-work-listener")
    monkeypatch.setenv("BAY2_WATCHER_DB_URL", FAKE_URL)
    monkeypatch.setattr(work_listener, "_import_psycopg", lambda: object())
    monkeypatch.setenv("BAY2_WATCHER_SSLROOTCERT", str(tmp_path / "does-not-exist.crt"))

    assert work_listener.start_listener() is False
    assert work_listener.start_listener() is False
    assert work_listener.listening() is False

    msgs = [r.message for r in caplog.records if "CA cert" in r.message]
    assert len(msgs) == 1


def test_bundled_ca_cert_is_valid_pem_and_default_connect_uses_verify_full(monkeypatch):
    cert = work_listener.DEFAULT_CA_CERT_PATH
    text = cert.read_text(encoding="utf-8")
    assert "-----BEGIN CERTIFICATE-----" in text
    assert "-----END CERTIFICATE-----" in text

    calls = []

    class FakePsycopg:
        @staticmethod
        def connect(url, **kwargs):
            calls.append((url, kwargs))
            return "fake-conn"

    monkeypatch.setattr(work_listener, "_import_psycopg", lambda: FakePsycopg)

    conn = work_listener.default_connect(FAKE_URL, cert)
    assert conn == "fake-conn"
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == FAKE_URL
    assert kwargs["autocommit"] is True
    assert kwargs["prepare_threshold"] is None
    assert kwargs["sslmode"] == "verify-full"
    assert kwargs["sslrootcert"] == str(cert)
    assert kwargs["keepalives"] == 1


@pytest.mark.parametrize(
    "ny_dt",
    [
        datetime(2026, 12, 12, 12, 0, tzinfo=NY),  # Saturday
        datetime(2026, 12, 13, 12, 0, tzinfo=NY),  # Sunday
        datetime(2026, 12, 14, 5, 59, tzinfo=NY),  # Mon before 06:00
        datetime(2026, 12, 14, 19, 0, tzinfo=NY),  # Mon at 19:00
    ],
)
def test_offhours_never_connects(ny_dt):
    connects = []
    waits = []
    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=lambda u, c: connects.append((u, c)),
        now_fn=lambda: ny_dt.astimezone(timezone.utc),
        wait_fn=lambda d: waits.append(d),
    )

    listener.run(max_cycles=1)

    assert connects == []
    assert listener.listening() is False
    assert len(waits) == 1 and 0.5 <= waits[0] <= 60.0


def test_closes_connection_when_leaving_ny_daytime():
    times = iter(
        [
            datetime(2026, 12, 14, 18, 59, tzinfo=NY).astimezone(timezone.utc),
            datetime(2026, 12, 14, 18, 59, tzinfo=NY).astimezone(timezone.utc),
            datetime(2026, 12, 14, 19, 0, tzinfo=NY).astimezone(timezone.utc),
        ]
    )
    current = datetime(2026, 12, 14, 19, 0, tzinfo=NY).astimezone(timezone.utc)

    def now_fn():
        nonlocal current
        current = next(times, current)
        return current

    conns: list[FakeConn] = []
    wakes: list[bool] = []
    listener_ref: list[WorkListener] = []

    def connect_fn(url, cert):
        c = FakeConn()
        conns.append(c)
        return c

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=now_fn,
        monotonic_fn=lambda: 0.0,
        wait_fn=lambda d: None,
        on_wake=lambda: wakes.append(listener_ref[0].listening()),
    )
    listener_ref.append(listener)

    listener.run(max_cycles=1)

    assert len(conns) == 1
    assert conns[0].closed is True
    assert listener.listening() is False
    # Only the initial wake right after LISTEN confirmed — no drop wake on planned close.
    assert wakes == [True]


def test_listen_confirmed_before_first_drain_and_notify_wakes_door():
    events: list[str] = []
    listener_ref: list[WorkListener] = []
    batches = iter(
        [
            # Burst of two notifications delivered in the same packet → one wake.
            [
                SimpleNamespace(channel="bay2_work", payload="as400_captures"),
                SimpleNamespace(channel="bay2_work", payload="as400_order_requests"),
            ],
            [SimpleNamespace(channel="bay2_work", payload="app_flags")],
        ]
    )

    def notifies_fn(*, timeout=None, stop_after=None):
        assert stop_after == 1
        try:
            return iter(next(batches))
        except StopIteration:
            listener_ref[0].stop()
            return iter(())

    def connect_fn(url, cert):
        events.append("connect")
        return FakeConn(events=events, notifies_fn=notifies_fn)

    def on_wake():
        events.append(f"wake(listening={listener_ref[0].listening()})")

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=lambda: DAY_UTC,
        monotonic_fn=lambda: 10.0,
        wait_fn=lambda d: None,
        on_wake=on_wake,
    )
    listener_ref.append(listener)

    listener.run(max_cycles=1)

    assert events[:3] == ["connect", "LISTEN bay2_work", "wake(listening=True)"]
    assert events.count("wake(listening=True)") == 3  # initial + 2 notify batches
    assert listener.has_pending_notify() is True
    assert listener.consume_notify() is True
    assert listener.consume_notify() is False
    assert listener.has_listen_confirmed() is True
    assert listener.consume_listen_confirmed() is True
    assert listener.consume_listen_confirmed() is False


def test_listen_confirmed_flag_set_only_on_new_listen_not_regular_notify():
    listener_ref: list[WorkListener] = []
    seen_confirmed: list[bool] = []
    step = {"n": 0}

    def notifies_fn(*, timeout=None, stop_after=None):
        step["n"] += 1
        if step["n"] == 1:
            # Right after LISTEN confirmation, consume both flags before first NOTIFY.
            assert listener_ref[0].consume_listen_confirmed() is True
            assert listener_ref[0].consume_notify() is True
            return iter([SimpleNamespace(channel="bay2_work", payload="as400_captures")])
        seen_confirmed.append(listener_ref[0].has_listen_confirmed())
        listener_ref[0].stop()
        return iter(())

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=lambda u, c: FakeConn(notifies_fn=notifies_fn),
        now_fn=lambda: DAY_UTC,
        monotonic_fn=lambda: 10.0,
        wait_fn=lambda d: None,
    )
    listener_ref.append(listener)

    listener.run(max_cycles=1)

    assert seen_confirmed == [False]
    assert listener.has_pending_notify() is True
    assert listener.has_listen_confirmed() is False


def test_listen_failure_does_not_wake_and_backs_off():
    wakes = []
    waits = []

    def connect_fn(url, cert):
        def boom(sql):
            raise RuntimeError("listen refused")

        return FakeConn(execute_fn=boom)

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=lambda: DAY_UTC,
        wait_fn=lambda d: waits.append(d),
        on_wake=lambda: wakes.append(1),
    )

    listener.run(max_cycles=2)

    assert wakes == []
    assert listener.listening() is False
    assert waits == [1.0, 2.0]


def test_reconnect_backoff_grows_to_60s_and_resets_after_success():
    waits: list[float] = []
    wakes: list[bool] = []
    listener_ref: list[WorkListener] = []
    calls = {"n": 0}
    mono = {"t": 0.0}

    def notifies_drop(*, timeout=None, stop_after=None):
        # Connection stayed up long enough (>= 60 s) before dropping.
        mono["t"] += 65.0
        raise ConnectionError("socket dropped")

    def connect_fn(url, cert):
        calls["n"] += 1
        if calls["n"] <= 8:
            raise ConnectionError("pooler unavailable")
        if calls["n"] == 9:
            return FakeConn(notifies_fn=notifies_drop)
        raise ConnectionError("down again")

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=lambda: DAY_UTC,
        monotonic_fn=lambda: mono["t"],
        wait_fn=lambda d: waits.append(d),
        on_wake=lambda: wakes.append(listener_ref[0].listening()),
    )
    listener_ref.append(listener)

    listener.run(max_cycles=10)

    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 1.0, 2.0]
    # Cycle 9: woke on LISTEN (True) and woke on drop (False).
    assert wakes == [True, False]
    assert listener.listening() is False


def test_immediate_drop_after_listen_grows_backoff_until_connection_lasts():
    waits: list[float] = []
    mono = {"t": 0.0}
    calls = {"n": 0}

    def notifies_drop(*, timeout=None, stop_after=None):
        calls["n"] += 1
        # Cycles 1..8 drop 1 s after LISTEN; cycle 9 survives 65 s.
        mono["t"] += 65.0 if calls["n"] == 9 else 1.0
        raise ConnectionError("instant drop")

    def connect_fn(url, cert):
        return FakeConn(notifies_fn=notifies_drop)

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=lambda: DAY_UTC,
        monotonic_fn=lambda: mono["t"],
        wait_fn=lambda d: waits.append(d),
        backoff_reset_sec=60.0,
    )

    listener.run(max_cycles=10)

    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 1.0, 2.0]


def test_select_1_keepalive_detects_hung_connection():
    mono = iter([0.0, 50.0, 181.0, 200.0, 370.0])
    current = 0.0

    def mono_fn():
        nonlocal current
        current = next(mono, current)
        return current

    waits: list[float] = []
    wakes: list[bool] = []
    listener_ref: list[WorkListener] = []
    conns: list[FakeConn] = []
    ping_count = {"n": 0}

    def execute_fn(sql):
        if sql == "SELECT 1":
            ping_count["n"] += 1
            if ping_count["n"] == 2:
                raise TimeoutError("dead socket")

    def connect_fn(url, cert):
        c = FakeConn(execute_fn=execute_fn)
        conns.append(c)
        if len(conns) == 2:
            listener_ref[0].stop()
        return c

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=lambda: DAY_UTC,
        monotonic_fn=mono_fn,
        wait_fn=lambda d: waits.append(d),
        on_wake=lambda: wakes.append(listener_ref[0].listening()),
        ping_interval_sec=180.0,
    )
    listener_ref.append(listener)

    listener.run(max_cycles=2)

    assert conns[0].executed == ["LISTEN bay2_work", "SELECT 1", "SELECT 1"]
    assert conns[0].closed is True
    assert wakes == [True, False]
    assert waits == [1.0]


def test_never_logs_db_url_or_password(caplog):
    caplog.set_level(logging.DEBUG, logger="pickd-work-listener")
    secret = "s3cr3t-pw-987"
    kv_secret = "other-secret-456"

    def connect_fn(url: str, cert: Path):
        raise RuntimeError(
            f"failed to connect to {FAKE_URL} with password='{kv_secret}' and password={secret}"
        )

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=lambda: DAY_UTC,
        wait_fn=lambda d: None,
    )

    listener.run(max_cycles=1)

    text = caplog.text
    assert secret not in text
    assert kv_secret not in text
    assert FAKE_URL not in text
    assert "failed to connect to" not in text
    assert "RuntimeError (connection error)" in text


def test_real_psycopg_percent_zz_password_never_logged(caplog):
    pytest.importorskip("psycopg")
    caplog.set_level(logging.DEBUG, logger="pickd-work-listener")
    bad_url = "postgresql://bay2_watcher:pw@localhost/postgres?password=secret%zz"

    listener = WorkListener(
        url=bad_url,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        now_fn=lambda: DAY_UTC,
        wait_fn=lambda d: None,
    )

    listener.run(max_cycles=1)

    text = caplog.text
    assert "secret%zz" not in text
    assert "secret" not in text
    assert "invalid percent-encoded" not in text
    assert "ProgrammingError (invalid connection config)" in text


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RuntimeError("FATAL: password authentication failed for user raw-secret"), "auth failed"),
        (TimeoutError("connect timed out raw-secret"), "timeout"),
        (RuntimeError("could not translate host name 'raw-secret.host'"), "dns error"),
        (RuntimeError("SSL error: certificate verify failed raw-secret"), "tls/ssl error"),
        (ConnectionRefusedError("connection refused to raw-secret"), "connection refused"),
        (RuntimeError("server closed the connection unexpectedly raw-secret"), "connection closed"),
    ],
)
def test_safe_error_never_leaks_exception_message(exc, expected):
    out = work_listener._safe_error(exc)
    assert "raw-secret" not in out
    assert out == f"{type(exc).__name__} ({expected})"


def test_listener_io_stays_single_threaded_with_tcp_keepalives_and_notify_timeout(monkeypatch):
    """Design decision: keep all DB I/O on the listener thread (no helper I/O threads
    or cross-thread socket shutdown). Dead connections are caught by libpq TCP
    keepalives (30/10/3), bounded notifies(timeout=...), and periodic SELECT 1;
    a pooler that answers keepalives but stops returning SQL is bounded by door's
    300 s safety timeout."""
    import threading

    calls = []

    class FakePsycopg:
        @staticmethod
        def connect(url, **kwargs):
            calls.append(kwargs)
            return FakeConn()

    monkeypatch.setattr(work_listener, "_import_psycopg", lambda: FakePsycopg)
    work_listener.default_connect(FAKE_URL, work_listener.DEFAULT_CA_CERT_PATH)
    assert calls[0]["keepalives"] == 1
    assert calls[0]["keepalives_idle"] == 30
    assert calls[0]["keepalives_interval"] == 10
    assert calls[0]["keepalives_count"] == 3
    assert calls[0]["connect_timeout"] == 10

    seen_threads: list[tuple[str, int]] = []
    mono = iter([0.0, 200.0])
    current = 200.0
    listener_ref: list[WorkListener] = []

    def mono_fn():
        nonlocal current
        current = next(mono, current)
        return current

    class RecordingConn(FakeConn):
        def execute(self, sql: str):
            seen_threads.append((sql, threading.get_ident()))
            if sql == "SELECT 1":
                listener_ref[0].stop()
            return super().execute(sql)

        def notifies(self, *, timeout=None, stop_after=None):
            seen_threads.append(("notifies", threading.get_ident()))
            assert timeout == work_listener.NOTIFY_TIMEOUT_SEC
            assert stop_after == 1
            return iter(())

        def close(self):
            seen_threads.append(("close", threading.get_ident()))
            super().close()

    def connect_fn(url, cert):
        seen_threads.append(("connect", threading.get_ident()))
        return RecordingConn()

    listener = WorkListener(
        url=FAKE_URL,
        cert_path=work_listener.DEFAULT_CA_CERT_PATH,
        connect_fn=connect_fn,
        now_fn=lambda: DAY_UTC,
        monotonic_fn=mono_fn,
        wait_fn=lambda d: None,
        ping_interval_sec=180.0,
    )
    listener_ref.append(listener)

    t = threading.Thread(target=listener.run, kwargs={"max_cycles": 1})
    t.start()
    t.join(timeout=2.0)
    assert not t.is_alive()

    tids = {tid for _, tid in seen_threads}
    assert tids == {t.ident}
    assert [op for op, _ in seen_threads] == [
        "connect",
        "LISTEN bay2_work",
        "notifies",
        "SELECT 1",
        "close",
    ]
    assert not any(th.name == "work-listener-io" for th in threading.enumerate())


def test_stop_listener_waits_for_thread_before_allowing_restart(monkeypatch):
    import threading
    import time

    monkeypatch.setenv("BAY2_WATCHER_DB_URL", FAKE_URL)
    monkeypatch.setattr(work_listener, "_import_psycopg", lambda: object())
    monkeypatch.setattr(work_listener, "_default_is_daytime", lambda now: True)

    entered = threading.Event()
    closed = threading.Event()
    connect_calls = {"n": 0}

    def fake_connect(url, cert):
        connect_calls["n"] += 1

        def notifies_fn(*, timeout=None, stop_after=None):
            entered.set()
            time.sleep(0.02)
            return iter(())

        return FakeConn(notifies_fn=notifies_fn, on_close=closed.set)

    monkeypatch.setattr(work_listener, "default_connect", fake_connect)

    assert work_listener.start_listener() is True
    first_thread = work_listener._thread
    assert entered.wait(1.0)

    assert work_listener.stop_listener(timeout=2.0) is True
    assert not first_thread.is_alive()
    assert closed.is_set()

    # Restart cleanly starts a new thread after the previous one exited.
    entered.clear()
    assert work_listener.start_listener() is True
    assert entered.wait(1.0)
    assert connect_calls["n"] == 2
    assert work_listener.stop_listener(timeout=2.0) is True


def test_stop_listener_timeout_blocks_duplicate_start(monkeypatch):
    import threading

    monkeypatch.setenv("BAY2_WATCHER_DB_URL", FAKE_URL)
    monkeypatch.setattr(work_listener, "_import_psycopg", lambda: object())
    monkeypatch.setattr(work_listener, "_default_is_daytime", lambda now: True)

    release = threading.Event()
    started = threading.Event()
    connect_calls = {"n": 0}

    def slow_connect(url, cert):
        connect_calls["n"] += 1
        started.set()
        release.wait(5.0)
        return FakeConn()

    monkeypatch.setattr(work_listener, "default_connect", slow_connect)

    assert work_listener.start_listener() is True
    assert started.wait(1.0)

    try:
        assert work_listener.stop_listener(timeout=0.05) is False
        assert work_listener.start_listener() is False
        assert connect_calls["n"] == 1
    finally:
        release.set()

    assert work_listener.stop_listener(timeout=1.0) is True
