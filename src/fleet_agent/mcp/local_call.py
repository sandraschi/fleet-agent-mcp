"""Call a fleet-agent tool in-process (no HTTP hop to our own /mcp endpoint)."""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("fleet_agent.mcp.local_call")


async def call_local_tool(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Call a fleet-agent tool in-process and normalize the result dict."""
    from .registry import mcp

    try:
        local = await mcp.call_tool(tool, args)
        for block in getattr(local, "content", []):
            text = getattr(block, "text", None)
            if text is None:
                continue
            if isinstance(text, dict):
                return text
            try:
                payload = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                payload = {"text": text}
            return payload if isinstance(payload, dict) else {"text": str(payload)}
        return {"success": False, "message": f"Local tool '{tool}' returned no content"}
    except Exception as exc:
        logger.error("Local tool '%s' failed: %s", tool, exc)
        return {"success": False, "message": f"Local tool '{tool}' failed: {exc}"}
