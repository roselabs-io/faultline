"""Journald adapter: error entries of one systemd unit from the local journal, read with `journalctl`.

`Journald` runs `journalctl -o json --all --no-pager --utc -u <unit> --priority <level> --since <since>` once per
application, with `--after-cursor <cursor>` in place of `--since` when the application has a `journal_cursor`, and
reads its standard output line by line. `--all` keeps fields of 4096 bytes or more, which `journalctl -o json`
otherwise writes as `null`. `--priority` selects the level and every more severe one.
`journalctl` runs on the host faultline runs on, as the user faultline runs as, so that user must be allowed to
read the journal. A nonzero exit raises `OSError` with the standard error text, as a missing `journalctl` does;
there is no retry.

Mapping to `Entry`: `__REALTIME_TIMESTAMP` is the timestamp, `MESSAGE` the body, `PRIORITY` the severity (below),
`_HOSTNAME` the `host.name` resource attribute and the source's `unit` the `service.name`; the other fields with a
string value are attributes. The observed timestamp is the time the line was read. There are no trace or span IDs.

| PRIORITY | Severity text | Severity number |
|---|---|---|
| 0 | emerg | 24 |
| 1 | alert | 23 |
| 2 | crit | 22 |
| 3 | err | 17 |
| 4 | warning | 13 |
| 5 | notice | 10 |
| 6 | info | 9 |
| 7 | debug | 5 |

Limits:
- The read position is the `__CURSOR` of the last line read, kept in the application's `journal_cursor` checkpoint
  field and passed as `--after-cursor`. Without one (a first run, or a checkpoint written before the field existed)
  the timestamp the caller keeps is passed as `--since`. A cursor the journal no longer holds is not detected here:
  `journalctl` decides what it returns.
- Entries are read as `journalctl` orders them, by journal time.
- An output line over `_LINE_LIMIT` bytes (64 MiB) fails the read with `ValueError`.
- A `MESSAGE` that is not text is decoded as UTF-8 with replacement characters; a field with a list value is not
  an attribute.
- `context` runs `journalctl` for the unit with `--until` one microsecond past the error's timestamp (and `--since`
  the start of the `before` window for the time window), for each match attempt, with no `--priority`, and keeps the
  entries that meet the match. There are no trace IDs, so the attempts are the first configured request ID field the
  error has, matched against the journal field of that exact spelling, then the time window. A request match reads the
  unit's journal up to the error. It drops the error entry itself, the one with the same timestamp, body and
  attributes.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, datetime, timedelta

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, JournaldConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.sources.breadcrumbs import matches, preceding, selects

_SEVERITIES = {
    "0": ("emerg", 24),
    "1": ("alert", 23),
    "2": ("crit", 22),
    "3": ("err", 17),
    "4": ("warning", 13),
    "5": ("notice", 10),
    "6": ("info", 9),
    "7": ("debug", 5),
}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NOT_ATTRIBUTES = {"__CURSOR", "__REALTIME_TIMESTAMP", "MESSAGE", "PRIORITY", "_HOSTNAME"}
_LINE_LIMIT = 64 * 1024 * 1024


class Journald:
    async def errors(
        self, application: ApplicationConfig, since: datetime, state: ApplicationState
    ) -> AsyncGenerator[Entry, None]:
        config = _config(application)
        async with aclosing(_records(_command(config, since, state.journal_cursor))) as records:
            async for record in records:
                if isinstance(cursor := record.get("__CURSOR"), str):
                    state.journal_cursor = cursor
                yield _entry(record, config, datetime.now(UTC))

    async def context(
        self, application: ApplicationConfig, entry: Entry, before: timedelta, limit: int
    ) -> Breadcrumbs | None:
        config = _config(application)
        until = ["--until", _instant(entry.timestamp + timedelta(microseconds=1))]
        for match in matches(application, entry, before, None):
            since = ["--since", _instant(match.start)] if match.start else []
            found = []
            async with aclosing(_records([*_base(config), *since, *until])) as records:
                async for record in records:
                    item = _entry(record, config, datetime.now(UTC))
                    if selects(item, match, entry):
                        found.append(item)
            if crumbs := preceding(found, entry, limit):
                return Breadcrumbs(match.matched_by, crumbs)
        return None

    def query(self, application: ApplicationConfig) -> str:
        """The `journalctl` command for one application's error entries, without the read position the run adds."""
        return " ".join(_command(_config(application), None, None))


def _config(application: ApplicationConfig) -> JournaldConfig:
    assert isinstance(application.source, JournaldConfig)
    return application.source


def _base(config: JournaldConfig) -> list[str]:
    return ["journalctl", "-o", "json", "--all", "--no-pager", "--utc", "-u", config.unit]


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f UTC")


def _command(config: JournaldConfig, since: datetime | None, cursor: str | None) -> list[str]:
    command = [*_base(config), "--priority", config.level]
    if cursor is not None:
        return [*command, "--after-cursor", cursor]
    if since is not None:
        return [*command, "--since", _instant(since)]
    return command


async def _records(command: list[str]) -> AsyncGenerator[dict[str, object], None]:
    """The JSON records `journalctl` prints, one per line."""
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=_LINE_LIMIT
    )
    assert process.stdout is not None and process.stderr is not None
    try:
        async for line in process.stdout:
            text = line.decode("utf-8", errors="replace").strip()
            if text.startswith("{"):
                yield json.loads(text)
        stderr = await process.stderr.read()
        if await process.wait() != 0:
            raise OSError(f"journalctl exited {process.returncode}: {stderr.decode(errors='replace').strip()}")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def _entry(record: dict[str, object], config: JournaldConfig, observed: datetime) -> Entry:
    # A record written through the native journal protocol may have no PRIORITY; journalctl shows it as info.
    text, number = _SEVERITIES[str(record.get("PRIORITY", "6"))]
    host = record.get("_HOSTNAME")
    resource = {"service.name": config.unit} | ({"host.name": host} if isinstance(host, str) else {})
    return Entry(
        timestamp=_EPOCH + timedelta(microseconds=int(str(record["__REALTIME_TIMESTAMP"]))),
        observed_timestamp=observed,
        severity_number=number,
        severity_text=text,
        body=_body(record.get("MESSAGE")),
        attributes={
            name: value for name, value in record.items() if name not in _NOT_ATTRIBUTES and isinstance(value, str)
        },
        resource=resource,
    )


def _body(message: object) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        return bytes(message).decode("utf-8", errors="replace")
    return ""
