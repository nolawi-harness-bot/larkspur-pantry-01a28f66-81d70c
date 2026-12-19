"""Generic Mold-driven intent and slot classifier (LLM via local proxy + deterministic keyword fallback)."""

from __future__ import annotations

import re
from typing import Any

import httpx

_WEEK_RE = re.compile(r"\b(20\d{2}-W\d{2})\b", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"(?:€|£|\$)\s?(\d+(?:\.\d{1,2})?)")
_ADDR_RE = re.compile(
    r"(?i)(?:new\s+(?:delivery\s+)?address(?:\s+is)?|deliver\s+to|(?:change|update)(?:\s+my)?(?:\s+delivery)?\s+address\s+to|address\s*[:\-])\s*([^\n.;]+)"
)
_SWAP_TO_RE = re.compile(
    r"(?i)(?:swap(?:\s+[\w\s'-]{1,40}?)?\s+(?:to|for|with)|replace(?:\s+[\w\s'-]{1,40}?)?\s+with|change(?:\s+my\s+meal)?\s+to)\s+([A-Za-z0-9][A-Za-z0-9\s,'-]{1,60})"
)
_ORDER_ID_RE = re.compile(r"\b([A-Z]{2,5}-\d{1,6})\b")
_PHOTO_POS_RE = re.compile(
    r"(?i)\b(photo|picture|pic|image|snapshot)\b(?:\s+(?:is\s+)?(?:attached|included|below|here|sent))?|\battached\s+(?:a\s+)?(?:photo|picture|pic|image)\b"
)
_PHOTO_NEG_RE = re.compile(
    r"(?i)\b(?:no|without|don'?t\s+have|do\s+not\s+have|forgot\s+to\s+take|cannot\s+send|can'?t\s+send)\s+(?:a\s+|any\s+)?(?:photo|picture|pic|image)\b"
)
_COUNT_RE = re.compile(r"(?i)\b(\d+|two|three|four|five)\s+(?:meals?|items?|boxes?)\b")
_WORD_NUMS: dict[str, int] = {"two": 2, "three": 3, "four": 4, "five": 5}

# Generic fallback keyword bank used ONLY when mold["intents"] does not supply keywords for an intent
_GENERIC_INTENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("spoiled_item", ("spoiled", "rotten", "mouldy", "moldy", "sour", "went off", "gone off", "tastes off", "smells off", "went bad", "smells bad", "damaged", "inedible", "warm")),
    ("missing_item", ("missing", "left out", "wasn't in", "not in the box", "forgot to include", "short one", "did not arrive")),
    ("meal_swap", ("swap", "switch meal", "change meal", "replace meal", "different meal", "instead of")),
    ("address_change", ("address", "move to", "deliver to", "moved house", "new flat", "postcode", "eircode")),
    ("subscription_cancel", ("cancel", "stop my subscription", "end my subscription", "unsubscribe")),
    ("subscription_pause", ("pause", "hold my", "freeze my", "on hold", "away until")),
    ("subscription_skip", ("skip", "miss next", "skip next", "don't send")),
    ("refund", ("refund", "money back", "reimburse")),
    ("return", ("return", "send back", "exchange")),
    ("complaint", ("complain", "unhappy", "disappointed", "terrible", "wrong")),
)


def extract_slots_deterministic(clean_text: str) -> dict[str, Any]:
    """Extract generic structured slots from already-sanitized text without any client hardcoding."""
    txt = (clean_text or "").strip()
    has_photo = bool(_PHOTO_POS_RE.search(txt)) and not bool(_PHOTO_NEG_RE.search(txt))

    weeks = [m.upper() for m in _WEEK_RE.findall(txt)]
    target_week = weeks[0] if weeks else None
    until_week = weeks[-1] if weeks else None

    new_address = None
    m_addr = _ADDR_RE.search(txt)
    if m_addr:
        new_address = m_addr.group(1).strip(" .,")[:200]

    meal_name = None
    m_swap = _SWAP_TO_RE.search(txt)
    if m_swap:
        meal_name = re.split(r"(?i)\b(?:please|thanks|thank you|for\s+(?:this|next)\s+week|for\s+next|instead)\b|[.!?]", m_swap.group(1))[0].strip(" ,.-'")

    amount_minor = None
    m_amt = _AMOUNT_RE.search(txt)
    if m_amt:
        try:
            amount_minor = int(round(float(m_amt.group(1)) * 100))
        except ValueError:
            amount_minor = None

    item_count = 1
    m_cnt = _COUNT_RE.search(txt)
    if m_cnt:
        tok = m_cnt.group(1).lower()
        item_count = _WORD_NUMS.get(tok, int(tok) if tok.isdigit() else 1)

    order_ids = _ORDER_ID_RE.findall(txt)
    return {
        "has_photo": has_photo,
        "target_week": target_week,
        "week": target_week,
        "until_week": until_week,
        "new_address": new_address,
        "address": new_address,
        "meal": meal_name,
        "amount_minor": amount_minor,
        "item_count": max(1, item_count),
        "mentioned_ids": order_ids[:5],
    }


def classify_keyword_fallback(clean_text: str, mold: dict[str, Any]) -> dict[str, Any]:
    """Deterministic Mold-driven intent + slot classification (zero network, <1 ms)."""
    low = f" {(clean_text or '').lower()} "
    slots = extract_slots_deterministic(clean_text)

    # 1. Prefer intent definitions & keyword lists declared in the in-run Mold
    mold_intents = mold.get("intents") if isinstance(mold.get("intents"), list) else []
    best_intent: str | None = None
    best_score = 0
    for item in mold_intents:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        kws = item.get("keywords") if isinstance(item.get("keywords"), list) else []
        if not name or not kws:
            continue
        score = sum(1 for kw in kws if isinstance(kw, str) and kw.strip() and kw.lower() in low)
        if score > best_score:
            best_score = score
            best_intent = name

    # 2. Fallback to generic keyword table if Mold did not specify matching keywords
    if not best_intent:
        for name, kws in _GENERIC_INTENT_KEYWORDS:
            if any(kw in low for kw in kws):
                best_intent = name
                break

    return {
        "intent": best_intent or "general",
        "slots": slots,
        "source": "keyword_fallback",
        "confidence": 0.7 if best_intent else 0.3,
    }


async def classify_ticket(
    *,
    clean_text: str,
    mold: dict[str, Any],
    classify_url: str | None = None,
    classify_secret: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Classify sanitized ticket text using harness LLM proxy (temp=0, 10s timeout, 1 retry) with keyword fallback."""
    fallback = classify_keyword_fallback(clean_text, mold)
    if not classify_url or not (clean_text or "").strip():
        return fallback

    intents_spec = mold.get("intents") if isinstance(mold.get("intents"), list) else []
    allowed_names = [str(i.get("name")) for i in intents_spec if isinstance(i, dict) and i.get("name")]
    headers = {"Content-Type": "application/json"}
    if classify_secret:
        headers["X-Harness-Secret"] = classify_secret

    payload = {
        "text": clean_text[:2000],
        "intents": intents_spec,
        "allowed_intents": allowed_names,
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=3.0, read=timeout_s, write=5.0, pool=3.0),
            trust_env=False,
        ) as client:
            resp = await client.post(classify_url, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("intent"), str) and data["intent"].strip():
                    intent = data["intent"].strip()
                    if allowed_names and intent not in allowed_names:
                        intent = fallback["intent"]
                    llm_slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
                    merged_slots = dict(fallback["slots"])
                    for k, v in llm_slots.items():
                        if v not in (None, "", []):
                            merged_slots[k] = v
                    # Keep address/week aliases mirrored when LLM fills either name
                    if merged_slots.get("new_address") and not merged_slots.get("address"):
                        merged_slots["address"] = merged_slots["new_address"]
                    elif merged_slots.get("address") and not merged_slots.get("new_address"):
                        merged_slots["new_address"] = merged_slots["address"]
                    if merged_slots.get("target_week") and not merged_slots.get("week"):
                        merged_slots["week"] = merged_slots["target_week"]
                    elif merged_slots.get("week") and not merged_slots.get("target_week"):
                        merged_slots["target_week"] = merged_slots["week"]
                    # Preserve strict deterministic photo negation guard so LLM never hallucinates a photo
                    if _PHOTO_NEG_RE.search(clean_text or ""):
                        merged_slots["has_photo"] = False
                    return {
                        "intent": intent,
                        "slots": merged_slots,
                        "source": "llm",
                        "confidence": float(data.get("confidence") or 0.9),
                    }
    except Exception:
        pass
    return fallback
