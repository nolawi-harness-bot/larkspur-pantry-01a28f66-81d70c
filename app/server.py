"""Lightweight asyncio HTTP/1.1 product runtime server (zero extra dependencies, ~20 MB RSS)."""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.prompt_guard import strip_prompt_injection
from app.state_client import ProductStateClient
from app.world_rpc import WorldRPC, make_idempotency_key


@dataclass
class ProductContext:
    product_id: str
    run_id: str
    version: str
    commit_sha: str
    mold: dict[str, Any]
    world: WorldRPC
    state: ProductStateClient
    classify_url: str | None = None
    classify_secret: str | None = None

    def make_idempotency_key(self, operation: str, entity_id: str, sub_id: str | None = None) -> str:
        return make_idempotency_key(self.product_id, operation, entity_id, sub_id)

    @staticmethod
    def strip_prompt_injection(raw_text: str) -> tuple[str, bool, str | None]:
        return strip_prompt_injection(raw_text)

    def days_between(self, start_date_or_iso: str | None, end_iso: str | None, tz_name: str | None = None) -> int | None:
        """Return integer calendar days from start_date_or_iso (day 0) to end_iso in Mold timezone.

        Safely handles naive YYYY-MM-DD dates paired with UTC ISO timestamps (...Z) without TypeError.
        """
        if not start_date_or_iso or not end_iso:
            return None
        tz_key = str(tz_name or self.mold.get("timezone") or "UTC").strip() or "UTC"
        try:
            tz = ZoneInfo(tz_key)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            tz = timezone.utc

        def _to_local_date(val: str) -> date | None:
            s = str(val).strip()
            if not s:
                return None
            if len(s) == 10 and s[4] == "-" and s[7] == "-":
                try:
                    return date.fromisoformat(s)
                except ValueError:
                    return None
            try:
                iso = s[:-1] + "+00:00" if s.endswith("Z") else s
                dt = datetime.fromisoformat(iso)
                if dt.tzinfo is None:
                    return dt.date()
                return dt.astimezone(tz).date()
            except ValueError:
                try:
                    return date.fromisoformat(s[:10])
                except ValueError:
                    return None

        d1 = _to_local_date(start_date_or_iso)
        d2 = _to_local_date(end_iso)
        if d1 is None or d2 is None:
            return None
        return (d2 - d1).days


async def _read_http_request(reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], bytes] | None:
    raw_head = await reader.readuntil(b"\r\n\r\n")
    lines = raw_head.decode("iso-8859-1").split("\r\n")
    if not lines or not lines[0]:
        return None
    parts = lines[0].split(" ", 2)
    if len(parts) < 2:
        return None
    method, path = parts[0].upper(), parts[1]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    clen = int(headers.get("content-length", "0") or "0")
    body = await reader.readexactly(clen) if clen > 0 else b""
    return method, path, headers, body


def _build_http_response(status: int, reason: str, payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    return head + body


async def run_product_server(policy: dict[str, Any]) -> None:
    """Start the isolated product HTTP server and dispatch /healthz, /deliver, /webhook, /shutdown."""
    from app import handler  # type: ignore[import-not-found]  # noqa: PLC0415

    product_id = str(policy["product_id"])
    run_id = str(policy["run_id"])
    version = str(policy["version"])
    commit_sha = str(policy.get("commit_sha") or "uncommitted")
    secret = str(policy.get("harness_secret") or "")
    port = int(policy.get("app_port") or 0)
    mold_path = pathlib.Path(policy["mold_path"])
    mold = json.loads(mold_path.read_text(encoding="utf-8"))

    allowed_tools = set(policy.get("allowed_tools") or [])
    if not allowed_tools:
        wt = mold.get("world_tools") or {}
        allowed_tools = set(wt.get("app_tool_names") or [])

    world = WorldRPC(
        mcp_url=str(policy["world_mcp_url"]),
        app_token=policy.get("app_token"),
        allowed_tools=allowed_tools,
    )
    state = ProductStateClient(policy["db_path"], run_id=run_id, product_id=product_id)
    ctx = ProductContext(
        product_id=product_id,
        run_id=run_id,
        version=version,
        commit_sha=commit_sha,
        mold=mold,
        world=world,
        state=state,
        classify_url=policy.get("classify_url"),
        classify_secret=policy.get("classify_secret"),
    )

    in_flight = 0
    stop_event = asyncio.Event()

    async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal in_flight
        try:
            try:
                req = await asyncio.wait_for(_read_http_request(reader), timeout=15.0)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            if req is None:
                return
            method, path, headers, body = req
            if secret and headers.get("x-harness-secret", "") != secret:
                writer.write(_build_http_response(403, "Forbidden", {"ok": False, "error": "forbidden"}))
                await writer.drain()
                return

            if method == "GET" and path == "/healthz":
                writer.write(
                    _build_http_response(
                        200,
                        "OK",
                        {
                            "ok": True,
                            "product_id": product_id,
                            "version": version,
                            "commit_sha": commit_sha,
                            "in_flight": in_flight,
                        },
                    )
                )
                await writer.drain()
                return

            if method == "POST" and path == "/shutdown":
                writer.write(_build_http_response(200, "OK", {"ok": True, "stopping": True}))
                await writer.drain()
                stop_event.set()
                return

            payload = json.loads(body.decode("utf-8")) if body else {}
            in_flight += 1
            try:
                if method == "POST" and path == "/deliver":
                    res = await handler.handle_deliver(payload, ctx)
                    if not isinstance(res, dict):
                        res = {"status": "handled", "summary": str(res)}
                    res.setdefault("request_id", str(payload.get("request_id") or ""))
                    res.setdefault("served_by_version", version)
                    writer.write(_build_http_response(200, "OK", res))
                elif method == "POST" and path == "/webhook":
                    res = await handler.handle_webhook(payload, ctx)
                    if not isinstance(res, dict):
                        res = {"ok": True, "processed": True}
                    writer.write(_build_http_response(200, "OK", res))
                elif method == "POST" and path == "/reload_mold":
                    new_mold = payload.get("mold")
                    if isinstance(new_mold, dict):
                        ctx.mold = new_mold
                        if payload.get("version"):
                            ctx.version = str(payload["version"])
                        writer.write(_build_http_response(200, "OK", {"ok": True, "version": ctx.version}))
                    else:
                        writer.write(_build_http_response(400, "Bad Request", {"ok": False, "error": "missing mold"}))
                else:
                    writer.write(_build_http_response(404, "Not Found", {"ok": False, "error": "not_found"}))
            except Exception as exc:
                writer.write(
                    _build_http_response(
                        500,
                        "Internal Server Error",
                        {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    )
                )
            finally:
                in_flight -= 1
            await writer.drain()
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle_conn, host="127.0.0.1", port=port)
    bound_port = server.sockets[0].getsockname()[1]
    ready_file = policy.get("ready_file")
    if ready_file:
        pathlib.Path(ready_file).write_text(
            json.dumps({"port": bound_port, "version": version, "commit_sha": commit_sha}),
            encoding="utf-8",
        )
    print(f"READY port={bound_port} version={version}", file=sys.stderr, flush=True)

    try:
        await stop_event.wait()
        # Drain in-flight requests up to 10s
        for _ in range(100):
            if in_flight <= 0:
                break
            await asyncio.sleep(0.1)
    finally:
        server.close()
        await server.wait_closed()
        await world.aclose()
        state.close()
