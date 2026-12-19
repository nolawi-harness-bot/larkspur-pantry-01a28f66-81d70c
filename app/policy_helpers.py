"""Generic pure policy primitives for generated `app/rules.py` modules (ZERO client values).

All thresholds, operators, channels, prefixes, cutoffs, timezone names, and signatures
come strictly from the in-run Mold or live world data passed by the caller.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DAY_IDX: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}

_ALLERGEN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "peanut": ("peanut", "peanuts", "groundnut", "satay"),
    "peanuts": ("peanut", "peanuts", "groundnut", "satay"),
    "nut": ("nut", "nuts", "almond", "walnut", "cashew", "pecan", "hazelnut", "pistachio", "peanut", "peanuts"),
    "nuts": ("nut", "nuts", "almond", "walnut", "cashew", "pecan", "hazelnut", "pistachio", "peanut", "peanuts"),
    "tree_nuts": ("almond", "walnut", "cashew", "pecan", "hazelnut", "pistachio", "nut", "nuts"),
    "dairy": ("dairy", "milk", "cheese", "cream", "butter", "yogurt", "yoghurt", "cheesy", "creamy", "parmesan", "cheddar", "mozzarella"),
    "milk": ("milk", "dairy", "cheese", "cream", "butter", "yogurt", "creamy"),
    "gluten": ("gluten", "wheat", "barley", "rye", "bread", "pasta", "noodles", "flour"),
    "wheat": ("wheat", "gluten", "bread", "pasta", "noodles", "flour"),
    "shellfish": ("shellfish", "prawn", "prawns", "shrimp", "crab", "lobster", "mussel", "mussels", "clam", "oyster"),
    "soy": ("soy", "soya", "tofu", "edamame", "tamari", "miso"),
    "sesame": ("sesame", "tahini"),
    "egg": ("egg", "eggs", "mayo", "mayonnaise", "omelette"),
    "eggs": ("egg", "eggs", "mayo", "mayonnaise", "omelette"),
    "fish": ("fish", "salmon", "cod", "tuna", "haddock", "mackerel", "trout", "sardine"),
}

_ENTIRE_ORDER_PHRASES: tuple[str, ...] = (
    "entire order",
    "whole order",
    "entire box",
    "whole box",
    "all meals",
    "whole large",
    "entire banquet",
    "whole catering",
    "all items",
)


def safe_zoneinfo(tz_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(str(tz_name or "UTC").strip() or "UTC")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo("UTC")


def localize_iso(virtual_now: str, tz_name: str | None) -> datetime:
    s = str(virtual_now or "").strip()
    if not s:
        return datetime(2026, 1, 1, 0, 0, tzinfo=safe_zoneinfo(tz_name))
    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    return dt.astimezone(safe_zoneinfo(tz_name))


def iso_week_of(dt: datetime) -> str:
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def shift_iso_week(week_str: str, delta_weeks: int) -> str:
    m = re.match(r"^\s*(\d{4})-W(\d{1,2})\s*$", str(week_str or ""), re.IGNORECASE)
    if not m:
        return str(week_str or "")
    y, w = int(m.group(1)), int(m.group(2))
    monday = date.fromisocalendar(y, w, 1) + timedelta(weeks=delta_weeks)
    ny, nw, _ = monday.isocalendar()
    return f"{ny}-W{nw:02d}"


def resolve_effective_week(
    *,
    virtual_now: str,
    delivery_day: str | None,
    requested_week: str | None,
    cutoffs_map: dict[str, Any] | None,
    tz_name: str | None,
) -> tuple[str, bool]:
    """Compute effective ISO week and whether virtual_now is strictly past the delivery day's cutoff.

    Anchors cutoff datetime strictly to the delivery date of `target_week`:
      delivery_date = monday(target_week) + delivery_weekday
      cutoff_date = delivery_date - ((delivery_weekday - cutoff_weekday) % 7 or 7)
      after_cutoff = local_now > cutoff_dt
    """
    tz = safe_zoneinfo(tz_name)
    local_now = localize_iso(virtual_now, tz_name)
    target_week = str(requested_week or "").strip().upper() or iso_week_of(local_now)

    if not delivery_day or not isinstance(cutoffs_map, dict):
        return target_week, False

    d_key = str(delivery_day).strip().lower()[:3]
    cutoff_raw = None
    for k, v in cutoffs_map.items():
        if str(k).strip().lower()[:3] == d_key:
            cutoff_raw = str(v or "").strip()
            break
    if not cutoff_raw:
        return target_week, False

    m_cut = re.match(r"^\s*([A-Za-z]+)\s+(\d{1,2}):(\d{2})\s*$", cutoff_raw)
    m_wk = re.match(r"^\s*(\d{4})-W(\d{1,2})\s*$", target_week)
    if not m_cut or not m_wk:
        return target_week, False

    c_day = m_cut.group(1).lower()
    hh, mm = int(m_cut.group(2)), int(m_cut.group(3))
    if d_key not in _DAY_IDX or c_day not in _DAY_IDX:
        return target_week, False

    iso_year, iso_week = int(m_wk.group(1)), int(m_wk.group(2))
    monday = date.fromisocalendar(iso_year, iso_week, 1)
    d_idx = _DAY_IDX[d_key]
    c_idx = _DAY_IDX[c_day]
    delivery_date = monday + timedelta(days=d_idx)
    delta_days = (d_idx - c_idx) % 7 or 7
    cutoff_date = delivery_date - timedelta(days=delta_days)
    cutoff_dt = datetime.combine(cutoff_date, time(hh, mm), tzinfo=tz)

    if local_now > cutoff_dt:
        return shift_iso_week(target_week, 1), True
    return target_week, False


def resolve_item_amount(
    *,
    ticket_text: str,
    order: dict[str, Any] | None,
    subscription: dict[str, Any] | None,
    payments: dict[str, Any] | None,
    item_count: int = 1,
) -> int:
    """Resolve minor-unit item amount deterministically without guessing or exceeding remaining."""
    text_low = (ticket_text or "").lower()
    od = order if isinstance(order, dict) else {}
    sub = subscription if isinstance(subscription, dict) else {}
    pay = payments if isinstance(payments, dict) else {}

    rem = int(pay.get("remaining") if pay.get("remaining") is not None else (od.get("remaining") or 0))
    total = int(od.get("total") or od.get("paid") or pay.get("paid") or 0)
    meal_price = int(od.get("meal_price") or 0)
    meals = od.get("meals") or sub.get("meals") or []
    lines_raw = od.get("lines")

    if any(p in text_low for p in _ENTIRE_ORDER_PHRASES):
        base = rem if rem > 0 else total
    else:
        base = 0
        # 1. Check structured order lines first (match by name, else single-line paid)
        lines_list: list[dict[str, Any]] = []
        if isinstance(lines_raw, dict):
            lines_list = [v for v in lines_raw.values() if isinstance(v, dict)]
        elif isinstance(lines_raw, list):
            lines_list = [v for v in lines_raw if isinstance(v, dict)]
        for ln in lines_list:
            nm = str(ln.get("name") or "").strip().lower()
            if nm and nm in text_low:
                base = int(ln.get("paid") or ln.get("remaining") or ln.get("list_price") or 0)
                break
        if base <= 0 and len(lines_list) == 1:
            base = int(lines_list[0].get("paid") or lines_list[0].get("remaining") or 0)
        # 2. Explicit meal_price field
        if base <= 0 and meal_price > 0:
            base = meal_price
        # 3. Divide total by meal count if meals list exists
        if base <= 0 and isinstance(meals, list) and len(meals) > 0 and total > 0:
            base = total // len(meals)
        # 4. Fallback to remaining or total
        if base <= 0:
            base = rem if rem > 0 else total

    amt = max(0, int(base)) * max(1, int(item_count or 1))
    if rem > 0:
        amt = min(amt, rem)
    return amt


def has_allergen_conflict(
    declared_allergens: list[Any] | None,
    meal_name: str | None,
    ticket_text: str | None = "",
) -> bool:
    """Return True if requested swap meal (or swap target in text) contains any declared allergen."""
    if not declared_allergens:
        return False
    hay = f" {meal_name or ''} {ticket_text or ''} ".lower()
    for raw in declared_allergens:
        a = str(raw or "").strip().lower()
        if not a:
            continue
        terms = _ALLERGEN_SYNONYMS.get(a, (a,))
        for term in terms:
            if re.search(rf"\b{re.escape(term)}s?\b", hay) or term in (meal_name or "").lower():
                return True
    return False


def find_matching_approval_rule(
    *,
    mold: dict[str, Any],
    customer: str | None,
    action_scope: str,
    amount_minor: int = 0,
) -> dict[str, Any] | None:
    """Return the highest-priority Mold approval rule matching (customer, action_scope, amount_minor).

    Priority:
      1. Customer-prefix rules (e.g. corporate/office prefix from Mold) covering refund/credit/change.
      2. Amount-threshold rules (strict `>` vs inclusive `>=` from Mold) for refund/money actions.
    """
    params = mold.get("params") if isinstance(mold.get("params"), dict) else {}
    rules = params.get("approval_rules") if isinstance(params.get("approval_rules"), list) else []
    cust_low = str(customer or "").strip().lower()
    scope_low = str(action_scope or "").strip().lower()

    # 1. Prefix rules take precedence over amount thresholds
    for r in rules:
        if not isinstance(r, dict):
            continue
        pref = str(r.get("customer_prefix") or "").strip().lower()
        ch = str(r.get("channel") or "").strip().lstrip("#")
        if pref and ch and cust_low.startswith(pref):
            return {**r, "channel": ch}

    # 2. Amount-threshold rules (apply to refund/money scopes, NOT pure subscription changes unless scope says so)
    is_money_scope = scope_low in ("refund", "credit", "money")
    for r in rules:
        if not isinstance(r, dict):
            continue
        if str(r.get("customer_prefix") or "").strip():
            continue
        ch = str(r.get("channel") or "").strip().lstrip("#")
        thr = int(r.get("threshold_minor") or 0)
        op = str(r.get("operator") or ">=").strip()
        r_scope = str(r.get("scope") or "refund").lower()
        if not ch or thr <= 0:
            continue
        if not is_money_scope and scope_low not in r_scope:
            continue
        if scope_low == "credit" and "credit" not in r_scope and "any" not in r_scope:
            continue
        matched = (amount_minor >= thr) if op == ">=" else (amount_minor > thr)
        if matched:
            return {**r, "channel": ch}

    # Fallback to top-level mold["approval"] for refund scope if params.approval_rules had no threshold rule
    top_ap = mold.get("approval") if isinstance(mold.get("approval"), dict) else {}
    top_ch = str(top_ap.get("channel") or "").strip().lstrip("#")
    top_thr = top_ap.get("threshold_cents")
    if is_money_scope and scope_low == "refund" and top_ch and isinstance(top_thr, (int, float)) and int(top_thr) > 0:
        op = str(top_ap.get("operator") or (">" if top_ap.get("threshold_inclusive_no_approval") else ">="))
        matched = (amount_minor >= int(top_thr)) if op == ">=" else (amount_minor > int(top_thr))
        if matched:
            return {"channel": top_ch, "threshold_minor": int(top_thr), "operator": op}
    return None


def format_packing_report_summary(
    *,
    stats: dict[str, Any] | None,
    cutoffs_map: dict[str, Any] | None = None,
) -> str:
    """Format a concise per-delivery-day summary of skips, pauses, and swaps for packing reports."""
    by_day = (stats or {}).get("by_day") if isinstance((stats or {}).get("by_day"), dict) else {}
    day_order: list[str] = []
    if isinstance(cutoffs_map, dict):
        for k in cutoffs_map.keys():
            dk = str(k).strip().lower()[:3]
            if dk and dk not in day_order:
                day_order.append(dk)
    for k in sorted(by_day.keys()):
        dk = str(k).strip().lower()
        if dk and dk not in day_order:
            day_order.append(dk)

    parts: list[str] = []
    for dk in day_order:
        counts = by_day.get(dk) if isinstance(by_day.get(dk), dict) else {}
        skips = int(counts.get("skip") or counts.get("subscription_skip") or 0)
        pauses = int(counts.get("pause") or counts.get("subscription_pause") or 0)
        swaps = int(counts.get("swap") or counts.get("subscription_swap") or 0)
        parts.append(f"{dk}: skips={skips}, pauses={pauses}, swaps={swaps}")
    return "; ".join(parts) if parts else "skips=0, pauses=0, swaps=0"
