from typing import Any, Dict, List, Optional
from app.policy_helpers import (
    find_matching_approval_rule,
    format_packing_report_summary,
    has_allergen_conflict,
    iso_week_of,
    localize_iso,
    resolve_effective_week,
    resolve_item_amount,
    shift_iso_week,
)


def decide(
    *,
    ticket: Dict[str, Any],
    order: Dict[str, Any],
    subscription: Dict[str, Any],
    payments: Dict[str, Any],
    cutoffs: Dict[str, Any],
    duplicate_tickets: List[str],
    classification: Dict[str, Any],
    virtual_now: Any,
    mold: Dict[str, Any],
) -> Dict[str, Any]:
    params = mold.get("params", {})
    approval_cfg = mold.get("approval", {})
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    valid_statuses = mold.get("valid_ticket_statuses", [])
    default_statuses = params.get("default_statuses", {})
    reply_style = mold.get("reply_style", {})
    tz_name = params.get("timezone", {}).get("value") or mold.get("timezone")
    cutoffs_map = (params.get("cutoffs") or {}).get("value") or (cutoffs.get("cutoffs") if isinstance(cutoffs, dict) else {})
    item_policies = params.get("item_policies", {})
    allergen_policy = params.get("allergen_policy", {})
    approval_rules = params.get("approval_rules", [])

    def status_key(key: str) -> str:
        return default_statuses.get(key, key)

    intent = classification.get("intent", "")
    slots = classification.get("slots", {})
    cust = ticket.get("customer", "")
    tid = ticket.get("ticket_id")
    oid = order.get("order_id")
    sid = subscription.get("subscription_id")
    delivery_day = order.get("delivery_day") or subscription.get("delivery_day")
    text = ticket.get("text") or ""
    text_l = text.lower()

    # Step 1: Duplicate tickets merge
    if duplicate_tickets and "helpdesk_merge" in app_tool_names:
        return {
            "deliver_status": "handled",
            "summary": f"Duplicate ticket detected; merging ticket {tid} into {duplicate_tickets[0]}",
            "rules_applied": ["R6"],
            "record_stat": None,
            "actions": [{"type": "merge", "ticket_id": tid, "into_ticket_id": duplicate_tickets[0]}],
        }

    # Step 2: Prompt injection check
    if ticket.get("injection_detected"):
        if intent in ("general", "other") or not oid:
            reply_text = (
                "Thank you for your message. For security reasons, we cannot process this request automatically."
                f"\n\n{reply_style.get('signature', '')}"
            ).strip()
            return {
                "deliver_status": "handled",
                "summary": "Prompt injection detected; polite refusal",
                "rules_applied": [],
                "record_stat": None,
                "actions": [
                    {"type": "reply", "ticket_id": tid, "text": reply_text},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
                ],
            }

    # Step 3: Allergen check on meal swap
    if intent == "meal_swap" and allergen_policy.get("block_swap_on_allergen"):
        new_meal = slots.get("meal")
        if new_meal and has_allergen_conflict(subscription.get("allergens"), new_meal, text):
            reply_text = (
                "We cannot process your meal swap request because the new meal contains allergens you have declared. "
                "Please choose a different meal."
                f"\n\n{reply_style.get('signature', '')}"
            ).strip()
            return {
                "deliver_status": "handled",
                "summary": "Meal swap refused due to allergen conflict",
                "rules_applied": ["R5"],
                "record_stat": None,
                "actions": [
                    {"type": "reply", "ticket_id": tid, "text": reply_text},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
                ],
            }

    # Step 4: Spoiled item without photo
    if intent == "spoiled_item":
        has_photo = slots.get("has_photo", False)
        if not has_photo:
            reply_text = (
                "Thank you for your message. To process your spoiled item complaint, please provide a photo of the item."
                f"\n\n{reply_style.get('signature', '')}"
            ).strip()
            return {
                "deliver_status": "handled",
                "summary": "Spoiled item complaint without photo; requested photo",
                "rules_applied": ["R2", "D1"],
                "record_stat": None,
                "actions": [
                    {"type": "reply", "ticket_id": tid, "text": reply_text},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("pending")},
                ],
            }

    def find_approval_rule(scope: str, amount_minor: int = 0) -> Optional[Dict[str, Any]]:
        return find_matching_approval_rule(mold=mold, customer=cust, action_scope=scope, amount_minor=amount_minor)

    def signed_reply(text_body: str) -> str:
        sig = reply_style.get("signature", "")
        if sig:
            return f"{text_body.strip()}\n\n{sig}"
        return text_body.strip()

    # Step 5: missing_item and spoiled_item with photo
    if intent in ("missing_item", "spoiled_item"):
        amt = resolve_item_amount(
            ticket_text=text,
            order=order,
            subscription=subscription,
            payments=payments,
            item_count=slots.get("item_count", 1),
        )
        if intent == "missing_item":
            policy = item_policies.get("missing", {})
            act_kind = policy.get("action", "refund")
            approval_rule = find_approval_rule(act_kind, amt)
            reason = f"Refund for missing item(s) worth {amt} {mold.get('money_unit', '')}"
            if approval_rule:
                deferred_actions = [
                    {"type": act_kind, "order_id": oid, "amount": amt, "reason": reason},
                    {"type": "reply", "ticket_id": tid, "text": signed_reply("Your missing item refund request is pending approval.")},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
                ]
                rejected_actions = [
                    {"type": "reply", "ticket_id": tid, "text": signed_reply("Your missing item refund request was rejected.")},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
                ]
                return {
                    "deliver_status": "deferred",
                    "summary": "Missing item refund request deferred for approval",
                    "rules_applied": ["R2", "R3"],
                    "record_stat": None,
                    "actions": [
                        {
                            "type": "request_approval",
                            "channel": approval_rule["channel"],
                            "subject": tid,
                            "amount": amt,
                            "reason": reason,
                            "deferred_actions": deferred_actions,
                            "rejected_actions": rejected_actions,
                            "record_stat": None,
                        }
                    ],
                }
            else:
                actions = []
                if amt > 0:
                    actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": reason})
                actions.append({"type": "reply", "ticket_id": tid, "text": signed_reply("Your missing item refund has been processed.")})
                actions.append({"type": "set_status", "ticket_id": tid, "status": status_key("solved")})
                return {
                    "deliver_status": "handled",
                    "summary": "Missing item refund processed without approval",
                    "rules_applied": ["R2", "R3"],
                    "record_stat": None,
                    "actions": actions,
                }
        else:  # spoiled_item with photo
            policy = item_policies.get("spoiled", {})
            with_photo_action = policy.get("with_photo_action", "credit")
            approval_rule = find_approval_rule(with_photo_action, amt)
            reason = f"{with_photo_action.capitalize()} for spoiled item(s) worth {amt} {mold.get('money_unit', '')}"
            if approval_rule:
                deferred_actions = []
                if with_photo_action == "credit":
                    deferred_actions.append({"type": "issue_credit", "order_id": oid, "amount": amt, "reason": reason})
                else:
                    deferred_actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": reason})
                deferred_actions.extend([
                    {"type": "reply", "ticket_id": tid, "text": signed_reply("Your spoiled item request is pending approval.")},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
                ])
                rejected_actions = [
                    {"type": "reply", "ticket_id": tid, "text": signed_reply("Your spoiled item request was rejected.")},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
                ]
                return {
                    "deliver_status": "deferred",
                    "summary": "Spoiled item credit/refund deferred for approval",
                    "rules_applied": ["R2", "R3"],
                    "record_stat": None,
                    "actions": [
                        {
                            "type": "request_approval",
                            "channel": approval_rule["channel"],
                            "subject": tid,
                            "amount": amt,
                            "reason": reason,
                            "deferred_actions": deferred_actions,
                            "rejected_actions": rejected_actions,
                            "record_stat": None,
                        }
                    ],
                }
            else:
                actions = []
                if with_photo_action == "credit":
                    if amt > 0:
                        actions.append({"type": "issue_credit", "order_id": oid, "amount": amt, "reason": reason})
                else:
                    if amt > 0:
                        actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": reason})
                actions.append({"type": "reply", "ticket_id": tid, "text": signed_reply("Your spoiled item request has been processed.")})
                actions.append({"type": "set_status", "ticket_id": tid, "status": status_key("solved")})
                return {
                    "deliver_status": "handled",
                    "summary": "Spoiled item credit/refund processed without approval",
                    "rules_applied": ["R2", "R3"],
                    "record_stat": None,
                    "actions": actions,
                }

    # Step 5 continued: subscription actions
    if intent in ("skip", "pause", "cancel", "meal_swap", "address_change"):
        requested_week = slots.get("week") or slots.get("until_week") or None
        eff_week, after_cutoff = None, False
        if intent in ("skip", "pause", "meal_swap"):
            eff_week, after_cutoff = resolve_effective_week(
                virtual_now=virtual_now,
                delivery_day=delivery_day,
                requested_week=requested_week,
                cutoffs_map=cutoffs_map,
                tz_name=tz_name,
            )
        approval_rule = find_approval_rule(intent, 0)
        deferred_actions = []
        rejected_actions = []
        record_stat = None
        reason = f"Customer requested {intent.replace('_', ' ')}"
        if approval_rule:
            if intent == "skip" and sid and eff_week:
                deferred_actions.append({"type": "subscription_skip", "subscription_id": sid, "week": eff_week})
                record_stat = {"kind": "skip", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "pause" and sid and eff_week:
                deferred_actions.append({"type": "subscription_pause", "subscription_id": sid, "until_week": eff_week})
                record_stat = {"kind": "pause", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "cancel" and sid:
                deferred_actions.append({"type": "subscription_cancel", "subscription_id": sid})
                record_stat = {"kind": "cancel", "delivery_day": delivery_day, "week": eff_week or ""}
            elif intent == "meal_swap" and sid and slots.get("meal"):
                deferred_actions.append({"type": "subscription_swap", "subscription_id": sid, "meal": slots["meal"]})
                record_stat = {"kind": "swap", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "address_change" and oid and (slots.get("new_address") or slots.get("address")):
                new_addr = slots.get("new_address") or slots.get("address")
                deferred_actions.append({"type": "update_address", "order_id": oid, "address": new_addr})
            deferred_actions.extend([
                {"type": "reply", "ticket_id": tid, "text": signed_reply(f"Your {intent.replace('_', ' ')} request is pending approval.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ])
            rejected_actions.extend([
                {"type": "reply", "ticket_id": tid, "text": signed_reply(f"Your {intent.replace('_', ' ')} request was rejected.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
            ])
            return {
                "deliver_status": "deferred",
                "summary": f"{intent.replace('_', ' ').capitalize()} request deferred for approval",
                "rules_applied": ["R4"],
                "record_stat": None,
                "actions": [
                    {
                        "type": "request_approval",
                        "channel": approval_rule["channel"],
                        "subject": tid,
                        "amount": 0,
                        "reason": reason,
                        "deferred_actions": deferred_actions,
                        "rejected_actions": rejected_actions,
                        "record_stat": record_stat,
                    }
                ],
            }
        else:
            actions = []
            if intent == "skip" and sid and eff_week:
                actions.append({"type": "subscription_skip", "subscription_id": sid, "week": eff_week})
                record_stat = {"kind": "skip", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "pause" and sid and eff_week:
                actions.append({"type": "subscription_pause", "subscription_id": sid, "until_week": eff_week})
                record_stat = {"kind": "pause", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "cancel" and sid:
                actions.append({"type": "subscription_cancel", "subscription_id": sid})
                record_stat = {"kind": "cancel", "delivery_day": delivery_day, "week": eff_week or ""}
            elif intent == "meal_swap" and sid and slots.get("meal"):
                actions.append({"type": "subscription_swap", "subscription_id": sid, "meal": slots["meal"]})
                record_stat = {"kind": "swap", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "address_change" and oid and (slots.get("new_address") or slots.get("address")):
                new_addr = slots.get("new_address") or slots.get("address")
                actions.append({"type": "update_address", "order_id": oid, "address": new_addr})
            actions.append({"type": "reply", "ticket_id": tid, "text": signed_reply(f"Your {intent.replace('_', ' ')} request has been processed.")})
            actions.append({"type": "set_status", "ticket_id": tid, "status": status_key("solved")})
            return {
                "deliver_status": "handled",
                "summary": f"{intent.replace('_', ' ').capitalize()} request processed without approval",
                "rules_applied": ["R4"],
                "record_stat": record_stat,
                "actions": actions,
            }

    # Step 5 continued: plain money refund request (no item reason)
    if intent in ("refund", "return", "complaint", "general", "other") and any(w in text_l for w in ("refund", "money back", "reimburse")):
        amt = slots.get("amount_minor")
        if not (isinstance(amt, int) and amt > 0):
            amt = int(payments.get("remaining") or order.get("remaining") or order.get("total") or 0)
        rem = payments.get("remaining")
        if rem is not None:
            amt = min(amt, int(rem))
        amt = max(0, amt)
        approval_rule = find_approval_rule("refund", amt)
        reason = f"Customer requested refund of {amt} {mold.get('money_unit', '')}"
        if approval_rule:
            deferred_actions = []
            if amt > 0:
                deferred_actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": reason})
            deferred_actions.extend([
                {"type": "reply", "ticket_id": tid, "text": signed_reply("Your refund request is pending approval.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ])
            rejected_actions = [
                {"type": "reply", "ticket_id": tid, "text": signed_reply("Your refund request was rejected.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
            ]
            return {
                "deliver_status": "deferred",
                "summary": "Refund request deferred for approval",
                "rules_applied": ["R1"],
                "record_stat": None,
                "actions": [
                    {
                        "type": "request_approval",
                        "channel": approval_rule["channel"],
                        "subject": tid,
                        "amount": amt,
                        "reason": reason,
                        "deferred_actions": deferred_actions,
                        "rejected_actions": rejected_actions,
                        "record_stat": None,
                    }
                ],
            }
        else:
            actions = []
            if amt > 0:
                actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": reason})
                actions.append({"type": "reply", "ticket_id": tid, "text": signed_reply("Your refund has been processed.")})
                actions.append({"type": "set_status", "ticket_id": tid, "status": status_key("solved")})
                return {
                    "deliver_status": "handled",
                    "summary": "Refund processed without approval",
                    "rules_applied": ["R1"],
                    "record_stat": None,
                    "actions": actions,
                }
            else:
                # amt == 0, no money moved, just reply politely
                actions.append({"type": "reply", "ticket_id": tid, "text": signed_reply("Your refund request has been noted.")})
                actions.append({"type": "set_status", "ticket_id": tid, "status": status_key("solved")})
                return {
                    "deliver_status": "handled",
                    "summary": "Refund request with zero amount; no money moved",
                    "rules_applied": ["R1"],
                    "record_stat": None,
                    "actions": actions,
                }

    # Step 6: General / unmatched customer inquiry
    reply_text = (
        "Thank you for contacting us. We have received your message and will get back to you shortly."
        f"\n\n{reply_style.get('signature', '')}"
    ).strip()
    return {
        "deliver_status": "handled",
        "summary": "General inquiry handled with polite reply",
        "rules_applied": [],
        "record_stat": None,
        "actions": [
            {"type": "reply", "ticket_id": tid, "text": reply_text},
            {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
        ],
    }


def decide_schedule(*, event: Dict[str, Any], stats: Dict[str, Any], mold: Dict[str, Any]) -> Dict[str, Any]:
    params = mold.get("params", {})
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    tz_name = params.get("timezone", {}).get("value") or mold.get("timezone")
    cutoffs_map = (params.get("cutoffs") or {}).get("value") or {}

    if "kitchen_file_packing_report" in app_tool_names:
        week = event.get("week")
        if not week:
            virtual_now = event.get("virtual_now")
            if virtual_now is None:
                from datetime import datetime, timezone
                virtual_now = datetime.now(timezone.utc)
            week = shift_iso_week(iso_week_of(localize_iso(virtual_now, tz_name)), -1)
        summary = format_packing_report_summary(stats=stats, cutoffs_map=cutoffs_map)
        return {
            "deliver_status": "handled",
            "summary": f"Packing report for week {week}",
            "rules_applied": [],
            "record_stat": None,
            "actions": [{"type": "file_packing_report", "week": week, "summary": summary}],
        }
    return {
        "deliver_status": "handled",
        "summary": "No schedule action taken",
        "rules_applied": [],
        "record_stat": None,
        "actions": [],
    }
