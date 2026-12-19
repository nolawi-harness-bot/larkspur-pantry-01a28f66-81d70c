"""World MCP RPC client for generated products with strict service-tool allowlist and 503 retries."""

from __future__ import annotations

import asyncio
import json
import random
import re
from typing import Any

import httpx

# Control tools that generated product apps are NEVER allowed to invoke (C1 Q1.5).
FORBIDDEN_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        "mark_build_complete",
        "report_change_live",
        "ask_person",
        "practice_reset",
        "view",
        "world_view",
        "world_brief",
    }
)

_TRANSIENT_TOKENS: tuple[str, ...] = (
    "503",
    "502",
    "504",
    "429",
    "service_unavailable",
    "temporarily_unavailable",
    "unavailable",
    "timeout",
    "rate_limit",
)

_RETRY_BACKOFF_S: tuple[float, ...] = (0.5, 1.0, 2.0)
_RETRY_AFTER_CAP_S = 8.0  # stay well inside the per-delivery guard


def _retry_delay(attempt: int, retry_after_s: float | None = None) -> float:
    """Growing wait with up to 25 % jitter; a server Retry-After (bounded) is a floor."""
    step = _RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S) - 1)]
    delay = step + step * 0.25 * random.random()
    if retry_after_s and retry_after_s > 0:
        delay = max(delay, min(float(retry_after_s), _RETRY_AFTER_CAP_S))
    return delay


def make_idempotency_key(
    product_slug: str,
    operation: str,
    entity_id: str,
    sub_id: str | None = None,
) -> str:
    """Build a deterministic, VERSION-FREE idempotency key (C1 Q2.1: never include app version!)."""
    slug = re.sub(r"[^a-z0-9_-]+", "_", product_slug.strip().lower()).strip("_")[:24] or "prod"
    op = re.sub(r"[^a-z0-9_-]+", "_", operation.strip().lower()).strip("_")[:32] or "op"
    ent = re.sub(r"[^A-Za-z0-9._-]+", "_", str(entity_id).strip())[:64] or "entity"
    if sub_id is not None and str(sub_id).strip():
        sub = re.sub(r"[^A-Za-z0-9._-]+", "_", str(sub_id).strip())[:48]
        return f"{slug}:{op}:{ent}:{sub}"
    return f"{slug}:{op}:{ent}"


class WorldRPCError(RuntimeError):
    """Domain or protocol error returned by a world service tool."""

    def __init__(self, tool_name: str, code: str, message: str, raw: Any = None) -> None:
        self.tool_name = tool_name
        self.code = code
        self.op_message = message
        self.raw = raw
        super().__init__(f"World tool {tool_name!r} failed ({code}): {message}")


def _raise_if_error(tool_name: str, obj: dict[str, Any], raw: Any) -> None:
    status = str(obj.get("status") or "").lower()
    if obj.get("ok") is False or status in ("error", "failed"):
        err = obj.get("error") or obj.get("code") or obj.get("message") or status or "service_error"
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("error") or obj.get("code") or "service_error")
            msg = str(err.get("message") or err.get("detail") or obj.get("message") or code)
        else:
            code = str(obj.get("code") or err)
            msg = str(obj.get("message") or err)
        raise WorldRPCError(tool_name, code, msg, raw=raw)
    if obj.get("error") not in (None, False, "", {}):
        err = obj["error"]
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("error") or "service_error")
            msg = str(err.get("message") or err.get("detail") or code)
        else:
            code = str(err)
            msg = str(obj.get("message") or err)
        raise WorldRPCError(tool_name, code, msg, raw=raw)


def unwrap_mcp_result(tool_name: str, raw: Any) -> Any:
    """Unwrap Sim Hours {ok, data, error} AND inner {status, response|result} envelopes."""
    if not isinstance(raw, dict):
        return raw
    cur: Any = raw
    if "ok" in cur:
        if cur.get("ok") is False:
            _raise_if_error(tool_name, cur, raw)
        if cur.get("data") is not None:
            cur = cur["data"]
    if isinstance(cur, dict):
        inner = (
            cur.get("response")
            if isinstance(cur.get("response"), dict)
            else cur.get("result")
            if isinstance(cur.get("result"), dict)
            else None
        )
        inner_status = str(cur.get("status") or "").lower()
        if inner_status in ("error", "failed") or (cur.get("error") and inner is None):
            if inner is not None and (inner.get("error") or inner.get("code")):
                _raise_if_error(tool_name, {"status": "error", **inner}, raw)
            _raise_if_error(tool_name, cur, raw)
        if inner is not None:
            cur = inner
            _raise_if_error(tool_name, cur, raw)
    return cur


def _extract_jsonrpc_result(data: dict[str, Any]) -> Any:
    if "error" in data and data["error"] is not None:
        err = data["error"]
        if isinstance(err, dict):
            raise WorldRPCError("mcp", str(err.get("code", "rpc_error")), str(err.get("message", err)), raw=data)
        raise WorldRPCError("mcp", "rpc_error", str(err), raw=data)
    res = data.get("result")
    if isinstance(res, dict):
        if res.get("isError"):
            text = _extract_mcp_text(res)
            raise WorldRPCError("mcp", "tool_error", text or str(res), raw=res)
        if "structuredContent" in res and res["structuredContent"] is not None:
            return res["structuredContent"]
        text = _extract_mcp_text(res)
        if text is not None:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
    return res


def _extract_mcp_text(res: dict[str, Any]) -> str | None:
    content = res.get("content")
    if isinstance(content, list):
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        if parts:
            return "\n".join(parts)
    return None


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, WorldRPCError):
        hay = f"{exc.code} {exc.op_message}".lower()
        return any(tok in hay for tok in _TRANSIENT_TOKENS)
    return False


class WorldRPC:
    """Allowlisted MCP Streamable HTTP client for generated product apps."""

    def __init__(
        self,
        *,
        mcp_url: str,
        app_token: str | None,
        allowed_tools: set[str] | frozenset[str] | list[str],
        timeout_s: float = 8.0,
    ) -> None:
        self.mcp_url = mcp_url.strip()
        self._app_token = (app_token or "").strip() or None
        self.allowed_tools: frozenset[str] = frozenset(
            t for t in allowed_tools if isinstance(t, str) and t and t not in FORBIDDEN_CONTROL_TOOLS
        )
        self._req_id = 0
        self._session_id: str | None = None
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=timeout_s, write=10.0, pool=5.0),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
            trust_env=not self.mcp_url.startswith(("http://127.0.0.1", "http://localhost")),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def _post_rpc(self, method: str, params: dict[str, Any]) -> Any:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._app_token:
            headers["Authorization"] = f"Bearer {self._app_token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id

        payload = {"jsonrpc": "2.0", "id": self._next_id(), "method": method, "params": params}
        resp = await self._client.post(self.mcp_url, headers=headers, json=payload)
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        if resp.status_code in (429, 502, 503, 504):
            err = WorldRPCError(method, str(resp.status_code), f"HTTP {resp.status_code}: {resp.text[:200]}")
            try:
                err.retry_after_s = float(resp.headers.get("retry-after") or 0) or None  # type: ignore[attr-defined]
            except ValueError:
                err.retry_after_s = None  # type: ignore[attr-defined]
            raise err
        if resp.status_code >= 400:
            raise WorldRPCError(method, f"http_{resp.status_code}", resp.text[:300])

        ctype = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in ctype:
            last_obj: dict[str, Any] | None = None
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    raw_data = line[5:].strip()
                    if raw_data and raw_data != "[DONE]":
                        try:
                            parsed = json.loads(raw_data)
                            if isinstance(parsed, dict):
                                last_obj = parsed
                        except json.JSONDecodeError:
                            pass
            if last_obj is None:
                raise WorldRPCError(method, "empty_sse", "Empty SSE response from world MCP")
            return _extract_jsonrpc_result(last_obj)
        return _extract_jsonrpc_result(resp.json())

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Invoke an allowlisted world service tool with automatic 503 retry & envelope unwrapping."""
        if tool_name in FORBIDDEN_CONTROL_TOOLS:
            raise PermissionError(f"Generated product is forbidden from calling control tool {tool_name!r}")
        if self.allowed_tools and tool_name not in self.allowed_tools:
            raise PermissionError(
                f"Tool {tool_name!r} is not in product service allowlist ({sorted(self.allowed_tools)})"
            )

        last_exc: Exception | None = None
        for attempt in range(len(_RETRY_BACKOFF_S) + 1):
            try:
                raw = await self._post_rpc("tools/call", {"name": tool_name, "arguments": arguments or {}})
                return unwrap_mcp_result(tool_name, raw)
            except Exception as exc:
                last_exc = exc
                if _is_transient(exc) and attempt < len(_RETRY_BACKOFF_S):
                    await asyncio.sleep(_retry_delay(attempt, getattr(exc, "retry_after_s", None)))
                    continue
                raise
        assert last_exc is not None
        raise last_exc
