"""GitLab tracker for one project's issues (REST v4), on a shared `httpx.AsyncClient`.

`api_url` is the instance's API root, `https://gitlab.com/api/v4` or a self-managed `<host>/api/v4`; requests use
absolute URLs, so one client serves several instances. The token, a personal or project access token, is sent in
the `PRIVATE-TOKEN` header. The project is a numeric ID or a path (`group/project`), URL-encoded in requests. A
response other than 2xx raises `httpx.HTTPStatusError`; there is no retry and no rate-limit handling.

An issue carries its fingerprint as the last line of its description, `<!-- faultline fingerprint: <digest> -->`,
and the marker is removed from `Issue.body`. Issues are found with GitLab's description search. `Issue.ref` is the
project-scoped issue number (`iid`); GitLab's `opened` state is reported as `open`. System notes (label and state
changes) are not comments.
"""

import re
from datetime import datetime
from urllib.parse import quote

import httpx

from faultline_core.trackers.base import Comment, Issue, NewIssue

MARKER_PREFIX = "<!-- faultline fingerprint:"
_MARKER_LINE = re.compile(r"\s*" + re.escape(MARKER_PREFIX) + r" (\S+) -->\Z")
_PAGE_SIZE = 100


def marker(digest: str) -> str:
    return f"{MARKER_PREFIX} {digest} -->"


class GitLab:
    def __init__(self, client: httpx.AsyncClient, token: str, api_url: str, project: str, labels: list[str]) -> None:
        self._client = client
        self._labels = labels
        self._project = f"{api_url.rstrip('/')}/projects/{quote(project, safe='')}"
        self._headers = {"PRIVATE-TOKEN": token}

    async def find(self, fingerprint: str) -> list[Issue]:
        return [issue for issue in await self._carrying(marker(fingerprint)) if issue.fingerprint == fingerprint]

    async def incidents(self) -> list[Issue]:
        return await self._carrying(MARKER_PREFIX)

    async def create(self, issue: NewIssue) -> Issue:
        payload = {"title": issue.title, "description": f"{issue.body}\n\n{marker(issue.fingerprint)}"}
        if self._labels:
            payload["labels"] = ",".join(self._labels)
        response = await self._client.post(f"{self._project}/issues", json=payload, headers=self._headers)
        response.raise_for_status()
        return self._issue(response.json(), issue.fingerprint)

    async def comment(self, ref: str, text: str) -> None:
        response = await self._client.post(
            f"{self._project}/issues/{ref}/notes", json={"body": text}, headers=self._headers
        )
        response.raise_for_status()

    async def comments(self, ref: str) -> list[Comment]:
        params = {"per_page": _PAGE_SIZE, "order_by": "created_at", "sort": "asc"}
        notes = await self._pages(f"{self._project}/issues/{ref}/notes", params)
        return [
            Comment(str(note["id"]), note["body"], _time(note["created_at"])) for note in notes if not note["system"]
        ]

    async def edit_comment(self, ref: str, comment_id: str, text: str) -> None:
        response = await self._client.put(
            f"{self._project}/issues/{ref}/notes/{comment_id}", json={"body": text}, headers=self._headers
        )
        response.raise_for_status()

    async def _carrying(self, text: str) -> list[Issue]:
        params = {"search": text, "in": "description", "state": "all", "per_page": _PAGE_SIZE}
        issues = []
        for item in await self._pages(f"{self._project}/issues", params):
            match = _MARKER_LINE.search((item["description"] or "").rstrip())
            if match:
                issues.append(self._issue(item, match.group(1)))
        return sorted(issues, key=lambda issue: int(issue.ref), reverse=True)

    def _issue(self, item: dict, fingerprint: str) -> Issue:
        body = _MARKER_LINE.sub("", (item["description"] or "").rstrip())
        state = "open" if item["state"] == "opened" else item["state"]
        created = _time(item["created_at"])
        return Issue(str(item["iid"]), state, item["title"], body, created, item["web_url"], fingerprint)

    async def _pages(self, url: str, params: dict[str, str | int]) -> list[dict]:
        items: list[dict] = []
        response = await self._client.get(url, params=params, headers=self._headers)
        while True:
            response.raise_for_status()
            items.extend(response.json())
            next_url = response.links.get("next", {}).get("url")
            if not next_url:
                return items
            response = await self._client.get(next_url, headers=self._headers)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)
