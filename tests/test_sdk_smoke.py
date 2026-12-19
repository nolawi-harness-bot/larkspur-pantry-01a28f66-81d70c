"""Harness-generated client-agnostic smoke test catching runtime crashes before Examiner."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from app import handler
from app.server import ProductContext
from app.state_client import ProductStateClient


class _SmokeWorld:
    def __init__(self, samples: dict[str, Any], app_tools: list[dict[str, Any]]) -> None:
        self.samples = samples
        self.schemas = {str(t.get('name')): t for t in app_tools if isinstance(t, dict) and t.get('name')}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, dict(args)))
        for k, v in args.items():
            if k.endswith('_id') and (v is None or str(v).strip() == ''):
                raise RuntimeError(f'Empty identifier {k!r} passed to {name}')
        if 'channel' in args and str(args['channel']).startswith('#'):
            raise RuntimeError(f'Channel must not start with # in {name}: {args["channel"]!r}')
        schema = self.schemas.get(name)
        if isinstance(schema, dict):
            in_s = schema.get('inputSchema') or {}
            for req_k in (in_s.get('required') or []):
                if req_k not in args or args[req_k] is None:
                    raise RuntimeError(f'Missing required arg {req_k!r} for {name}')
            props = in_s.get('properties') or {}
            for pk, pv in props.items():
                if pk in args and isinstance(pv, dict) and isinstance(pv.get('enum'), list) and pv['enum']:
                    if args[pk] not in pv['enum']:
                        raise RuntimeError(f'Invalid enum {pk}={args[pk]!r} for {name}; allowed={pv["enum"]}')
        rec = self.samples.get(name)
        if isinstance(rec, dict) and isinstance(rec.get('response_sample'), dict):
            return json.loads(json.dumps(rec['response_sample']))
        if 'approval' in name:
            return {'approval_id': 'AP-SMOKE-1', 'status': 'pending'}
        if name in ('orders_get', 'payments_get_order'):
            return {'order_id': args.get('order_id', 'O-SM'), 'customer': 'c1', 'total': 1500, 'paid': 1500, 'remaining': 1500, 'delivered_on': '2026-03-05', 'delivered_at': '2026-03-05T10:00:00', 'tz': 'UTC', 'lines': {'L1': {'paid': 1500, 'remaining': 1500}}}
        if name == 'payments_get':
            return {'order_id': args.get('order_id', 'O-SM'), 'paid': 1500, 'refunded': 0, 'credited': 0, 'remaining': 1500}
        if name == 'helpdesk_get_ticket':
            return {'ticket_id': args.get('ticket_id', 'TK-SM'), 'text': 'General question about my order', 'ticket': {'customer': 'c1', 'order_id': 'O-SM', 'status': 'open'}, 'merged_into': ''}
        return {'ok': True}


def _make_ctx(tmp_path: Path) -> ProductContext:
    mold_files = sorted((Path(__file__).resolve().parent.parent / 'mold').glob('v*.json'))
    mold = json.loads(mold_files[-1].read_text(encoding='utf-8'))
    samples = ((mold.get('practice_samples') or {}).get('samples') or {})
    app_tools = ((mold.get('world_tools') or {}).get('app_tools') or [])
    state = ProductStateClient(tmp_path / 'smoke.sqlite', run_id='smoke', product_id=str(mold['product_id']))
    return ProductContext(
        product_id=str(mold['product_id']),
        run_id='smoke',
        version=str(mold['version']),
        commit_sha='smoke',
        mold=mold,
        world=_SmokeWorld(samples, app_tools),  # type: ignore[arg-type]
        state=state,
    )


def test_sdk_smoke_schedule_and_sample_deliver(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path)
    try:
        vnow = str(ctx.mold.get('virtual_now') or '2026-12-15T12:00:00Z')
        r_sched = asyncio.run(handler.handle_deliver({
            'product_id': ctx.product_id, 'request_id': 'sm-sched', 'kind': 'schedule.daily_summary',
            'virtual_now': vnow, 'policy_version': ctx.version, 'payload': {},
        }, ctx))
        assert isinstance(r_sched, dict) and r_sched.get('status') in ('handled', 'deferred')

        samples = ((ctx.mold.get('practice_samples') or {}).get('samples') or {})
        sample_payload: dict[str, Any] = {}
        for rec in samples.values():
            if isinstance(rec, dict) and isinstance(rec.get('arguments'), dict):
                for k, v in rec['arguments'].items():
                    if k.endswith('_id') and isinstance(v, str) and v:
                        sample_payload.setdefault(k, v)
        if sample_payload:
            kind = ((ctx.mold.get('event_kinds') or {}).get('deliver') or ['ticket.created'])[0]
            r_sample = asyncio.run(handler.handle_deliver({
                'product_id': ctx.product_id, 'request_id': 'sm-sample', 'kind': kind,
                'virtual_now': vnow, 'policy_version': ctx.version, 'payload': sample_payload,
            }, ctx))
            assert isinstance(r_sample, dict) and r_sample.get('status') in ('handled', 'deferred')

        # Missing/empty secondary IDs must never crash by calling *_get_* with empty string
        r_empty = asyncio.run(handler.handle_deliver({
            'product_id': ctx.product_id, 'request_id': 'sm-empty', 'kind': 'ticket.created',
            'virtual_now': vnow, 'policy_version': ctx.version, 'payload': {'ticket_id': 'SM-NO-ORDER', 'order_id': ''},
        }, ctx))
        assert isinstance(r_empty, dict) and r_empty.get('status') in ('handled', 'deferred')

        r_wh = asyncio.run(handler.handle_webhook({
            'outbox_id': 1, 'webhook_id': 'wh-sm-1', 'event_type': 'approval.decided',
            'payload': {'type': 'approval.decided', 'data': {'approval_id': 'UNKNOWN-AP', 'status': 'approved'}},
        }, ctx))
        assert isinstance(r_wh, dict)
    finally:
        ctx.state.close()
