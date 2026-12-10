r"""The shared server: one MCP server on http://127.0.0.1:<port>/mcp that several clients use at once (Claude Code,
Claude Desktop and ChatGPT/Codex through the stdio bridge, see bridge.py).

  .venv\Scripts\python.exe -m personal_mcp.server --http [--port 8765]     (or Start-SharedMCP.bat)

Localhost only: it listens on 127.0.0.1 and nothing else (there is no option to change that in this version).
Every request must carry "Authorization: Bearer <token>"; the token is one line in
%LOCALAPPDATA%\PersonalPCMCP\secrets\mcp_http_token.txt that the person creates (load_token says how). Requests whose
Host or Origin header is not localhost are refused too (a web page in a browser can't reach the server through DNS
rebinding). The token is never printed or logged.
"""
from __future__ import annotations

import secrets
import sys

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse

from . import caller
from .paths import http_token_file, secret_value

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MCP_PATH = "/mcp"
TOKEN_MIN_LEN = 24
ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
ALLOWED_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
LOCAL_PEERS = {"127.0.0.1", "::1", "localhost"}


def url(port: int = DEFAULT_PORT) -> str:
    return f"http://{HOST}:{port}{MCP_PATH}"


def token_file():
    return http_token_file()


SHELL_NAME = "PowerShell"


def make_token_hint(path) -> str:
    """A PowerShell line the person runs to create the token file (random, 64 hex
    characters, readable only by the person)."""
    return (f"New-Item -ItemType Directory -Force '{path.parent}' | Out-Null; $b = New-Object byte[] 32; "
            "[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); "
            f"-join ($b | ForEach-Object {{ $_.ToString('x2') }}) | Set-Content -Encoding ascii '{path}'")


def read_token() -> str:
    """The token from the person's file ('' if there is none). A bare line or MCP_HTTP_TOKEN=... ."""
    return secret_value(token_file(), "MCP_HTTP_TOKEN")


def load_token() -> str | None:
    """The token, or None after telling the person (stderr) how to create the file."""
    p = token_file()
    tok = read_token()
    if not tok:
        print(f"The shared server needs a token file and there is none yet: {p}\n"
              f"Create it with this {SHELL_NAME} line, then start the server again:\n  {make_token_hint(p)}",
              file=sys.stderr, flush=True)
        return None
    if len(tok) < TOKEN_MIN_LEN or any(c.isspace() for c in tok):
        print(f"The token in {p} is too short or contains spaces (it needs at least {TOKEN_MIN_LEN} characters). "
              f"Replace it with this {SHELL_NAME} line:\n  {make_token_hint(p)}", file=sys.stderr, flush=True)
        return None
    return tok


def _match(value: str, allowed: list[str]) -> bool:
    for a in allowed:
        # "<host>:*" means that host with a numeric port only (so "localhost:8765.example" never matches)
        if value == a or (a.endswith(":*") and value.startswith(a[:-1]) and value[len(a) - 1:].isdigit()):
            return True
    return False


class Guard:
    """ASGI wrapper around the MCP app: localhost peers, localhost Host/Origin, and the bearer token, checked on
    every HTTP request before the MCP sees it. When a client ends its session (DELETE), its desktop lease is freed."""

    def __init__(self, app, token: str):
        if not token:
            raise ValueError("The shared server needs a token.")
        self.app, self._token = app, token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":   # no websockets
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        h = Headers(scope=scope)
        peer = (scope.get("client") or ("", 0))[0]
        if peer and peer not in LOCAL_PEERS:
            return await self._refuse(scope, receive, send, 403, "Only this PC may connect.", f"peer {peer}")
        if not _match(h.get("host", ""), ALLOWED_HOSTS):
            return await self._refuse(scope, receive, send, 421, "Invalid Host header.", "host not localhost")
        origin = h.get("origin")
        if origin and not _match(origin, ALLOWED_ORIGINS):
            return await self._refuse(scope, receive, send, 403, "Invalid Origin header.", "origin not localhost")
        scheme, _, presented = h.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(presented.strip().encode(), self._token):
            return await self._refuse(scope, receive, send, 401, "Missing or wrong token.",
                                      "no token" if not presented else "wrong token",
                                      {"WWW-Authenticate": 'Bearer realm="personal-pc"'})
        await self.app(scope, receive, send)
        if scope.get("method") == "DELETE":    # the client ended its session
            sid = h.get("mcp-session-id", "")
            if caller.LEASE.release_session(sid):
                _audit("desktop_lease", "released", reason="client ended its session")

    async def _refuse(self, scope, receive, send, status: int, text: str, why: str, headers: dict | None = None):
        _audit("http_request", "refused", status=status, reason=why, path=scope.get("path", ""))
        await PlainTextResponse(text, status_code=status, headers=headers)(scope, receive, send)


def _audit(what: str, result: str, **extra) -> None:
    from .policy import audit
    audit(what, {}, result, **extra)


def build_app(mcp, token: str):
    """The MCP streamable-HTTP app (with the library's own DNS-rebinding check) wrapped in Guard."""
    from mcp.server.transport_security import TransportSecuritySettings
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=ALLOWED_HOSTS,
                                         allowed_origins=ALLOWED_ORIGINS)
    return Guard(mcp.streamable_http_app(streamable_http_path=MCP_PATH, transport_security=security, host=HOST), token)


def make_server(mcp, token: str, port: int = DEFAULT_PORT, host: str = HOST, log_level: str = "warning"):
    """A uvicorn server for the shared MCP; refuses any host but 127.0.0.1."""
    if host != HOST:
        raise ValueError(f"The shared server listens on {HOST} only (localhost); {host!r} is refused.")
    import uvicorn
    cfg = uvicorn.Config(build_app(mcp, token), host=HOST, port=port, log_level=log_level, lifespan="on",
                         ws="none")
    return uvicorn.Server(cfg)


def serve(mcp, token: str, port: int = DEFAULT_PORT, host: str = HOST) -> None:
    server = make_server(mcp, token, port, host)
    print(f"personal-pc shared MCP server on {url(port)} (localhost only, token required). "
          "Keep this window open; close it or press Ctrl+C to stop.", file=sys.stderr, flush=True)
    server.run()
