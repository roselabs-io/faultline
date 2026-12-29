"""Intake tracker: tickets filed through an HTTP intake API, on a shared `httpx.AsyncClient`.

The API has two routes and no reads: `POST <url>` files a ticket, or comments on the project's open ticket with the
same `external_key` (the fingerprint), and answers the ticket's `number`; `POST <url>/<number>/comments` comments on a
ticket. Requests carry a bearer token read from the environment. A response other than 2xx raises
`httpx.HTTPStatusError`; there is no retry and no rate-limit handling. `docs/trackers.md` states the contract.

With no read route, `find`, `incidents()` and `comments()` return no issue and `edit_comment` raises: every filing goes
through `create`, and the API's create-or-comment turns a repeat of an open fingerprint into a comment on its ticket.
The API answers no issue URL and no creation time, so `Issue.url` is empty and `Issue.created_at` is the time of the
response.
"""

from datetime import UTC, datetime

import httpx

from faultline_core.config import IntakeConfig
from faultline_core.trackers.base import Comment, Issue, NewIssue


class Intake:
    def __init__(self, client: httpx.AsyncClient, token: str, config: IntakeConfig) -> None:
        self._client = client
        self._config = config
        self._url = config.url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}

    async def find(self, fingerprint: str) -> list[Issue]:
        return []

    async def incidents(self) -> list[Issue]:
        return []

    async def create(self, issue: NewIssue) -> Issue:
        suffix = self._config.body_suffix.strip("\n")
        response = await self._client.post(
            self._url,
            json={
                "project": self._config.project,
                "title": issue.title,
                "body": f"{issue.body}\n\n{suffix}" if suffix else issue.body,
                "external_key": issue.fingerprint,
                "metadata": self._config.metadata,
            },
            headers=self._headers,
        )
        response.raise_for_status()
        number = response.json()["number"]
        return Issue(str(number), "open", issue.title, issue.body, datetime.now(UTC), "", issue.fingerprint)

    async def comment(self, ref: str, text: str) -> None:
        response = await self._client.post(f"{self._url}/{ref}/comments", json={"body": text}, headers=self._headers)
        response.raise_for_status()

    async def comments(self, ref: str) -> list[Comment]:
        return []

    async def edit_comment(self, ref: str, comment_id: str, text: str) -> None:
        raise NotImplementedError("the intake API has no route to edit a comment")
