"""Shared FastMCP instance for tool registration."""

import re
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware

from fleet_agent.ceiling.context import call_actor

_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _client_actor(context: Any) -> str:
    """mcp-client:<clientInfo.name> from the MCP session; mcp-client:unknown on any gap."""
    try:
        name = context.fastmcp_context.session.client_params.clientInfo.name
    except Exception:  # noqa: BLE001 - no session, no params, no info: all mean unknown
        name = None
    clean = _NAME_RE.sub("_", str(name or "").strip())[:64]
    return f"mcp-client:{clean}" if clean else "mcp-client:unknown"


class ActorMiddleware(Middleware):
    """Tag tool calls from MCP clients with an actor, unless one is already set."""

    async def on_call_tool(self, context, call_next):
        if call_actor.get() is not None:
            return await call_next(context)
        token = call_actor.set(_client_actor(context))
        try:
            return await call_next(context)
        finally:
            call_actor.reset(token)


mcp = FastMCP("fleet-agent")
mcp.add_middleware(ActorMiddleware())
