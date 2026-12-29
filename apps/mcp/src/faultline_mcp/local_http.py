"""Authenticated loopback Streamable HTTP transport for the MCP server."""

import hmac
import os
import secrets
from collections.abc import Mapping
from urllib.parse import urlsplit

import uvicorn
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from faultline_core.config import FaultlineConfig
from faultline_mcp.server import create_server
from faultline_core.trackers.base import Tracker

_HOST = "127.0.0.1"
_PORT = 8000


class _LocalMCPAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: object, token: str) -> None:
        super().__init__(app)
        self._token = token

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and not _local_origin(origin):
            return PlainTextResponse("Forbidden", status_code=403)
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied, f"Bearer {self._token}"):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)


def _local_origin(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1"}
            and parsed.username is None
            and parsed.password is None
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


async def serve(config: FaultlineConfig, trackers: Mapping[str, Tracker]) -> None:
    """Run the authenticated loopback server and remove its discovery token at shutdown."""
    token_path = config.checkpoint_path.with_name("mcp-token")
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    descriptor = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as token_file:
            token_file.write(token)
            token_file.write("\n")
        server = create_server(config, trackers)
        app = server.streamable_http_app(host=_HOST, stateless_http=True)
        app.add_middleware(_LocalMCPAuthMiddleware, token=token)
        await uvicorn.Server(uvicorn.Config(app, host=_HOST, port=_PORT, log_level="info")).serve()
    finally:
        token_path.unlink(missing_ok=True)
