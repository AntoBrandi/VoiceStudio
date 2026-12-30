"""The Claude connector: VoiceStudio's MCP tools for Claude on the web.

A claude.ai custom connector is called from Anthropic's servers, so it needs
a public HTTPS URL. Pointing a tunnel at the main backend port would publish
the whole API, because the backend trusts loopback callers as the desktop
user and a tunnel connects from 127.0.0.1. Instead this module runs a second
listener, bound to loopback only, that serves **just** the MCP endpoint
behind a secret path::

    https://<machine>.<tailnet>.ts.net/c/<token>/mcp

Every other path, and a wrong token, gets 404. Requests that pass are
stripped of credentials (cookies, Authorization, PIN, API-key query) so the
connector is always a plain consumer: it can generate, clone and transcribe,
and can never reach administrator routes. The MCP tools treat the caller as
the ``claude-ai`` client, so Settings → MCP can bind it to a voice.

Tailscale Funnel publishes the listener (``services.tailscale.funnel_*``).
Nothing listens and nothing is published until the user enables the
connector; the state survives restarts. The token lives in ``prefs.json``
(mode 0600) and can be rotated at any time, which invalidates the old URL.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
import socket
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode

logger = logging.getLogger("omnivoice.claude_connector")

PREF_KEY = "claude_connector"
CLIENT_ID = "claude-ai"
_DEFAULT_PORT = 3960
_PORT_TRIES = 20
_HOST = "127.0.0.1"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")

# Inbound headers the gate never passes on: credentials (the connector must
# not borrow a cookie or key that happens to travel with a request), browser
# and proxy provenance, and the MCP bridge's own internal markers.
_DROPPED_HEADERS = frozenset({
    b"authorization", b"cookie", b"x-omnivoice-pin", b"x-voicestudio-csrf",
    b"origin", b"referer", b"forwarded", b"x-forwarded-for", b"x-forwarded-host",
    b"x-forwarded-proto", b"x-forwarded-port", b"x-real-ip", b"host",
    b"x-omnivoice-client-id", b"x-omnivoice-delegated", b"x-omnivoice-delegated-consumer",
})
_DROPPED_QUERY = frozenset({"api_key", "pin", "token"})


def _settings() -> dict:
    from core import prefs

    value = prefs.get(PREF_KEY, {})
    return value if isinstance(value, dict) else {}


def _save(changes: dict) -> None:
    from core import prefs

    prefs.update_mapping(PREF_KEY, changes)


def current_token() -> Optional[str]:
    token = _settings().get("token")
    return token if isinstance(token, str) and _TOKEN_RE.fullmatch(token) else None


def ensure_token() -> str:
    token = current_token()
    if token is None:
        token = secrets.token_urlsafe(32)
        _save({"token": token})
    return token


def rotate_token() -> str:
    token = secrets.token_urlsafe(32)
    _save({"token": token})
    logger.info("Claude connector token rotated")
    return token


def is_enabled() -> bool:
    return _settings().get("enabled") is True


def connector_port_base() -> int:
    raw = os.environ.get("OMNIVOICE_CONNECTOR_PORT")
    try:
        port = int(raw) if raw else _DEFAULT_PORT
    except ValueError:
        return _DEFAULT_PORT
    return port if 0 < port < 65536 else _DEFAULT_PORT


# ── The gate ────────────────────────────────────────────────────────────────


async def _not_found(scope, receive, send) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    await send({
        "type": "http.response.start",
        "status": 404,
        "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", b"9")],
    })
    await send({"type": "http.response.body", "body": b"Not Found"})


class ConnectorGate:
    """ASGI app: ``/c/<token>/mcp[/...]`` → the MCP app, everything else → 404.

    ``token_getter`` is read per request, so rotating the token takes effect
    without restarting the listener.
    """

    def __init__(self, mcp_app, token_getter: Callable[[], Optional[str]], backend_port: int) -> None:
        self._mcp_app = mcp_app
        self._token_getter = token_getter
        self._backend_port = backend_port

    def _match(self, path: str) -> Optional[str]:
        """The MCP sub-path for an authorised request path, else None."""
        token = self._token_getter()
        if not token or not path.startswith("/c/"):
            return None
        candidate, _, rest = path[3:].partition("/")
        if not hmac.compare_digest(candidate.encode(), token.encode()):
            return None
        rest = "/" + rest
        if rest == "/mcp":
            return "/"
        if rest.startswith("/mcp/"):
            return rest[len("/mcp"):]
        return None

    def _scope(self, scope: dict, sub_path: str) -> dict:
        headers = [(k, v) for k, v in scope.get("headers", []) if k.lower() not in _DROPPED_HEADERS]
        # A loopback Host the MCP transport's DNS-rebinding guard accepts:
        # the secret path already authenticated this caller, and the public
        # tailnet name must not widen the main /mcp endpoint's allowlist.
        headers.append((b"host", f"127.0.0.1:{self._backend_port}".encode()))
        headers.append((b"x-omnivoice-client-id", CLIENT_ID.encode()))
        query = scope.get("query_string", b"").decode("latin-1")
        kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() not in _DROPPED_QUERY]
        scope = dict(scope)
        scope.update({
            "path": sub_path,
            "raw_path": sub_path.encode(),
            "root_path": "",
            "headers": headers,
            "query_string": urlencode(kept).encode("latin-1"),
        })
        return scope

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            # The main server owns the MCP session manager's lifespan.
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            return
        sub_path = self._match(scope.get("path", "")) if scope["type"] == "http" else None
        if sub_path is None:
            await _not_found(scope, receive, send)
            return
        await self._mcp_app(self._scope(scope, sub_path), receive, send)


# ── Listener lifecycle ──────────────────────────────────────────────────────


@dataclass
class _Runtime:
    server: Optional[object] = None
    task: Optional[asyncio.Task] = None
    port: Optional[int] = None
    public_base: str = ""
    error: str = ""
    action_url: str = ""


_runtime = _Runtime()
_lock: Optional[asyncio.Lock] = None


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _free_port(base: int) -> int:
    for port in range(base, min(base + _PORT_TRIES, 65536)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((_HOST, port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"no free connector port in {base}-{base + _PORT_TRIES - 1}")


def _listening() -> bool:
    return _runtime.server is not None and bool(getattr(_runtime.server, "started", False))


async def _serve(server) -> None:
    """Run the listener, turning uvicorn's startup ``sys.exit()`` into an
    exception: a SystemExit raised in a task escapes the event loop and would
    take the whole backend down with it (see network_share._serve_share)."""
    try:
        await server.serve()
    except SystemExit as exc:
        raise RuntimeError(f"connector listener exited during startup (code {exc.code})") from exc


async def _start_listener(app) -> int:
    import uvicorn
    from services.network_share import backend_port

    if _listening():
        return _runtime.port
    mcp_app = getattr(app.state, "mcp_asgi_app", None)
    if mcp_app is None:
        raise RuntimeError("The MCP server is not running (OMNIVOICE_MCP_DISABLE may be set).")
    ensure_token()
    port = _free_port(connector_port_base())
    config = uvicorn.Config(
        ConnectorGate(mcp_app, current_token, backend_port()),
        host=_HOST,
        port=port,
        log_level="warning",
        # Request lines carry the secret path; never write them to a log.
        access_log=False,
        lifespan="off",
        limit_concurrency=32,
        # The public hop is the tunnel; never trust forwarded headers.
        proxy_headers=False,
        # The MCP Streamable HTTP endpoint answers browserless JSON-RPC only.
        ws="none",
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # never hijack signals in-process
    task = asyncio.create_task(_serve(server))
    for _ in range(100):  # ~5 s for the socket to bind
        if getattr(server, "started", False) or task.done():
            break
        await asyncio.sleep(0.05)
    if not getattr(server, "started", False):
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=2)
        except Exception:  # noqa: BLE001 — startup already failed
            pass
        raise RuntimeError("The connector listener failed to start.")
    _runtime.server, _runtime.task, _runtime.port = server, task, port
    logger.info("Claude connector listening on %s:%s", _HOST, port)
    return port


async def _stop_listener() -> None:
    server, task = _runtime.server, _runtime.task
    if server is not None:
        server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            except Exception:  # noqa: BLE001
                logger.warning("Claude connector listener did not stop cleanly")
                if not task.done():
                    task.cancel()
        logger.info("Claude connector listener stopped")
    _runtime.server = _runtime.task = None
    _runtime.port = None


async def _publish(port: int) -> None:
    from services import tailscale

    result = await asyncio.to_thread(tailscale.funnel_enable, port)
    _runtime.public_base = result.get("url", "") if result.get("ok") else ""
    _runtime.error = "" if result.get("ok") else result.get("error", "Tailscale Funnel failed.")
    _runtime.action_url = result.get("action_url", "") if not result.get("ok") else ""


async def enable(app) -> dict:
    """Start the listener, publish it with Funnel and remember the choice."""
    async with _get_lock():
        port = await _start_listener(app)
        _save({"enabled": True})
        await _publish(port)
        return await _state_unlocked()


async def disable(app=None) -> dict:
    """Withdraw the Funnel, stop the listener and remember the choice."""
    from services import tailscale

    async with _get_lock():
        _save({"enabled": False})
        port = _runtime.port
        result = {"ok": True}
        if port is not None:
            result = await asyncio.to_thread(tailscale.funnel_disable, port)
        await _stop_listener()
        _runtime.public_base = _runtime.action_url = ""
        _runtime.error = "" if result.get("ok") else result.get("error", "")
        return await _state_unlocked()


async def rotate(app=None) -> dict:
    async with _get_lock():
        rotate_token()
        return await _state_unlocked()


async def resume_if_enabled(app) -> None:
    """Backend startup: bring the connector back when the user left it on."""
    try:
        if not is_enabled():
            return
    except Exception:  # noqa: BLE001 — settings unreadable: stay off
        return
    try:
        async with _get_lock():
            port = await _start_listener(app)
            await _publish(port)
    except Exception as exc:  # noqa: BLE001 — never block startup
        _runtime.error = str(exc)
        logger.warning("Claude connector not started: %s", exc)


async def shutdown() -> None:
    """Backend shutdown: stop listening but leave the Funnel config and the
    enabled choice alone, so the next start resumes with the same URL."""
    async with _get_lock():
        await _stop_listener()


async def _state_unlocked() -> dict:
    from services import drive_upload, tailscale

    token = current_token()
    listening = _listening()
    if listening and not _runtime.public_base:
        found = await asyncio.to_thread(tailscale.funnel_status, _runtime.port)
        if found.get("active"):
            _runtime.public_base = found["url"]
    ts = await asyncio.to_thread(tailscale.status)
    url = f"{_runtime.public_base}/c/{token}/mcp" if listening and _runtime.public_base and token else ""
    return {
        "enabled": is_enabled(),
        "listening": listening,
        "port": _runtime.port if listening else None,
        "local_url": f"http://{_HOST}:{_runtime.port}/c/{token}/mcp" if listening and token else "",
        "url": url,
        "error": _runtime.error,
        "action_url": _runtime.action_url,
        "tailscale": {"installed": ts.get("installed", False), "running": ts.get("running", False)},
        **drive_upload.status(),
    }


async def state() -> dict:
    async with _get_lock():
        return await _state_unlocked()
