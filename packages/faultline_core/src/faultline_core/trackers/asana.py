"""Asana tracker: the tasks of one project, filed into one section of it when one is set, on a shared
`httpx.AsyncClient`.

The client's `base_url` is the Asana API root. Requests send a personal access token as a bearer credential. A
response other than 2xx raises `httpx.HTTPStatusError`; there is no retry and no rate-limit handling.

A task is an issue: its `name` is the title, its `notes` the body, and `completed` makes it closed. A task carries
its fingerprint as the last line of its notes, `<!-- faultline fingerprint: <digest> -->`, so log text in an excerpt
cannot claim a fingerprint. The marker is removed from `Issue.body`. Comments are the task's `comment_added`
stories; `Issue.ref` and a comment's id are Asana gids.

`find` and `incidents` list every task of the project and filter on the marker, because Asana's task search needs a
paid workspace. The project is listed rather than the section, so a task moved to another section stays the issue of
its fingerprint. The cost of a call grows with the size of the project. Asana returns the notes as
plain text, so the marker is visible in the task's description.
"""

from datetime import datetime

import httpx

from faultline_core.trackers.base import Comment, Issue, NewIssue
from faultline_core.trackers.github import MARKER_LINE, MARKER_PREFIX, marker

_PAGE_SIZE = 100
_TASK_FIELDS = "name,notes,completed,created_at,permalink_url"
_STORY_FIELDS = "resource_subtype,text,created_at"


class Asana:
    def __init__(self, client: httpx.AsyncClient, token: str, project: str, section: str | None = None) -> None:
        self._client = client
        self._project = project
        self._section = section
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    async def find(self, fingerprint: str) -> list[Issue]:
        return [issue for issue in await self.incidents() if issue.fingerprint == fingerprint]

    async def incidents(self) -> list[Issue]:
        issues = []
        for item in await self._pages(f"/projects/{self._project}/tasks", {"opt_fields": _TASK_FIELDS}):
            notes = (item["notes"] or "").rstrip()
            if MARKER_PREFIX in notes and (match := MARKER_LINE.search(notes)):
                issues.append(self._issue(item, match.group(1)))
        return sorted(issues, key=lambda issue: (issue.created_at, int(issue.ref)), reverse=True)

    async def create(self, issue: NewIssue) -> Issue:
        data: dict[str, object] = {"name": issue.title, "notes": f"{issue.body}\n\n{marker(issue.fingerprint)}"}
        if self._section:
            data["memberships"] = [{"project": self._project, "section": self._section}]
        else:
            data["projects"] = [self._project]
        response = await self._client.post(
            "/tasks", params={"opt_fields": _TASK_FIELDS}, json={"data": data}, headers=self._headers
        )
        response.raise_for_status()
        return self._issue(response.json()["data"], issue.fingerprint)

    async def comment(self, ref: str, text: str) -> None:
        response = await self._client.post(
            f"/tasks/{ref}/stories", json={"data": {"text": text}}, headers=self._headers
        )
        response.raise_for_status()

    async def comments(self, ref: str) -> list[Comment]:
        stories = await self._pages(f"/tasks/{ref}/stories", {"opt_fields": _STORY_FIELDS})
        return [
            Comment(item["gid"], item["text"] or "", _time(item["created_at"]))
            for item in stories
            if item["resource_subtype"] == "comment_added"
        ]

    async def edit_comment(self, ref: str, comment_id: str, text: str) -> None:
        response = await self._client.put(
            f"/stories/{comment_id}", json={"data": {"text": text}}, headers=self._headers
        )
        response.raise_for_status()

    def _issue(self, item: dict, fingerprint: str) -> Issue:
        return Issue(
            item["gid"],
            "closed" if item["completed"] else "open",
            item["name"],
            MARKER_LINE.sub("", (item["notes"] or "").rstrip()),
            _time(item["created_at"]),
            item["permalink_url"],
            fingerprint,
        )

    async def _pages(self, path: str, params: dict[str, str]) -> list[dict]:
        items: list[dict] = []
        query: dict[str, str | int] = {**params, "limit": _PAGE_SIZE}
        while True:
            response = await self._client.get(path, params=query, headers=self._headers)
            response.raise_for_status()
            payload = response.json()
            items.extend(payload["data"])
            if not payload.get("next_page"):
                return items
            query["offset"] = payload["next_page"]["offset"]


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)
