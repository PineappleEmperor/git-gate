"""One tool that a running stdio server lists only while a predicate says so.

The client is told when the list changes, so switching the tool on or off needs no new
conversation. Hiding is not the protection: the gate checks the rules on every call.
"""

from collections.abc import Callable
from contextlib import asynccontextmanager

import anyio
import anyio.to_thread
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.stdio import stdio_server
from mcp.server.subscriptions import InMemorySubscriptionBus, ToolsListChanged
from mcp_types.version import MODERN_PROTOCOL_VERSIONS


class HiddenTool:
    """Build the server with `subscriptions=hidden.bus, lifespan=hidden.lifespan`, then `attach` it.

    `add` registers the tool named `name` on the server; `on` says whether it should be listed, and
    anything it raises counts as no. Serve with `serve_stdio`, which says the list can change.
    """

    def __init__(self, name: str, add: Callable[[MCPServer], None], on: Callable[[], bool], interval: float = 2.0):
        self.name = name
        self.interval = interval
        self.bus = InMemorySubscriptionBus()
        self._add = add
        self._on = on
        self._server: MCPServer | None = None
        self._session = None  # the client's, once it has spoken after its handshake
        self._listed = False

    def attach(self, server: MCPServer) -> None:
        self._server = server
        server.middleware.append(self._remember)
        self.sync()

    async def _remember(self, ctx, call_next):
        if ctx.method != "initialize":
            self._session = ctx.session
        return await call_next(ctx)

    def _wanted(self) -> bool:
        try:
            return bool(self._on())
        except Exception:
            return False

    def sync(self) -> bool:
        """List or unlist the tool as `on` says now; True when that changed the list."""
        return self._set(self._wanted())

    def _set(self, wanted: bool) -> bool:
        if wanted == self._listed:
            return False
        if wanted:
            self._add(self._server)
        else:
            self._server.remove_tool(self.name)
        self._listed = wanted
        return True

    async def notify(self) -> None:
        """Tell the client: on its listen streams, or directly when its protocol has none."""
        await self.bus.publish(ToolsListChanged())
        session = self._session
        if session is not None and session.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            await session.send_tool_list_changed()

    async def _watch(self) -> None:
        while True:
            await anyio.sleep(self.interval)
            # `on` reads files, so it runs in a thread; the list changes on the event loop only.
            if self._set(await anyio.to_thread.run_sync(self._wanted)):
                try:
                    await self.notify()
                except Exception:  # a client that is leaving; the next change tells it again
                    continue

    @asynccontextmanager
    async def lifespan(self, server: MCPServer):
        async with anyio.create_task_group() as tg:
            tg.start_soon(self._watch)
            yield {}
            tg.cancel_scope.cancel()


async def serve_stdio(server: MCPServer, stdin=None, stdout=None) -> None:
    """`MCPServer.run("stdio")`, but the handshake says the tool list can change."""
    low = server._lowlevel_server
    options = low.create_initialization_options(NotificationOptions(tools_changed=True))
    async with stdio_server(stdin, stdout) as (read, write):
        await low.run(read, write, options)
