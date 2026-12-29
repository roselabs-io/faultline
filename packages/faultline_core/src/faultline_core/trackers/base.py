"""The interface an issue tracker implements."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class Issue:
    """An issue as a tracker holds it. `ref` is the tracker's own identifier; `body` has no fingerprint marker."""

    ref: str
    state: str
    title: str
    body: str
    created_at: datetime
    url: str
    fingerprint: str


@dataclass(frozen=True)
class Comment:
    id: str
    body: str
    created_at: datetime


@dataclass(frozen=True)
class NewIssue:
    title: str
    body: str
    fingerprint: str


class Tracker(Protocol):
    async def find(self, fingerprint: str) -> list[Issue]:
        """Issues, open and closed, that carry `fingerprint`, newest first."""
        ...

    async def incidents(self) -> list[Issue]:
        """Issues, open and closed, that carry any fingerprint, newest first."""
        ...

    async def create(self, issue: NewIssue) -> Issue:
        """Create an issue that carries `issue.fingerprint`, stored where the tracker allows."""
        ...

    async def comment(self, ref: str, text: str) -> None: ...

    async def comments(self, ref: str) -> list[Comment]: ...

    async def edit_comment(self, ref: str, comment_id: str, text: str) -> None: ...
