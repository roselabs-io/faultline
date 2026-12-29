"""The interface a log source implements."""

from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from typing import Protocol

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig
from faultline_core.entry import Breadcrumbs, Entry


class Source(Protocol):
    def errors(
        self, application: ApplicationConfig, since: datetime, state: ApplicationState
    ) -> AsyncGenerator[Entry, None]:
        """Entries of the application at or above the source's lowest level (error unless the source sets another),
        from `since` (inclusive), streamed as they arrive.

        The caller moves the application's read position past `Entry.timestamp` of each entry it takes, so the
        entries need not arrive in order and an entry whose timestamp precedes `since` is not selected. `state` is
        the application's checkpoint entry; a source that keeps a position of its own sets it there, and the caller
        saves it with the checkpoint. The JSON lines source (`file_position`) and the journald source (`journal_cursor`)
        do, and read from that position instead of `since`.
        """
        ...

    def query(self, application: ApplicationConfig) -> str:
        """The source's own query for the application's error entries, printed in the issue body."""
        ...

    async def context(
        self, application: ApplicationConfig, entry: Entry, before: timedelta, limit: int
    ) -> Breadcrumbs | None:
        """Up to `limit` entries preceding `entry`, oldest first, or None when there are none.

        The first of these that yields entries is returned: entries of the application with the same `trace_id`;
        entries of the application with the same value of the first of `application.breadcrumbs.request_id_fields`
        that `entry.attributes` holds; entries of the application in the `before` that precedes `entry.timestamp`.
        Entries are at or before `entry.timestamp`, `entry` itself is not among them, and they are the latest
        `limit` that match. A failure to read raises.
        """
        ...
