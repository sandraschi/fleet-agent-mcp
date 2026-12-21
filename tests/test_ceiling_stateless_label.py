"""Pin the actor label a client gets over stateless HTTP (README known gap)."""

import httpx
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from mcp.types import Implementation

from fleet_agent.ceiling.context import current_actor
from fleet_agent.mcp.registry import ActorMiddleware


async def test_stateless_http_client_is_labelled_unknown():
    app_mcp = FastMCP("probe")
    app_mcp.add_middleware(ActorMiddleware())

    @app_mcp.tool
    def who() -> str:
        return current_actor()

    asgi = app_mcp.http_app(path="/", transport="http", stateless_http=True)

    def factory(headers=None, timeout=None, auth=None, **kw):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi),
            base_url="http://probe.test",
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=True,
        )

    transport = StreamableHttpTransport("http://probe.test/", httpx_client_factory=factory)
    async with asgi.router.lifespan_context(asgi):
        async with Client(transport, client_info=Implementation(name="opencode", version="1")) as c:
            result = await c.call_tool("who", {})
    assert result.data == "mcp-client:unknown"
