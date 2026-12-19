"""Pristine scaffold handler delegating to app.runtime_engine (generic factory runtime)."""

from __future__ import annotations

from typing import Any

from app import runtime_engine
from app.server import ProductContext


async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    return await runtime_engine.handle_deliver(event, ctx)


async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    return await runtime_engine.handle_webhook(event, ctx)
