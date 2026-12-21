"""Route SpeechIntent payloads to fleet MCP members."""

from __future__ import annotations

import json
import logging
import re
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from .ceiling.context import acting_as, call_actor
from .voice_registry import load_registry, resolve_entity

logger = logging.getLogger("fleet_agent.voice_router")


def _format_args(template: dict[str, Any], *, remainder: str, transcript: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in template.items():
        if isinstance(value, str):
            out[key] = value.format(remainder=remainder, transcript=transcript)
        else:
            out[key] = value
    return out


def _pick_handler(
    entity_id: str,
    remainder: str,
    transcript: str,
    registry: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    handlers = (registry.get("handlers") or {}).get(entity_id)
    if not isinstance(handlers, list):
        return None
    lower = remainder.lower()
    for entry in handlers:
        if not isinstance(entry, dict):
            continue
        if "default" in entry:
            continue
        keywords = entry.get("keywords") or []
        if any(str(k).lower() in lower for k in keywords):
            tool = str(entry.get("tool", ""))
            args = _format_args(entry.get("args") or {}, remainder=remainder, transcript=transcript)
            return tool, args
    for entry in handlers:
        if isinstance(entry, dict) and "default" in entry:
            spec = entry["default"]
            if isinstance(spec, dict):
                tool = str(spec.get("tool", ""))
                args = _format_args(
                    spec.get("args") or {},
                    remainder=remainder,
                    transcript=transcript,
                )
                return tool, args
    return None


async def route_voice_intent(
    *,
    wake: str,
    transcript: str,
    source: str = "speech-mcp",
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Match entity + handler, call fleet MCP tool, return structured result."""
    from .mcp.tools.fleet_bridge import FLEET_SERVERS, fleet_call_tool

    registry = load_registry()
    text = transcript.strip()
    if not text:
        return {
            "success": False,
            "message": "Empty transcript",
            "wake": wake,
            "source": source,
        }

    entity_id, remainder = resolve_entity(text, registry)
    if not entity_id:
        default = str(((registry.get("router") or {}).get("default_entity")) or "").strip()
        if default:
            entity_id = default
            logger.info("No entity in transcript; using default entity '%s'", default)
        else:
            return {
                "success": False,
                "message": "No fleet entity matched (say boomy, alexa, or fritz first)",
                "transcript": text,
                "wake": wake,
                "known_entities": list((registry.get("entities") or {}).keys()),
            }

    entity_spec = (registry.get("entities") or {}).get(entity_id) or {}
    server = str(entity_spec.get("server", entity_id))
    if server not in FLEET_SERVERS:
        return {
            "success": False,
            "message": f"Entity '{entity_id}' maps to unknown server '{server}'",
            "entity": entity_id,
        }

    picked = _pick_handler(entity_id, remainder, text, registry)
    if not picked:
        return {
            "success": False,
            "message": f"No handler for entity '{entity_id}'",
            "entity": entity_id,
            "remainder": remainder,
        }

    tool, args = picked
    logger.info(
        "Voice route: %s -> %s/%s args=%s",
        text[:80],
        server,
        tool,
        list(args.keys()),
    )
    # route_voice_intent is also an MCP tool: only label the call "voice" when no
    # caller is set, so an external client keeps its own (gated) actor.
    scope = acting_as("voice") if call_actor.get() is None else nullcontext()
    local = server in ("fleet-agent", "self")
    with scope:
        # fleet-agent loops back in-process (no HTTP hop) and is still ledgered.
        result = await fleet_call_tool(
            server="fleet-agent" if local else server, tool=tool, arguments=args
        )
    if local and "status" not in result and isinstance(result.get("data"), dict):
        # Loopback wraps the local payload in data; unwrap it for the summary.
        inner = result["data"]
        result = {**inner, "success": bool(inner.get("success", result.get("success")))}
    ts = timestamp or datetime.now(UTC).isoformat()
    summary = _bridge_summary(result)
    return {
        "success": bool(result.get("success")),
        "message": summary or result.get("message", "Delegated"),
        "next_steps": result.get("next_steps", []),
        "wake": wake,
        "transcript": text,
        "entity": entity_id,
        "server": server,
        "tool": tool,
        "arguments": args,
        "timestamp": ts,
        "source": source,
        "data": result.get("data", result),
    }


def _bridge_summary(result: dict[str, Any]) -> str:
    """Extract a speakable summary from a fleet_call_tool result.

    Remote tools return their payload as raw content blocks; the generic
    "Called X on Y" message is useless for spoken replies. This unwraps the
    first JSON payload (message/summary key) or strips markdown from plain
    text payloads (e.g. dreame_tool telemetry).
    """
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return ""
    for part in data.get("content") or []:
        text = part if isinstance(part, str) else None
        if text is None:
            continue
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            payload = text
        if isinstance(payload, dict):
            msg = payload.get("message") or payload.get("summary")
            if msg:
                return str(msg)[:200]
            continue
        cleaned = re.sub(r"#{1,6}\s*", "", str(payload))
        cleaned = re.sub(r"\*{1,2}", "", cleaned)
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
        cleaned = " ".join(cleaned.split())
        if cleaned:
            return cleaned[:200]
    return ""
