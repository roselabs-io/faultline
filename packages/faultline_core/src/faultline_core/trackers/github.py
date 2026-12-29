"""GitHub tracker for one repository's issues, on a shared `httpx.AsyncClient`.

The client's `base_url` is the GitHub API root. Requests send the token as a bearer credential. A response
other than 2xx raises `httpx.HTTPStatusError`; there is no retry and no rate-limit handling.

An issue carries its fingerprint as the last line of its body, `<!-- faultline fingerprint: <digest> -->`, so log
text in an excerpt cannot claim a fingerprint. The marker is removed from `Issue.body`.

Known limit: the search index updates after an issue is created, so a search made seconds after a creation
may not return the new issue.
"""

import re
from datetime import datetime

import httpx

from faultline_core.trackers.base import Comment, Issue, NewIssue

MARKER_PREFIX = "<!-- faultline fingerprint:"
MARKER_LINE = re.compile(r"\s*" + re.escape(MARKER_PREFIX) + r" (\S+) -->\Z")
_PAGE_SIZE = 100


def marker(digest: str) -> str:
    return f"{MARKER_PREFIX} {digest} -->"


class GitHub:
    def __init__(self, client: httpx.AsyncClient, token: str, repo: str) -> None:
        self._client = client
        self._repo = repo
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def find(self, fingerprint: str) -> list[Issue]:
        return [issue for issue in await self._carrying(marker(fingerprint)) if issue.fingerprint == fingerprint]

    async def incidents(self) -> list[Issue]:
        return await self._carrying(MARKER_PREFIX)

    async def create(self, issue: NewIssue) -> Issue:
        body = f"{issue.body}\n\n{marker(issue.fingerprint)}"
        response = await self._client.post(
            f"/repos/{self._repo}/issues", json={"title": issue.title, "body": body}, headers=self._headers
        )
        response.raise_for_status()
        return self._issue(response.json(), issue.fingerprint)

    async def comment(self, ref: str, text: str) -> None:
        response = await self._client.post(
            f"/repos/{self._repo}/issues/{ref}/comments", json={"body": text}, headers=self._headers
        )
        response.raise_for_status()

    async def comments(self, ref: str) -> list[Comment]:
        items = await self._pages(f"/repos/{self._repo}/issues/{ref}/comments", {"per_page": _PAGE_SIZE})
        return [Comment(str(item["id"]), item["body"] or "", _time(item["created_at"])) for item in items]

    async def edit_comment(self, ref: str, comment_id: str, text: str) -> None:
        response = await self._client.patch(
            f"/repos/{self._repo}/issues/comments/{comment_id}", json={"body": text}, headers=self._headers
        )
        response.raise_for_status()

    async def search_issues(self, text: str) -> list[dict]:
        """Items of the repository's issues whose body matches `text`, as the search returns them (all pages)."""
        query = f'"{text}" repo:{self._repo} is:issue in:body'
        return await self._pages("/search/issues", {"q": query, "per_page": _PAGE_SIZE}, key="items")

    async def _carrying(self, text: str) -> list[Issue]:
        issues = []
        for item in await self.search_issues(text):
            match = MARKER_LINE.search((item["body"] or "").rstrip())
            if match:
                issues.append(self._issue(item, match.group(1)))
        return sorted(issues, key=lambda issue: int(issue.ref), reverse=True)

    def _issue(self, item: dict, fingerprint: str) -> Issue:
        body = MARKER_LINE.sub("", (item["body"] or "").rstrip())
        return Issue(
            str(item["number"]),
            item["state"],
            item["title"],
            body,
            _time(item["created_at"]),
            f"https://github.com/{self._repo}/issues/{item['number']}",
            fingerprint,
        )

    async def _pages(self, path: str, params: dict[str, str | int], key: str | None = None) -> list[dict]:
        items: list[dict] = []
        response = await self._client.get(path, params=params, headers=self._headers)
        while True:
            response.raise_for_status()
            payload = response.json()
            items.extend(payload[key] if key else payload)
            next_url = response.links.get("next", {}).get("url")
            if not next_url:
                return items
            response = await self._client.get(next_url, headers=self._headers)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)
