"""
The cached bike catalog (supabase_client.get_bike_skus). Supabase mocked.

estimate_pallets used to live here too; it was the watcher's port of Pickd's
pallet rule, drifted from it, and only fed a line of text on a card. Pickd
counts pallets on the board and in Double Check. The catalog cache stays: door.py
embeds is_bike into every capture it publishes.
"""

import supabase_client


class _FakeBikeQuery:
    def __init__(self, rows, calls):
        self.rows = rows
        self.calls = calls
        self._ordered = None
        self._start = 0
        self._end = len(rows) - 1

    def select(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def order(self, col, **k):
        self._ordered = col
        return self

    def range(self, start, end):
        self._start = start
        self._end = end
        return self

    def execute(self):
        self.calls.append((self._ordered, self._start, self._end))
        return type("R", (), {"data": self.rows[self._start : self._end + 1]})()


class _FakeClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def table(self, name):
        assert name == "sku_metadata"
        return _FakeBikeQuery(self.rows, self.calls)


def test_get_bike_skus_is_cached(monkeypatch):
    client = _FakeClient([{"sku": "03-3684BR"}, {"sku": "01-0530"}])
    monkeypatch.setattr(supabase_client, "get_client", lambda: client)
    supabase_client._bike_skus_cache.update({"skus": None, "at": 0.0})

    first = supabase_client.get_bike_skus()
    second = supabase_client.get_bike_skus()

    assert first == {"033684BR", "010530"}  # normalized, the way the parser spells them
    assert second is first and len(client.calls) == 1


def test_get_bike_skus_paginates_past_postgrest_1000_cap(monkeypatch):
    rows = [{"sku": f"03-{i:04d}BR"} for i in range(1176)]
    client = _FakeClient(rows)
    monkeypatch.setattr(supabase_client, "get_client", lambda: client)
    supabase_client._bike_skus_cache.update({"skus": None, "at": 0.0})

    skus = supabase_client.get_bike_skus()

    assert len(skus) == 1176
    assert "030000BR" in skus and "031175BR" in skus
    assert client.calls == [("sku", 0, 999), ("sku", 1000, 1999)]


def test_get_bike_skus_stops_after_exact_page_boundary(monkeypatch):
    rows = [{"sku": f"03-{i:04d}BR"} for i in range(1000)]
    client = _FakeClient(rows)
    monkeypatch.setattr(supabase_client, "get_client", lambda: client)
    supabase_client._bike_skus_cache.update({"skus": None, "at": 0.0})

    skus = supabase_client.get_bike_skus()

    assert len(skus) == 1000
    assert client.calls == [("sku", 0, 999), ("sku", 1000, 1999)]
