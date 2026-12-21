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
    auto_scanner._request.clear()
    auto_scanner.request_events_ready.clear()
    yield
    door.sending.clear()
    door.busy.clear()
    door._stop.clear()
    stock_reread._reset_for_tests()
    work_listener._reset_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._request.clear()
    auto_scanner.request_events_ready.clear()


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
        "recovered_once": True,
        "requests_failing": False,
        "last_recover_requests": 100.0,
        "poll_work_missing": False,
        "order_requests_truncated": False,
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
    state = _base_state()
    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=110.0)

    assert client.rpc_calls == 3
    assert len(sent) == 43
    assert sent[0] == "1" and sent[-1] == "43"


def test_drain_repeats_on_20_order_requests_and_guards_against_stuck_queue(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)

    # Case A: batch progresses (20 new ids, then 4) → 2 calls and stops.
    client_a = _ScriptedRpcClient(
        [
            {"captures_requested": [], "order_requests_queued": [_order_req(i) for i in range(20)]},
            {
                "captures_requested": [],
                "order_requests_queued": [_order_req(i) for i in range(20, 24)],
            },
        ]
    )
    state_a = _base_state()
    work_listener.notify_event.set()
    door._run_loop_tick(client_a, "v1", state_a, now_mono=110.0)
    assert client_a.rpc_calls == 2
    assert state_a["order_requests_truncated"] is False

    # Case B: same 20 queued rows returned twice → stops at 2 calls (no infinite loop),
    # marks truncated, and re-polls once scanner drains an event leaving queue empty.
    same_20 = [_order_req(i) for i in range(20)]
    client_b = _ScriptedRpcClient(
        [
            {"captures_requested": [], "order_requests_queued": list(same_20)},
            {"captures_requested": [], "order_requests_queued": list(same_20)},
            {"captures_requested": [], "order_requests_queued": [_order_req(99)]},
        ]
    )
    state_b = _base_state()
    work_listener.notify_event.set()
    door._run_loop_tick(client_b, "v1", state_b, now_mono=110.0)
    assert client_b.rpc_calls == 2
    assert state_b["order_requests_truncated"] is True

    # Simulate scanner emptying its queue and posting a finished event.
    auto_scanner._req_queue.clear()
    monkeypatch.setattr(door, "drain_order_request_events", lambda c: 1)
    door._run_loop_tick(client_b, "v1", state_b, now_mono=120.0)
    assert client_b.rpc_calls == 3
    assert state_b["order_requests_truncated"] is False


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

    class _StopAfterWait(threading.Event):
        def wait(self, timeout=None):
            wait_calls.append(timeout)
            door._stop.set()
            return True

    fake_event = _StopAfterWait()
    monkeypatch.setattr(door, "auto_scanner_events", lambda: fake_event)

    client = _ScriptedRpcClient(
        [
            {"captures_requested": [_capture(1)], "order_requests_queued": []},
            {"captures_requested": [], "order_requests_queued": []},
        ]
    )

    door._loop()

    # Initial poll (with burst of 5 notifies during send_one) + exactly 1 extra drain.
    assert client.rpc_calls == 2
    assert len(wait_calls) == 1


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
    state_missing = _base_state(poll_work_missing=True)
    assert door._next_wait_delay(state_missing, now_mono=110.0, is_listening=True) == 10.0

    client = _ScriptedRpcClient(
        [], missing_exc=RuntimeError("PGRST202 Could not find the function")
    )
    door._run_loop_tick(client, "v1", state_missing, now_mono=110.0)
    assert client.select_calls == ["as400_captures", "as400_order_requests"]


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

    with pytest.raises(RuntimeError, match="second page boom"):
        door._run_loop_tick(client, "v1", state, now_mono=110.0)

    assert state["work_poll_pending"] is True
    assert client.rpc_calls == 2
    assert len(sent) == 20

    # Next tick (no notify, before safety limit) retries and completes the drain.
    door._run_loop_tick(client, "v1", state, now_mono=130.0)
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
        door._poll_and_drain_work(client, _base_state(), req_ok=True, is_listening=True)
    else:
        client = _ScriptedRpcClient([], missing_exc=RuntimeError("500 internal error"))
        with pytest.raises(RuntimeError, match="500 internal error"):
            door._poll_and_drain_work(client, _base_state(), req_ok=True, is_listening=True)

    # Even while listener is still True, RPC failure/404 cleared the long TTL.
    mono["t"] = 135.0
    assert stock_reread.active(_FlagClient()) is False
    assert reads == [135.0]


def test_drain_hitting_max_passes_keeps_work_poll_pending_and_continues(monkeypatch):
    monkeypatch.setattr(work_listener, "listening", lambda: True)
    monkeypatch.setattr(door, "MAX_DRAIN_PASSES", 2)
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
            {
                "captures_requested": [_capture(i) for i in range(1, 21)],
                "order_requests_queued": [],
            },
            {
                "captures_requested": [_capture(i) for i in range(21, 41)],
                "order_requests_queued": [],
            },
            {"captures_requested": [_capture(41)], "order_requests_queued": []},
        ]
    )
    state = _base_state(last_poll_work=100.0, work_poll_pending=False)

    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert client.rpc_calls == 2
    assert len(sent) == 40
    assert state["work_poll_pending"] is True
    # Cooldown enforces at least poll_sec() (10 s) before continuing, never 0.0.
    assert door._next_wait_delay(state, now_mono=110.0, is_listening=True) == 10.0

    # Before cooldown expires (t=115.0): does not call the RPC yet.
    door._run_loop_tick(client, "v1", state, now_mono=115.0)
    assert client.rpc_calls == 2

    # After poll_sec() (t=120.0, no notify): continues and drains #41.
    door._run_loop_tick(client, "v1", state, now_mono=120.0)
    assert client.rpc_calls == 3
    assert len(sent) == 41 and sent[-1] == "41"
    assert state["work_poll_pending"] is False
    assert door._next_wait_delay(state, now_mono=120.0, is_listening=True) > 0.0


def test_alternating_order_same_20_rows_does_not_loop_and_throttles_to_poll_sec(monkeypatch):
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
    monkeypatch.setattr(door, "send_one", lambda c, row, **kw: {"action": "sent"})

    asc_reqs = [_order_req(i) for i in range(1, 21)]
    desc_reqs = list(reversed(asc_reqs))
    asc_caps = [_capture(i) for i in range(1, 21)]
    desc_caps = list(reversed(asc_caps))

    class _AlternatingClient:
        def __init__(self):
            self.rpc_calls = 0

        def rpc(self, name, params=None):
            self.rpc_calls += 1
            even = (self.rpc_calls % 2) == 0
            data = {
                "captures_requested": desc_caps if even else asc_caps,
                "order_requests_queued": desc_reqs if even else asc_reqs,
                "stock_reread": {},
            }
            return _FakeRpcResult(data)

    client = _AlternatingClient()
    state = _base_state(last_heartbeat=100.0, last_reconcile=100.0, last_poll_work=100.0)

    # Tick at t=100: detects identical sets on pass 2 (never runs 25 passes), cools down 10 s.
    work_listener.notify_event.set()
    door._run_loop_tick(client, "v1", state, now_mono=100.0)
    assert client.rpc_calls == 2
    assert door._next_wait_delay(state, now_mono=100.0, is_listening=True) == 10.0

    # Frequent notifies/ticks across 30 s: at most 1 RPC every 10 s once stuck is detected.
    for t in (101.0, 105.0):
        work_listener.notify_event.set()
        door._run_loop_tick(client, "v1", state, now_mono=t)
    assert client.rpc_calls == 2

    door._run_loop_tick(client, "v1", state, now_mono=110.0)
    assert client.rpc_calls == 3
    assert door._next_wait_delay(state, now_mono=110.0, is_listening=True) == 10.0

    for t in (112.0, 115.0):
        work_listener.notify_event.set()
        door._run_loop_tick(client, "v1", state, now_mono=t)
    assert client.rpc_calls == 3

    door._run_loop_tick(client, "v1", state, now_mono=120.0)
    assert client.rpc_calls == 4
    door._run_loop_tick(client, "v1", state, now_mono=130.0)
    assert client.rpc_calls == 5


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
    door._run_loop_tick(client, "v1", state, now_mono=110.0)

    # First batch brings 20 rows and marks truncated.
    assert [r["id"] for r in auto_scanner._req_queue] == list(range(1, 21))
    assert state["order_requests_truncated"] is True

    # Real scanner cycle: take each of the 20 queued rows, post started -> result.
    while auto_scanner._req_queue:
        req = auto_scanner._take_request()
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

    # Next tick (NO new notify, well before 300 s) drains the events into DB and
    # automatically fetches the remaining 15 queued rows.
    door._run_loop_tick(client, "v1", state, now_mono=120.0)
    assert [r["id"] for r in auto_scanner._req_queue] == list(range(21, 36))
    assert state["order_requests_truncated"] is False
    closed = [r for r in client.tables["as400_order_requests"] if r["status"] == "not_in_as400"]
    assert len(closed) == 20
