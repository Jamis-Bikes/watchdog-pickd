"""
customer_enrichment.py — The dealer's phone and e-mail from AS400, in the gaps
between orders, and the map of where the CONTACT lives.

Rafael, 29 sep 2026: «empieza con la fase de los datos alcanzables, luego tienes
que mandar al watcher a explorar cada opción para descubrir el mapa completo. Lo
que queremos es lo que dice contact en esta orden». The printed pack slip of
881753 carries `TELEPHONE (201) 891-5500` and `CONTACT MICHAEL PORRARO-OWNER`;
ORDER INQUIRY shows neither, and nobody has found the screen that does.

Same rules as the SKU queue (sku_enrichment.py), which is the precedent this
copies on purpose. The reachable data (docs/customer-enrichment.md): CUSTOMER
DISPLAY has `Phone No` and `EMAIL Address`. One account at a time, inside the
scanner's not-found gap, under the same `capture_lock` and operator-idle gate. The
account on screen must be the one asked for, or nothing is written; and a value
already in PickD is never overwritten.

The expedition that opened every function key and menu option to find the
CONTACT ran on 29 sep 2026 and was switched off (`config.explore: false`); its
code was removed on 10 dec 2026 with the rest of what nothing used any more.

Switched on from PickD, not from Bay 2's .env: `app_flags` row
`as400_customer_enrich` (`enabled`, `config.write`). An env var, when set, wins —
`CUSTOMER_ENRICH=0` is the kill switch on the Mac itself.
"""

from __future__ import annotations  # "dict | None" hints on Python 3.9 (Bay 2 Mac)

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from as400_capture import (
    AS400Disconnected,
    AS400ManualLoginRequired,
    CaptureError,
    OperatorTookOver,
    capture_customer_display,
)
from parser import mask_bank_numbers, parse_customer_display

log = logging.getLogger("pickd-customer-enrichment")

FLAG_KEY = "as400_customer_enrich"

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _client(client=None):
    if client is not None:
        return client
    from supabase_client import get_client

    return get_client()


# ── the switch, from PickD ───────────────────────────────────────────────────
_flag_cache: dict = {"at": 0.0, "row": None}


def _flag(client=None) -> dict:
    """The `app_flags` row, cached for 60 s by day and 300 s outside. No row, or no way to
    read it, is OFF: a feature that drives the terminal starts only when asked."""
    from door import ny_poll_interval

    now = time.monotonic()
    if _flag_cache["row"] is not None and now - _flag_cache["at"] < ny_poll_interval(60, 300):
        return _flag_cache["row"]
    row = {}
    try:
        res = (
            _client(client)
            .table("app_flags")
            .select("enabled, config")
            .eq("key", FLAG_KEY)
            .limit(1)
            .execute()
        )
        row = (res.data or [{}])[0] or {}
    except Exception as e:  # noqa: BLE001 — unreadable means off, never on
        log.warning("customer enrich: could not read app_flags (%s) — treating as off", e)
    _flag_cache.update(at=now, row=row)
    return row


def _config(client=None) -> dict:
    cfg = _flag(client).get("config")
    return cfg if isinstance(cfg, dict) else {}


def _env_bool(name: str):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    return raw.strip() in ("1", "true", "True", "yes")


def enabled(client=None) -> bool:
    env = _env_bool("CUSTOMER_ENRICH")
    return env if env is not None else bool(_flag(client).get("enabled"))


def writes_enabled(client=None) -> bool:
    """E2's switch. Off: the step reads, logs what it would write, and writes nothing."""
    env = _env_bool("CUSTOMER_ENRICH_WRITE")
    return env if env is not None else bool(_config(client).get("write"))


def gap_budget_sec(client=None) -> float:
    return max(0.0, float(_config(client).get("gap_budget_sec", 300)))


def max_per_gap(client=None) -> int:
    return max(1, int(_config(client).get("max_per_gap", 10)))


# ── what has been read, so a read-only phase does not ask twice ──────────────


def _seen_path() -> Path:
    return Path(
        os.getenv(
            "CUSTOMER_SEEN_PATH",
            str(Path(__file__).resolve().parent / ".customer_seen.json"),
        )
    )


def load_seen() -> dict:
    try:
        p = _seen_path()
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception as e:  # noqa: BLE001
        log.warning("customer enrich: could not read the seen list: %s", e)
    return {}


MAX_FAILED_TRIES = 3


def remember(key: str, entry: dict) -> None:
    with _lock:
        data = load_seen()
        tries = (data.get(key) or {}).get("tries", 0) + 1
        data[key] = {**entry, "tries": tries, "at": _now()}
        p = _seen_path()
        tmp = p.with_suffix(p.suffix + ".tmp")
        # Masked as a whole: entries written before the masking existed (the
        # first reads of 29 sep) are cleaned by the next write, not kept for ever.
        tmp.write_text(
            mask_bank_numbers(json.dumps(data, ensure_ascii=False, indent=2)), encoding="utf-8"
        )
        os.replace(tmp, p)


def account_key(account, suffix="00") -> str:
    return f"{str(account).strip()}-{str(suffix or '00').strip().zfill(2)}"


# ── the queue ────────────────────────────────────────────────────────────────


def rank_customers(customers, orders, seen=None, today=None, writes=False) -> list:
    """Who to read next, pure so it is testable.

    `customers`: rows with id, as400_account, ship_to_varies, phone, email.
    `orders`: picking_lists rows with customer_id — TODAY's orders only.

    Only the customers of today's orders (Rafael, 29 sep 2026: «lo importante es
    cumplir con las órdenes que se registraron en el día, no tenemos que volvernos
    locos buscando información de clientes de órdenes antiguas»). Only accounts
    AS400 can be asked for, never `ship_to_varies` (end consumer, eBay, warranty),
    never one already read, and never one that has both phone and e-mail already.
    """
    seen = seen or {}
    count: dict = {}
    for o in orders or []:
        cid = o.get("customer_id")
        if cid:
            count[cid] = count.get(cid, 0) + 1
    out = []
    for c in customers or []:
        if c.get("id") not in count:
            continue
        acct = str(c.get("as400_account") or "").strip()
        if not acct.isdigit() or c.get("ship_to_varies") or is_rep_account(acct):
            continue
        if c.get("phone") and c.get("email"):
            continue
        prior = seen.get(account_key(acct))
        # A write is final (❓2: no refresh), and so is a read that had nothing
        # to write — or any read while writing is off. A read that DID have a plan
        # comes back once writing is on: the read-only phase of 29 sep read them,
        # and they must not stay unwritten for ever. A failure is retried a few
        # times — the first run failed on every account because of how the number
        # was typed, and that must not bury them either.
        if prior:
            action = prior.get("action")
            pending = action == "read" and writes and bool(prior.get("plan"))
            if action in ("read", "written") and not pending:
                continue
            if action not in ("read", "written") and prior.get("tries", 1) >= MAX_FAILED_TRIES:
                continue
        out.append(c)
    out.sort(key=lambda c: (-count.get(c["id"], 0), c.get("name") or ""))
    return out


def today_start_utc(now=None) -> str:
    """Midnight of today in New York — the warehouse's day — as a UTC timestamp.

    `Z`, never `+00:00`: the `+` travels unencoded in the query string, PostgREST
    reads it as a space and rejects the filter — the first run on Bay 2 died
    there, before a single customer (29 sep 2026)."""
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    local = (now or datetime.now(timezone.utc)).astimezone(ny)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_queue(client=None) -> list:
    cl = _client(client)
    customers = (
        cl.table("customers")
        .select("id, name, as400_account, ship_to_varies, phone, email")
        .limit(5000)
        .execute()
        .data
        or []
    )
    since = today_start_utc()
    orders = (
        cl.table("picking_lists")
        .select("customer_id, created_at")
        .gte("created_at", since)
        .limit(5000)
        .execute()
        .data
        or []
    )
    return rank_customers(customers, orders, load_seen(), writes=writes_enabled(client))


# ── what a read would write ──────────────────────────────────────────────────


def is_rep_account(account) -> bool:
    """A 055xxxx account is a rep's sample account (JOHN EPPLEY, HAMISH PARSONS…):
    its CUSTOMER DISPLAY says `SAMPLE ACCOUNT`, never a dealer's contact."""
    a = str(account or "").strip().lstrip("0")
    return len(a) == 6 and a.startswith("55")


def plan_write(row: dict, parsed: dict) -> dict:
    """The columns a read fills. Pure, and it is the whole write rule:

    - the screen's account must be the one asked for, or nothing at all;
    - only an empty column is filled — a phone a person typed is never replaced;
    - `contact_name` is the Bike Buyer when it is a person (the CONTACT of the
      pack slip — 881753 ⇄ WYCKOFF, 29 sep 2026). It lives on the customer's
      addresses (`customer_addresses.contact_name`, the column FedEx reads), so
      it is planned apart, under `_addresses`, and filled only where empty.
    """
    asked = str(row.get("as400_account") or "").strip()
    got = str(parsed.get("account") or "").strip()
    if not asked or not got or int(asked) != int(got):
        return {}
    plan = {}
    if parsed.get("phone") and not (row.get("phone") or "").strip():
        plan["phone"] = parsed["phone"]
    if parsed.get("email") and not (row.get("email") or "").strip():
        plan["email"] = parsed["email"]
    if parsed.get("contact"):
        plan["_addresses"] = {"contact_name": parsed["contact"]}
    return plan


def apply_write(customer_id: str, plan: dict, client=None) -> int:
    """An update by id that only lands on columns still empty (the `is null`
    filters repeat the rule in the database, so a phone typed between the read
    and the write is not overwritten either)."""
    written = 0
    cl = _client(client)
    addresses = plan.get("_addresses") or {}
    for col, value in addresses.items():
        # Only the default address: the dealer's own store. Writing it on every
        # row put WYCKOFF's owner on a junk row and Consumer All Access's buyer
        # on LUCKY BIKES (29 oct 2026).
        res = (
            cl.table("customer_addresses")
            .update({col: value})
            .eq("customer_id", customer_id)
            .eq("is_default", True)
            .is_(col, "null")
            .execute()
        )
        written += len(res.data or [])
    for col, value in plan.items():
        if col == "_addresses":
            continue
        res = (
            cl.table("customers")
            .update({col: value})
            .eq("id", customer_id)
            .is_(col, "null")
            .execute()
        )
        written += len(res.data or [])
    return written


def keep_screen(label: str, classified: str, after: str, raw: str, client=None) -> bool:
    """Every customer screen is kept, not a sample: they are the evidence for
    where the CONTACT is, and there are a few hundred at most."""
    if not raw:
        return False
    try:
        _client(client).table("as400_screens").insert(
            {"sku": label, "classified": classified, "after": after, "raw": mask_bank_numbers(raw)}
        ).execute()
        return True
    except Exception as e:  # noqa: BLE001 — looking cannot take the step down
        log.warning("customer enrich: could not keep the %s screen (%s)", classified, e)
        return False


# ── the step ─────────────────────────────────────────────────────────────────


def run_customer_step(driver, row: dict, *, capture_fn=capture_customer_display, client=None):
    """Read ONE customer's CUSTOMER DISPLAY and report. It does not walk home:
    the gap does that once, at the end (the next lookup starts from anywhere
    `capture_customer_display` accepts)."""
    acct = str(row.get("as400_account") or "").strip()
    suffix = "00"
    key = account_key(acct, suffix)
    started = time.monotonic()
    try:
        entry, screen = capture_fn(acct, suffix, driver)
    except OperatorTookOver as e:
        # Not the account's fault: nothing is remembered, it is read next time.
        return {"action": "unavailable", "account": acct, "why": str(e)}
    except (AS400Disconnected, AS400ManualLoginRequired) as e:
        return {"action": "unavailable", "account": acct, "why": str(e)}
    except CaptureError as e:
        if getattr(e, "screen", None):
            keep_screen(f"acct:{key}", "customer_fail", str(e), e.screen, client)
        remember(key, {"action": "mismatch", "why": str(e)})
        return {"action": "mismatch", "account": acct, "why": str(e)}
    except Exception as e:  # noqa: BLE001
        log.exception("customer %s: the lookup crashed", acct)
        return {"action": "error", "account": acct, "why": str(e)}

    keep_screen(f"acct:{key}", "customer_entry", "1+ENTER", entry, client)
    keep_screen(f"acct:{key}", "customer_display", f"{acct} TAB {suffix} ENTER", screen, client)
    parsed = parse_customer_display(screen)
    if not parsed.get("account") or int(parsed["account"]) != int(acct):
        log.warning("customer %s: the screen shows %s — not ours", acct, parsed.get("account"))
        remember(key, {"action": "mismatch", "screen_account": parsed.get("account")})
        return {"action": "mismatch", "account": acct, "why": f"screen {parsed.get('account')}"}

    log.info(
        "customer %s in %.1fs — phone=%r email=%r contact=%r bike_buyer=%r parts_buyer=%r other_buyer=%r",
        acct,
        time.monotonic() - started,
        parsed.get("phone"),
        parsed.get("email"),
        parsed.get("contact"),
        parsed.get("bike_buyer"),
        parsed.get("parts_buyer"),
        parsed.get("other_buyer"),
    )
    plan = plan_write(row, parsed)
    action = "read"
    if plan and writes_enabled(client):
        n = apply_write(row["id"], plan, client)
        action = "written"
        log.info("customer %s wrote %s (%d column(s))", acct, plan, n)
    elif plan:
        log.info("customer %s WOULD write: %s", acct, plan)
    remember(key, {"action": action, "plan": plan, "parsed": parsed})
    return {"action": action, "account": acct, "parsed": parsed, "plan": plan}
