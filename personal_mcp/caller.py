"""Who is calling, and which client controls the desktop.

With the shared HTTP server several clients (Claude Code, Claude Desktop, ChatGPT/Codex through the bridge) use one
server at once. Every request runs with CURRENT set to its client (the MCP `initialize` clientInfo name and version,
and the HTTP session id), so the audit log and the approval requests in the Tester say who asked.

Desktop actions (clicks, typing, keys, menus, window layout) need the desktop control lease: the first client to use
one holds it; the others are refused until the holder has not used it for LEASE_IDLE_S or its session ends. Reading
(screenshots, UI trees), Zotero, PPMS and the cluster are shared freely. In stdio mode there is one client, so it
always holds the lease.
"""
from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

LEASE_IDLE_S = 5 * 60  # the desktop lease frees after this long without a desktop action by its holder

# tools that act on desktop windows (config/tool_safety.yaml L1+ tools that touch windows)
DESKTOP_TOOLS = frozenset({"click_element", "set_toggle", "select_item", "set_text", "type_text", "send_keys",
                           "click_at", "reveal", "hide_popups", "arrange_window"})

NICE_NAMES = {"claude-code": "Claude Code", "claude-ai": "Claude Desktop", "codex-mcp-client": "Codex",
              "openai-mcp": "ChatGPT", "chatgpt": "ChatGPT"}


@dataclass(frozen=True)
class Caller:
    name: str = ""          # clientInfo.name from initialize ("claude-code", ...)
    version: str = ""
    session: str = ""       # HTTP Mcp-Session-Id ('' on stdio)
    transport: str = "stdio"

    @property
    def key(self) -> str:
        """Identifies one connected client (one HTTP session; the stdio client is the only one)."""
        if self.session:
            return f"session:{self.session}"
        return "stdio" if self.transport == "stdio" else f"{self.transport}:{self.name}/{self.version}"

    @property
    def label(self) -> str:
        nice = NICE_NAMES.get(self.name.lower(), self.name) if self.name else "unknown client"
        return nice + (f" {self.version}" if self.version else "") + (f" [{self.session[:8]}]" if self.session else "")


CURRENT: contextvars.ContextVar[Caller | None] = contextvars.ContextVar("personal_mcp_caller", default=None)
TRANSPORT = "stdio"  # set to "http" by the shared server at start


def current() -> Caller:
    return CURRENT.get() or Caller(transport=TRANSPORT)


def from_request(ctx: Any) -> Caller:
    """The caller of one MCP request (a ServerRequestContext of the mcp library)."""
    name = version = session = ""
    try:
        info = getattr(getattr(ctx.session, "client_params", None), "client_info", None)
        if info is not None:
            name, version = info.name or "", info.version or ""
        elif ctx.method == "initialize" and isinstance(ctx.params, Mapping):
            ci = ctx.params.get("clientInfo") or {}
            name, version = str(ci.get("name") or ""), str(ci.get("version") or "")
    except Exception:  # noqa: BLE001  (identity is best effort; it never breaks a request)
        pass
    try:
        req = getattr(ctx, "request", None)
        if req is not None and hasattr(req, "headers"):
            session = req.headers.get("mcp-session-id") or ""
        if not session:
            session = getattr(getattr(ctx.session, "_connection", None), "session_id", None) or ""
    except Exception:  # noqa: BLE001
        pass
    return Caller(name=name, version=version, session=session, transport=TRANSPORT)


class IdentifyCaller:
    """mcp ServerMiddleware: sets CURRENT for everything that runs for this request (tools run in worker threads,
    which copy the context)."""

    async def __call__(self, ctx, call_next):
        tok = CURRENT.set(from_request(ctx))
        try:
            return await call_next(ctx)
        finally:
            CURRENT.reset(tok)


class DesktopLease:
    """One client at a time acts on the desktop."""

    def __init__(self, idle_s: float = LEASE_IDLE_S, clock=time.monotonic):
        self.idle_s, self.clock = idle_s, clock
        self._lock = threading.Lock()
        self.holder: str | None = None
        self.holder_label = ""
        self.last = 0.0

    def claim(self, who: Caller) -> str | None:
        """None if `who` holds the lease now (taking it if free); otherwise the refusal text."""
        with self._lock:
            now = self.clock()
            if self.holder is None or self.holder == who.key or now - self.last >= self.idle_s:
                self.holder, self.holder_label, self.last = who.key, who.label, now
                return None
            left = max(1, round((self.idle_s - (now - self.last)) / 60))
            return (f"Desktop control is in use by {self.holder_label}; it frees after {self.idle_s / 60:g} minutes "
                    f"without use (about {left} min from now) or when that client disconnects. Reading windows, "
                    "Zotero, PPMS and the cluster work meanwhile.")

    def touch(self, who: Caller) -> None:
        """The holder used it again (e.g. at the end of a long action)."""
        with self._lock:
            if self.holder == who.key:
                self.last = self.clock()

    def release_session(self, session: str) -> bool:
        """The client with this HTTP session disconnected; True if it held the lease."""
        with self._lock:
            if session and self.holder == f"session:{session}":
                self.holder, self.holder_label = None, ""
                return True
            return False

    def state(self) -> dict:
        with self._lock:
            if self.holder is None or self.clock() - self.last >= self.idle_s:
                return {"held": False}
            return {"held": True, "by": self.holder_label, "idle_s": round(self.clock() - self.last)}


LEASE = DesktopLease()
