"""A tool that appears and goes on a running stdio server, as a client sees it."""

import json
from contextlib import asynccontextmanager

import anyio
from mcp.server.mcpserver import MCPServer

from git_gate import Refused
from git_gate.hidden import HiddenTool, serve_stdio

CHANGED = "notifications/tools/list_changed"
MODERN = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "0"},
}


class Switch:
    """What the server asks: `state` is the answer, or an exception to raise."""

    def __init__(self, state=False):
        self.state = state

    def __call__(self) -> bool:
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


def make_server(on) -> MCPServer:
    def add(server: MCPServer) -> None:
        async def extra() -> str:
            """A tool that is not always there."""
            return "here"

        server.add_tool(extra)

    hidden = HiddenTool("extra", add, on, interval=0.05)
    server = MCPServer("t", subscriptions=hidden.bus, lifespan=hidden.lifespan)

    @server.tool()
    async def always() -> str:
        """A tool that is always there."""
        return "here"

    hidden.attach(server)
    return server


class Client:
    """The far end of the server's stdin and stdout: JSON lines in, JSON lines out."""

    def __init__(self):
        self.send_line, self.lines = anyio.create_memory_object_stream[str](100)
        self.seen: list[dict] = []
        self.news = anyio.Event()
        self.next_id = 0

    def __aiter__(self):  # the server's stdin
        return self

    async def __anext__(self) -> str:
        try:
            return await self.lines.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def write(self, text: str) -> None:  # the server's stdout
        self.seen.append(json.loads(text))
        self.news.set()
        self.news = anyio.Event()

    async def flush(self) -> None:
        pass

    async def post(self, method: str, params: dict | None = None, *, notify: bool = False) -> int:
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            self.next_id += 1
            message["id"] = self.next_id
        await self.send_line.send(json.dumps(message) + "\n")
        return self.next_id

    async def until(self, found) -> dict:
        with anyio.fail_after(5):
            while True:
                for message in self.seen:
                    if found(message):
                        return message
                await self.news.wait()

    async def ask(self, method: str, params: dict | None = None) -> dict:
        n = await self.post(method, params)
        return await self.until(lambda m: m.get("id") == n)

    async def names(self, meta: dict | None = None) -> set[str]:
        answer = await self.ask("tools/list", {"_meta": meta} if meta else None)
        return {t["name"] for t in answer["result"]["tools"]}

    def changes(self) -> list[dict]:
        return [m for m in self.seen if m.get("method") == CHANGED]

    async def until_changes(self, n: int) -> None:
        await self.until(lambda _: len(self.changes()) >= n)

    async def handshake(self) -> dict:
        info = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
        answer = await self.ask("initialize", info)
        await self.post("notifications/initialized", notify=True)
        return answer


@asynccontextmanager
async def connected(server: MCPServer):
    client = Client()
    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(serve_stdio, server, client, client)
            yield client
            client.send_line.close()


def test_initialize_says_the_list_can_change():
    async def check():
        async with connected(make_server(Switch())) as client:
            answer = await client.handshake()
            assert answer["result"]["capabilities"]["tools"]["listChanged"] is True

    anyio.run(check)


def test_the_tool_appears_and_goes():
    async def check():
        switch = Switch()
        async with connected(make_server(switch)) as client:
            await client.handshake()
            assert await client.names() == {"always"}
            switch.state = True
            await client.until_changes(1)
            assert await client.names() == {"always", "extra"}
            switch.state = False
            await client.until_changes(2)
            assert await client.names() == {"always"}

    anyio.run(check)


def test_a_tool_that_is_on_is_in_the_first_list():
    async def check():
        async with connected(make_server(Switch(True))) as client:
            await client.handshake()
            assert await client.names() == {"always", "extra"}
            assert client.changes() == []

    anyio.run(check)


def test_a_listen_stream_hears_it():
    """Protocol 2026-07-28: no handshake, and changes arrive only on a subscriptions/listen stream."""

    async def check():
        switch = Switch()
        async with connected(make_server(switch)) as client:
            assert await client.names(MODERN) == {"always"}
            await client.post("subscriptions/listen", {"_meta": MODERN, "notifications": {"toolsListChanged": True}})
            await client.until(lambda m: m.get("method") == "notifications/subscriptions/acknowledged")
            switch.state = True
            await client.until_changes(1)
            assert await client.names(MODERN) == {"always", "extra"}
            switch.state = False
            await client.until_changes(2)
            assert await client.names(MODERN) == {"always"}
            assert len(client.changes()) == 2

    anyio.run(check)


def test_a_failing_predicate_hides_the_tool():
    async def check():
        switch = Switch(True)
        async with connected(make_server(switch)) as client:
            await client.handshake()
            switch.state = Refused("rules.toml is broken")
            await client.until_changes(1)
            assert await client.names() == {"always"}
            switch.state = True
            await client.until_changes(2)
            switch.state = RuntimeError("boom")
            await client.until_changes(3)
            assert await client.names() == {"always"}

    anyio.run(check)


def test_no_notification_without_a_change():
    async def check():
        async with connected(make_server(Switch(True))) as client:
            await client.handshake()
            await anyio.sleep(0.5)
            assert client.changes() == []

    anyio.run(check)
