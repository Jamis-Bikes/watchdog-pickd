"""
scanned_store.py — Local cache of orders the auto-scanner has captured from AS400.

The auto-scanner walks order numbers from a start (e.g. 880112) upward and stores
each captured order here, WITHOUT sending it to PickD. The door (door.py) publishes
each entry to PickD and sends it when PickD asks for it.

It lives on disk as a single JSON object keyed by order number, so it survives a
restart. (Until 10 dec 2026 it was also the hand-off to the PDF folder watcher and
the Bay 2 UI, both removed.) Writes are atomic (tmp + os.replace) so a reader never sees a half-written
file. It is local working state — gitignored, never committed.

Shape:
    {
      "880112": {
        "order_number": "880112",
        "raw_text": "<full AS400 capture text>",
        "customer": "...", "item_count": 13, "total_units": 13,
        "subtotal": 4850.35, "parsed_total": 4850.35, "total_mismatch": false,
        "scanned_at": "2026-06-09T...Z", "source": "auto_scan" | "manual_capture"
      },
      ...
    }
"""

from __future__ import annotations  # PEP 563: keep "dict | None" annotations working on Python 3.9

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("pickd-scanned-store")

# The first order number the auto-scanner should try when the cache is empty.
SCAN_START = int(os.getenv("SCAN_START", "880112"))

# Capturas que NO son del barrido: un número cualquiera, tecleado a mano en Bay 2
# o pedido desde la búsqueda de PickD (5 nov 2026). Ninguna mueve el cursor ni
# cuenta como «la última» del barrido: un error de dedo pedido desde un teléfono
# (892090) saltaría diez mil órdenes.
NOT_THE_SWEEP = ("manual_capture", "pickd_request")

_lock = threading.Lock()


def _path() -> Path:
    return Path(
        os.getenv(
            "SCANNED_STORE_PATH",
            str(Path(__file__).resolve().parent / ".scanned_orders.json"),
        )
    )


def _parked_path() -> Path:
    return Path(
        os.getenv(
            "SCAN_PARKED_PATH",
            str(Path(__file__).resolve().parent / ".scan_parked.json"),
        )
    )


def _cursor_path() -> Path:
    # The scan cursor is a separate, monotonic high-water mark so removing/archiving
    # a cached order never rewinds the scanner (which would re-capture that number).
    return Path(
        os.getenv(
            "SCAN_CURSOR_PATH",
            str(Path(__file__).resolve().parent / ".scan_cursor"),
        )
    )


def _read_cursor() -> int | None:
    try:
        return int(_cursor_path().read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _write_cursor(n: int) -> None:
    try:
        _cursor_path().write_text(str(int(n)), encoding="utf-8")
    except Exception as e:
        log.warning("Could not write scan cursor: %s", e)


def load() -> dict:
    """Read the whole cache (best-effort; returns {} on missing/corrupt file)."""
    p = _path()
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception as e:
        log.warning("Could not read scanned store: %s", e)
    return {}


def _save(data: dict) -> None:
    """Atomically write the cache so cross-process readers never see a partial file."""
    p = _path()
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def get(order_number) -> dict | None:
    """Return the cached entry for an order number, or None."""
    if not order_number:
        return None
    return load().get(str(order_number))


def put(order_number, raw_text: str, meta: dict | None = None, source: str = "auto_scan") -> dict:
    """Insert/update a scanned order. Returns the stored entry.

    For auto-scan captures, also advances the persistent cursor past this number so
    the scanner never rewinds — even if this entry is later archived/removed.
    """
    key = str(order_number)
    entry = {
        "order_number": key,
        "raw_text": raw_text,
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
        **(meta or {}),
    }
    with _lock:
        data = load()
        data[key] = entry
        _save(data)
        # Only auto-scan advances the cursor; a manual capture of an arbitrary number
        # must not make the scanner skip the orders in between.
        if source == "auto_scan" and key.isdigit() and int(key) >= SCAN_START:
            if int(key) + 1 > (_read_cursor() or 0):
                _write_cursor(int(key) + 1)
        # Una aparcada que por fin se capturó (en su repaso o a mano) sale de la lista.
        parked = _load_parked()
        if key in parked:
            del parked[key]
            _save_parked(parked)
    return entry


def update_meta(order_number, **meta) -> None:
    """Merge extra fields into a cached entry (e.g. in_pickd=True). No-op if absent."""
    key = str(order_number)
    with _lock:
        data = load()
        if key in data:
            data[key].update(meta)
            _save(data)


def skip(order_number) -> None:
    """Advance the scan cursor past a number WITHOUT caching anything.

    For orders that exist in AS400 but must never become candidates — e.g. a VOID
    order (complete screen, zero items). Without this the scanner would treat the
    number as not-found and retry it forever, never reaching the next order.
    """
    key = str(order_number)
    with _lock:
        if key.isdigit() and int(key) >= SCAN_START:
            if int(key) + 1 > (_read_cursor() or 0):
                _write_cursor(int(key) + 1)


def delete(order_number) -> None:
    """Remove an order from the cache (e.g. after archiving it). Does NOT rewind the
    cursor, so the scanner won't re-capture the removed number."""
    key = str(order_number)
    with _lock:
        data = load()
        if key in data:
            del data[key]
            _save(data)


def next_scan_number(start: int = SCAN_START) -> int:
    """The next order number the scanner should try.

    The persistent cursor is authoritative; we also floor at `start` and at one past
    the highest cached number (so a cache from before the cursor existed still
    advances correctly). With nothing scanned this is `start` (e.g. 880112)."""
    candidates = [start]
    cur = _read_cursor()
    if cur is not None:
        candidates.append(cur)
    # Floor at one past the highest AUTO-scanned number (back-compat for caches from
    # before the cursor existed). Manual captures of arbitrary numbers are excluded —
    # they must not make the scanner skip the orders in between.
    for k, e in load().items():
        if str(k).isdigit() and int(k) >= start and (e or {}).get("source") not in NOT_THE_SWEEP:
            candidates.append(int(k) + 1)
    return max(candidates)


def latest_number(start: int = SCAN_START) -> int:
    """Highest auto-scanned order number on hand (>= start), or `start` if none yet.

    Mirrors next_scan_number's exclusion of manual captures: a one-off manual grab of
    an old order must not drag the 'latest' backwards, nor a stray high one push it
    forward — only the auto-scanned sequence defines the live front. Backs the UI's
    capture prefill, which shows this number's leading digits so the operator types
    only the last two, and rolls to the next hundred on its own when the sequence
    crosses a boundary."""
    highest = start
    for k, e in load().items():
        if str(k).isdigit() and int(k) >= start and (e or {}).get("source") not in NOT_THE_SWEEP:
            highest = max(highest, int(k))
    return highest


def search(query: str, limit: int = 25) -> list[dict]:
    """Substring search over the scan cache by order number and customer.

    Returns lightweight match descriptors (never raw_text), newest first. Backs the
    UI's live filter so orders that exist only in the scan cache — captured by the
    auto-scanner but not yet materialized into the visible list — are still findable
    as the operator types, WITHOUT driving AS400. A blank query returns []."""
    q = (query or "").strip().lower()
    if not q:
        return []
    out: list[dict] = []
    for key, e in load().items():
        if not isinstance(e, dict):
            continue
        number = str(e.get("order_number") or key)
        customer = str(e.get("customer") or "")
        if q in number.lower() or q in customer.lower():
            out.append(
                {
                    "order_number": number,
                    "customer": e.get("customer"),
                    "item_count": e.get("item_count"),
                    "total_units": e.get("total_units"),
                    "scanned_at": e.get("scanned_at"),
                    "source": e.get("source"),
                    "in_pickd": bool(e.get("in_pickd")),
                }
            )
    # Newest first — ISO 8601 scanned_at strings sort lexicographically by time.
    out.sort(key=lambda d: d.get("scanned_at") or "", reverse=True)
    return out[:limit]


def count() -> int:
    return len(load())


# ── Órdenes aparcadas (28 oct 2026) ──────────────────────────────────────────
#
# La 882082 existía en el AS400 y no abría: al teclearla, la búsqueda volvía
# vacía, sin «Invalid Order Number». Eso es justo lo que se ve con una sesión
# muerta, así que el escáner reinició el AS400 50 veces en una hora sobre ese
# número, y como el cursor sólo avanza al capturar, ninguna orden posterior
# entró. Una orden así se APARTA: el cursor sigue con la siguiente y ella se
# repasa cada tanto, sin reinicios, hasta que abra o caduque.
#
# Archivo aparte del caché: es estado del escáner, no una orden capturada, y
# `load()` lo leen la UI y la puerta como lista de órdenes.


def _load_parked() -> dict:
    p = _parked_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        log.warning("scan parked list unreadable at %s — starting empty", p)
        return {}


def _save_parked(data: dict) -> None:
    p = _parked_path()
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def park(order_number, now: datetime | None = None) -> dict:
    """Aparta una orden que no abre y adelanta el cursor más allá de ella.

    Llamarla otra vez sobre la misma orden cuenta un intento más y mueve la hora
    del último, que es lo que espacia el siguiente repaso."""
    key = str(order_number)
    at = (now or datetime.now(timezone.utc)).isoformat()
    with _lock:
        if key.isdigit() and int(key) >= SCAN_START:
            if int(key) + 1 > (_read_cursor() or 0):
                _write_cursor(int(key) + 1)
        parked = _load_parked()
        entry = parked.get(key) or {"first_at": at, "tries": 0}
        entry["last_at"] = at
        entry["tries"] = int(entry.get("tries") or 0) + 1
        parked[key] = entry
        _save_parked(parked)
        return dict(entry)


def unpark(order_number) -> None:
    """Saca una orden de la lista sin capturarla (p. ej. resultó VOID)."""
    key = str(order_number)
    with _lock:
        data = _load_parked()
        if key in data:
            del data[key]
            _save_parked(data)


def parked() -> dict:
    """Las órdenes apartadas, {número: {first_at, last_at, tries}}."""
    with _lock:
        return _load_parked()


def due_parked(every_sec: float, max_age_sec: float, now: datetime | None = None) -> str | None:
    """La aparcada que toca repasar (la más antigua de las que esperaron
    `every_sec`), o None. Las que llevan más de `max_age_sec` aparcadas se
    sueltan aquí, con un aviso: a esa edad la puerta ya la habría archivado."""
    now = now or datetime.now(timezone.utc)
    with _lock:
        data = _load_parked()
        expired = []
        due = []
        for key, e in data.items():
            try:
                first = datetime.fromisoformat(e["first_at"])
                last = datetime.fromisoformat(e["last_at"])
            except (KeyError, TypeError, ValueError):
                expired.append(key)
                continue
            if (now - first).total_seconds() > max_age_sec:
                expired.append(key)
            elif (now - last).total_seconds() >= every_sec:
                due.append((last, key))
        if expired:
            for key in expired:
                log.warning(
                    "scan: #%s never opened in the AS400 — dropped from the parked list", key
                )
                del data[key]
            _save_parked(data)
        return min(due)[1] if due else None
