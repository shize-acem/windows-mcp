"""Synchronous wrapper around the official MCP client: starts personal_mcp.server over stdio exactly as Claude
Code does, so plain code (the self-test) can call its tools. Adapted from SpectraUltraMCP tester/client.py."""
from __future__ import annotations

import asyncio
import base64
import os
import sys
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT = Path(__file__).resolve().parent.parent
PYTHON = PROJECT / ".venv" / "Scripts" / "python.exe"


@dataclass
class ToolResult:
    text: str = ""
    images: list[bytes] = field(default_factory=list)
    is_error: bool = False

    @property
    def refused(self) -> bool:
        return self.text.startswith("REFUSED")


class MCPClient:
    def __init__(self, env: dict | None = None):
        self.python = PYTHON if PYTHON.exists() else Path(sys.executable)
        self.env = env or {}
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.session: ClientSession | None = None
        self._stack: AsyncExitStack | None = None
        self.tools: list = []

    def _run(self, coro, timeout: float = 120):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def connect(self) -> None:
        self._run(self._connect(), 60)

    async def _connect(self):
        self._stack = AsyncExitStack()
        env = {**os.environ, "PYTHONPATH": str(PROJECT), "PYTHONIOENCODING": "utf-8", **self.env}
        params = StdioServerParameters(command=str(self.python), args=["-m", "personal_mcp.server"], env=env,
                                       cwd=str(PROJECT))
        read, write = await self._stack.enter_async_context(stdio_client(params, errlog=open(os.devnull, "w")))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()
        self.tools = (await self.session.list_tools()).tools

    def close(self) -> None:
        if self._stack:
            try:
                self._run(self._stack.aclose(), 20)
            except Exception:  # noqa: BLE001
                pass
        self._stack, self.session = None, None

    def call(self, name: str, args: dict | None = None, timeout: float = 120) -> ToolResult:
        res = self._run(self.session.call_tool(name, args or {}), timeout)
        out = ToolResult(is_error=bool(getattr(res, "is_error", False)))
        texts = []
        for c in getattr(res, "content", []) or []:
            if getattr(c, "type", "") == "text":
                texts.append(c.text)
            elif getattr(c, "type", "") == "image":
                out.images.append(base64.b64decode(c.data))
        out.text = "\n".join(texts)
        return out
