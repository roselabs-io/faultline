"""JSON lines adapter: error entries of one application from newline-delimited JSON on a file or stdin.

`JsonLines` reads `source.path`, or standard input when `path` is absent, one JSON object per line.

A file is read from the application's `file_position` checkpoint: an inode and the byte offset past the last line
read. The position moves past each line read, before the line's entry is yielded, and is saved with the checkpoint.
- Without a position (a first run), the file is read from its start and entries whose timestamp precedes `since` are
  dropped. With one, every line past the offset is read, whatever its timestamp.
- When the file at `path` has another inode (rotated by a rename), the file of the stored inode in the same
  directory is read from the offset to its end, then the file at `path` from its start.
- When the file at `path` has the stored inode and is shorter than the offset (truncated in place), it is read
  from its start.

Standard input is read once per process from its start, with entries before `since` dropped, so only one application
can read it; it keeps no position.

Mapping to `Entry`: the `timestamp_field` value is the timestamp, `message_field` the body, `level_field` the
severity text, `trace_id` and `span_id` the trace and span IDs, `host` or `hostname` the `host.name` resource
attribute and the application's name the `service.name`; the other fields are attributes, with non-string values
written as JSON. The observed timestamp is the time the line was read.

The severity number comes from the level text, compared case-insensitively: trace 1, debug 5, info 9, warn or
warning 13, error 17, and fatal, critical, panic, alert or emergency 21. An entry is yielded when its number is at
least that of `source.min_level`.

Limits:
- A timestamp is an ISO 8601 string or a number of seconds since the epoch; a string without a zone is read as UTC.
- A line that is not a JSON object, has no usable timestamp, or has a level text not listed above is skipped.
- A file's last line is read only once it ends with a newline; the unterminated last line of standard input is read.
- A rotated file that was compressed, moved to another directory or removed before the next run is not read past
  the offset, and neither is the unterminated last line of a rotated file.
- A new file at `path` that has the stored inode (a deleted file's inode reused) and is at least as long as the
  offset is read from the offset, and its lines before it are not read.
- A file copied and then truncated in place (logrotate's `copytruncate`) keeps its inode, so the copy is not read:
  the lines written past the offset before the copy are lost. When the truncated file has grown back to at least the
  offset by the next run, it is read from the offset, and its lines before it are lost too.
- Entries come in file order.
- `context` reads `path` from its start once for each match attempt (a `trace_id` equal to the error's, the first
  configured request ID field the error has, the `before` window), parses each line as above with no level
  minimum, and drops the error entry itself, the one with the same timestamp, body and attributes. Lines of a rotated
  file are not read, and standard input has no breadcrumbs. A line with a level text not listed above is not an entry
  and so not a breadcrumb.
"""

import json
import os
import sys
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from faultline_core.checkpoint import ApplicationState, FilePosition
from faultline_core.config import ApplicationConfig, JsonLinesConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.sources.breadcrumbs import matches, preceding, selects

SEVERITIES = {
    "trace": 1,
    "debug": 5,
    "info": 9,
    "warn": 13,
    "warning": 13,
    "error": 17,
    "fatal": 21,
    "critical": 21,
    "panic": 21,
    "alert": 21,
    "emergency": 21,
}
_FIELDS_NOT_ATTRIBUTES = {"trace_id", "span_id"}


class JsonLines:
    async def errors(
        self, application: ApplicationConfig, since: datetime, state: ApplicationState
    ) -> AsyncGenerator[Entry, None]:
        config = _config(application)
        minimum = SEVERITIES[config.min_level]
        if config.path is None:
            for line in sys.stdin.buffer:
                if (entry := _entry(line, application, config, since, minimum)) is not None:
                    yield entry
            return
        after = since if state.file_position is None else None
        for line, position in _file_lines(Path(config.path), state.file_position):
            state.file_position = position
            if (entry := _entry(line, application, config, after, minimum)) is not None:
                yield entry

    async def context(
        self, application: ApplicationConfig, entry: Entry, before: timedelta, limit: int
    ) -> Breadcrumbs | None:
        config = _config(application)
        if config.path is None:
            return None
        path = Path(config.path)
        for match in matches(application, entry, before, "trace_id"):
            with open(path, "rb") as handle:
                items = (_entry(line, application, config, None, 0) for line, _ in _read(handle, FilePosition(0, 0)))
                found = [item for item in items if item is not None and selects(item, match, entry)]
            if crumbs := preceding(found, entry, limit):
                return Breadcrumbs(match.matched_by, crumbs)
        return None

    def query(self, application: ApplicationConfig) -> str:
        """The input and level filter, in place of a query."""
        config = _config(application)
        return f"{config.path or 'stdin'} {config.level_field}>={config.min_level}"


def _config(application: ApplicationConfig) -> JsonLinesConfig:
    assert isinstance(application.source, JsonLinesConfig)
    return application.source


def _file_lines(path: Path, position: FilePosition | None) -> Iterator[tuple[bytes, FilePosition]]:
    """Each complete line past `position`, with the position past it; a rotated file's rest comes first."""
    with open(path, "rb") as current:
        status = os.fstat(current.fileno())
        if position is not None and position.inode != status.st_ino:
            rotated = _rotated(path, position.inode)
            if rotated is not None:
                with open(rotated, "rb") as handle:
                    yield from _read(handle, position)
            position = None
        elif position is not None and status.st_size < position.offset:
            position = None
        yield from _read(current, position or FilePosition(status.st_ino, 0))


def _rotated(path: Path, inode: int) -> Path | None:
    """The file in `path`'s directory whose inode is `inode`."""
    with os.scandir(path.parent) as found:
        return next((Path(item.path) for item in found if item.inode() == inode and item.is_file()), None)


def _read(handle: BinaryIO, start: FilePosition) -> Iterator[tuple[bytes, FilePosition]]:
    handle.seek(start.offset)
    offset = start.offset
    for raw in handle:
        if not raw.endswith(b"\n"):
            return
        offset += len(raw)
        yield raw, FilePosition(start.inode, offset)


def _entry(
    line: bytes, application: ApplicationConfig, config: JsonLinesConfig, since: datetime | None, minimum: int
) -> Entry | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    timestamp = _timestamp(record.get(config.timestamp_field))
    level = record.get(config.level_field)
    severity = SEVERITIES.get(level.lower()) if isinstance(level, str) else None
    if timestamp is None or (since is not None and timestamp < since) or severity is None or severity < minimum:
        return None
    message = record.get(config.message_field)
    host = record.get("host") or record.get("hostname")
    named = {config.timestamp_field, config.level_field, config.message_field} | _FIELDS_NOT_ATTRIBUTES
    return Entry(
        timestamp=timestamp,
        observed_timestamp=datetime.now(UTC),
        severity_number=severity,
        severity_text=level,
        body=message if isinstance(message, str) else "" if message is None else json.dumps(message),
        attributes={name: _text(value) for name, value in record.items() if name not in named},
        resource={"service.name": application.name} | ({"host.name": _text(host)} if host else {}),
        trace_id=_optional_text(record.get("trace_id")),
        span_id=_optional_text(record.get("span_id")),
    )


def _timestamp(value: object) -> datetime | None:
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)
