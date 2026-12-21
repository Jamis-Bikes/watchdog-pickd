"""
door.py — The captures the watchdog holds, published to Pickd; the requests
Pickd makes, executed here.

Rafael, 2026-09-08: "el watcher se encarga de la parte operativa y pickd de la
visual". Until now the only way to know what the scanner had captured was to
walk to Bay 2 and press Send on this app's own UI. This module turns that
around:

  - every entry in the scan cache is PUBLISHED to `as400_captures` — parsed
    summary, the items with each one's is_bike, the raw screen text — so the
    Live Board can draw the order (FedEx/regular, customer, pallets, bikes,
    parts) before anyone taps anything;
  - a tap on "Traer" in Pickd only flips the row to `requested`; this module
    POLLS for that and sends through `process_order_text`, the exact path the
    Send button always used. Nothing travels from Pickd to Bay 2 — it cannot:
    this Mac is behind the warehouse NAT.

Two things this deliberately does NOT do, both found by review before a line
was written:

  - It does not publish from the capture path. If the watcher auto-deployed
    before the migration, PostgREST would 404 on every put, the scanner's loop
    would treat that as UNAVAILABLE and crawl at one order per five minutes.
    Publishing is a reconciler on its own thread: idempotent, best effort, its
    own backoff — and, for free, the backfill of whatever the cache already
    holds when the table appears.
  - It does not take capture_lock. Sending is database work and never drives
    the terminal. What it DOES take is `busy`, which auto_update checks so an
    update can't restart the process between a picking_lists insert and the
    row being marked sent.

The junk rules live here — ebay, no customer, lost page, stale — because until
8 sep 2026 they only ran when somebody opened the Bay 2 UI (`GET /api/orders`).
That UI was removed on 10 dec 2026; the door is the only place they run.
"""

from __future__ import annotations  # PEP 563: "dict | None" hints on Python 3.9 (Bay 2 Mac)

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import scanned_store
from parser import canonical_sku, normalize_sku

log = logging.getLogger("pickd-door")


# ── switches, read at call time (a .env edit and a restart, never a deploy) ──


def enabled() -> bool:
    return os.getenv("AS400_DOOR", "1") in ("1", "true", "True", "yes")


NY_TZ = ZoneInfo("America/New_York")
DAY_START_HOUR = 6
DAY_END_HOUR = 19


def is_daytime_ny(now: datetime | None = None) -> bool:
    """True Monday to Friday from 06:00 inclusive to 19:00 exclusive, New York time.

    Weekends run at the off-hours pace (9 Dec 2026): the office does not work them, and
    every poll is a line of Supabase's API log, which the free plan caps at 1 GB/month."""
    local = (now or datetime.now(timezone.utc)).astimezone(NY_TZ)
    return local.weekday() < 5 and DAY_START_HOUR <= local.hour < DAY_END_HOUR


def ny_poll_interval(
    day_sec: float,
    offhours_sec: float,
    *,
    override: float | None = None,
    env_var: str | None = None,
    min_sec: float = 1.0,
    now: datetime | None = None,
) -> float:
    """Return `day_sec` Mon–Fri 06:00–19:00 NY and `offhours_sec` outside, unless overridden."""
    if override is not None:
        return float(override)
    if env_var:
        raw = os.getenv(env_var)
        if raw:
            return max(min_sec, float(raw))
    return day_sec if is_daytime_ny(now) else offhours_sec


def _day_poll_sec() -> float:
    return max(3.0, float(os.getenv("AS400_DOOR_POLL_SEC", "10")))


def _offhours_poll_sec() -> float:
    return max(3.0, float(os.getenv("AS400_DOOR_OFFHOURS_POLL_SEC", "300")))


def poll_sec(now: datetime | None = None) -> float:
    """How often requests are picked up: 10 s Mon–Fri 06:00–19:00 NY, 300 s outside."""
    return ny_poll_interval(_day_poll_sec(), _offhours_poll_sec(), now=now)


def listen_safety_sec() -> float:
    """Max time between `bay2_poll_work` calls while LISTEN `bay2_work` is active."""
    return max(10.0, float(os.getenv("AS400_DOOR_LISTEN_SAFETY_SEC", "300")))


POLL_WORK_LIMIT = 20
MAX_DRAIN_PASSES = 25


def _until_open(delay: float, now: datetime | None = None) -> float:
    """Wake at 06:00 NY before the daytime heartbeat timeout takes effect."""
    local = (now or datetime.now(timezone.utc)).astimezone(NY_TZ)
    if local.weekday() < 5 and local.hour < DAY_START_HOUR:
        opening = local.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
        return min(delay, (opening - local).total_seconds())
    return delay


def recover_requests_sec() -> float:
    """How often order requests stuck in `opening` are looked for (5 min by default).

    They only get stuck when the process dies mid-capture and are reclaimed after 3 min,
    so a look every tick (a second GET every 10 s, 9 Dec 2026) bought nothing."""
    return max(10.0, float(os.getenv("AS400_RECOVER_REQUESTS_SEC", "300")))


def heartbeat_sec(now: datetime | None = None) -> float:
    """Beat every 60 s by day, 300 s otherwise. AS400_HEARTBEAT_SEC overrides both."""
    if os.getenv("AS400_HEARTBEAT_SEC"):
        return max(10.0, float(os.environ["AS400_HEARTBEAT_SEC"]))
    outside = max(10.0, float(os.getenv("AS400_HEARTBEAT_OFFHOURS_SEC", "300")))
    return ny_poll_interval(60, outside, now=now)


def reconcile_sec(now: datetime | None = None) -> float:
    """Check for changed captures every minute by day and every five minutes otherwise."""
    return ny_poll_interval(60, 300, env_var="AS400_DOOR_RECONCILE_SEC", min_sec=15, now=now)


def auto_send() -> bool:
    """The lever for the day the numbers say the manual gate is theatre: with
    it on, clean `pending` rows are requested by the reconciler itself. Off,
    because Rafael chose the gate — the human choice at Bay 2 IS today's junk
    filter — and this is measured before it is flipped."""
    return os.getenv("AS400_AUTO_SEND", "0") in ("1", "true", "True", "yes")


def hold_stale_days() -> float:
    """A capture nobody brought in after this long is probably an order that
    will not be picked. Real orders complete in a median of 1.1 h (p90 25 h);
    three days survives a weekend."""
    return float(os.getenv("AS400_HOLD_STALE_DAYS", "3"))


def archive_days() -> float:
    """Today's AUTO_ARCHIVE_DAYS, applied here instead of by a UI poll."""
    return float(os.getenv("AS400_ARCHIVE_DAYS", os.getenv("AUTO_ARCHIVE_DAYS", "8")))


# Bill-to customers whose orders are never picked here (parts-only channels).
JUNK_CUSTOMERS = tuple(
    c.strip()
    for c in os.getenv("AUTO_ARCHIVE_CUSTOMERS", "EBAY PART SALES").split(",")
    if c.strip()
)


def is_junk_customer(customer) -> bool:
    norm = " ".join(str(customer or "").upper().split())
    return any(c in norm for c in JUNK_CUSTOMERS)


# ── one send at a time per order ─────────────────────────────────────────────
# Keyed by ORDER NUMBER. Without it, two sends of the same order at the same
# moment (it was shared with the Bay 2 UI's Send button until that UI was
# removed, 10 dec 2026) run two process_order_text calls that both miss in
# find_existing_order and both create a row — there is no UNIQUE on
# picking_lists.order_number.
sending: set[str] = set()
sending_lock = threading.Lock()

# A send is in flight. auto_update refuses to restart the process while set.
busy = threading.Event()


def claim(order_number: str) -> bool:
    with sending_lock:
        if order_number in sending:
            return False
        sending.add(order_number)
        return True


def release(order_number: str) -> None:
    with sending_lock:
        sending.discard(order_number)


# ── the junk rules (pure) ────────────────────────────────────────────────────


def classify(entry: dict, now: datetime) -> tuple[str, str | None] | None:
    """What state a cached capture belongs in. None = never publish it.

    Order matters: a lost page is held even if the customer is fine; a junk
    customer is junk even if the capture is fresh. Stale is judged last so a
    held row keeps its more specific reason.
    """
    if not entry.get("order_number") or not (entry.get("item_count") or 0):
        return None  # the 'Invalid Order Number' screen an old scanner cached
    # Junk is a Bill-to rule (EBAY PART SALES pays); «no customer» is about who
    # RECEIVES: the Ship-to, or the Bill-to when the capture has no Ship-to
    # (same store, pick up). 29 oct 2026.
    if is_junk_customer(entry.get("customer")):
        return ("junk", "ebay")
    receiver = (entry.get("ship_to") or entry.get("customer") or "").strip()
    if not receiver or receiver == "Unknown":
        return ("held", "no_customer")
    if entry.get("total_mismatch"):
        return ("held", "total_mismatch")

    age_days = _age_days(entry.get("scanned_at"), now)
    if age_days is not None:
        if age_days >= archive_days():
            return ("archived", "stale")
        if age_days >= hold_stale_days():
            return ("held", "stale")
    return ("pending", None)


def _age_days(scanned_at, now: datetime):
    if not scanned_at:
        return None
    try:
        ts = datetime.fromisoformat(str(scanned_at).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds() / 86400.0


# ── what gets published ──────────────────────────────────────────────────────


def build_payload(entry: dict, preview: dict, bike_skus: set) -> dict:
    """The row Pickd will draw the card from.

    Items carry the CANONICAL spelling (`03-3684BR`) and an embedded
    `sku_metadata.is_bike`, because that is what the board's own classifier
    reads: `autoClassifyShippingType` prefers the embedded flag and needs
    `pickingQty`, and its SKU lookup is an exact-string match that the parser's
    normalized `033684BR` would miss — every order would read as parts, FDX.
    """
    items = []
    for it in preview.get("items") or []:
        qty = int(it.get("qty") or 0)
        if qty <= 0:
            continue
        norm = normalize_sku(it.get("sku") or "")
        items.append(
            {
                "sku": canonical_sku(it.get("raw_sku") or it.get("sku") or ""),
                "pickingQty": qty,
                "description": it.get("description"),
                "unit_price": it.get("unit_price"),
                "sku_metadata": {"is_bike": norm in bike_skus},
            }
        )
    shipping = preview.get("shipping_address") or {}
    return {
        "source": entry.get("source"),
        "captured_at": entry.get("scanned_at"),
        "customer": preview.get("customer"),
        "ship_to": preview.get("ship_to")
        or (shipping.get("name") if isinstance(shipping, dict) else None),
        "as400_account_number": preview.get("as400_account_number")
        or entry.get("as400_account_number"),
        "order_date": preview.get("order_date"),
        "item_count": preview.get("item_count"),
        "total_units": preview.get("total_units"),
        "subtotal": preview.get("subtotal"),
        "total_mismatch": bool(preview.get("total_mismatch")),
        "items": items,
        "raw_text": entry.get("raw_text"),
    }


def _signature(status: str, reason, payload: dict) -> str:
    """So an unchanged capture is not re-published every minute."""
    body = json.dumps([status, reason, payload], sort_keys=True, default=str)
    return hashlib.sha1(body.encode("utf-8")).hexdigest()


# ── the reconciler ───────────────────────────────────────────────────────────

# None = not yet loaded from disk; a dict = in-memory cache synced to disk.
_published: dict | None = None
_published_lock = threading.Lock()


def _published_path() -> Path:
    """Persisted next to .scanned_orders.json so hashes survive restarts."""
    env = os.getenv("DOOR_PUBLISHED_PATH")
    if env:
        return Path(env)
    return scanned_store._path().with_name(".door_published.json")


def _load_published() -> dict:
    p = _published_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:  # noqa: BLE001
        log.warning("door: could not read %s (%s) — starting empty", p, e)
        return {}


def _save_published(data: dict) -> None:
    p = _published_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as e:  # noqa: BLE001
        log.warning("door: could not write %s (%s)", p, e)


def _ensure_published() -> dict:
    global _published
    if _published is None:
        _published = _load_published()
    return _published


def _prev_entry(published: dict, key: str) -> tuple[str | None, str | None]:
    prev = published.get(key)
    if isinstance(prev, dict):
        return prev.get("sig"), prev.get("status")
    if isinstance(prev, str):
        return prev, None
    return None, None


def _forget_published(order_number) -> None:
    key = str(order_number)
    with _published_lock:
        published = _ensure_published()
        if key in published:
            del published[key]
            _save_published(published)


def reconcile(client, *, now=None, preview_fn=None, bike_skus=None) -> dict:
    """Publish every cached capture whose state or content changed. Idempotent.

    Published hashes persist next to `.scanned_orders.json` so restarts do not
    re-publish unchanged captures. Entries already archived (past `archive_days()`)
    are never republished once archived or if they arrived already archived.
    """
    from pipeline import preview_order

    now = now or datetime.now(timezone.utc)
    preview_fn = preview_fn or preview_order
    if bike_skus is None:
        from supabase_client import get_bike_skus

        bike_skus = get_bike_skus()

    dirty = False
    counts = {"published": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    try:
        for number, entry in scanned_store.load().items():
            decision = classify(entry, now)
            if decision is None:
                counts["skipped"] += 1
                continue
            status, reason = decision
            key = str(number)
            with _published_lock:
                prev_sig, prev_status = _prev_entry(_ensure_published(), key)
            # An already-archived entry (> archive_days()) must never be republished,
            # even on a restart or when bike_skus changes its payload hash. Only a
            # previously non-archived entry transitions once to 'archived'.
            if status == "archived" and prev_status in (None, "archived"):
                counts["skipped"] += 1
                continue
            try:
                preview = preview_fn(entry.get("raw_text") or "")
            except Exception as e:  # noqa: BLE001 — one bad capture must not stop the rest
                log.warning("door: could not parse cached #%s (%s)", number, e)
                counts["failed"] += 1
                continue
            payload = build_payload(entry, preview, bike_skus)
            sig = _signature(status, reason, payload)
            if prev_sig == sig:
                counts["unchanged"] += 1
                continue
            try:
                _publish(client, number, status, reason, payload, sig, save=False)
                dirty = True
                counts["published"] += 1
            except Exception as e:  # noqa: BLE001
                counts["failed"] += 1
                log.warning("door: publish #%s failed (%s)", number, e)
                if counts["failed"] >= 3:
                    # The table isn't there, or the network is. Say it once and
                    # let the next tick try again; do not walk the whole cache
                    # into the same error.
                    log.error(
                        "door: publishing keeps failing — is the as400_captures migration applied?"
                    )
                    break
    finally:
        if dirty:
            with _published_lock:
                _save_published(_ensure_published())
    return counts


def _publish(
    client, number, status: str, reason, payload: dict, sig: str, *, save: bool = True
) -> None:
    client.rpc(
        "publish_as400_capture",
        {
            "p_order_number": str(number),
            "p_status": status,
            "p_hold_reason": reason,
            "p_payload": payload,
        },
    ).execute()
    with _published_lock:
        published = _ensure_published()
        published[str(number)] = {"sig": sig, "status": status}
        if save:
            _save_published(published)


def publish_cached(client, number, *, now=None, preview_fn=None, bike_skus=None) -> bool:
    """Publish ONE cached capture now, the same way the reconciler does.

    For an order asked for in PickD: `as400_request_captured` reads the row, so
    it cannot wait for the next reconcile. False = nothing publishable cached.
    """
    from pipeline import preview_order

    entry = scanned_store.get(number)
    if not entry:
        return False
    decision = classify(entry, now or datetime.now(timezone.utc))
    if decision is None:
        return False
    status, reason = decision
    if bike_skus is None:
        from supabase_client import get_bike_skus

        bike_skus = get_bike_skus()
    preview = (preview_fn or preview_order)(entry.get("raw_text") or "")
    payload = build_payload(entry, preview, bike_skus)
    _publish(client, number, status, reason, payload, _signature(status, reason, payload))
    return True


# ── the requests ─────────────────────────────────────────────────────────────

SENT_STATUSES = ("created", "appended", "reopened", "duplicate")


def outcome_of(result: dict) -> tuple[str, str | None]:
    """Map a process_order_text result onto the door's states. Pure.

    `duplicate` is `sent`: the order is already on the board, which is the
    whole point. `waiting_locked` is held with that reason so a person can
    unmark waiting in Pickd and tap again. Anything else is held with the
    pipeline's own message.
    """
    status = (result or {}).get("status")
    if status in SENT_STATUSES:
        return ("sent", None)
    if status == "waiting_locked":
        return ("held", "waiting_locked")
    return ("held", status or "error")


def send_one(client, row: dict, *, send_fn=None, find_fn=None, now=None) -> dict:
    """Execute one request. Returns what it did, for the log and the tests."""
    from pipeline import process_order_text
    from supabase_client import find_existing_order

    send_fn = send_fn or process_order_text
    find_fn = find_fn or find_existing_order
    number = str(row["order_number"])
    now_iso = (now or datetime.now(timezone.utc)).isoformat()

    if not claim(number):
        return {"order_number": number, "action": "already sending"}
    busy.set()
    try:
        # requested → sending, and only if it is still requested: a cancel from
        # the phone between the poll and here wins.
        took = (
            client.table("as400_captures")
            .update({"status": "sending", "updated_at": now_iso})
            .eq("order_number", number)
            .eq("status", "requested")
            .execute()
        ).data
        if not took:
            return {"order_number": number, "action": "no longer requested"}

        try:
            result = send_fn(row.get("raw_text") or "", source_name=f"pickd_door:{number}")
        except Exception as e:  # noqa: BLE001 — the row must say why, not the thread
            log.exception("door: send #%s crashed", number)
            client.table("as400_captures").update(
                {
                    "status": "held",
                    "hold_reason": "error",
                    "last_error": str(e)[:500],
                    "updated_at": now_iso,
                }
            ).eq("order_number", number).execute()
            return {"order_number": number, "action": "held", "reason": "error"}

        status, reason = outcome_of(result)
        if status == "sent":
            pl = result.get("picking_list") or {}
            list_id = pl.get("id")
            if not list_id:
                try:
                    found = find_fn(number)
                    list_id = (found or {}).get("id")
                except Exception:  # noqa: BLE001
                    list_id = None
            client.table("as400_captures").update(
                {
                    "status": "sent",
                    "sent_at": now_iso,
                    "picking_list_id": list_id,
                    "result": {k: v for k, v in result.items() if k != "picking_list"},
                    "last_error": None,
                    "updated_at": now_iso,
                }
            ).eq("order_number", number).execute()
            scanned_store.delete(number)
            _forget_published(number)
            log.info("door: sent #%s → %s", number, result.get("status"))
            return {"order_number": number, "action": "sent", "result": result.get("status")}

        client.table("as400_captures").update(
            {
                "status": "held",
                "hold_reason": reason,
                "last_error": (result.get("message") or "")[:500] or None,
                "result": {k: v for k, v in result.items() if k != "picking_list"},
                "updated_at": now_iso,
            }
        ).eq("order_number", number).execute()
        log.info("door: #%s held (%s)", number, reason)
        return {"order_number": number, "action": "held", "reason": reason}
    finally:
        busy.clear()
        release(number)


def poll_requests(client, *, rows: list[dict] | None = None) -> int:
    if rows is None:
        rows = (
            client.table("as400_captures")
            .select("order_number, raw_text, requested_at")
            .eq("status", "requested")
            .order("requested_at")
            .limit(20)
            .execute()
        ).data or []
    for row in rows:
        send_one(client, row)
    return len(rows)


def recover_stuck(client, *, now=None, find_fn=None, stale_after_sec: float = 120.0) -> int:
    """A `sending` older than two minutes was interrupted — a restart, a crash.

    Retrying is safe because the pipeline finds an order by number and answers
    `duplicate`, so: if the picking list exists the request is done, otherwise
    it goes back to `requested` and the next poll takes it.
    """
    from supabase_client import find_existing_order

    find_fn = find_fn or find_existing_order
    now = now or datetime.now(timezone.utc)
    cutoff = datetime.fromtimestamp(now.timestamp() - stale_after_sec, tz=timezone.utc).isoformat()
    rows = (
        client.table("as400_captures")
        .select("order_number")
        .eq("status", "sending")
        .lt("updated_at", cutoff)
        .execute()
    ).data or []
    for row in rows:
        number = str(row["order_number"])
        try:
            found = find_fn(number)
        except Exception:  # noqa: BLE001
            found = None
        if found:
            client.table("as400_captures").update(
                {
                    "status": "sent",
                    "picking_list_id": found.get("id"),
                    "sent_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                }
            ).eq("order_number", number).execute()
            scanned_store.delete(number)
            _forget_published(number)
            log.warning("door: #%s was mid-send at restart — it had landed, marked sent", number)
        else:
            client.table("as400_captures").update(
                {"status": "requested", "updated_at": now.isoformat()}
            ).eq("order_number", number).execute()
            log.warning("door: #%s was mid-send at restart — back to requested", number)
    return len(rows)


def auto_request(client) -> int:
    """AS400_AUTO_SEND: the reconciler asks for clean pending rows itself."""
    rows = (
        client.table("as400_captures")
        .select("order_number")
        .eq("status", "pending")
        .eq("total_mismatch", False)
        .execute()
    ).data or []
    now_iso = datetime.now(timezone.utc).isoformat()
    for row in rows:
        client.table("as400_captures").update(
            {"status": "requested", "requested_at": now_iso, "updated_at": now_iso}
        ).eq("order_number", row["order_number"]).eq("status", "pending").execute()
    return len(rows)


# ── orders asked for from PickD's search (5 nov 2026) ───────────────────────
#
# docs/prds/ask-as400-from-search.md §4 (pickd). A tap on «Bring #n from AS400»
# leaves a `queued` row in as400_order_requests when nothing already holds the
# order. This side reads them, hands them to the scanner (which types them on
# Bay 2 before the sweep), and writes what happened. Every database write of a
# request lives HERE: the scanner only posts events, the same rule as «nothing
# is published from run_scan_step».

REQUEST_OPEN = ("queued", "opening")
# 60 min in the queue and the board shows it as expired (as400_order_request_json);
# typing one of those would bring an order nobody is waiting for any more.
REQUEST_EXPIRE_SEC = 3600.0
# An `opening` this old was interrupted — a restart, a crash (§4.3 step 5).
REQUEST_STUCK_SEC = 180.0
# Interrupted three times ⇒ `failed` (the migration's own definition).
REQUEST_MAX_ATTEMPTS = 3
# The scanner's outcome → the request's final status.
REQUEST_FINAL = {"not_in_as400": "not_in_as400", "void": "void", "wont_open": "wont_open"}


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def poll_order_requests(
    client, *, now=None, enqueue_fn=None, rows: list[dict] | None = None
) -> int:
    """The queue, a person's search first and then oldest first, handed to the scanner.
    Returns how many."""
    import auto_scanner

    enqueue_fn = enqueue_fn or auto_scanner.set_request_queue
    if rows is None:
        now = now or datetime.now(timezone.utc)
        since = datetime.fromtimestamp(now.timestamp() - REQUEST_EXPIRE_SEC, tz=timezone.utc)
        rows = (
            client.table("as400_order_requests")
            .select("id, order_number, attempts, started_at, requested_at, purpose")
            .eq("status", "queued")
            .gte("requested_at", _iso(since))
            # A person searching first ('search' > 'as400_check'): PickD's daytime queue can
            # put dozens of orders here (13 Nov 2026) and nobody at the board waits behind them.
            .order("purpose", desc=True)
            .order("requested_at")
            .limit(20)
            .execute()
        ).data or []
    enqueue_fn(rows)
    return len(rows)


def _retry_or_fail(client, event: dict, now: datetime, detail) -> str:
    """Back to the queue, or `failed` on the third interrupted attempt."""
    attempts = int(event.get("attempts") or 0)
    row = {"updated_at": _iso(now), "detail": (detail or None)}
    if attempts >= REQUEST_MAX_ATTEMPTS:
        row.update(status="failed", resolved_at=_iso(now))
    else:
        row["status"] = "queued"
    client.table("as400_order_requests").update(row).eq("id", event["id"]).in_(
        "status", list(REQUEST_OPEN)
    ).execute()
    return row["status"]


def resolve_order_request(client, event: dict, *, now=None, publish_fn=None, send_fn=None) -> str:
    """Write one scanner event. Returns what the row became (for logs/tests).

    `started` → opening (only from queued: a row the board already closed stays
    closed). `result` → the final state, or back to the queue. A good capture is
    published at once and handed to `as400_request_captured`, which decides in
    SQL — in PickD already, invoiced, held — and on `send` the door sends it in
    the act instead of waiting for the next tick.
    """
    now = now or datetime.now(timezone.utc)
    publish_fn = publish_fn or publish_cached
    send_fn = send_fn or poll_requests
    rid = event["id"]
    number = event.get("order_number")

    if event["kind"] == "started":
        took = (
            client.table("as400_order_requests")
            .update(
                {
                    "status": "opening",
                    "attempts": int(event.get("attempts") or 1),
                    "started_at": event.get("started_at") or _iso(now),
                    "updated_at": _iso(now),
                }
            )
            .eq("id", rid)
            .eq("status", "queued")
            .execute()
        ).data
        if not took:
            log.info("door: request %s (#%s) was no longer queued", rid, number)
            return "not queued"
        return "opening"

    outcome = event.get("outcome")
    if outcome in REQUEST_FINAL:
        status = REQUEST_FINAL[outcome]
        client.table("as400_order_requests").update(
            {
                "status": status,
                "resolved_at": _iso(now),
                "updated_at": _iso(now),
                "detail": event.get("detail"),
            }
        ).eq("id", rid).in_("status", list(REQUEST_OPEN)).execute()
        log.info("door: request %s — #%s is %s", rid, number, status)
        return status

    if outcome == "captured":
        if not publish_fn(client, number):
            return _retry_or_fail(client, event, now, "the capture is not in the cache")
        said = (client.rpc("as400_request_captured", {"p_request_id": rid}).execute()).data
        log.info("door: request %s — #%s captured, PickD says %s", rid, number, said)
        if said == "send":
            send_fn(client)
            return "sending"
        if said == "missing":
            return _retry_or_fail(client, event, now, "no capture row to read")
        return str(said)

    return _retry_or_fail(client, event, now, event.get("detail"))


def drain_order_request_events(client, **kw) -> int:
    """Write every event the scanner left, in order. An event leaves the list
    only once written, so a network blip retries it on the next tick."""
    import auto_scanner

    n = 0
    while True:
        event = auto_scanner.peek_request_event()
        if event is None:
            return n
        resolve_order_request(client, event, **kw)
        auto_scanner.pop_request_event()
        n += 1


def recover_stuck_requests(client, *, now=None, held=None) -> int:
    """`opening` for more than three minutes and not in this process's hands:
    a restart cut it (auto_update, a crash). Back to the queue, or failed."""
    import auto_scanner

    now = now or datetime.now(timezone.utc)
    held = auto_scanner.requests_held() if held is None else held
    cutoff = datetime.fromtimestamp(now.timestamp() - REQUEST_STUCK_SEC, tz=timezone.utc)
    rows = (
        client.table("as400_order_requests")
        .select("id, order_number, attempts")
        .eq("status", "opening")
        .lt("updated_at", _iso(cutoff))
        .execute()
    ).data or []
    n = 0
    for row in rows:
        if row["id"] in held:
            continue
        became = _retry_or_fail(client, row, now, "interrupted while opening")
        log.warning(
            "door: request %s (#%s) was cut mid-opening — %s",
            row["id"],
            row.get("order_number"),
            became,
        )
        n += 1
    return n


# ── the pulse ────────────────────────────────────────────────────────────────


def _version() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def heartbeat(client, version: str) -> None:
    """Say we are alive, and say what we are doing.

    The second half is not decoration. Why the catalogue step is idle lives in
    Bay 2's log, and reading that log means typing on Bay 2 — which IS the
    operator coming back, which is one of the reasons the step stands down. The
    diagnosis switched off the thing it was measuring (Rafael, 10 sep 2026). It
    rides the beat that was already going out; no new write, no new schedule.
    """
    row = {
        "id": 1,
        "seen_at": datetime.now(timezone.utc).isoformat(),
        "version": version,
    }
    try:
        import auto_scanner

        gap = auto_scanner.gap_state()
        row["last_gap_reason"] = gap.get("reason")
        row["last_gap_at"] = gap.get("at")
        row["skus_read_total"] = gap.get("read")
        # Whether the terminal answers at all, and where it got stuck if not.
        # This lived only in the process that paints Bay 2's own dot, so from
        # anywhere else a jammed scanner looked exactly like a quiet weekend
        # (12 sep 2026, 00:20 NY).
        h = auto_scanner.as400_health()
        row["as400_state"] = (
            h["state"] if h["state"] != "err" or not h.get("parked") else f"err: {h['parked']}"
        )
        # A person on Bay 2: an order asked for in PickD waits for them, and the
        # board says so («Bay 2 is in use») instead of just «queued».
        row["operator_seen_at"] = auto_scanner.operator_seen_at()
    except Exception:  # noqa: BLE001 — the beat matters more than the detail
        pass
    try:
        client.table("as400_watcher_heartbeat").upsert(row).execute()
    except Exception:
        # Before pickd's migration 20261105164051 the column is not there and
        # PostgREST refuses the whole row: the beat goes out without it.
        if row.pop("operator_seen_at", "absent") == "absent":
            raise
        client.table("as400_watcher_heartbeat").upsert(row).execute()


# ── the thread ───────────────────────────────────────────────────────────────

_stop = threading.Event()
_thread: threading.Thread | None = None


def _due(last_at: float | None, now_mono: float, interval: float, *, slack: float = 0.0) -> bool:
    return last_at is None or (now_mono - last_at) >= max(0.0, interval - slack)


def _is_missing_rpc_error(exc: Exception) -> bool:
    """True when `bay2_poll_work` is not deployed yet (PostgREST PGRST202 / HTTP 404)."""
    code = getattr(exc, "code", None)
    if code in ("PGRST202", "42883", "404", 404):
        return True
    if getattr(exc, "status_code", None) == 404 or getattr(exc, "status", None) == 404:
        return True
    resp = getattr(exc, "response", None)
    if getattr(resp, "status_code", None) == 404:
        return True
    msg = str(exc)
    return (
        "PGRST202" in msg
        or "Could not find the function" in msg
        or "42883" in msg
        or bool(re.search(r"\b404\b", msg))
    )


def poll_work(client) -> dict | None:
    """Fetch requested captures, queued order requests, and `as400_stock_reread` in one RPC.

    Returns None when `bay2_poll_work` is missing (PGRST202 / 404) so the loop falls back to
    the separate queries and the watcher can deploy before or after the migration.
    """
    if not hasattr(client, "rpc"):
        return None
    try:
        res = client.rpc("bay2_poll_work", {}).execute()
    except Exception as exc:  # noqa: BLE001
        if _is_missing_rpc_error(exc):
            return None
        raise
    data = getattr(res, "data", None)
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
        data = data[0]
    if not isinstance(data, dict):
        raise ValueError(f"bay2_poll_work returned unexpected payload: {type(data).__name__}")
    return data


def _run_order_requests_step(state: dict, fn) -> bool:
    try:
        fn()
        return True
    except Exception as e:  # noqa: BLE001
        # Once per bad run, not every ten seconds.
        (log.info if state["requests_failing"] else log.warning)(
            "door: order requests tick failed (%s)", e
        )
        state["requests_failing"] = True
        return False


def _scanner_queue_nonempty() -> bool:
    import auto_scanner

    with auto_scanner._req_lock:
        return bool(auto_scanner._req_queue)


def _poll_and_drain_work(client, state: dict, *, req_ok: bool, is_listening: bool) -> str:
    """Call `bay2_poll_work` and drain while either list hits its `LIMIT 20`.

    `poll_requests` moves captures out of `requested` synchronously, so repeating
    drains them completely. `poll_order_requests` only copies queued rows into
    memory (they stay `queued` in Postgres until the scanner takes them), so we
    compare unordered ID sets separately for captures and order requests and stop
    when neither saturated side makes progress.

    Returns one of:
    - `"done"`: drained cleanly (or fell back to legacy separate polls).
    - `"truncated"`: only `order_requests_queued` stayed saturated with the same
      ID set (waiting for the scanner to work through the local queue).
    - `"stalled"`: `captures_requested` stayed saturated with the same ID set.
    - `"max_passes"`: hit `MAX_DRAIN_PASSES` with saturated work remaining.
    """
    import stock_reread

    prev_cap_ids = state.get("last_stuck_cap_ids")
    prev_req_ids = state.get("last_stuck_req_ids")
    req_saturated = False
    passes = 0

    for _ in range(MAX_DRAIN_PASSES):
        passes += 1
        try:
            work = poll_work(client)
        except Exception:
            stock_reread.clear_seeded_ttl()
            raise
        if work is None:
            stock_reread.clear_seeded_ttl()
            if hasattr(client, "rpc") and not state.get("poll_work_missing"):
                log.warning(
                    "door: bay2_poll_work RPC not available — falling back to separate polls"
                )
                state["poll_work_missing"] = True
            poll_requests(client)
            if _run_order_requests_step(state, lambda: poll_order_requests(client)) and req_ok:
                state["requests_failing"] = False
            state["order_requests_truncated"] = False
            state["last_stuck_cap_ids"] = None
            state["last_stuck_req_ids"] = None
            return "done"

        if state.get("poll_work_missing"):
            log.info("door: bay2_poll_work RPC is active again")
            state["poll_work_missing"] = False
        if "stock_reread" in work:
            stock_reread.seed_flag(
                work.get("stock_reread"),
                ttl_sec=listen_safety_sec() if is_listening else None,
            )
        captures = work.get("captures_requested") or []
        queued = work.get("order_requests_queued") or []
        poll_requests(client, rows=captures)
        if (
            _run_order_requests_step(state, lambda q=queued: poll_order_requests(client, rows=q))
            and req_ok
        ):
            state["requests_failing"] = False

        cap_saturated = len(captures) >= POLL_WORK_LIMIT
        req_saturated = len(queued) >= POLL_WORK_LIMIT
        if not cap_saturated:
            state["last_stuck_cap_ids"] = None
        if not req_saturated:
            state["last_stuck_req_ids"] = None
            state["order_requests_truncated"] = False
        if not (cap_saturated or req_saturated):
            return "done"

        cap_ids = frozenset(str(r.get("order_number")) for r in captures)
        req_ids = frozenset((r.get("id"), str(r.get("order_number"))) for r in queued)
        cap_progress = cap_saturated and cap_ids != prev_cap_ids
        req_progress = req_saturated and req_ids != prev_req_ids
        if not (cap_progress or req_progress):
            state["last_stuck_cap_ids"] = cap_ids if cap_saturated else None
            state["last_stuck_req_ids"] = req_ids if req_saturated else None
            state["order_requests_truncated"] = req_saturated
            return "stalled" if cap_saturated else "truncated"

        if cap_progress:
            state["last_stuck_cap_ids"] = None
        if req_progress:
            state["last_stuck_req_ids"] = None
        prev_cap_ids = cap_ids if cap_saturated else None
        prev_req_ids = req_ids if req_saturated else None

    log.warning("door: bay2_poll_work drain hit %d passes — yielding until next tick", passes)
    state["order_requests_truncated"] = req_saturated
    state["last_stuck_cap_ids"] = None
    state["last_stuck_req_ids"] = None
    return "max_passes"


def _next_wait_delay(
    state: dict,
    *,
    now_mono: float,
    is_listening: bool,
    now: datetime | None = None,
) -> float:
    """Seconds the door loop should sleep before its next tick."""
    import work_listener

    if not is_listening or state.get("poll_work_missing"):
        return _until_open(poll_sec(now), now)

    remaining = []
    work_poll_after = state.get("work_poll_after")
    if state.get("work_poll_pending"):
        if work_poll_after is None:
            return 0.0
        remaining.append(max(0.0, work_poll_after - now_mono))
    elif work_poll_after is not None and work_listener.has_pending_notify():
        remaining.append(max(0.0, work_poll_after - now_mono))

    intervals = (
        ("last_poll_work", listen_safety_sec()),
        ("last_heartbeat", heartbeat_sec(now)),
        ("last_reconcile", reconcile_sec(now)),
    )
    for key, interval in intervals:
        last_at = state.get(key)
        if last_at is None:
            return 0.0
        remaining.append(max(0.0, interval - (now_mono - last_at)))

    next_recover = state.get("next_recover_requests_at")
    if next_recover is not None:
        remaining.append(max(0.0, next_recover - now_mono))
    else:
        last_recover = state.get("last_recover_requests")
        if last_recover is None:
            return 0.0
        remaining.append(max(0.0, recover_requests_sec() - (now_mono - last_recover)))

    return _until_open(min(remaining), now)


def _run_loop_tick(client, version: str, state: dict, *, now_mono: float | None = None) -> None:
    import work_listener

    tick_mono = time.monotonic() if now_mono is None else now_mono
    if _due(state["last_heartbeat"], tick_mono, heartbeat_sec(), slack=0.5):
        heartbeat(client, version)
        state["last_heartbeat"] = tick_mono
    if not state["recovered_once"]:
        recover_stuck(client)
        state["recovered_once"] = True

    # Drain scanner results and recover stuck opening rows BEFORE polling the DB so
    # bay2_poll_work() never hands back a request this tick already closed or started,
    # and immediately sees any row recover_stuck_requests just returned to queued.
    drained = [0]
    next_recover = state.get("next_recover_requests_at")
    if next_recover is not None:
        recover_due = tick_mono >= next_recover - 0.5
    else:
        recover_due = _due(
            state.get("last_recover_requests"), tick_mono, recover_requests_sec(), slack=0.5
        )

    def _drain_and_recover() -> None:
        drained[0] = drain_order_request_events(client) or 0
        if recover_due:
            recover_stuck_requests(client)
            state["last_recover_requests"] = tick_mono
            state["recover_failures"] = 0
            state["next_recover_requests_at"] = tick_mono + recover_requests_sec()

    req_ok = _run_order_requests_step(state, _drain_and_recover)
    if not req_ok and recover_due:
        fails = int(state.get("recover_failures") or 0) + 1
        state["recover_failures"] = fails
        backoff = min(recover_requests_sec(), poll_sec() * (2 ** min(fails, 5)))
        state["next_recover_requests_at"] = tick_mono + backoff

    is_listening = work_listener.listening()
    work_poll_after = state.get("work_poll_after")
    cooldown_active = work_poll_after is not None and tick_mono < work_poll_after - 0.5
    notified = work_listener.consume_notify()
    if notified:
        state["work_poll_pending"] = True
    refill_truncated = bool(
        drained[0] > 0 and state.get("order_requests_truncated") and not _scanner_queue_nonempty()
    )
    poll_due = (
        not is_listening
        or bool(state.get("poll_work_missing"))
        or (
            not cooldown_active
            and (
                bool(state.get("work_poll_pending"))
                or refill_truncated
                or _due(state.get("last_poll_work"), tick_mono, listen_safety_sec(), slack=0.5)
            )
        )
    )
    if poll_due:
        # Keep the pending flag (with no cooldown) until the drain returns so a
        # transient RPC failure retries right after backoff instead of waiting 300 s.
        state["work_poll_pending"] = True
        state["work_poll_after"] = None
        outcome = _poll_and_drain_work(client, state, req_ok=req_ok, is_listening=is_listening)
        if outcome == "done":
            state["work_poll_pending"] = False
            state["work_poll_after"] = None
        elif outcome == "truncated":
            state["work_poll_pending"] = False
            state["work_poll_after"] = tick_mono + poll_sec()
        else:
            # "max_passes" or "stalled": keep pending, wait at least poll_sec().
            state["work_poll_pending"] = True
            state["work_poll_after"] = tick_mono + poll_sec()
        state["last_poll_work"] = tick_mono if now_mono is not None else time.monotonic()

    if _due(state["last_reconcile"], tick_mono, reconcile_sec(), slack=0.5):
        counts = reconcile(client)
        if counts["published"]:
            log.info("door: reconciled — %s", counts)
        if auto_send():
            n = auto_request(client)
            if n:
                log.info("door: AS400_AUTO_SEND requested %d pending capture(s)", n)
        state["last_reconcile"] = tick_mono


def _loop() -> None:
    import work_listener
    from supabase_client import get_client

    version = _version()
    client = None
    state = {
        "last_heartbeat": None,
        "last_reconcile": None,
        "last_poll_work": None,
        "work_poll_pending": False,
        "work_poll_after": None,
        "last_stuck_cap_ids": None,
        "last_stuck_req_ids": None,
        "recovered_once": False,
        "requests_failing": False,
        "last_recover_requests": None,
        "next_recover_requests_at": None,
        "recover_failures": 0,
        "poll_work_missing": False,
        "order_requests_truncated": False,
    }
    failures = 0
    log.info(
        "door: open — polling requests every %.0fs (NY 6–19h) / %.0fs (off-hours), "
        "listen safety %.0fs, heartbeat every %.0fs, reconciling every %.0fs",
        _day_poll_sec(),
        _offhours_poll_sec(),
        listen_safety_sec(),
        heartbeat_sec(),
        reconcile_sec(),
    )

    while not _stop.is_set():
        # Clear BEFORE ticking so any scanner event or NOTIFY arriving while we
        # process leaves the event set and wakes the next iteration immediately.
        auto_scanner_events().clear()
        try:
            if client is None:
                client = get_client()
            _run_loop_tick(client, version, state)
            failures = 0
            now_after = time.monotonic()
            work_poll_after = state.get("work_poll_after")
            cooling_down = work_poll_after is not None and now_after < work_poll_after - 0.5
            if not cooling_down and (
                work_listener.has_pending_notify()
                or (state.get("work_poll_pending") and work_poll_after is None)
            ):
                delay = 0.0
            else:
                delay = _next_wait_delay(
                    state,
                    now_mono=now_after,
                    is_listening=work_listener.listening(),
                )
        except Exception as e:  # noqa: BLE001 — the loop outlives any single failure
            failures += 1
            # Back off, and say it at ERROR only once it stops looking like a blip.
            delay = min(300.0, poll_sec() * (2 ** min(failures, 5)))
            (log.error if failures >= 3 else log.info)(
                "door: tick failed (%s) — next try in %.0fs", e, delay
            )
            if not _stop.is_set():
                auto_scanner_events().clear()
        # Woken early when the scanner finishes a request or LISTEN receives a
        # bay2_work notification.
        if delay > 0 and not _stop.is_set():
            auto_scanner_events().wait(delay)


def auto_scanner_events() -> threading.Event:
    import auto_scanner

    return auto_scanner.request_events_ready


def start_door() -> None:
    """Start the door thread (idempotent). Gated by AS400_DOOR."""
    global _thread
    import work_listener

    if not enabled():
        log.info("door: disabled (AS400_DOOR is off)")
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    work_listener.start_listener(on_wake=auto_scanner_events().set)
    _thread = threading.Thread(target=_loop, daemon=True, name="door")
    _thread.start()


def signal_stop_door() -> None:
    _stop.set()
    auto_scanner_events().set()


def join_door(*, timeout: float = 5.0) -> bool:
    t = _thread
    if t is not None and t is not threading.current_thread():
        t.join(timeout=timeout)
    return t is None or not t.is_alive()


def stop_door(*, timeout: float = 6.0) -> None:
    import work_listener

    signal_stop_door()
    if not work_listener.stop_listener(timeout=timeout):
        log.warning("door: work_listener did not stop within %.1fs", timeout)
    if not join_door(timeout=timeout):
        log.warning("door: thread did not stop within %.1fs", timeout)
