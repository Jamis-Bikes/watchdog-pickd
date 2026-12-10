"""
pipeline.py — Core ingestion pipeline: AS400 order text to a PickD picking list.

Takes the ORDER TEXT of an AS400 screen capture, parses it and pushes it into
Supabase (create / append / reopen), applying the same duplicate-detection and
needs_correction rules. Its only caller is the door (door.py). The PDF folder
watcher and the Bay 2 web UI that also called it were removed on 10 dec 2026.

This is the single source of truth for "turn order text into a PickD picking list".
"""

import hashlib
import logging
import re
from typing import Optional

from parser import parse_order
from supabase_client import (
    append_to_order,
    check_duplicate,
    create_order,
    find_existing_order,
    get_client,
    get_new_items_delta,
    reopen_completed_order,
)

log = logging.getLogger("pickd-pipeline")


def compute_hash(text: str) -> str:
    """SHA-256 of the order text: the duplicate key in `pdf_import_log`.

    Two captures with the exact same text are the same order. (It lived in
    extractor.py with the PDF reader until that was removed.)
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Carrier hints in the AS400 'Ship Via' field that map to a shipping class. These
# are LOCAL-ONLY (the door's preview); PickD keeps its own auto-classification.
# Grows with the carriers actually seen in the header — never with guesses. Seen
# so far: FEDEX, R&L (LTL freight, order 880996), and blank.

# Verification-board heuristic fallback: an order of 5+ total units is "regular"
# (palletized / big), fewer is small-parcel "fedex". We lack per-SKU weights
# locally, so only the units rule applies.

# ── Note filtering (mirror of pickd's meaningfulNote, src/features/picking/utils) ──
# Order Comments mix real instructions with freight boilerplate. The red note on
# the card should only show meaningful ones; the FULL comment is still sent to
# PickD untouched (filtering is display-only).
_NOTE_KEEP = re.compile(
    r"\bship|\bnot\b|\bwait|\bhold|\bdo\s*not\b|\bback\s*order|\burgent\b|\basap\b"
    r"|\battn\b|\brush\b|\bcall\b|\bcancel|\bdamage|\bshort|\bmissing|\bbefore\b"
    r"|\bafter\b|\bpick\s*up|\bwill\s*call|\bdate\b",
    re.IGNORECASE,
)
_NOTE_NOISE = re.compile(
    r"free\s*freight|freight\s*\$?\s*[\d.,]+|^\s*freight\s*$|\bprepaid\b|\bf\.?o\.?b\.?\b",
    re.IGNORECASE,
)


def meaningful_note(raw) -> Optional[str]:
    """Return the note when it's worth showing, None when it's pure freight noise.

    Keep rules win (a real instruction next to 'FREE FREIGHT' is kept verbatim);
    unknown notes are kept too — never lose information.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if _NOTE_KEEP.search(text):
        return text
    if _NOTE_NOISE.search(text):
        return None
    return text


def preview_order(text: str) -> dict:
    """
    Parse order text WITHOUT touching Supabase. Used to show a preview
    (customer, order number, total item count) before the user sends it.

    It does NOT say whether the order is FedEx or a truck. That rule lives in
    Pickd — `src/utils/shippingClassification.ts` and the DB's
    `classify_picking_list_fedex` — and a third copy here only ever drifted:
    it counted every unit, so five pedals read as a truck (Rafael, 2026-09-08).
    The watcher's job is to send the order; Pickd decides what it is.
    """
    data = parse_order(text)
    items = data.get("items", [])

    # Reconciliation guard: the AS400 header carries the order Sub-Total, which is
    # the sum of the line items' extended prices. If our parsed lines don't add up
    # to it, a line was silently dropped or misparsed — surface it BEFORE sending so
    # an incomplete order is caught at capture time, not discovered downstream.
    subtotal = data.get("subtotal")
    parsed_total = round(sum(float(i.get("extend_price") or 0) for i in items), 2)
    total_mismatch = subtotal is not None and abs(parsed_total - subtotal) > 0.01

    total_units = sum(int(i.get("qty") or 0) for i in items)

    return {
        "order_number": data.get("order_number"),
        # Bill-to: who pays. The door's junk rule reads it (EBAY PART SALES is a
        # Bill-to) and as400_captures.customer shows it. Since 29 oct 2026 it is
        # NOT what customers.name gets: that is the Ship-to (parser.parse_parties).
        "customer": data.get("bill_to_name") or data.get("customer_name") or "Unknown",
        # Ship-to name: what the floor reads on the card and who the order is for.
        "ship_to": (data.get("shipping") or {}).get("name") or None,
        "item_count": len(items),  # number of distinct line items / SKUs
        "total_units": total_units,  # sum of quantities
        "subtotal": subtotal,  # order Sub-Total from the header (None if not found)
        "parsed_total": parsed_total,  # sum of parsed line extends
        "total_mismatch": total_mismatch,  # True → likely a missing/misparsed line
        "is_last_page": data.get("is_last_page", False),
        "order_comments": data.get("order_comments"),
        "shipping_address": data.get("shipping_address"),
        "ship_via": data.get("ship_via"),
        "order_date": data.get("order_date"),  # AS400 'Order Date' as ISO YYYY-MM-DD
        "items": items,
    }


def process_order_text(text: str, source_name: str = "as400_capture") -> dict:
    """
    Full ingestion pipeline for a single order's text.

    Returns a result dict:
        {
            "status": "created" | "appended" | "reopened" | "combined" | "waiting_locked"
                      | "duplicate" | "no_items" | "empty_text",
            "order_number": str | None,
            "customer": str,
            "item_count": int,          # items in the resulting picking list (when applicable)
            "needs_correction": bool,
            "picking_list": dict | None,
            "message": str,
        }

    Never raises for expected outcomes (duplicate / no items) — those come back as
    a status. Unexpected errors propagate to the caller.
    """
    if not text or len(text.strip()) < 20:
        return _result("empty_text", message="No usable text in capture.")

    pdf_hash = compute_hash(text)

    # 1. Is this exact content already processed? We do NOT bail here. A re-send of
    # the identical capture must still be able to TOP UP an existing order with SKUs
    # that a newer parser now extracts (e.g. after fixing a parse gap). The hash only
    # guards the create/combine paths below — never the delta-append to an existing
    # order, and never silently recreates an order whose content was seen before.
    existing_log = check_duplicate(pdf_hash)
    is_duplicate_content = existing_log is not None
    dup_date = existing_log.get("processed_at", "unknown date") if existing_log else None

    # 2. Parse
    order_data = parse_order(text)
    items = order_data.get("items", [])
    if not items:
        return _result("no_items", message="No items found in the capture.")

    order_number = order_data.get("order_number")
    customer = order_data.get("customer_name") or "Unknown"

    result = None
    status = None  # action taken

    # 3. Existing order by number → delta append / reopen (self-healing re-send)
    if order_number:
        existing = find_existing_order(order_number)
        if existing:
            list_id = existing["id"]
            existing_items = existing.get("items", []) or []
            existing_status = existing.get("status", "")

            client = get_client()
            delta_items = get_new_items_delta(existing_items, items, client)

            if not delta_items:
                msg = f"Order #{order_number}: no new SKUs. Nothing to add."
                if is_duplicate_content:
                    msg = (
                        f"Order #{order_number}: identical content already processed "
                        f"on {dup_date}. No new SKUs to add."
                    )
                return _result(
                    "duplicate",
                    order_number=order_number,
                    customer=customer,
                    message=msg,
                )

            if existing_status == "completed":
                result = reopen_completed_order(
                    list_id, existing_items, delta_items, order_number, pdf_hash, source_name
                )
                status = "reopened"
            elif existing.get("is_waiting_inventory"):
                # Waiting orders are PARKED: a re-send with new SKUs must never
                # mutate them automatically. Adding to one is a manual action in
                # PickD (unmark waiting / edit the order), then re-send.
                skus = ", ".join(str(i.get("sku") or i.get("raw_sku") or "?") for i in delta_items)
                return _result(
                    "waiting_locked",
                    order_number=order_number,
                    customer=customer,
                    message=(
                        f"Order #{order_number} is WAITING FOR INVENTORY in PickD — "
                        f"{len(delta_items)} new item(s) NOT added automatically ({skus}). "
                        "Unmark waiting in PickD (or edit the order manually) and re-send."
                    ),
                )
            elif existing_status in (
                "active",
                "ready_to_double_check",
                "double_checking",
                "needs_correction",
            ):
                result = append_to_order(
                    list_id, existing_items, delta_items, order_number, pdf_hash, source_name
                )
                status = "appended"
            elif not is_duplicate_content:
                result = create_order(order_data, pdf_hash, source_name)
                status = "created"
            else:
                # Terminal/other status (e.g. cancelled) AND content already seen —
                # don't recreate it from a re-send.
                return _result(
                    "duplicate",
                    order_number=order_number,
                    customer=customer,
                    message=f"Identical content already processed on {dup_date}.",
                )

    # 3b. No existing order to append to, but this exact content was already
    # processed before (e.g. the order was deleted) — report duplicate instead of
    # silently recreating or combining it.
    if result is None and is_duplicate_content:
        return _result(
            "duplicate",
            order_number=order_number,
            customer=customer,
            message=f"Identical content already processed on {dup_date}.",
        )

    # 4. Create it. The watcher does not decide that two orders of the same
    #    customer are one shipment — PickD does, with a person confirming.
    #    (create_order resolves the customer itself, so nothing is lost here.)
    if result is None:
        result = create_order(order_data, pdf_hash, source_name)
        status = "created"
        if not order_number:
            get_client().table("picking_lists").update({"status": "needs_correction"}).eq(
                "id", result["id"]
            ).execute()

    # 6. Flag needs_correction on unknown SKUs / low stock
    updated_items = result.get("items", [])
    has_unknown = any(i.get("sku_not_found") for i in updated_items)
    has_low_stock = any(i.get("insufficient_stock") for i in updated_items)
    needs_correction = has_unknown or has_low_stock

    if needs_correction:
        get_client().table("picking_lists").update({"status": "needs_correction"}).eq(
            "id", result["id"]
        ).execute()

    message = f"Order #{result.get('order_number')} ({len(updated_items)} items)."

    return _result(
        status,
        order_number=result.get("order_number"),
        customer=customer,
        item_count=len(updated_items),
        needs_correction=needs_correction,
        picking_list=result,
        message=message,
    )


def _result(
    status,
    order_number=None,
    customer="Unknown",
    item_count=0,
    needs_correction=False,
    picking_list=None,
    message="",
):
    return {
        "status": status,
        "order_number": order_number,
        "customer": customer,
        "item_count": item_count,
        "needs_correction": needs_correction,
        "picking_list": picking_list,
        "message": message,
    }
