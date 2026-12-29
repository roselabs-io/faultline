"""VictoriaLogs adapter: error entries of one application from the LogsQL query API.

`VictoriaLogs` sends one request to `<url>/select/logsql/query` per application on a shared `httpx.AsyncClient`
whose `base_url` is the source's URL. The query selects the entries whose `log_field` equals `log_value` and whose
`level` field is one of `LEVELS`, from the `since` instant on. The response is newline-delimited JSON and is read
line by line. A response other than 2xx raises `httpx.HTTPStatusError`; there is no retry. The log store is not
authenticated.

Mapping to `Entry`: `_time` is the timestamp, `_msg` the body, `level` the severity text (severity number: `trace` 1,
`debug` 5, `info` 9, `warn` and `warning` 13, `error` 17, any other level 21), `trace_id` and `span_id` the trace and
span IDs, `host` or `hostname` the `host.name` resource attribute and the source's `log_value` the
`service.name`; the other fields are attributes. The observed timestamp is the time the line was read.

`context` sends one request per match attempt to the same endpoint, with the application's selector and one of
`trace_id:="<id>"`, `"<field>":="<value>"` for the first configured request ID field the error entry has, or
nothing more (the time window), the `end` argument one microsecond past the error's timestamp, and `start` set to
the window's beginning for the time window only. It asks for the latest `limit + 1` entries of any level
(`| sort by (_time desc) | limit n`) and drops the error entry itself, the one with the same timestamp, body and
attributes. A trace or request match has no lower time bound, so it searches the log store's whole retention.

Limits:
- Entries are filtered on the `level` field as the log store holds it; an entry without that field is not selected.
- Only the lower-case and upper-case spellings of each level are matched.
- Entries come in no particular order.
- An entry that reaches the log store after a run read past its timestamp is not read by a later run.
- Timestamps are truncated to microseconds.
"""

import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, VictoriaLogsConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.sources.breadcrumbs import matches, preceding

LEVELS = ("error", "critical", "fatal", "panic", "alert", "emergency")
_SEVERITIES = {"trace": 1, "debug": 5, "info": 9, "warn": 13, "warning": 13, "error": 17}
_FATAL_SEVERITY = 21
_NOT_ATTRIBUTES = {"_time", "_msg", "trace_id", "span_id"}


class VictoriaLogs:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def errors(
        self, application: ApplicationConfig, since: datetime, state: ApplicationState
    ) -> AsyncGenerator[Entry, None]:
        config = _config(application)
        data = {"query": self.query(application), "start": _instant(since)}
        async for entry in self._read(data, config):
            yield entry

    async def context(
        self, application: ApplicationConfig, entry: Entry, before: timedelta, limit: int
    ) -> Breadcrumbs | None:
        config = _config(application)
        selector = f"{_quote(config.log_field)}:={_quote(config.log_value)}"
        for match in matches(application, entry, before, "trace_id"):
            condition = f"{_quote(match.field)}:={_quote(match.value)}" if match.field else ""
            data = {
                "query": f"{selector} {condition} | sort by (_time desc) | limit {limit + 1}",
                "end": _instant(entry.timestamp + timedelta(microseconds=1)),
            }
            if match.start:
                data["start"] = _instant(match.start)
            found = preceding([item async for item in self._read(data, config)], entry, limit)
            if found:
                return Breadcrumbs(match.matched_by, found)
        return None

    async def _read(self, data: dict[str, str], config: VictoriaLogsConfig) -> AsyncGenerator[Entry, None]:
        async with self._client.stream("POST", "/select/logsql/query", data=data) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.strip():
                    yield _entry(json.loads(line), config, datetime.now(UTC))

    def query(self, application: ApplicationConfig) -> str:
        """The LogsQL query for one application's error entries."""
        config = _config(application)
        levels = ", ".join(_quote(level) for name in LEVELS for level in (name, name.upper()))
        return f"{_quote(config.log_field)}:={_quote(config.log_value)} level:in({levels})"


def _config(application: ApplicationConfig) -> VictoriaLogsConfig:
    assert isinstance(application.source, VictoriaLogsConfig)
    return application.source


def _quote(value: str) -> str:
    return json.dumps(value)


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _entry(record: dict[str, str], config: VictoriaLogsConfig, observed: datetime) -> Entry:
    level = record.get("level", "")
    host = record.get("host") or record.get("hostname")
    resource = {"service.name": config.log_value} | ({"host.name": host} if host else {})
    return Entry(
        timestamp=datetime.fromisoformat(record["_time"]),
        observed_timestamp=observed,
        severity_number=_SEVERITIES.get(level.lower(), _FATAL_SEVERITY),
        severity_text=level,
        body=record.get("_msg", ""),
        attributes={name: value for name, value in record.items() if name not in _NOT_ATTRIBUTES},
        resource=resource,
        trace_id=record.get("trace_id"),
        span_id=record.get("span_id"),
    )
