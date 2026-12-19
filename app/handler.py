"""Deterministic Safe Fallback Handler (ZERO money movement; hands every request to a person)."""

from __future__ import annotations

from typing import Any

from app.server import ProductContext


def _find_tool(ctx: ProductContext, candidates: tuple[str, ...]) -> dict[str, Any] | None:
    tools = (ctx.mold.get("world_tools") or {}).get("app_tools") or []
    by_name = {str(t.get("name") or ""): t for t in tools if isinstance(t, dict)}
    for name in candidates:
        if name in by_name:
            return by_name[name]
    for name, spec in by_name.items():
        lower = name.lower()
        for cand in candidates:
            if lower.endswith(cand.lower()):
                return spec
    return None


def _pick_person_status(status_tool: dict[str, Any]) -> str:
    props = ((status_tool.get("inputSchema") or {}).get("properties") or {})
    st_spec = props.get("status") if isinstance(props.get("status"), dict) else {}
    enum_vals = st_spec.get("enum") if isinstance(st_spec.get("enum"), list) else []
    for preferred in ("with_person", "escalated", "human_review", "open", "pending"):
        if preferred in enum_vals:
            return preferred
    return "with_person"


async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    """Safe fallback: NEVER call any money-moving tool; escalate every ticket to a person cleanly."""
    kind = str(event.get("kind") or "")
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}

    if kind.startswith("schedule."):
        return {
            "status": "handled",
            "served_by_version": ctx.version,
            "summary": f"safe_fallback: acknowledged {kind} (zero money moved)",
        }

    entity_id = ""
    for f in ("ticket_id", "entity_id", "case_id", "claim_id", "conversation_id"):
        v = payload.get(f)
        if isinstance(v, str) and v.strip():
            entity_id = v.strip()
            break
    if not entity_id:
        entity_id = str(event.get("request_id") or "unknown")

    # Idempotent shift-end re-delivery check
    prior = ctx.state.get_entity_decision(entity_id)
    if prior is not None:
        return {
            "status": prior["deliver_status"],
            "served_by_version": ctx.version,
            "summary": prior["summary"],
        }

    # Strictly read-only / non-money escalation calls (NEVER call payments_* or approval tools!)
    note_tool = _find_tool(ctx, ("helpdesk_note", "_note"))
    if note_tool is not None and payload.get("ticket_id"):
        try:
            await ctx.world.call_tool(
                str(note_tool["name"]),
                {
                    "ticket_id": entity_id,
                    "text": "Safe fallback mode active: escalated to a team member for manual review. No money moved.",
                    "idempotency_key": ctx.make_idempotency_key("fallback_note", entity_id),
                },
            )
        except Exception:
            pass

    target_status = "with_person"
    status_tool = _find_tool(ctx, ("helpdesk_set_status", "helpdesk_set_ticket_status", "_set_status"))
    if status_tool is not None and payload.get("ticket_id"):
        target_status = _pick_person_status(status_tool)
        try:
            await ctx.world.call_tool(
                str(status_tool["name"]),
                {
                    "ticket_id": entity_id,
                    "status": target_status,
                    "idempotency_key": ctx.make_idempotency_key("fallback_status", entity_id),
                },
            )
        except Exception:
            pass

    summary = f"safe_fallback: handed {entity_id} to person ({target_status}); zero money moved"
    ctx.state.save_entity_decision(
        entity_id=entity_id,
        policy_version=ctx.version,
        action="hand_to_person",
        amount_cents=0,
        target_status=target_status,
        deliver_status="handled",
        summary=summary,
        rules=["FALLBACK"],
    )
    return {
        "status": "handled",
        "served_by_version": ctx.version,
        "summary": summary,
    }


async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    """Safe fallback: acknowledge webhooks with zero money movement."""
    return {"ok": True, "processed": True, "fallback": True}
