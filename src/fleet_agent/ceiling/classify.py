"""World-effect classification: does a target tool change the outside world?"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fleet_agent.ceiling.policy import CeilingPolicy

logger = logging.getLogger(__name__)

# A hung server must not stall the guard: a timeout classifies as world-effect.
_LIST_TOOLS_TIMEOUT = 5.0

DISPATCH_TOOLS = frozenset({"script_run", "coworker_execute", "workflow_start", "fleet_call_tool"})

# server -> {tool name: (readonly, portmanteau)}; failed fetches are never stored.
_CACHE: dict[str, dict[str, tuple[bool, bool]]] = {}


def clear_annotation_cache() -> None:
    _CACHE.clear()


def _is_readonly(annotations: Any) -> bool:
    """True when readOnlyHint is True or the fleet's non-standard readOnly is True."""
    if annotations is None:
        return False
    if isinstance(annotations, dict):
        return annotations.get("readOnlyHint") is True or annotations.get("readOnly") is True
    if getattr(annotations, "readOnlyHint", None) is True:
        return True
    extra = getattr(annotations, "model_extra", None) or {}
    if extra.get("readOnly") is True:
        return True
    return getattr(annotations, "readOnly", None) is True


def _is_portmanteau(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    return isinstance(props, dict) and "operation" in props


def _table(tools: Any, schema_attr: str) -> dict[str, tuple[bool, bool]]:
    out: dict[str, tuple[bool, bool]] = {}
    for t in tools:
        schema = getattr(t, schema_attr, None)
        out[t.name] = (_is_readonly(getattr(t, "annotations", None)), _is_portmanteau(schema))
    return out


async def _tool_annotations(server: str) -> dict[str, tuple[bool, bool]]:
    """Map tool name -> (readonly, portmanteau). {} when unknown or unreachable."""
    cached = _CACHE.get(server)
    if cached is not None:
        return cached
    try:
        if server == "fleet-agent":
            import fleet_agent.mcp.tools  # noqa: F401  (registers tools)
            from fleet_agent.mcp.registry import mcp

            table = _table(await mcp.list_tools(), "parameters")
        else:
            from fleet_agent.mcp.tools import fleet_bridge

            info = fleet_bridge._all_servers().get(server)
            url = info.get("url") if info else None
            if not url:
                return {}
            async with await fleet_bridge._get_client(url) as client:
                table = _table(
                    await asyncio.wait_for(client.list_tools(), _LIST_TOOLS_TIMEOUT), "inputSchema"
                )
    except Exception as e:  # noqa: BLE001 - fail closed: everything world-effect
        logger.warning("annotation fetch failed for %s: %s", server, e)
        return {}
    _CACHE[server] = table
    return table


async def is_world_effect(server: str, tool: str, args: dict, policy: CeilingPolicy) -> bool:
    if server == "fleet-agent" and tool in DISPATCH_TOOLS:
        return True
    override = policy.override(server, tool, args)
    if override == "world_effect":
        return True
    if override == "readonly":
        return False
    entry = (await _tool_annotations(server)).get(tool)
    if entry is None:
        return True
    readonly, portmanteau = entry
    return not (readonly and not portmanteau)
