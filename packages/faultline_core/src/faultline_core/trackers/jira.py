"""Jira tracker for one project's issues, on a shared `httpx.AsyncClient`.

The client's `base_url` is the Jira site root. Jira Cloud uses REST v3, where descriptions and comments are Atlassian
Document Format (ADF) and search pages by token; Data Center uses REST v2, where they are strings and search pages by
offset. Requests send basic authentication when an email is configured, else the token as a bearer credential. A
response other than 2xx raises `httpx.HTTPStatusError`; there is no retry and no rate-limit handling.

An issue carries two labels: `faultline`, which `incidents()` searches, and `faultline-<digest>`, which `find`
searches and from which `Issue.fingerprint` is read. Text is written one ADF paragraph per line (an empty line is an
empty paragraph) and read back the same way, so a comment's lines survive a round trip. On Data Center the text is
sent unchanged and Jira renders it as wiki markup.

`Issue.ref` is the issue key (`PROJ-12`). Issues are open until their status category is Done.

Known limit: Jira's search index updates after an issue is created, so a search made seconds after a creation may not
return the new issue.
"""

import base64
from datetime import datetime

import httpx

from faultline_core.config import JiraConfig
from faultline_core.trackers.base import Comment, Issue, NewIssue

LABEL = "faultline"
_LABEL_PREFIX = f"{LABEL}-"
_PAGE_SIZE = 100
_SUMMARY_LIMIT = 255
_FIELDS = "summary,description,status,created,labels"


def fingerprint_label(digest: str) -> str:
    return f"{_LABEL_PREFIX}{digest}"


class Jira:
    def __init__(self, client: httpx.AsyncClient, token: str, config: JiraConfig) -> None:
        self._client = client
        self._config = config
        self._cloud = config.deployment == "cloud"
        self._api = "/rest/api/3" if self._cloud else "/rest/api/2"
        if config.email:
            credential = base64.b64encode(f"{config.email}:{token}".encode()).decode()
            authorization = f"Basic {credential}"
        else:
            authorization = f"Bearer {token}"
        self._headers = {"Authorization": authorization, "Accept": "application/json"}

    async def find(self, fingerprint: str) -> list[Issue]:
        issues = await self._search(f'labels = "{fingerprint_label(fingerprint)}"')
        return [issue for issue in issues if issue.fingerprint == fingerprint]

    async def incidents(self) -> list[Issue]:
        return await self._search(f'labels = "{LABEL}"')

    async def create(self, issue: NewIssue) -> Issue:
        fields = {
            "project": {"key": self._config.project},
            "issuetype": {"name": self._config.issue_type},
            "summary": issue.title[:_SUMMARY_LIMIT],
            "description": self._text(issue.body),
            "labels": [LABEL, fingerprint_label(issue.fingerprint)],
        }
        response = await self._client.post(f"{self._api}/issue", json={"fields": fields}, headers=self._headers)
        response.raise_for_status()
        key = response.json()["key"]
        created = await self._client.get(f"{self._api}/issue/{key}", params={"fields": _FIELDS}, headers=self._headers)
        created.raise_for_status()
        return self._issue(created.json())

    async def comment(self, ref: str, text: str) -> None:
        response = await self._client.post(
            f"{self._api}/issue/{ref}/comment", json={"body": self._text(text)}, headers=self._headers
        )
        response.raise_for_status()

    async def comments(self, ref: str) -> list[Comment]:
        items: list[dict] = []
        while True:
            params = {"startAt": len(items), "maxResults": _PAGE_SIZE}
            response = await self._client.get(f"{self._api}/issue/{ref}/comment", params=params, headers=self._headers)
            response.raise_for_status()
            payload = response.json()
            items.extend(payload["comments"])
            if not payload["comments"] or len(items) >= payload["total"]:
                break
        return [Comment(item["id"], self._read(item["body"]), _time(item["created"])) for item in items]

    async def edit_comment(self, ref: str, comment_id: str, text: str) -> None:
        response = await self._client.put(
            f"{self._api}/issue/{ref}/comment/{comment_id}", json={"body": self._text(text)}, headers=self._headers
        )
        response.raise_for_status()

    async def _search(self, condition: str) -> list[Issue]:
        jql = f'project = "{self._config.project}" AND {condition} ORDER BY created DESC'
        items: list[dict] = []
        if self._cloud:
            params: dict[str, str | int] = {"jql": jql, "fields": _FIELDS, "maxResults": _PAGE_SIZE}
            while True:
                response = await self._client.get(f"{self._api}/search/jql", params=params, headers=self._headers)
                response.raise_for_status()
                payload = response.json()
                items.extend(payload["issues"])
                if payload.get("isLast", True) or not payload.get("nextPageToken"):
                    break
                params = {**params, "nextPageToken": payload["nextPageToken"]}
        else:
            while True:
                params = {"jql": jql, "fields": _FIELDS, "startAt": len(items), "maxResults": _PAGE_SIZE}
                response = await self._client.get(f"{self._api}/search", params=params, headers=self._headers)
                response.raise_for_status()
                payload = response.json()
                items.extend(payload["issues"])
                if not payload["issues"] or len(items) >= payload["total"]:
                    break
        issues = [self._issue(item) for item in items if _fingerprint_of(item["fields"]["labels"])]
        return sorted(issues, key=lambda issue: (issue.created_at, _sequence(issue.ref)), reverse=True)

    def _issue(self, item: dict) -> Issue:
        fields = item["fields"]
        done = fields["status"]["statusCategory"]["key"] == "done"
        return Issue(
            item["key"],
            "closed" if done else "open",
            fields["summary"],
            self._read(fields["description"]),
            _time(fields["created"]),
            f"{self._config.url}/browse/{item['key']}",
            _fingerprint_of(fields["labels"]) or "",
        )

    def _text(self, text: str) -> str | dict:
        if not self._cloud:
            return text
        return {"version": 1, "type": "doc", "content": [_paragraph(line) for line in text.split("\n")]}

    def _read(self, value: str | dict | None) -> str:
        if not self._cloud:
            return value or ""
        if not value:
            return ""
        return "\n".join(_lines(node) for node in value["content"])


def _paragraph(line: str) -> dict:
    return {"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []}


def _lines(node: dict) -> str:
    """The text of an ADF block node; a hard break is a newline."""
    if node["type"] == "text":
        return node["text"]
    if node["type"] == "hardBreak":
        return "\n"
    return "".join(_lines(child) for child in node.get("content", []))


def _fingerprint_of(labels: list[str]) -> str | None:
    return next((label[len(_LABEL_PREFIX) :] for label in labels if label.startswith(_LABEL_PREFIX)), None)


def _sequence(key: str) -> int:
    return int(key.rsplit("-", 1)[1])


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)
