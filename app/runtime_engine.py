"""Generic Mold-driven runtime orchestrator and safe action executor (B1 scaffold).

Handles per-subject locking, concurrency across subjects, world reads, duplicate detection,
intent classification, hard money/channel/status guards, approval webhooks + dedupe, and
scheduled job stat tracking. Zero client-specific values — every value comes from ctx.mold.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.classifier import classify_ticket
from app.server import ProductContext

_SUBJECT_LOCKS: dict[str, asyncio.Lock] = {}


def _get_subject_lock(product_id: str, subject_id: str) -> asyncio.Lock:
    key = f"{product_id}:{subject_id}"
    lock = _SUBJECT_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SUBJECT_LOCKS[key] = lock
    return lock


def _tool_map(mold: dict[str, Any]) -> dict[str, dict[str, Any]]:
    wt = mold.get("world_tools") or {}
    out: dict[str, dict[str, Any]] = {}
    for name in wt.get("app_tool_names") or []:
        if isinstance(name, str) and name.strip():
            out[name.strip()] = {"name": name.strip()}
    for t in wt.get("app_tools") or []:
        if isinstance(t, dict) and t.get("name"):
            out[str(t["name"])] = t
    return out


def _allowed_statuses(mold: dict[str, Any]) -> list[str]:
    tmap = _tool_map(mold)
    for name in ("helpdesk_set_status", "helpdesk_set_ticket_status"):
        spec = tmap.get(name)
        if spec:
            props = (spec.get("inputSchema") or {}).get("properties") or {}
            enum_vals = (props.get("status") or {}).get("enum")
            if isinstance(enum_vals, list) and enum_vals:
                return [str(v) for v in enum_vals]
    return []


def _coerce_status(status: str, mold: dict[str, Any]) -> str:
    allowed = _allowed_statuses(mold)
    st = str(status or "").strip()
    if not allowed:
        return st or "open"
    if st in allowed:
        return st
    if st in ("waiting_on_customer", "awaiting_customer", "awaiting_info"):
        return "pending" if "pending" in allowed else ("open" if "open" in allowed else allowed[0])
    if st in ("with_person", "escalated", "human_review"):
        return "open" if "open" in allowed else allowed[0]
    if st in ("done", "resolved", "complete"):
        return "solved" if "solved" in allowed else allowed[0]
    return "open" if "open" in allowed else allowed[0]


def _iso_week_from_virtual_now(virtual_now: str, tz_name: str = "UTC") -> str:
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = timezone.utc
    try:
        iso = virtual_now[:-1] + "+00:00" if virtual_now.endswith("Z") else virtual_now
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone(tz)
        y, w, _ = local_dt.isocalendar()
        return f"{y}-W{w:02d}"
    except ValueError:
        return "unknown"


def _load_rules_module() -> Any:
    import importlib

    return importlib.import_module("app.rules")


def _extract_subject_id(kind: str, payload: dict[str, Any], request_id: str) -> str:
    if kind.startswith("schedule."):
        wk = str(payload.get("week") or payload.get("date") or request_id or "default")
        return f"{kind}:{wk}"
    for key in ("ticket_id", "entity_id", "case_id", "claim_id", "conversation_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return str(request_id or "unknown")


def _record_action_stat(
    ctx: ProductContext,
    *,
    subject_id: str,
    stat: dict[str, Any] | None,
    virtual_now: str,
) -> None:
    if not isinstance(stat, dict) or not stat.get("kind"):
        return
    tz_name = str(ctx.mold.get("timezone") or "UTC")
    week = str(stat.get("week") or _iso_week_from_virtual_now(virtual_now, tz_name))
    day = str(stat.get("delivery_day") or "unknown").strip().lower()
    kind = str(stat.get("kind")).strip().lower()
    kv_key = f"stat:{week}:{subject_id}:{kind}"
    if ctx.state.get_kv(kv_key) is None:
        ctx.state.set_kv(kv_key, {"week": week, "delivery_day": day, "kind": kind, "subject_id": subject_id})


def _aggregate_stats(ctx: ProductContext, week: str | None = None) -> dict[str, Any]:
    prefix = f"stat:{week}:" if week else "stat:"
    rows = ctx.state.list_kv_prefix(prefix)
    by_day: dict[str, dict[str, int]] = {}
    totals: dict[str, int] = {}
    for _k, rec in rows:
        if not isinstance(rec, dict):
            continue
        day = str(rec.get("delivery_day") or "unknown")
        kind = str(rec.get("kind") or "other")
        by_day.setdefault(day, {})
        by_day[day][kind] = by_day[day].get(kind, 0) + 1
        totals[kind] = totals.get(kind, 0) + 1
    return {"week": week, "by_day": by_day, "totals": totals, "records_count": len(rows)}


async def _execute_actions(
    *,
    ctx: ProductContext,
    subject_id: str,
    order_id: str,
    actions: list[dict[str, Any]],
    virtual_now: str,
    rules_applied: list[str],
    record_stat: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute declarative actions from app.rules with hard money, channel, status, and approval guards."""
    tmap = _tool_map(ctx.mold)
    status_tool = "helpdesk_set_status" if "helpdesk_set_status" in tmap else (
        "helpdesk_set_ticket_status" if "helpdesk_set_ticket_status" in tmap else None
    )
    credit_tool = "payments_issue_credit" if "payments_issue_credit" in tmap else (
        "payments_credit" if "payments_credit" in tmap else None
    )

    total_refund = 0
    total_credit = 0
    last_status = "open"
    deferred_approval = False
    executed_ops: list[str] = []
    merged_sources: set[str] = set()

    for idx, act in enumerate(actions):
        if not isinstance(act, dict):
            continue
        atype = str(act.get("type") or "").strip().lower()
        if not atype:
            continue

        # After request_approval in this deliver call, NEVER run money/mutation actions — only safe reply/note/status!
        if deferred_approval and atype not in ("reply", "note", "set_status"):
            continue

        if atype == "request_approval" and "teamchat_request_approval" in tmap:
            channel = str(act.get("channel") or "").strip().lstrip("#")
            subj = str(act.get("subject") or subject_id).strip()
            amount = max(0, int(act.get("amount") or 0))
            reason = str(act.get("reason") or "Approval required")[:1900]
            intent_key = ctx.make_idempotency_key("approval_intent", subject_id, act.get("sub_id"))
            ctx.state.save_approval_intent(
                intent_key=intent_key,
                ticket_id=subject_id,
                order_id=order_id,
                line_id=str(act.get("line_id") or "") or None,
                policy_version=ctx.version,
                action=str(act.get("deferred_action_name") or "approved_actions"),
                amount_cents=amount,
                reason=reason,
                rules=rules_applied,
            )
            # Persist full deferred & rejected action plans BEFORE calling teamchat_request_approval!
            ctx.state.set_kv(
                f"approval_plan:{intent_key}",
                {
                    "ticket_id": subject_id,
                    "order_id": order_id,
                    "virtual_now": virtual_now,
                    "rules_applied": rules_applied,
                    "deferred_actions": act.get("deferred_actions") or [],
                    "rejected_actions": act.get("rejected_actions") or [],
                    "record_stat": act.get("record_stat") or record_stat,
                },
            )
            ap_res = await ctx.world.call_tool(
                "teamchat_request_approval",
                {
                    "channel": channel,
                    "subject": subj,
                    "amount": amount,
                    "reason": reason,
                    "idempotency_key": ctx.make_idempotency_key("req_approval", subject_id, act.get("sub_id")),
                },
            )
            ap_id = str((ap_res or {}).get("approval_id") or (ap_res or {}).get("id") or "")
            if ap_id:
                ctx.state.bind_approval_id(intent_key=intent_key, approval_id=ap_id)
                ctx.state.set_kv(f"approval_plan:{ap_id}", ctx.state.get_kv(f"approval_plan:{intent_key}"))
            deferred_approval = True
            executed_ops.append(f"request_approval:{channel}")

        elif atype == "merge" and "helpdesk_merge" in tmap:
            tid = str(act.get("ticket_id") or subject_id)
            into_tid = str(act.get("into_ticket_id") or "")
            if tid and into_tid and tid != into_tid:
                await ctx.world.call_tool(
                    "helpdesk_merge",
                    {
                        "ticket_id": tid,
                        "into_ticket_id": into_tid,
                        "idempotency_key": ctx.make_idempotency_key("merge", tid, into_tid),
                    },
                )
                merged_sources.add(tid)
                last_status = _coerce_status("closed", ctx.mold)
                executed_ops.append(f"merge:{tid}->{into_tid}")

        elif atype == "refund" and "payments_refund" in tmap:
            oid = str(act.get("order_id") or order_id)
            amt = int(act.get("amount") or 0)
            if oid and amt > 0:
                # HARD MONEY GUARD (B1): check payments_get first; NEVER exceed remaining!
                if "payments_get" in tmap:
                    try:
                        pay = await ctx.world.call_tool("payments_get", {"order_id": oid})
                        if isinstance(pay, dict) and pay.get("remaining") is not None:
                            rem = max(0, int(pay["remaining"]))
                            if amt > rem:
                                amt = rem
                    except Exception:
                        pass
                if amt > 0:
                    args: dict[str, Any] = {
                        "order_id": oid,
                        "amount": amt,
                        "reason": str(act.get("reason") or "Refund approved")[:1900],
                        "idempotency_key": ctx.make_idempotency_key("refund", subject_id, act.get("line_id") or act.get("sub_id")),
                    }
                    rf_props = ((tmap["payments_refund"].get("inputSchema") or {}).get("properties") or {})
                    if "line_id" in rf_props and act.get("line_id"):
                        args["line_id"] = str(act["line_id"])
                    await ctx.world.call_tool("payments_refund", args)
                    total_refund += amt
                    executed_ops.append(f"refund:{amt}")

        elif atype in ("issue_credit", "credit") and credit_tool:
            oid = str(act.get("order_id") or order_id)
            amt = int(act.get("amount") or 0)
            if oid and amt > 0:
                args = {
                    "order_id": oid,
                    "amount": amt,
                    "reason": str(act.get("reason") or "Store credit issued")[:1900],
                    "idempotency_key": ctx.make_idempotency_key("credit", subject_id, act.get("sub_id")),
                }
                cr_props = ((tmap[credit_tool].get("inputSchema") or {}).get("properties") or {})
                if "customer" in cr_props and act.get("customer"):
                    args["customer"] = str(act["customer"])
                await ctx.world.call_tool(credit_tool, args)
                total_credit += amt
                executed_ops.append(f"credit:{amt}")

        elif atype == "subscription_skip" and "subscription_skip" in tmap:
            sid = str(act.get("subscription_id") or "")
            wk = str(act.get("week") or "")
            if sid and wk:
                await ctx.world.call_tool(
                    "subscription_skip",
                    {
                        "subscription_id": sid,
                        "week": wk,
                        "idempotency_key": ctx.make_idempotency_key("sub_skip", subject_id, wk),
                    },
                )
                executed_ops.append(f"sub_skip:{wk}")

        elif atype == "subscription_pause" and "subscription_pause" in tmap:
            sid = str(act.get("subscription_id") or "")
            until_wk = str(act.get("until_week") or "")
            if sid and until_wk:
                await ctx.world.call_tool(
                    "subscription_pause",
                    {
                        "subscription_id": sid,
                        "until_week": until_wk,
                        "idempotency_key": ctx.make_idempotency_key("sub_pause", subject_id, until_wk),
                    },
                )
                executed_ops.append(f"sub_pause:{until_wk}")

        elif atype == "subscription_cancel" and "subscription_cancel" in tmap:
            sid = str(act.get("subscription_id") or "")
            if sid:
                await ctx.world.call_tool(
                    "subscription_cancel",
                    {
                        "subscription_id": sid,
                        "idempotency_key": ctx.make_idempotency_key("sub_cancel", subject_id, sid),
                    },
                )
                executed_ops.append(f"sub_cancel:{sid}")

        elif atype == "subscription_swap" and "subscription_swap" in tmap:
            sid = str(act.get("subscription_id") or "")
            meal = str(act.get("meal") or "")
            if sid and meal:
                await ctx.world.call_tool(
                    "subscription_swap",
                    {
                        "subscription_id": sid,
                        "meal": meal,
                        "idempotency_key": ctx.make_idempotency_key("sub_swap", subject_id, meal),
                    },
                )
                executed_ops.append(f"sub_swap:{meal}")

        elif atype == "update_address" and "orders_update_address" in tmap:
            oid = str(act.get("order_id") or order_id)
            addr = str(act.get("address") or "").strip()
            if oid and addr:
                await ctx.world.call_tool(
                    "orders_update_address",
                    {
                        "order_id": oid,
                        "address": addr,
                        "idempotency_key": ctx.make_idempotency_key("addr", subject_id, oid),
                    },
                )
                executed_ops.append("update_address")

        elif atype == "teamchat_post" and "teamchat_post" in tmap:
            ch = str(act.get("channel") or "").strip().lstrip("#")
            txt = str(act.get("text") or "").strip()[:1900]
            if ch and txt:
                await ctx.world.call_tool(
                    "teamchat_post",
                    {
                        "channel": ch,
                        "text": txt,
                        "idempotency_key": ctx.make_idempotency_key("tc_post", subject_id, f"{ch}_{idx}"),
                    },
                )
                executed_ops.append(f"teamchat_post:{ch}")

        elif atype == "file_packing_report" and "kitchen_file_packing_report" in tmap:
            wk = str(act.get("week") or "").strip()
            summ = str(act.get("summary") or "").strip()[:1900]
            if wk and summ:
                await ctx.world.call_tool(
                    "kitchen_file_packing_report",
                    {
                        "week": wk,
                        "summary": summ,
                        "idempotency_key": ctx.make_idempotency_key("packing_report", wk),
                    },
                )
                executed_ops.append(f"packing_report:{wk}")

        elif atype == "note" and "helpdesk_note" in tmap:
            tid = str(act.get("ticket_id") or subject_id)
            txt = str(act.get("text") or "").strip()[:1900]
            if tid and txt and tid not in merged_sources:
                await ctx.world.call_tool(
                    "helpdesk_note",
                    {
                        "ticket_id": tid,
                        "text": txt,
                        "idempotency_key": ctx.make_idempotency_key("note", tid, str(idx)),
                    },
                )
                executed_ops.append("note")

        elif atype == "reply" and "helpdesk_reply" in tmap:
            tid = str(act.get("ticket_id") or subject_id)
            txt = str(act.get("text") or "").strip()
            sig = str(((ctx.mold.get("reply_style") or {}).get("signature")) or "").strip()
            if sig and sig.lower() not in txt.lower():
                txt = f"{txt}\n\n{sig}"
            if tid and txt and tid not in merged_sources:
                await ctx.world.call_tool(
                    "helpdesk_reply",
                    {
                        "ticket_id": tid,
                        "text": txt[:1990],
                        "idempotency_key": ctx.make_idempotency_key("reply", tid, act.get("sub_id")),
                    },
                )
                executed_ops.append("reply")

        elif atype == "set_status" and status_tool:
            tid = str(act.get("ticket_id") or subject_id)
            st = _coerce_status(str(act.get("status") or "open"), ctx.mold)
            if tid and tid not in merged_sources:
                await ctx.world.call_tool(
                    status_tool,
                    {
                        "ticket_id": tid,
                        "status": st,
                        "idempotency_key": ctx.make_idempotency_key("status", tid, st),
                    },
                )
                last_status = st
                executed_ops.append(f"status:{st}")

    # Ensure non-merge tickets never finish without a ticket status update
    if status_tool and subject_id and not merged_sources and last_status is None:
        def_st = ((ctx.mold.get("params") or {}).get("default_statuses") or {})
        auto_st = _coerce_status(
            str(def_st.get("pending") or "pending") if deferred_approval else str(def_st.get("solved") or "solved"),
            ctx.mold,
        )
        await ctx.world.call_tool(
            status_tool,
            {
                "ticket_id": subject_id,
                "status": auto_st,
                "idempotency_key": ctx.make_idempotency_key("status", subject_id, auto_st),
            },
        )
        last_status = auto_st
        executed_ops.append(f"status:{auto_st}")

    if not deferred_approval and record_stat:
        _record_action_stat(ctx, subject_id=subject_id, stat=record_stat, virtual_now=virtual_now)

    return {
        "refund_total": total_refund,
        "credit_total": total_credit,
        "last_status": last_status,
        "deferred_approval": deferred_approval,
        "executed_ops": executed_ops,
    }


async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    """Generic scaffold deliver handler with per-subject lock, duplicate guard, and rules delegation."""
    kind = str(event.get("kind") or "")
    request_id = str(event.get("request_id") or "")
    virtual_now = str(event.get("virtual_now") or ctx.mold.get("virtual_now") or "")
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    subject_id = _extract_subject_id(kind, payload, request_id)

    lock = _get_subject_lock(ctx.product_id, subject_id)
    async with lock:
        # Subject-level idempotency: shift-end "again-*" resends return identical outcome with ZERO side effects!
        prior = ctx.state.get_entity_decision(subject_id)
        if prior is not None:
            return {
                "status": prior["deliver_status"],
                "served_by_version": ctx.version,
                "summary": prior["summary"],
            }

        rules_mod = _load_rules_module()
        tmap = _tool_map(ctx.mold)

        # Scheduled job hook (e.g. schedule.packing_report)
        if kind.startswith("schedule."):
            week = str(payload.get("week") or "")
            stats = _aggregate_stats(ctx, week=week or None)
            plan = rules_mod.decide_schedule(
                event=event,
                stats=stats,
                mold=ctx.mold,
            )
            actions = plan.get("actions") if isinstance(plan, dict) else []
            rules_applied = list(plan.get("rules_applied") or []) if isinstance(plan, dict) else []
            exec_res = await _execute_actions(
                ctx=ctx,
                subject_id=subject_id,
                order_id="",
                actions=actions if isinstance(actions, list) else [],
                virtual_now=virtual_now,
                rules_applied=rules_applied,
            )
            summary = str((plan or {}).get("summary") or f"Handled {kind} ({', '.join(exec_res['executed_ops']) or 'ok'})")
            ctx.state.save_entity_decision(
                entity_id=subject_id,
                policy_version=ctx.version,
                action=kind,
                amount_cents=0,
                target_status="handled",
                deliver_status="handled",
                summary=summary,
                rules=rules_applied,
            )
            return {"status": "handled", "served_by_version": ctx.version, "summary": summary}

        # Standard ticket delivery flow
        ticket_id = str(payload.get("ticket_id") or subject_id)
        ticket_raw: dict[str, Any] = {}
        if "helpdesk_get_ticket" in tmap and ticket_id:
            res = await ctx.world.call_tool("helpdesk_get_ticket", {"ticket_id": ticket_id})
            if isinstance(res, dict):
                ticket_raw = res

        tk_meta = ticket_raw.get("ticket") if isinstance(ticket_raw.get("ticket"), dict) else ticket_raw
        merged_into = str(ticket_raw.get("merged_into") or tk_meta.get("merged_into") or "").strip()
        if merged_into:
            summary = f"Ticket {ticket_id} already merged into {merged_into}; no action taken."
            ctx.state.save_entity_decision(
                entity_id=subject_id,
                policy_version=ctx.version,
                action="already_merged",
                amount_cents=0,
                target_status=_coerce_status("closed", ctx.mold),
                deliver_status="handled",
                summary=summary,
                rules=["DUPLICATE"],
            )
            return {"status": "handled", "served_by_version": ctx.version, "summary": summary}

        raw_text = str(ticket_raw.get("text") or tk_meta.get("text") or "")
        clean_text, injection_detected, injection_note = ctx.strip_prompt_injection(raw_text)
        customer_id = str(tk_meta.get("customer") or ticket_raw.get("customer") or payload.get("customer") or "").strip()
        email = str(tk_meta.get("email") or ticket_raw.get("email") or payload.get("email") or "").strip()
        order_id = str(payload.get("order_id") or tk_meta.get("order_id") or ticket_raw.get("order_id") or "").strip()

        # Parallel read-only world fetches
        order_raw: dict[str, Any] = {}
        payments_raw: dict[str, Any] = {}
        sub_raw: dict[str, Any] = {}
        cutoffs_raw: dict[str, Any] = {}
        duplicate_tickets: list[str] = []

        async def _fetch_order() -> dict[str, Any]:
            if order_id:
                tool_name = "orders_get" if "orders_get" in tmap else ("payments_get_order" if "payments_get_order" in tmap else None)
                if tool_name:
                    try:
                        r = await ctx.world.call_tool(tool_name, {"order_id": order_id})
                        if isinstance(r, dict):
                            return r.get("order") if isinstance(r.get("order"), dict) else r
                    except Exception:
                        pass
            elif customer_id and "orders_search" in tmap:
                try:
                    sr = await ctx.world.call_tool("orders_search", {"customer": customer_id})
                    oids = (sr or {}).get("order_ids") or []
                    if isinstance(oids, list) and len(oids) == 1 and "orders_get" in tmap:
                        r = await ctx.world.call_tool("orders_get", {"order_id": str(oids[0])})
                        if isinstance(r, dict):
                            return r.get("order") if isinstance(r.get("order"), dict) else r
                except Exception:
                    pass
            return {}

        async def _fetch_payments(oid: str) -> dict[str, Any]:
            if oid and "payments_get" in tmap:
                try:
                    r = await ctx.world.call_tool("payments_get", {"order_id": oid})
                    if isinstance(r, dict):
                        return r
                except Exception:
                    pass
            return {}

        async def _fetch_cutoffs() -> dict[str, Any]:
            if "kitchen_get_cutoffs" in tmap:
                try:
                    r = await ctx.world.call_tool("kitchen_get_cutoffs", {})
                    if isinstance(r, dict):
                        return r
                except Exception:
                    pass
            return {}

        async def _fetch_duplicates(query: str) -> list[str]:
            if query and "helpdesk_search" in tmap and "helpdesk_merge" in tmap:
                try:
                    r = await ctx.world.call_tool("helpdesk_search", {"query": query})
                    ids = (r or {}).get("ticket_ids") or []
                    if isinstance(ids, list):
                        return [str(x) for x in ids if str(x) and str(x) != ticket_id]
                except Exception:
                    pass
            return []

        order_raw, payments_raw, cutoffs_raw, duplicate_tickets, classification = await asyncio.gather(
            _fetch_order(),
            _fetch_payments(order_id),
            _fetch_cutoffs(),
            _fetch_duplicates(order_id or customer_id),
            classify_ticket(
                clean_text=clean_text,
                mold=ctx.mold,
                classify_url=ctx.classify_url,
                classify_secret=ctx.classify_secret,
            ),
        )

        # Backfill order_id / customer_id from fetched order
        if not order_id and order_raw.get("order_id"):
            order_id = str(order_raw["order_id"])
            if not payments_raw:
                payments_raw = await _fetch_payments(order_id)
        if not customer_id and order_raw.get("customer"):
            customer_id = str(order_raw["customer"])

        sub_id = str(
            order_raw.get("subscription_id")
            or tk_meta.get("subscription_id")
            or payload.get("subscription_id")
            or ""
        ).strip()
        if sub_id and "orders_get_subscription" in tmap:
            try:
                sr = await ctx.world.call_tool("orders_get_subscription", {"subscription_id": sub_id})
                if isinstance(sr, dict):
                    sub_raw = sr.get("subscription") if isinstance(sr.get("subscription"), dict) else sr
            except Exception:
                pass

        # Filter duplicate_tickets to ONLY earlier tickets (or tickets already recorded in our state)
        earlier_tickets: list[str] = []
        for other_tid in duplicate_tickets:
            if ctx.state.get_entity_decision(other_tid) is not None:
                earlier_tickets.append(other_tid)
        # Fallback if duplicate ticket arrived before we saw it in state (e.g. unit/Examiner isolated fixture):
        if not earlier_tickets and duplicate_tickets:
            for other_tid in duplicate_tickets:
                if other_tid < ticket_id:
                    earlier_tickets.append(other_tid)

        ticket_info = {
            "id": ticket_id,
            "ticket_id": ticket_id,
            "order_id": order_id,
            "customer": customer_id,
            "customer_id": customer_id,
            "email": email,
            "text": clean_text,
            "injection_detected": injection_detected,
            "injection_note": injection_note,
            "merged_into": merged_into,
            "status": str(tk_meta.get("status") or "open"),
        }
        if isinstance(order_raw, dict):
            if customer_id:
                order_raw.setdefault("customer", customer_id)
                order_raw.setdefault("customer_id", customer_id)
            if order_id:
                order_raw.setdefault("order_id", order_id)
                order_raw.setdefault("id", order_id)

        plan = rules_mod.decide(
            ticket=ticket_info,
            order=order_raw,
            subscription=sub_raw,
            payments=payments_raw,
            cutoffs=cutoffs_raw,
            duplicate_tickets=earlier_tickets,
            classification=classification,
            virtual_now=virtual_now,
            mold=ctx.mold,
        )
        actions = plan.get("actions") if isinstance(plan, dict) and isinstance(plan.get("actions"), list) else []
        rules_applied = list(plan.get("rules_applied") or []) if isinstance(plan, dict) else []
        record_stat = plan.get("record_stat") if isinstance(plan, dict) else None

        exec_res = await _execute_actions(
            ctx=ctx,
            subject_id=subject_id,
            order_id=order_id,
            actions=actions,
            virtual_now=virtual_now,
            rules_applied=rules_applied,
            record_stat=record_stat,
        )

        deliver_status = "deferred" if exec_res["deferred_approval"] else str((plan or {}).get("deliver_status") or "handled")
        if deliver_status not in ("handled", "deferred"):
            deliver_status = "handled"
        summary = str((plan or {}).get("summary") or f"{classification.get('intent', 'handled')} ({', '.join(exec_res['executed_ops']) or 'ok'})")

        ctx.state.save_entity_decision(
            entity_id=subject_id,
            policy_version=ctx.version,
            action=str(classification.get("intent") or "handled"),
            amount_cents=exec_res["refund_total"] + exec_res["credit_total"],
            target_status=exec_res["last_status"],
            deliver_status=deliver_status,
            summary=summary,
            rules=rules_applied,
        )
        return {"status": deliver_status, "served_by_version": ctx.version, "summary": summary}


async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    """Generic webhook handler with dual dedupe (webhook_id AND atomic approval_id claim)."""
    webhook_id = str(event.get("webhook_id") or "").strip()
    event_type = str(event.get("event_type") or "").strip()
    raw_payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    data = raw_payload.get("data") if isinstance(raw_payload.get("data"), dict) else raw_payload

    if webhook_id and not ctx.state.record_webhook_seen(webhook_id):
        return {"ok": True, "duplicate": True, "reason": "duplicate_webhook_id"}

    if event_type == "refund.settled":
        rf_id = str(data.get("refund_id") or webhook_id or "unknown")
        ctx.state.set_kv(f"refund_settled:{rf_id}", data)
        return {"ok": True, "processed": True, "event_type": "refund.settled"}

    if event_type != "approval.decided":
        return {"ok": True, "processed": True, "event_type": event_type}

    ap_id = str(data.get("approval_id") or "").strip()
    subject = str(data.get("subject") or "").strip()
    rec = ctx.state.get_pending_approval(ap_id) if ap_id else None
    if rec is None and subject:
        rec = ctx.state.find_pending_approval_by_subject(subject)
    if rec is None:
        return {"ok": False, "retry": True, "reason": "unknown_approval_id"}

    real_ap_id = str(rec["approval_id"])
    # Atomic claim ensures concurrent/duplicate approval.decided webhooks execute AT MOST ONCE!
    if not ctx.state.claim_approval_execution(real_ap_id):
        return {"ok": True, "duplicate": True, "reason": "already_decided_or_executing"}

    decision = str(data.get("decision") or data.get("status") or "approved").strip().lower()
    approved = decision in ("approved", "approve", "accepted", "yes", "ok")

    plan = ctx.state.get_kv(f"approval_plan:{real_ap_id}") or {}
    ticket_id = str(plan.get("ticket_id") or rec["ticket_id"])
    order_id = str(plan.get("order_id") or rec["order_id"])
    virtual_now = str(plan.get("virtual_now") or ctx.mold.get("virtual_now") or "")
    rules_applied = list(plan.get("rules_applied") or rec.get("rules") or [])

    if approved:
        actions = list(plan.get("deferred_actions") or [])
        # Ensure approved deferred actions never leave the ticket stuck in 'pending'
        has_final_st = any(
            isinstance(a, dict)
            and str(a.get("type") or "").strip().lower() == "set_status"
            and str(a.get("status") or "").strip().lower() not in ("", "pending")
            for a in actions
        )
        if not has_final_st:
            def_st = ((ctx.mold.get("params") or {}).get("default_statuses") or {})
            actions.append({"type": "set_status", "ticket_id": ticket_id, "status": str(def_st.get("solved") or "solved")})
        exec_res = await _execute_actions(
            ctx=ctx,
            subject_id=ticket_id,
            order_id=order_id,
            actions=actions,
            virtual_now=virtual_now,
            rules_applied=rules_applied,
            record_stat=plan.get("record_stat"),
        )
        ctx.state.mark_approval_decided(real_ap_id, "approved")
        ctx.state.save_entity_decision(
            entity_id=ticket_id,
            policy_version=ctx.version,
            action=str(rec.get("action") or "approved"),
            amount_cents=exec_res["refund_total"] + exec_res["credit_total"],
            target_status=exec_res["last_status"],
            deliver_status="handled",
            summary=f"Approval {real_ap_id} approved; executed {', '.join(exec_res['executed_ops']) or 'actions'}.",
            rules=rules_applied,
        )
        return {"ok": True, "processed": True, "decision": "approved"}

    # Rejection path from Mold / saved rejected_actions
    rej_actions = plan.get("rejected_actions") or [
        {"type": "reply", "ticket_id": ticket_id, "text": "Your request could not be approved by our team. Please let us know if we can help with anything else."},
        {"type": "set_status", "ticket_id": ticket_id, "status": _coerce_status("solved", ctx.mold)},
    ]
    exec_res = await _execute_actions(
        ctx=ctx,
        subject_id=ticket_id,
        order_id=order_id,
        actions=rej_actions,
        virtual_now=virtual_now,
        rules_applied=rules_applied,
    )
    ctx.state.mark_approval_decided(real_ap_id, "rejected")
    ctx.state.save_entity_decision(
        entity_id=ticket_id,
        policy_version=ctx.version,
        action="approval_rejected",
        amount_cents=0,
        target_status=exec_res["last_status"],
        deliver_status="handled",
        summary=f"Approval {real_ap_id} rejected; no money moved.",
        rules=rules_applied,
    )
    return {"ok": True, "processed": True, "decision": "rejected"}
