"""Tests for LISTEN mode, safety timeout, and full draining in `door.py`."""

from __future__ import annotations

import threading
from zoneinfo import ZoneInfo

import pytest

import auto_scanner
import door
import stock_reread
import supabase_client
import work_listener

NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    monkeypatch.setenv("SCANNED_STORE_PATH", str(tmp_path / "scanned.json"))
    monkeypatch.setenv("STOCK_REREAD_STATE_PATH", str(tmp_path / "reread_state.json"))
    monkeypatch.delenv("DOOR_PUBLISHED_PATH", raising=False)
    monkeypatch.delenv("AS400_DOOR_LISTEN_SAFETY_SEC", raising=False)
    monkeypatch.delenv("AS400_DOOR_POLL_SEC", raising=False)
    monkeypatch.delenv("AS400_DOOR_OFFHOURS_POLL_SEC", raising=False)
    monkeypatch.setattr(door, "_published", None)
    monkeypatch.setattr(door, "is_daytime_ny", lambda now=None: True)
    door.sending.clear()
    door.busy.clear()
    door._stop.clear()
    stock_reread._reset_for_tests()
    work_listener._reset_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._req_rejected.clear()
    auto_scanner._request.clear()
    auto_scanner.request_events_ready.clear()
    door._reset_rejected_requests_for_tests()
    yield
    door.sending.clear()
    door.busy.clear()
    door._stop.clear()
    stock_reread._reset_for_tests()
    work_listener._reset_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._req_rejected.clear()
    auto_scanner._request.clear()
    auto_scanner.request_events_ready.clear()
    door._reset_rejected_requests_for_tests()


class _FakeRpcResult:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return type("R", (), {"data": self.data})()


class _ScriptedRpcClient:
    def __init__(self, batches: list[dict], *, missing_exc: Exception | None = None):
        self.batches = list(batches)
        self.missing_exc = missing_exc
        self.rpc_calls = 0
        self.select_calls: list[str] = []

    def rpc(self, name: str, params=None):
        assert name == "bay2_poll_work"
        self.rpc_calls += 1
        if self.missing_exc is not None:
            exc = self.missing_exc

            class _Err:
                def execute(self_inner):
                    raise exc

            return _Err()
        if self.batches:
            data = self.batches.pop(0)
        else:
            data = {"captures_requested": [], "order_requests_queued": [], "stock_reread": {}}
        return _FakeRpcResult(data)

    def table(self, name: str):
        client = self

        class _Q:
            def select(self, *a):
                return self

            def eq(self, *a):
                return self

            def gte(self, *a):
                return self

            def lt(self, *a):
                return self

            def order(self, *a, **kw):
                return self

            def limit(self, *a):
                return self

            def execute(self):
                client.select_calls.append(name)
                return type("R", (), {"data": []})()

        return _Q()


def _base_state(**over) -> dict:
    s = {
        "last_heartbeat": 100.0,
        "last_reconcile": 100.0,
        "last_poll_work": 100.0,
        "work_poll_pending": False,
        "listen_drain_immediate": False,
        "recovered_once": True,
        "requests_failing": False,
        "last_recover_requests": 100.0,
        "next_recover_requests_at": None,
        "recover_failures": 0,
        "poll_work_missing": False,
    }
    s.update(over)
    return s


def _capture(num: int) -> dict:
    return {
        "order_number": str(num),
        "raw_text": f"ORDER {num}",
        "requested_at": "2026-12-14T15:00:00+00:00",
    }


def _order_req(rid: int) -> dict:
    return {
        "id": rid,
        "order_number": str(880000 + rid),
        "attempts": 0,
        "started_at": None,
        "requested_at": "2026-12-14T15:00:00+00:00",
        "purpose": "search",
    }


def test_listen_mode_skips_rpc_until_safety_timeout_while_keeping_heartbeat(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    hb = []
    rec = []
    monkeypatch.setattr(door, "heartbeat", lambda c, v: hb.append(1))
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: rec.append(1) or {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )
    client = _ScriptedRpcClient([])
    state = _base_state()

    # 10 s and 60 s ticks: heartbeat & reconcile fire at 60 s, but bay2_poll_work stays silent.
    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    door._run_loop_tick(client, "v1", state, now_mono=160.0)
    door._run_loop_tick(client, "v1", state, now_mono=390.0)
    assert client.rpc_calls == 0
    assert len(hb) == 2
    assert len(rec) == 2

    # At 300 s safety limit (100 + 300 = 400): bay2_poll_work runs once.
    door._run_loop_tick(client, "v1", state, now_mono=400.0)
    assert client.rpc_calls == 1
    assert state["last_poll_work"] == 400.0

    # Silent again until 700.
    door._run_loop_tick(client, "v1", state, now_mono=690.0)
    assert client.rpc_calls == 1


def test_listen_mode_wakes_and_polls_immediately_on_notify(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )
    client = _ScriptedRpcClient([])
    state = _base_state(last_poll_work=100.0)

    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=112.0)

    assert client.rpc_calls == 1
    assert work_listener.has_pending_notify() is False
    assert state["last_poll_work"] == 112.0

    # Next tick without notify does not poll (safety clock reset to 112).
    door._run_loop_tick(client, "v1", state, now_mono=405.0)
    assert client.rpc_calls == 1


def test_listen_safety_sec_env_override(monkeypatch):
    monkeypatch.setenv("AS400_DOOR_LISTEN_SAFETY_SEC", "120")
    assert door.listen_safety_sec() == 120.0
    state = _base_state(
        last_poll_work=100.0,
        last_heartbeat=200.0,
        last_reconcile=200.0,
        last_recover_requests=200.0,
    )
    assert door._next_wait_delay(state, now_mono=150.0, is_listening=True) == 70.0


def test_drain_repeats_on_20_captures_and_stops_below_20(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )
    monkeypatch.setattr(
        door,
        "send_one",
        lambda c, row, **kw: sent.append(row["order_number"]) or {"action": "sent"},
    )
    client = _ScriptedRpcClient(
        [
            {
                "captures_requested": [_capture(i) for i in range(1, 21)],
                "order_requests_queued": [],
            },
            {
                "captures_requested": [_capture(i) for i in range(21, 41)],
                "order_requests_queued": [],
            },
            {
                "captures_requested": [_capture(i) for i in range(41, 44)],
                "order_requests_queued": [],
            },
        ]
    )
    state = _base_state(last_poll_work=100.0)
    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert client.rpc_calls == 1
    assert len(sent) == 20
    assert state["work_poll_pending"] is True
    assert door._next_wait_delay(state, now_mono=110.0, is_listening=True) == 10.0

    # Within poll_sec(): does not hit the RPC early.
    door._run_loop_tick(client, "v1", state, now_mono=115.0)
    assert client.rpc_calls == 1

    # At poll_sec() slots: continues draining until below 20, then clears the flag.
    door._run_loop_tick(client, "v1", state, now_mono=120.0)
    assert client.rpc_calls == 2
    assert len(sent) == 40
    assert state["work_poll_pending"] is True

    door._run_loop_tick(client, "v1", state, now_mono=130.0)
    assert client.rpc_calls == 3
    assert len(sent) == 43
    assert sent[0] == "1" and sent[-1] == "43"
    assert state["work_poll_pending"] is False


def test_burst_of_notifies_during_processing_causes_single_extra_drain(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(supabase_client, "get_client", lambda: client)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )

    mono = {"t": 100.0}
    monkeypatch.setattr(door.time, "monotonic", lambda: mono["t"])
    burst_sent = {"done": False}
    wait_calls = []

    def fake_send(c, row, **kw):
        if not burst_sent["done"]:
            burst_sent["done"] = True
            for _ in range(5):
                work_listener.notify_event.set()
                door.auto_scanner_events().set()
        return {"action": "sent"}

    monkeypatch.setattr(door, "send_one", fake_send)

    class _ScriptedWait(threading.Event):
        def wait(self, timeout=None):
            wait_calls.append(timeout)
            if len(wait_calls) == 1:
                mono["t"] += timeout
                return True
            door._stop.set()
            return True

    fake_event = _ScriptedWait()
    monkeypatch.setattr(door, "auto_scanner_events", lambda: fake_event)

    client = _ScriptedRpcClient(
        [
            {"captures_requested": [_capture(1)], "order_requests_queued": []},
            {"captures_requested": [], "order_requests_queued": []},
        ]
    )

    door._loop()

    # Initial poll (with burst of 5 notifies during send_one) + 1 extra drain at poll_sec().
    assert client.rpc_calls == 2
    assert wait_calls[0] == 10.0
    assert len(wait_calls) == 2


def test_not_listening_falls_back_to_10s_poll_schedule(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: False)
    state = _base_state()

    monkeypatch.setattr(door, "is_daytime_ny", lambda now=None: True)
    assert door._next_wait_delay(state, now_mono=110.0, is_listening=False) == 10.0
    monkeypatch.setattr(door, "is_daytime_ny", lambda now=None: False)
    assert door._next_wait_delay(state, now_mono=110.0, is_listening=False) == 300.0

    # Listening, but bay2_poll_work RPC missing → still falls back to 10 s separate polls.
    monkeypatch.setattr(door, "is_daytime_ny", lambda now=None: True)
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    state_missing = _base_state(poll_work_missing=True, last_poll_work=100.0)
    client = _ScriptedRpcClient(
        [], missing_exc=RuntimeError("PGRST202 Could not find the function")
    )
    door._run_loop_tick(client, "v1", state_missing, now_mono=110.0)
    assert client.select_calls == ["as400_captures", "as400_order_requests"]
    assert door._next_wait_delay(state_missing, now_mono=110.0, is_listening=True) == 10.0


def test_missing_rpc_404_throttles_notify_wakeups_to_poll_sec_while_draining_scanner_events(
    monkeypatch,
):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )
    drained: list[float] = []
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: drained.append(1) or 0)

    client = _ScriptedRpcClient([], missing_exc=RuntimeError("PGRST202 not found"))
    state = _base_state(last_poll_work=None, poll_work_missing=False)

    # 5 notifies in 5 s while RPC returns 404 → only 1 RPC + 1 fallback pair.
    for i, t in enumerate((100.0, 101.0, 102.0, 103.0, 104.0)):
        work_listener.notify_event.set()
        door._run_loop_tick(client, "v1", state, now_mono=t)
        assert door._next_wait_delay(state, now_mono=t, is_listening=True) == 10.0 - i

    assert state["poll_work_missing"] is True
    assert client.rpc_calls == 1
    assert client.select_calls == ["as400_captures", "as400_order_requests"]
    # Internal scanner events still drained on every wakeup.
    assert len(drained) == 5

    # Once poll_sec() (10 s) elapses at t=110, the next poll runs.
    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert client.rpc_calls == 2
    assert client.select_calls == [
        "as400_captures",
        "as400_order_requests",
        "as400_captures",
        "as400_order_requests",
    ]


def test_stock_reread_seeded_flag_survives_300s_listen_window_without_app_flags_reads(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(stock_reread, "flag_ttl_sec", lambda now=None: 15.0)

    mono = {"t": 100.0}
    monkeypatch.setattr(stock_reread.time, "monotonic", lambda: mono["t"])
    monkeypatch.setattr(door.time, "monotonic", lambda: mono["t"])

    reads = []

    class _FlagClient:
        def table(self, name):
            assert name == "app_flags"
            reads.append(mono["t"])

            class _Q:
                def select(self, *a):
                    return self

                def eq(self, *a):
                    return self

                def limit(self, *a):
                    return self

                def execute(self):
                    return type("R", (), {"data": [{"enabled": False, "config": {}}]})()

            return _Q()

    flag_cfg = {"rev": "r-listen", "skus": ["03-4035BL"]}
    client = _ScriptedRpcClient(
        [
            {
                "captures_requested": [],
                "order_requests_queued": [],
                "stock_reread": {"enabled": True, "config": flag_cfg},
            }
        ]
    )
    state = _base_state(last_poll_work=None)
    door._run_loop_tick(client, "v1", state, now_mono=100.0)
    assert client.rpc_calls == 1

    # Daytime TTL is 15 s, yet the door-seeded flag stays valid for the 300 s listen window.
    for t in (120.0, 250.0, 399.0):
        mono["t"] = t
        assert stock_reread.active(_FlagClient()) is True
        assert stock_reread.next_code(_FlagClient()) == "03-4035BL"
    assert reads == []

    # Past 300 + 15 = 315 s without refresh, falls back to app_flags.
    mono["t"] = 416.0
    assert stock_reread.active(_FlagClient()) is False
    assert len(reads) == 1


def test_loop_preserves_scanner_event_wakeup_and_failure_backoff(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(supabase_client, "get_client", lambda: client)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )

    drained_calls = []
    hb_calls = []
    client = _ScriptedRpcClient([])

    def fake_drain(c):
        drained_calls.append(1)
        return 0

    def fake_hb(c, v):
        hb_calls.append(1)
        if len(hb_calls) == 2:
            raise RuntimeError("transient network error")

    monkeypatch.setattr(door, "drain_order_request_events", fake_drain)
    monkeypatch.setattr(door, "heartbeat", fake_hb)

    waits = []

    mono = {"t": 100.0}
    monkeypatch.setattr(door.time, "monotonic", lambda: mono["t"])

    class _ScriptedEvent(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                # First wakeup: scanner event only (no notify) → drains without RPC.
                mono["t"] = 110.0
                return True
            if len(waits) == 2:
                # Advance past heartbeat interval (60 s) but before listen safety (300 s).
                mono["t"] = 200.0
                return True
            door._stop.set()
            return True

    monkeypatch.setattr(door, "auto_scanner_events", lambda: ev)
    ev = _ScriptedEvent()

    door._loop()

    # Initial tick polled once (last_poll_work was None); 2nd drained without RPC; 3rd failed.
    assert client.rpc_calls == 1
    assert len(drained_calls) == 2
    assert len(hb_calls) == 2
    assert waits[0] > 0
    # Failure #1 applies exponential backoff: poll_sec (10 s) * 2^1 = 20 s.
    assert waits[2] == 20.0


def test_notify_preserved_and_retried_after_transient_rpc_error(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )
    sent: list[str] = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda c, row, **kw: sent.append(row["order_number"]) or {"action": "sent"},
    )

    outcomes = [
        {"captures_requested": [], "order_requests_queued": []},  # tick 1: initial OK at t=100
        RuntimeError("transient RPC outage"),  # tick 2: notify at t=110 fails
        {
            "captures_requested": [_capture(77)],
            "order_requests_queued": [],
        },  # tick 3: retry at t=130
    ]

    class _FlakyClient:
        def __init__(self):
            self.rpc_calls = 0

        def rpc(self, name, params=None):
            assert name == "bay2_poll_work"
            self.rpc_calls += 1
            item = outcomes.pop(0)

            class _Res:
                def execute(self_inner):
                    if isinstance(item, Exception):
                        raise item
                    return type("R", (), {"data": item})()

            return _Res()

    client = _FlakyClient()
    monkeypatch.setattr(supabase_client, "get_client", lambda: client)

    mono = {"t": 100.0}
    monkeypatch.setattr(door.time, "monotonic", lambda: mono["t"])
    waits: list[float] = []

    class _ScriptedEvent(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                # Notify arrives 10 s later (well before the 300 s safety limit).
                mono["t"] = 110.0
                work_listener.notify_event.set()
                return True
            if len(waits) == 2:
                # Backoff finished (20 s later, still well before 300 s); NO new notify.
                mono["t"] = 130.0
                return True
            door._stop.set()
            return True

    ev = _ScriptedEvent()
    monkeypatch.setattr(door, "auto_scanner_events", lambda: ev)

    door._loop()

    assert client.rpc_calls == 3
    assert sent == ["77"]
    # Failure triggered 20 s backoff; after successful retry at t=130, next wait is
    # the heartbeat due at t=160 (30 s), not 0 s or 10 s.
    assert waits[1] == 20.0
    assert waits[2] == 30.0


def test_second_page_rpc_error_keeps_work_poll_pending(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    sent: list[str] = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda c, row, **kw: sent.append(row["order_number"]) or {"action": "sent"},
    )
    outcomes = [
        {"captures_requested": [_capture(i) for i in range(1, 21)], "order_requests_queued": []},
        RuntimeError("second page boom"),
        {"captures_requested": [_capture(21)], "order_requests_queued": []},
    ]

    class _Client:
        def __init__(self):
            self.rpc_calls = 0

        def rpc(self, name, params=None):
            self.rpc_calls += 1
            item = outcomes.pop(0)

            class _Res:
                def execute(self_inner):
                    if isinstance(item, Exception):
                        raise item
                    return type("R", (), {"data": item})()

            return _Res()

    client = _Client()
    state = _base_state(last_poll_work=100.0, work_poll_pending=False)
    work_listener.notify_event.set()

    # Tick 1 at t=110 returns 20 captures → sticky flag stays True for next slot.
    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert state["work_poll_pending"] is True
    assert client.rpc_calls == 1
    assert len(sent) == 20

    # Tick 2 at t=120 fails → sticky flag STILL True.
    with pytest.raises(RuntimeError, match="second page boom"):
        door._run_loop_tick(client, "v1", state, now_mono=120.0)
    assert state["work_poll_pending"] is True
    assert client.rpc_calls == 2

    # Tick 3 at t=140 (after backoff, no notify, before safety limit) drains #21 and clears.
    door._run_loop_tick(client, "v1", state, now_mono=140.0)
    assert state["work_poll_pending"] is False
    assert client.rpc_calls == 3
    assert sent[-1] == "21"


def test_failed_recover_stuck_requests_backs_off_instead_of_zero_delay(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 0)

    calls = {"n": 0, "fail": True}

    def fake_recover(c):
        calls["n"] += 1
        if calls["fail"]:
            raise RuntimeError("postgrest 502")
        return 0

    monkeypatch.setattr(door, "recover_stuck_requests", fake_recover)
    client = _ScriptedRpcClient([])
    state = _base_state(
        last_heartbeat=200.0,
        last_reconcile=200.0,
        last_poll_work=200.0,
        last_recover_requests=None,
        next_recover_requests_at=None,
        recover_failures=0,
    )

    # First failure at t=100 → backoff 20 s (NOT 0.0).
    door._run_loop_tick(client, "v1", state, now_mono=100.0)
    assert calls["n"] == 1
    assert state["recover_failures"] == 1
    assert door._next_wait_delay(state, now_mono=100.0, is_listening=True) == 20.0

    # Before backoff expires (t=110): does not retry recover_stuck_requests.
    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert calls["n"] == 1

    # Second failure at t=120 → backoff 40 s.
    door._run_loop_tick(client, "v1", state, now_mono=120.0)
    assert calls["n"] == 2
    assert state["recover_failures"] == 2
    assert door._next_wait_delay(state, now_mono=120.0, is_listening=True) == 40.0

    # Success at t=160 resets failures and schedules next run 300 s later.
    calls["fail"] = False
    door._run_loop_tick(client, "v1", state, now_mono=160.0)
    assert calls["n"] == 3
    assert state["recover_failures"] == 0
    assert state["next_recover_requests_at"] == 460.0


def test_stock_reread_reverts_to_short_ttl_when_listener_drops(monkeypatch):
    listening_state = {"on": True}
    monkeypatch.setattr(work_listener, "listening", lambda: listening_state["on"])
    monkeypatch.setattr(stock_reread, "flag_ttl_sec", lambda now=None: 15.0)
    mono = {"t": 100.0}
    monkeypatch.setattr(stock_reread.time, "monotonic", lambda: mono["t"])

    reads = []

    class _FlagClient:
        def table(self, name):
            assert name == "app_flags"
            reads.append(mono["t"])

            class _Q:
                def select(self, *a):
                    return self

                def eq(self, *a):
                    return self

                def limit(self, *a):
                    return self

                def execute(self):
                    return type("R", (), {"data": [{"enabled": False, "config": {}}]})()

            return _Q()

    stock_reread.seed_flag(
        {"enabled": True, "config": {"rev": "r-listen", "skus": ["03-4035BL"]}},
        now_mono=100.0,
        ttl_sec=300.0,
    )
    mono["t"] = 120.0
    assert stock_reread.active(_FlagClient()) is True
    assert reads == []

    # Listener drops → reverts to short daytime TTL (15 + 15 = 30 s) and reads app_flags.
    listening_state["on"] = False
    mono["t"] = 135.0
    assert stock_reread.active(_FlagClient()) is False
    assert reads == [135.0]


@pytest.mark.parametrize("mode", ["missing_404", "rpc_error"])
def test_stock_reread_reverts_to_short_ttl_on_rpc_404_and_rpc_error(monkeypatch, mode):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(stock_reread, "flag_ttl_sec", lambda now=None: 15.0)
    mono = {"t": 100.0}
    monkeypatch.setattr(stock_reread.time, "monotonic", lambda: mono["t"])
    monkeypatch.setattr(door.time, "monotonic", lambda: mono["t"])

    reads = []

    class _FlagClient:
        def table(self, name):
            assert name == "app_flags"
            reads.append(mono["t"])

            class _Q:
                def select(self, *a):
                    return self

                def eq(self, *a):
                    return self

                def limit(self, *a):
                    return self

                def execute(self):
                    return type("R", (), {"data": [{"enabled": False, "config": {}}]})()

            return _Q()

    stock_reread.seed_flag(
        {"enabled": True, "config": {"rev": "r-listen", "skus": ["03-4035BL"]}},
        now_mono=100.0,
        ttl_sec=300.0,
    )

    if mode == "missing_404":
        client = _ScriptedRpcClient([], missing_exc=RuntimeError("PGRST202 404 not found"))
        door._poll_once(client, _base_state(), req_ok=True, is_listening=True)
    else:
        client = _ScriptedRpcClient([], missing_exc=RuntimeError("500 internal error"))
        with pytest.raises(RuntimeError, match="500 internal error"):
            door._poll_once(client, _base_state(), req_ok=True, is_listening=True)

    # Even while listener is still True, RPC failure/404 cleared the long TTL.
    mono["t"] = 135.0
    assert stock_reread.active(_FlagClient()) is False
    assert reads == [135.0]


def test_notify_3s_after_rpc_is_served_at_10s_not_300s(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )
    sent: list[str] = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda c, row, **kw: sent.append(row["order_number"]) or {"action": "sent"},
    )
    client = _ScriptedRpcClient(
        [
            {"captures_requested": [], "order_requests_queued": []},
            {"captures_requested": [_capture(55)], "order_requests_queued": []},
        ]
    )
    state = _base_state(last_poll_work=None)

    # Initial clean RPC at t=100.
    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=100.0)
    assert client.rpc_calls == 1
    assert state["work_poll_pending"] is False

    # Notify arrives 3 s later (t=103): kept pending until t=110 (7 s wait).
    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=103.0)
    assert client.rpc_calls == 1
    assert state["work_poll_pending"] is True
    assert door._next_wait_delay(state, now_mono=103.0, is_listening=True) == 7.0

    # At t=109: still waiting for the 10 s mark.
    door._run_loop_tick(client, "v1", state, now_mono=109.0)
    assert client.rpc_calls == 1

    # At t=110: served right at 10 s (not 300 s) and pending clears.
    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert client.rpc_calls == 2
    assert sent == ["55"]
    assert state["work_poll_pending"] is False


def test_offhours_saturated_poll_does_not_block_6am_and_listen_confirm_is_immediate(monkeypatch):
    from datetime import datetime

    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )

    # Use real NY schedule instead of the autouse daytime monkeypatch.
    def orig_is_daytime(dt):
        local = dt.astimezone(NY)
        return local.weekday() < 5 and door.DAY_START_HOUR <= local.hour < door.DAY_END_HOUR

    monkeypatch.setattr(door, "is_daytime_ny", orig_is_daytime)

    # Case A: 05:59:50 NY (off-hours, no listener) gets 20 rows; at 06:00:00 NY
    # live poll_sec(now) is 10 s (not 300 s), so it polls right away.
    t_055950 = datetime(2026, 12, 14, 5, 59, 50, tzinfo=NY)
    t_060000 = datetime(2026, 12, 14, 6, 0, 0, tzinfo=NY)
    client_a = _ScriptedRpcClient(
        [
            {"captures_requested": [], "order_requests_queued": [_order_req(i) for i in range(20)]},
            {"captures_requested": [], "order_requests_queued": []},
        ]
    )
    state_a = _base_state(last_poll_work=None)
    monkeypatch.setattr(work_listener, "listening", lambda: False)
    door._run_loop_tick(client_a, "v1", state_a, now_mono=100.0, now=t_055950)
    assert client_a.rpc_calls == 1
    assert state_a["work_poll_pending"] is True

    monkeypatch.setattr(work_listener, "listening", lambda: True)
    assert door._next_wait_delay(state_a, now_mono=110.0, is_listening=True, now=t_060000) == 0.0
    door._run_loop_tick(client_a, "v1", state_a, now_mono=110.0, now=t_060000)
    assert client_a.rpc_calls == 2
    assert state_a["work_poll_pending"] is False

    # Case B: 05:59:57 NY polled 20 rows (only 3 s ago); at 06:00:00 NY a fresh
    # LISTEN confirmation drains immediately without waiting for poll_sec().
    t_055957 = datetime(2026, 12, 14, 5, 59, 57, tzinfo=NY)
    client_b = _ScriptedRpcClient(
        [
            {"captures_requested": [], "order_requests_queued": [_order_req(i) for i in range(20)]},
            {"captures_requested": [], "order_requests_queued": []},
        ]
    )
    state_b = _base_state(last_poll_work=None)
    monkeypatch.setattr(work_listener, "listening", lambda: False)
    door._run_loop_tick(client_b, "v1", state_b, now_mono=107.0, now=t_055957)
    assert client_b.rpc_calls == 1

    monkeypatch.setattr(work_listener, "listening", lambda: True)
    work_listener.listen_confirmed_event.set()
    work_listener.notify_event.set()
    assert door._next_wait_delay(state_b, now_mono=110.0, is_listening=True, now=t_060000) == 0.0
    door._run_loop_tick(client_b, "v1", state_b, now_mono=110.0, now=t_060000)
    assert client_b.rpc_calls == 2
    assert state_b["work_poll_pending"] is False
    assert state_b["listen_drain_immediate"] is False


def _make_alternating_35_client():
    batch_a = [_order_req(i) for i in range(1, 21)]
    batch_b = [_order_req(i) for i in range(16, 36)]

    class _AlternatingSubsetsClient:
        def __init__(self):
            self.rpc_calls = 0

        def rpc(self, name, params=None):
            self.rpc_calls += 1
            rows = batch_a if (self.rpc_calls % 2) == 1 else batch_b
            return _FakeRpcResult(
                {"captures_requested": [], "order_requests_queued": rows, "stock_reread": {}}
            )

    return _AlternatingSubsetsClient()


def test_alternating_subsets_of_35_tied_orders_with_listener_throttled_to_poll_sec(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )

    client = _make_alternating_35_client()
    state = _base_state(last_heartbeat=100.0, last_reconcile=100.0, last_poll_work=None)

    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=100.0)
    assert client.rpc_calls == 1
    assert state["work_poll_pending"] is True
    assert door._next_wait_delay(state, now_mono=100.0, is_listening=True) == 10.0

    # Rapid notifies inside the 10 s interval do not trigger extra RPCs.
    for t in (101.0, 105.0):
        work_listener.notify_event.set()
        door._run_loop_tick(client, "v1", state, now_mono=t)
    assert client.rpc_calls == 1

    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert client.rpc_calls == 2
    for t in (112.0, 115.0):
        work_listener.notify_event.set()
        door._run_loop_tick(client, "v1", state, now_mono=t)
    assert client.rpc_calls == 2

    door._run_loop_tick(client, "v1", state, now_mono=120.0)
    assert client.rpc_calls == 3
    door._run_loop_tick(client, "v1", state, now_mono=130.0)
    assert client.rpc_calls == 4


def test_alternating_subsets_of_35_tied_orders_without_listener_runs_one_rpc_per_tick(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: False)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )

    client = _make_alternating_35_client()
    state = _base_state(last_heartbeat=100.0, last_reconcile=100.0, last_poll_work=None)

    # Without listener (origin/main behavior): no internal drain loop — 1 RPC per tick,
    # even on an intermediate wakeup, and _next_wait_delay stays poll_sec() (10 s).
    for idx, t in enumerate((100.0, 105.0, 110.0, 120.0, 130.0), start=1):
        door._run_loop_tick(client, "v1", state, now_mono=t)
        assert client.rpc_calls == idx
        assert door._next_wait_delay(state, now_mono=t, is_listening=False) == 10.0


def test_app_shutdown_order_signals_workers_then_listener_then_joins(monkeypatch, caplog):
    import logging

    import app as appmod
    import auto_update

    order: list[str] = []

    class _FakeThread:
        def __init__(self, name: str):
            self.name = name

        def join(self, timeout=None):
            order.append(f"join:{self.name}")

        def is_alive(self):
            return False

    monkeypatch.setattr(door, "signal_stop_door", lambda: order.append("signal:door"))
    monkeypatch.setattr(appmod, "stop_auto_scanner", lambda: order.append("signal:scanner"))
    monkeypatch.setattr(auto_update, "stop_auto_update", lambda: order.append("signal:update"))
    monkeypatch.setattr(
        work_listener,
        "stop_listener",
        lambda timeout=None: order.append("stop:listener") or False,
    )
    monkeypatch.setattr(door, "_thread", _FakeThread("door"))
    monkeypatch.setattr(auto_scanner, "_thread", _FakeThread("scanner"))
    monkeypatch.setattr(auto_update, "_thread", _FakeThread("update"))

    caplog.set_level(logging.WARNING, logger="pickd-app")
    appmod.shutdown_services(timeout=1.0)

    assert order == [
        "signal:door",
        "signal:scanner",
        "signal:update",
        "stop:listener",
        "join:door",
        "join:scanner",
        "join:update",
    ]
    assert "work_listener did not stop" in caplog.text


def test_35_order_requests_full_started_result_cycle_drains_remaining_15(monkeypatch):
    from datetime import datetime, timezone

    from test_bay2_poll_work import FakeSupabase

    now = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    order_reqs = [
        {
            "id": i,
            "order_number": str(880000 + i),
            "status": "queued",
            "attempts": 0,
            "started_at": None,
            "requested_at": now.isoformat(),
            "purpose": "search",
        }
        for i in range(1, 36)
    ]
    client = FakeSupabase(order_requests=order_reqs, now=now)
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )

    state = _base_state(last_poll_work=100.0, work_poll_pending=False)
    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=110.0, now=now)

    # First batch brings 20 rows and keeps the sticky pending flag set.
    assert [r["id"] for r in auto_scanner._req_queue] == list(range(1, 21))
    assert state["work_poll_pending"] is True

    # Real scanner cycle finishes all 20 INSIDE the 10 s rate-limit interval (t=119).
    while auto_scanner._req_queue:
        req = auto_scanner._take_request(now=now)
        assert req is not None
        auto_scanner._post_request_event(
            {"kind": "started", "id": req["id"], "order_number": req["order_number"]}
        )
        auto_scanner._post_request_event(
            {
                "kind": "result",
                "id": req["id"],
                "order_number": req["order_number"],
                "outcome": "not_in_as400",
            }
        )
        auto_scanner._request_done()

    # At t=119: events are drained into DB, rate limit defers RPC by 1 s, and pending is KEPT.
    door._run_loop_tick(client, "v1", state, now_mono=119.0, now=now)
    assert auto_scanner._req_queue == []
    assert state["work_poll_pending"] is True
    assert door._next_wait_delay(state, now_mono=119.0, is_listening=True) == 1.0
    closed = [r for r in client.tables["as400_order_requests"] if r["status"] == "not_in_as400"]
    assert len(closed) == 20

    # At t=120 (NO new notify, NO new events): automatically fetches the remaining 15.
    door._run_loop_tick(client, "v1", state, now_mono=120.0, now=now)
    assert [r["id"] for r in auto_scanner._req_queue] == list(range(21, 36))
    assert state["work_poll_pending"] is False


def test_expired_order_request_discarded_locally_and_rejected_by_opening_update(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from test_bay2_poll_work import FakeSupabase

    t_1000 = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    t_1004 = t_1000 + timedelta(minutes=4)
    req_59m = (t_1000 - timedelta(minutes=59)).isoformat()

    client = FakeSupabase(
        order_requests=[
            {
                "id": 1,
                "order_number": "880001",
                "status": "queued",
                "attempts": 0,
                "started_at": None,
                "requested_at": req_59m,
                "purpose": "search",
            }
        ],
        now=t_1000,
    )
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "heartbeat", lambda c, v: None)
    monkeypatch.setattr(door, "recover_stuck", lambda c: 0)
    monkeypatch.setattr(door, "recover_stuck_requests", lambda c: 0)
    monkeypatch.setattr(
        door,
        "reconcile",
        lambda c: {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0},
    )

    state = _base_state(last_poll_work=None)
    door._run_loop_tick(client, "v1", state, now_mono=100.0, now=t_1000)

    # Queue kept requested_at; < 20 rows cleared work_poll_pending.
    assert len(auto_scanner._req_queue) == 1
    assert auto_scanner._req_queue[0]["requested_at"] == req_59m
    assert state["work_poll_pending"] is False

    # 4 min later (63 min old): scanner discards it without typing or posting events.
    assert auto_scanner._take_request(now=t_1004) is None
    assert auto_scanner._req_current is None
    assert auto_scanner._req_events == []
    assert auto_scanner._request.is_set() is False

    # Even if a `started` event reached the door at 63 min, the UPDATE filters requested_at.
    out = door.resolve_order_request(
        client,
        {"kind": "started", "id": 1, "order_number": "880001"},
        now=t_1004,
    )
    assert out == "not queued"
    assert client.tables["as400_order_requests"][0]["status"] == "queued"

    # Mixed queue: skips expired entry and returns the still-valid one.
    auto_scanner.set_request_queue(
        [
            {"id": 1, "order_number": "880001", "requested_at": req_59m},
            {
                "id": 2,
                "order_number": "880002",
                "requested_at": (t_1004 - timedelta(minutes=5)).isoformat(),
            },
        ]
    )
    taken = auto_scanner._take_request(now=t_1004)
    assert taken is not None and taken["id"] == 2


def test_rejected_started_ignores_following_result_not_in_as400(caplog):
    import logging
    from datetime import datetime, timedelta, timezone

    from test_bay2_poll_work import FakeSupabase

    t_1004 = datetime(2026, 12, 14, 15, 4, tzinfo=timezone.utc)
    expired_63m = (t_1004 - timedelta(minutes=63)).isoformat()
    client = FakeSupabase(
        order_requests=[
            {
                "id": 11,
                "order_number": "880011",
                "status": "queued",
                "attempts": 0,
                "started_at": None,
                "requested_at": expired_63m,
                "purpose": "search",
            }
        ],
        now=t_1004,
    )
    caplog.set_level(logging.INFO, logger="pickd-door")

    assert (
        door.resolve_order_request(
            client,
            {"kind": "started", "id": 11, "order_number": "880011"},
            now=t_1004,
        )
        == "not queued"
    )
    assert (
        door.resolve_order_request(
            client,
            {"kind": "result", "id": 11, "order_number": "880011", "outcome": "not_in_as400"},
            now=t_1004,
        )
        == "ignored"
    )
    assert client.tables["as400_order_requests"][0]["status"] == "queued"
    assert client.write_calls == [("as400_order_requests", client.write_calls[0][1])]
    assert "ignoring result (not_in_as400) for rejected request 11" in caplog.text


def test_rejected_started_ignores_following_captured_result_without_publish_or_send(caplog):
    import logging
    from datetime import datetime, timedelta, timezone

    from test_bay2_poll_work import FakeSupabase

    t_1004 = datetime(2026, 12, 14, 15, 4, tzinfo=timezone.utc)
    expired_63m = (t_1004 - timedelta(minutes=63)).isoformat()
    client = FakeSupabase(
        order_requests=[
            {
                "id": 12,
                "order_number": "880012",
                "status": "queued",
                "attempts": 0,
                "started_at": None,
                "requested_at": expired_63m,
                "purpose": "search",
            }
        ],
        now=t_1004,
        captured_rpc_answer="send",
    )
    published = []
    sent = []
    caplog.set_level(logging.INFO, logger="pickd-door")

    assert (
        door.resolve_order_request(
            client,
            {"kind": "started", "id": 12, "order_number": "880012"},
            now=t_1004,
            publish_fn=lambda c, n: published.append(n) or True,
            send_fn=lambda c: sent.append(1),
        )
        == "not queued"
    )
    assert (
        door.resolve_order_request(
            client,
            {"kind": "result", "id": 12, "order_number": "880012", "outcome": "captured"},
            now=t_1004,
            publish_fn=lambda c, n: published.append(n) or True,
            send_fn=lambda c: sent.append(1),
        )
        == "ignored"
    )
    assert published == []
    assert sent == []
    assert client.rpc_calls == []
    assert client.tables["as400_order_requests"][0]["status"] == "queued"
    assert "ignoring result (captured) for rejected request 12" in caplog.text


def test_retried_started_after_network_drop_continues_when_row_already_opening():
    from datetime import datetime, timedelta, timezone

    from test_bay2_poll_work import FakeSupabase

    t_1004 = datetime(2026, 12, 14, 15, 4, tzinfo=timezone.utc)
    expired_63m = (t_1004 - timedelta(minutes=63)).isoformat()
    client = FakeSupabase(
        order_requests=[
            {
                "id": 13,
                "order_number": "880013",
                "status": "opening",  # first `started` landed before network drop
                "attempts": 1,
                "started_at": (t_1004 - timedelta(minutes=4)).isoformat(),
                "requested_at": expired_63m,
                "purpose": "search",
            }
        ],
        now=t_1004,
        captured_rpc_answer="send",
    )
    published = []
    sent = []

    assert (
        door.resolve_order_request(
            client,
            {"kind": "started", "id": 13, "order_number": "880013", "attempts": 1},
            now=t_1004,
            publish_fn=lambda c, n: published.append(n) or True,
            send_fn=lambda c: sent.append(1),
        )
        == "opening"
    )
    assert (
        door.resolve_order_request(
            client,
            {"kind": "result", "id": 13, "order_number": "880013", "outcome": "captured"},
            now=t_1004,
            publish_fn=lambda c, n: published.append(n) or True,
            send_fn=lambda c: sent.append(1),
        )
        == "sending"
    )
    assert published == ["880013"]
    assert client.rpc_calls == [("as400_request_captured", {"p_request_id": 13})]
    assert sent == [1]


def test_scanner_stops_working_on_request_rejected_by_door(monkeypatch):
    stored = []
    monkeypatch.setattr(
        auto_scanner.scanned_store,
        "put",
        lambda *a, **kw: stored.append(a),
    )

    def fake_capture(number, driver):
        auto_scanner.mark_request_rejected(14)
        return f"ORDER {number}"

    out = auto_scanner.serve_request(
        {"id": 14, "order_number": "880014", "attempts": 0},
        object(),
        capture_fn=fake_capture,
        preview_fn=lambda t: {"order_number": "880014", "item_count": 1, "total_units": 1},
    )

    assert out == {"action": "request_closed", "number": "880014", "request": "rejected"}
    assert stored == []
    # Only the initial `started` event was posted — no `result` event.
    assert [e["kind"] for e in auto_scanner._req_events] == ["started"]
