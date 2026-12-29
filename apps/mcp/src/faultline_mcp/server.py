"""Read-only MCP tools over faultline issues stored in a tracker."""

import re
from collections.abc import Mapping
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from faultline_core.config import ApplicationConfig, FaultlineConfig
from faultline_core.trackers.base import Issue, Tracker

_BREADCRUMBS = re.compile(r"Breadcrumbs \(matched by (trace|request|time window)\):\n")
_ANNOTATIONS = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


def create_server(config: FaultlineConfig, trackers: Mapping[str, Tracker]) -> MCPServer[None]:
    """Create the MCP server with tools for incidents in the configured application trackers."""
    server = MCPServer("faultline", instructions="Read incidents filed by faultline.")

    def tracker(application_name: str) -> tuple[ApplicationConfig, Tracker]:
        application = next((item for item in config.applications if item.name == application_name), None)
        if application is None:
            raise ValueError("application: unknown application")
        return application, trackers[application.name]

    @server.tool(
        name="list_incidents",
        title="List incidents",
        description="List faultline incidents for one configured application.",
        annotations=_ANNOTATIONS,
    )
    async def list_incidents(
        application: str,
        cursor: Annotated[int, Field(ge=1)] = 1,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> dict[str, object]:
        app, issues_tracker = tracker(application)
        issues = await issues_tracker.incidents()
        start = (cursor - 1) * limit
        page = issues[start : start + limit]
        return {
            "application": app.name,
            "items": [_summary(app.name, issue) for issue in page],
            "next_cursor": cursor + 1 if start + limit < len(issues) else None,
        }

    @server.tool(
        name="read_incident",
        title="Read incident",
        description="Read incident details and its linked tracker issue by application and issue number.",
        annotations=_ANNOTATIONS,
    )
    async def read_incident(application: str, issue_number: Annotated[int, Field(gt=0)]) -> dict[str, object]:
        app, issues_tracker = tracker(application)
        issue = next((item for item in await issues_tracker.incidents() if item.ref == str(issue_number)), None)
        if issue is None:
            raise ValueError("issue_number: incident not found")
        data = _summary(app.name, issue)
        data["logs_query"] = _body_fields(issue.body).get("LogsQL")
        data["excerpt"] = _excerpt(issue.body) if app.excerpt_mode == "full" else None
        data["breadcrumbs"] = _breadcrumbs(issue.body) if app.excerpt_mode == "full" else None
        return data

    return server


def _summary(application: str, issue: Issue) -> dict[str, object]:
    fields = _body_fields(issue.body)
    count = int(fields["Count"]) if fields.get("Count", "").isdecimal() else None
    return {
        "application": application,
        "fingerprint": issue.fingerprint,
        "count": count,
        "first_seen": fields.get("First seen"),
        "last_seen": fields.get("Last seen"),
        "issue": {
            "number": int(issue.ref),
            "title": issue.title,
            "state": issue.state,
            "url": issue.url,
        },
    }


def _body_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in body.splitlines():
        key, separator, value = line.partition(": ")
        if separator and key in {"Count", "First seen", "Last seen", "LogsQL"}:
            fields[key] = value
    return fields


def _excerpt(body: str) -> str | None:
    _, separator, remainder = body.partition("\nExcerpt:\n")
    if not separator:
        return None
    return remainder


def _breadcrumbs(body: str) -> dict[str, object] | None:
    """The Breadcrumbs section, which filing places directly after the PM header, before any log text."""
    sections = body.split("\n\n", 2)
    match = _BREADCRUMBS.match(sections[1]) if len(sections) > 2 else None
    if not match:
        return None
    entries = []
    for line in sections[1].splitlines()[1:]:
        time, _, rest = line.partition(" ")
        level, _, message = rest.partition(" ")
        entries.append({"time": time, "level": None if level == "-" else level, "message": message})
    return {"matched_by": match.group(1), "entries": entries}
