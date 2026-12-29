import anyio
import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from faultline_core.config import ApplicationConfig, FaultlineConfig, PMHeaderConfig
from faultline_mcp.local_http import _LocalMCPAuthMiddleware
from faultline_mcp.server import create_server
from faultline_core.trackers.github import GitHub


def _config(mode: str) -> FaultlineConfig:
    return FaultlineConfig(
        applications=[
            ApplicationConfig(
                name="api",
                source={
                    "type": "victorialogs",
                    "url": "http://logs.example.invalid",
                    "log_field": "SERVICE",
                    "log_value": "api",
                },
                tracker={"type": "github", "repository": "owner/api"},
                excerpt_mode=mode,
            )
        ],
        pm_header=PMHeaderConfig(prefix="test", stage="Ready", work_type="Bug"),
        checkpoint_path="/tmp/faultline-checkpoint",
    )


def _issue(body: str) -> dict[str, object]:
    return {
        "number": 19,
        "state": "open",
        "title": "api: ValueError",
        "body": body,
        "created_at": "2026-10-25T12:00:00Z",
        "html_url": "https://github.com/owner/api/issues/19",
    }


async def _call(server: MCPServer[None], name: str, arguments: dict[str, object]):
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with ClientSession(*client_streams) as session:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(
                    server._lowlevel_server.run,
                    *server_streams,
                    server._lowlevel_server.create_initialization_options(),
                )
                await session.initialize()
                tools = await session.list_tools()
                result = await session.call_tool(name, arguments)
                task_group.cancel_scope.cancel()
    return tools, result


_CRUMBS = {
    "matched_by": "trace",
    "entries": [
        {"time": "2026-10-25T10:59:00Z", "level": "info", "message": "cart read"},
        {"time": "2026-10-25T10:59:30Z", "level": None, "message": "Count: 9 slow"},
    ],
}


@pytest.mark.parametrize(
    ("mode", "excerpt", "crumbs"), [("full", "RuntimeError: failed", _CRUMBS), ("none", None, None)]
)
def test_read_incident_exposes_excerpt_and_breadcrumbs_only_for_full_mode(
    mode: str, excerpt: str | None, crumbs: dict | None
) -> None:
    anyio.run(_read_incident, mode, excerpt, crumbs)


async def _read_incident(mode: str, excerpt: str | None, crumbs: dict | None) -> None:
    body = "\n".join(
        (
            "<!-- test-pm\nstage: Ready\n-->",
            "",
            "Breadcrumbs (matched by trace):",
            "2026-10-25T10:59:00Z info cart read",
            "2026-10-25T10:59:30Z - Count: 9 slow",
            "",
            "Fingerprint: abc123",
            "Count: 3",
            "First seen: 2026-10-25T11:00:00Z",
            "Last seen: 2026-10-25T12:00:00Z",
            "LogsQL: SERVICE:=api level:error",
            "",
            "Excerpt:",
            "RuntimeError: failed",
            "<!-- faultline fingerprint: abc123 -->",
        )
    )

    def github_api(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search/issues"
        return httpx.Response(
            200,
            json={"total_count": 1, "incomplete_results": False, "items": [_issue(body)]},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(github_api), base_url="https://api.github.com"
    ) as client:
        server = create_server(_config(mode), {"api": GitHub(client, "token", "owner/api")})
        tools, result = await _call(
            server, "read_incident", {"application": "api", "issue_number": 19}
        )

    assert [tool.name for tool in tools.tools] == ["list_incidents", "read_incident"]
    assert result.is_error is False
    assert result.structured_content == {
        "application": "api",
        "fingerprint": "abc123",
        "count": 3,
        "first_seen": "2026-10-25T11:00:00Z",
        "last_seen": "2026-10-25T12:00:00Z",
        "logs_query": "SERVICE:=api level:error",
        "issue": {
            "number": 19,
            "title": "api: ValueError",
            "state": "open",
            "url": "https://github.com/owner/api/issues/19",
        },
        "excerpt": excerpt,
        "breadcrumbs": crumbs,
    }


def test_mcp_tools_are_annotated_read_only() -> None:
    anyio.run(_read_only_tools)


async def _read_only_tools() -> None:
    def github_api(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"total_count": 0, "incomplete_results": False, "items": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(github_api), base_url="https://api.github.com"
    ) as client:
        server = create_server(_config("none"), {"api": GitHub(client, "token", "owner/api")})
        tools, _ = await _call(server, "list_incidents", {"application": "api"})

    assert all(tool.annotations.read_only_hint for tool in tools.tools)
    assert all(tool.annotations.destructive_hint is False for tool in tools.tools)
    assert all(tool.annotations.idempotent_hint for tool in tools.tools)
    assert all(tool.annotations.open_world_hint for tool in tools.tools)


def test_list_incidents_filters_and_paginates() -> None:
    anyio.run(_list_incidents)


async def _list_incidents() -> None:
    def github_api(request: httpx.Request) -> httpx.Response:
        bodies = [
            f"Fingerprint: {fingerprint}\nCount: 1\n<!-- faultline fingerprint: {fingerprint} -->"
            for fingerprint in ("newer", "older")
        ]
        items = [_issue(body) | {"number": number} for body, number in zip(bodies, (19, 18), strict=True)]
        return httpx.Response(200, json={"total_count": 2, "incomplete_results": False, "items": items})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(github_api), base_url="https://api.github.com"
    ) as client:
        server = create_server(_config("none"), {"api": GitHub(client, "token", "owner/api")})
        _, result = await _call(server, "list_incidents", {"application": "api", "limit": 1})

    assert result.structured_content["items"][0]["issue"]["number"] == 19
    assert result.structured_content["next_cursor"] == 2


def test_local_http_rejects_missing_tokens_and_nonlocal_origins() -> None:
    anyio.run(_local_http_auth)


async def _local_http_auth() -> None:
    async def endpoint(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/mcp", endpoint)])
    app.add_middleware(_LocalMCPAuthMiddleware, token="local-token")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        missing = await client.get("/mcp")
        foreign_origin = await client.get(
            "/mcp", headers={"Authorization": "Bearer local-token", "Origin": "https://example.com"}
        )
        local_origin = await client.get(
            "/mcp", headers={"Authorization": "Bearer local-token", "Origin": "http://localhost:5173"}
        )

    assert missing.status_code == 401
    assert foreign_origin.status_code == 403
    assert local_origin.status_code == 200
