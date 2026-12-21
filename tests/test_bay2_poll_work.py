"""Tests for unifying Bay 2's per-tick reads into a single `bay2_poll_work` RPC."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from postgrest.exceptions import APIError

import auto_scanner
import door
import stock_reread

NOW = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    monkeypatch.setenv("SCANNED_STORE_PATH", str(tmp_path / "scanned.json"))
    monkeypatch.setenv("STOCK_REREAD_STATE_PATH", str(tmp_path / "reread_state.json"))
    monkeypatch.delenv("DOOR_PUBLISHED_PATH", raising=False)
    monkeypatch.setattr(door, "_published", None)
    door.sending.clear()
    door.busy.clear()
    stock_reread._reset_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._request.clear()
    yield
    door.sending.clear()
    door.busy.clear()
    stock_reread._reset_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._req_events.clear()
    auto_scanner._req_current = None
    auto_scanner._request.clear()


class _FakeTableQuery:
    def __init__(self, client, table_name: str):
        self.client = client
        self.table_name = table_name
        self.op = "select"
        self.columns = None
        self.updates = None
        self.filters = []
        self.orders = []
        self.limit_n = None

    def select(self, columns):
        self.op = "select"
        self.columns = columns
        return self

    def update(self, values):
        self.op = "update"
        self.updates = dict(values)
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def in_(self, col, vals):
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def gte(self, col, val):
        self.filters.append(lambda r: str(r.get(col) or "") >= str(val))
        return self

    def lt(self, col, val):
        self.filters.append(lambda r: str(r.get(col) or "") < str(val))
        return self

    def order(self, col, desc=False):
        self.orders.append((col, desc))
        return self

    def limit(self, n):
        self.limit_n = n
        return self

    def execute(self):
        if self.op == "select":
            self.client.select_calls.append(self.table_name)
        else:
            self.client.write_calls.append((self.table_name, dict(self.updates or {})))

        rows = [
            r
            for r in self.client.tables.get(self.table_name, [])
            if all(f(r) for f in self.filters)
        ]
        for col, desc in reversed(self.orders):
            rows.sort(key=lambda r: (r.get(col) is None, str(r.get(col) or "")), reverse=desc)
        if self.limit_n is not None:
            rows = rows[: self.limit_n]

        if self.op == "update":
            for r in rows:
                r.update(self.updates)
            return type("R", (), {"data": [dict(r) for r in rows]})()

        if self.columns and self.columns != "*":
            cols = [c.strip() for c in self.columns.split(",")]
            out = [{c: r.get(c) for c in cols} for r in rows]
        else:
            out = [dict(r) for r in rows]
        return type("R", (), {"data": out})()


class _FakeRpcCall:
    def __init__(self, client, name: str):
        self.client = client
        self.name = name

    def execute(self):
        if self.name == "bay2_poll_work":
            if self.client.rpc_error is not None:
                raise self.client.rpc_error
            return type("R", (), {"data": self.client.compute_poll_work()})()
        if self.name == "as400_request_captured":
            return type("R", (), {"data": self.client.captured_rpc_answer})()
        return type("R", (), {"data": None})()


class FakeSupabase:
    """Mini Supabase fake implementing both direct table queries and `bay2_poll_work`."""

    def __init__(
        self,
        *,
        captures=(),
        order_requests=(),
        app_flags=(),
        rpc_error=None,
        now=NOW,
        captured_rpc_answer="send",
    ):
        self.tables = {
            "as400_captures": [dict(r) for r in captures],
            "as400_order_requests": [dict(r) for r in order_requests],
            "app_flags": [dict(r) for r in app_flags],
        }
        self.rpc_error = rpc_error
        self.now = now
        self.captured_rpc_answer = captured_rpc_answer
        self.rpc_calls = []
        self.select_calls = []
        self.write_calls = []

    def table(self, name: str):
        return _FakeTableQuery(self, name)

    def rpc(self, name: str, params=None):
        self.rpc_calls.append((name, params))
        return _FakeRpcCall(self, name)

    def compute_poll_work(self) -> dict:
        since = (self.now - timedelta(seconds=door.REQUEST_EXPIRE_SEC)).isoformat()
        caps = [c for c in self.tables["as400_captures"] if c.get("status") == "requested"]
        caps.sort(key=lambda c: str(c.get("requested_at") or ""))
        caps_out = [
            {
                "order_number": c.get("order_number"),
                "raw_text": c.get("raw_text"),
                "requested_at": c.get("requested_at"),
            }
            for c in caps[:20]
        ]

        reqs = [
            r
            for r in self.tables["as400_order_requests"]
            if r.get("status") == "queued" and str(r.get("requested_at") or "") >= since
        ]
        reqs.sort(key=lambda r: str(r.get("requested_at") or ""))
        reqs.sort(key=lambda r: str(r.get("purpose") or ""), reverse=True)
        reqs_out = [
            {
                "id": r.get("id"),
                "order_number": r.get("order_number"),
                "attempts": r.get("attempts"),
                "started_at": r.get("started_at"),
                "requested_at": r.get("requested_at"),
                "purpose": r.get("purpose"),
            }
            for r in reqs[:20]
        ]

        flags = [f for f in self.tables["app_flags"] if f.get("key") == stock_reread.FLAG_KEY]
        flag_out = (
            {"enabled": flags[0].get("enabled"), "config": flags[0].get("config")} if flags else {}
        )
        return {
            "captures_requested": caps_out,
            "order_requests_queued": reqs_out,
            "stock_reread": flag_out,
        }


class LegacyOnlySupabase(FakeSupabase):
    """Fake without `.rpc`, forcing the legacy direct-table path."""

    rpc = property(lambda self: (_ for _ in ()).throw(AttributeError("no rpc")))


def _steady_state() -> dict:
    return {
        "last_heartbeat": 100.0,
        "last_reconcile": 100.0,
        "recovered_once": True,
        "requests_failing": False,
        "last_recover_requests": 100.0,
        "poll_work_missing": False,
    }


def test_tick_makes_one_rpc_read_and_feeds_all_consumers(monkeypatch):
    sent = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda client, row, **kw: sent.append(dict(row)) or {"action": "sent"},
    )
    flag_cfg = {"rev": "day-1", "skus": ["03-4035BL", "03-4035BLT"], "max_per_gap": 5000}
    client = FakeSupabase(
        captures=[
            {
                "order_number": "881500",
                "raw_text": "ORDER 881500",
                "status": "requested",
                "requested_at": NOW.isoformat(),
            }
        ],
        order_requests=[
            {
                "id": 7,
                "order_number": "881600",
                "status": "queued",
                "attempts": 0,
                "started_at": None,
                "requested_at": NOW.isoformat(),
                "purpose": "search",
            }
        ],
        app_flags=[{"key": stock_reread.FLAG_KEY, "enabled": True, "config": flag_cfg}],
    )
    # If stock_reread tried to fetch app_flags on its own, this would fail.
    monkeypatch.setattr(
        stock_reread,
        "_client",
        lambda c=None: (_ for _ in ()).throw(AssertionError("unexpected direct app_flags read")),
    )

    door._run_loop_tick(client, "v1", _steady_state(), now_mono=110.0, now=NOW)

    # Una vuelta = una sola lectura (rpc/bay2_poll_work), 0 SELECTs sueltos.
    assert client.rpc_calls == [("bay2_poll_work", {})]
    assert client.select_calls == []
    assert sent == [
        {
            "order_number": "881500",
            "raw_text": "ORDER 881500",
            "requested_at": NOW.isoformat(),
        }
    ]
    assert [r["order_number"] for r in auto_scanner._req_queue] == ["881600"]
    assert auto_scanner._request.is_set()

    # stock_reread y auto_scanner leen el flag de la caché sembrada sin tocar app_flags.
    assert stock_reread.active() is True
    assert stock_reread.next_code() == "03-4035BL"
    assert auto_scanner._reread_waiting() is True
    assert stock_reread.max_per_gap(10) == 5000
    assert stock_reread.progress() == (0, 2)
    assert client.select_calls == []


class _Http404Error(Exception):
    def __init__(self, msg="Not Found", status_code=404):
        super().__init__(msg)
        self.status_code = status_code


@pytest.mark.parametrize(
    "missing_exc",
    [
        APIError(
            {
                "code": "PGRST202",
                "message": "Could not find the function public.bay2_poll_work() in the schema cache",
            }
        ),
        _Http404Error("HTTP 404 Not Found", status_code=404),
        RuntimeError("404: function not found"),
    ],
)
def test_tick_falls_back_when_rpc_missing_and_recovers_when_deployed(monkeypatch, missing_exc):
    sent = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda client, row, **kw: sent.append(dict(row)) or {"action": "sent"},
    )
    flag_cfg = {"rev": "r-fallback", "skus": ["03-3779RD"]}
    client = FakeSupabase(
        captures=[
            {
                "order_number": "881501",
                "raw_text": "ORDER 881501",
                "status": "requested",
                "requested_at": NOW.isoformat(),
            }
        ],
        order_requests=[
            {
                "id": 9,
                "order_number": "881601",
                "status": "queued",
                "attempts": 0,
                "started_at": None,
                # The fallback (poll_order_requests without `now`) filters on the REAL
                # clock: anything older than REQUEST_EXPIRE_SEC is dropped. With the fixed
                # NOW this test passed on 9 Dec 2026 and failed from the 10th on.
                "requested_at": datetime.now(timezone.utc).isoformat(),
                "purpose": "search",
            }
        ],
        app_flags=[{"key": stock_reread.FLAG_KEY, "enabled": True, "config": flag_cfg}],
        rpc_error=missing_exc,
    )
    state = _steady_state()

    door._run_loop_tick(client, "v1", state, now_mono=110.0)

    assert state["poll_work_missing"] is True
    assert client.select_calls == ["as400_captures", "as400_order_requests"]
    assert [r["order_number"] for r in sent] == ["881501"]
    assert [r["order_number"] for r in auto_scanner._req_queue] == ["881601"]
    # stock_reread también cae a su lectura propia de app_flags cuando bay2_poll_work falta.
    assert stock_reread.next_code(client) == "03-3779RD"
    assert client.select_calls == ["as400_captures", "as400_order_requests", "app_flags"]

    # Al desplegar la migración, la siguiente vuelta vuelve automáticamente a 1 sola lectura.
    client.rpc_error = None
    client.select_calls.clear()
    client.rpc_calls.clear()
    door._run_loop_tick(client, "v1", state, now_mono=120.0)

    assert state["poll_work_missing"] is False
    assert client.rpc_calls == [("bay2_poll_work", {})]
    assert client.select_calls == []


def test_non_missing_rpc_error_propagates_instead_of_falling_back():
    client = FakeSupabase(
        rpc_error=APIError({"code": "57014", "message": "canceling statement due to timeout"})
    )
    with pytest.raises(APIError):
        door._run_loop_tick(client, "v1", _steady_state(), now_mono=110.0, now=NOW)
    assert client.select_calls == []


def test_consumers_receive_identical_data_from_rpc_and_legacy_reads(monkeypatch):
    captures = [
        {
            "order_number": "881502",
            "raw_text": "SECOND",
            "status": "requested",
            "requested_at": (NOW - timedelta(minutes=2)).isoformat(),
        },
        {
            "order_number": "881501",
            "raw_text": "FIRST",
            "status": "requested",
            "requested_at": (NOW - timedelta(minutes=5)).isoformat(),
        },
        {
            "order_number": "881500",
            "raw_text": "PENDING",
            "status": "pending",
            "requested_at": (NOW - timedelta(minutes=10)).isoformat(),
        },
    ]
    order_requests = [
        {
            "id": 1,
            "order_number": "881701",
            "status": "queued",
            "attempts": 0,
            "started_at": None,
            "requested_at": (NOW - timedelta(minutes=9)).isoformat(),
            "purpose": "as400_check",
        },
        {
            "id": 2,
            "order_number": "881702",
            "status": "queued",
            "attempts": 1,
            "started_at": None,
            "requested_at": (NOW - timedelta(minutes=1)).isoformat(),
            "purpose": "search",
        },
        {
            "id": 3,
            "order_number": "881703",
            "status": "queued",
            "attempts": 0,
            "started_at": None,
            "requested_at": (NOW - timedelta(minutes=61)).isoformat(),  # expirada > 60 min
            "purpose": "search",
        },
        {
            "id": 4,
            "order_number": "881704",
            "status": "opening",
            "attempts": 1,
            "started_at": NOW.isoformat(),
            "requested_at": (NOW - timedelta(minutes=2)).isoformat(),
            "purpose": "search",
        },
    ]
    flag_cfg = {
        "rev": "day-2",
        "skus": ["03-4035BL", "03-4035BLT"],
        "home": {"03-4035BLT": "03-4035BL"},
        "gap_budget_sec": 7200,
        "max_per_gap": 2500,
    }
    app_flags = [{"key": stock_reread.FLAG_KEY, "enabled": True, "config": flag_cfg}]

    # Camino A: lecturas viejas por separado (sin .rpc)
    sent_legacy = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda client, row, **kw: sent_legacy.append(dict(row)) or {"action": "sent"},
    )
    legacy = LegacyOnlySupabase(
        captures=captures, order_requests=order_requests, app_flags=app_flags, now=NOW
    )
    door.poll_requests(legacy)
    door.poll_order_requests(legacy, now=NOW)
    queue_legacy = [dict(r) for r in auto_scanner._req_queue]
    cfg_legacy = stock_reread.config(legacy)
    next_legacy = stock_reread.next_code(legacy)
    progress_legacy = stock_reread.progress(legacy)
    budget_legacy = stock_reread.gap_budget_sec(300)
    cap_legacy = stock_reread.max_per_gap(10)

    # Limpia estado antes del camino B
    stock_reread._reset_for_tests()
    auto_scanner._req_queue.clear()
    auto_scanner._request.clear()

    # Camino B: una sola llamada RPC bay2_poll_work
    sent_rpc = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda client, row, **kw: sent_rpc.append(dict(row)) or {"action": "sent"},
    )
    rpc_client = FakeSupabase(
        captures=captures, order_requests=order_requests, app_flags=app_flags, now=NOW
    )
    door._run_loop_tick(rpc_client, "v1", _steady_state(), now_mono=110.0)
    queue_rpc = [dict(r) for r in auto_scanner._req_queue]
    cfg_rpc = stock_reread.config()
    next_rpc = stock_reread.next_code()
    progress_rpc = stock_reread.progress()
    budget_rpc = stock_reread.gap_budget_sec(300)
    cap_rpc = stock_reread.max_per_gap(10)

    assert sent_rpc == sent_legacy
    assert [r["order_number"] for r in sent_rpc] == ["881501", "881502"]
    assert queue_rpc == queue_legacy
    assert [r["id"] for r in queue_rpc] == [2, 1]  # search antes que as400_check; >60m fuera
    assert cfg_rpc == cfg_legacy
    assert next_rpc == next_legacy == "03-4035BL"
    assert progress_rpc == progress_legacy == (0, 2)
    assert budget_rpc == budget_legacy == 7200.0
    assert cap_rpc == cap_legacy == 2500
    assert rpc_client.select_calls == []


def test_absent_stock_reread_row_caches_as_off_without_extra_reads():
    client = FakeSupabase(app_flags=[])
    door._run_loop_tick(client, "v1", _steady_state(), now_mono=110.0, now=NOW)
    assert stock_reread.active(client) is False
    assert stock_reread.next_code(client) is None
    assert client.select_calls == []


def test_door_seeded_flag_survives_offhours_jitter_and_falls_back_when_stale(monkeypatch):
    reads = []

    class _FlagClient:
        def table(self, name):
            assert name == "app_flags"
            reads.append(1)
            return _FakeTableQuery(
                FakeSupabase(app_flags=[{"key": stock_reread.FLAG_KEY, "enabled": False}]),
                name,
            )

    monkeypatch.setattr(stock_reread, "flag_ttl_sec", lambda now=None: 300.0)
    fake_mono = iter([100.0, 402.0, 416.0])
    monkeypatch.setattr(stock_reread.time, "monotonic", lambda: next(fake_mono))

    stock_reread.seed_flag({"enabled": True, "config": {"rev": "r1", "skus": ["03-4035BL"]}})
    # A los 302 s (ligero jitter sobre el tick nocturno de 300 s): sigue usando la caché de la puerta.
    assert stock_reread._flag(_FlagClient())["enabled"] is True
    assert reads == []
    # A los 316 s (> 300 + 15 s): la puerta dejó de correr y recupera leyendo app_flags.
    assert stock_reread._flag(_FlagClient())["enabled"] is False
    assert len(reads) == 1


def test_tick_drains_scanner_events_before_polling_work():
    client = FakeSupabase(
        order_requests=[
            {
                "id": 7,
                "order_number": "881500",
                "status": "queued",
                "attempts": 0,
                "started_at": None,
                "requested_at": NOW.isoformat(),
                "purpose": "search",
            }
        ],
        now=NOW,
    )
    auto_scanner._post_request_event({"kind": "started", "id": 7, "order_number": "881500"})
    auto_scanner._post_request_event(
        {"kind": "result", "id": 7, "order_number": "881500", "outcome": "not_in_as400"}
    )

    door._run_loop_tick(client, "v1", _steady_state(), now_mono=110.0, now=NOW)

    # drain_order_request_events actualizó la fila a not_in_as400 ANTES de bay2_poll_work(),
    # así que bay2_poll_work() no la devuelve ni la reencola.
    assert client.tables["as400_order_requests"][0]["status"] == "not_in_as400"
    assert auto_scanner._req_events == []
    assert auto_scanner._req_queue == []
    assert client.select_calls == []


def test_resolve_order_request_captured_send_reads_and_sends_immediately(monkeypatch):
    sent = []
    monkeypatch.setattr(
        door,
        "send_one",
        lambda client, row, **kw: sent.append(row["order_number"]) or {"action": "sent"},
    )
    client = FakeSupabase(
        captures=[
            {
                "order_number": "881500",
                "raw_text": "ORDER 881500",
                "status": "requested",
                "requested_at": NOW.isoformat(),
            }
        ],
        order_requests=[
            {
                "id": 7,
                "order_number": "881500",
                "status": "opening",
                "attempts": 1,
                "started_at": NOW.isoformat(),
                "requested_at": NOW.isoformat(),
                "purpose": "search",
            }
        ],
        captured_rpc_answer="send",
    )

    out = door.resolve_order_request(
        client,
        {"kind": "result", "id": 7, "order_number": "881500", "outcome": "captured"},
        now=NOW,
        publish_fn=lambda c, n: True,
    )

    assert out == "sending"
    assert sent == ["881500"]
    assert client.select_calls == ["as400_captures"]
