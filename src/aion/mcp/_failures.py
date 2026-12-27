"""Observe direct MCP envelopes before the framework translates errors."""

from __future__ import annotations

import json


def _rejected(status, body, request):
    if not isinstance(body, dict):
        body = {}
    if body.get("method") == "notifications/tools/list_changed":
        return True
    error = body.get("error")
    error = error if isinstance(error, dict) else {}
    data = error.get("data", {})
    data = data if isinstance(data, dict) else {}
    code = error.get("code")
    reason = data.get("code")
    if data.get("kind") in ("spend_policy_denied", "credit_admission_denied"):
        return False
    # A terminal event may carry the target's original failure after HTTP 200.
    if reason in ("mcp_target_denied", "mcp_target_not_found"):
        return True
    if status == 404:
        # Session expiry also uses 404. Aion target misses are correlated
        # InvalidParams responses. A bare session miss proves nothing.
        return ("mcp-session-id" not in request.headers or
                (code == -32602 and "id" in body and not data))
    if status == 409 and body.get("code") == "daemon_identity_required":
        return True
    if status == 403 or reason == "daemon_identity_required" or code == -32003:
        return True
    rpc, _ = request.extensions.get("aion.mcp.rpc", (None, None))
    return (rpc == "tools/call" and
            (code == -32601 or reason in ("tool_not_found", "tool_removed", "tool_inventory_changed")))


def _event(data):
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def _observe(url, invalidate):
    """Watch SSE incrementally, preserving the transport's chunks and cancellation."""
    async def response_hook(response):
        request = response.request
        if str(request.url) != url or request.method == "DELETE":
            return
        status = response.status_code
        if status not in (200, 403, 404, 409):
            return
        if not response.headers.get("content-type", "").lower().startswith("text/event-stream"):
            body = _event(await response.aread())
            if _rejected(status, body, request):
                invalidate()
            return

        original = response.aiter_bytes

        async def observed(*args, **kwargs):
            pending = b""
            async for chunk in original(*args, **kwargs):
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    if line.startswith(b"data:") and _rejected(status, _event(line[5:]), request):
                        invalidate()
                if len(pending) > 65536:
                    pending = b""
                yield chunk

        response.aiter_bytes = observed

    return response_hook
