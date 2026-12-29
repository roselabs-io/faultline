"""Grafana Loki adapter: error entries of one application from the LogQL `query_range` API.

`Loki` sends GET requests to `<url>/loki/api/v1/query_range` on a shared `httpx.AsyncClient` whose `base_url` is the
source's URL, with `direction=forward`, `limit` of `PAGE_LIMIT`, `start` the `since` instant and `end` the instant
the read began, both in nanoseconds. The query selects the streams whose labels equal `labels` and keeps the entries
whose severity names a level at or above `min_level`. The severity is the label `level_label` (a stream label,
structured metadata or a label Loki detects), or, when `level_field` is set, that field of the line parsed as JSON,
extracted as the label `faultline_level`. A response other than 2xx raises `httpx.HTTPStatusError`; there is no
retry. `auth` adds HTTP basic or bearer authentication to each request, with the secret read from the environment
variable the configuration names.

Pagination: a page of `PAGE_LIMIT` entries is followed by a request from the latest timestamp of that page; the
entries of that timestamp already yielded are skipped.

Mapping to `Entry`: the entry's timestamp is the timestamp, the line the body, the level the severity text, mapped to
the OpenTelemetry severity number by `SEVERITY_NUMBERS`; the `trace_id` and `span_id` labels the trace and span IDs,
`service_name` the `service.name` resource attribute and `host` or `hostname` the `host.name`; the other labels are
attributes. The observed timestamp is the time the page was read.

`context` sends one `query_range` request per match attempt with `direction=backward` and `limit` of the breadcrumb
limit plus one, `end` one microsecond past the error's timestamp and `start` the beginning of the `before` window,
for each attempt. The query is the application's selector, the JSON parser when `level_field` is set, and one of
`| trace_id="<id>"`, `| <field>="<value>"` for the first configured request ID field the error entry has, or nothing
more (the time window). It drops the error entry itself, the one with the same timestamp, body and labels.

Limits:
- A trace or request match reads only the `before` window, because `query_range` needs a start; entries of the same
  trace or request from before it are not filed. The trace and request ID fields must be labels or structured
  metadata, not fields of the line.
- An entry without a level label, or whose level is not in `SEVERITY_NUMBERS`, is a breadcrumb with severity number 0.
- Severity names are matched case-insensitively against `SEVERITY_NUMBERS` only. Numeric levels (pino's `50`),
  abbreviations not listed (`eror`, `E`) and entries without the level label or JSON field are not read.
- A JSON field that holds a nested object or array is not a level; Loki's `json` parser does not extract it.
- When more than `PAGE_LIMIT` entries share one nanosecond, the entries of that nanosecond beyond the first page are
  not read.
- An entry that reaches Loki after a run read past its timestamp is not read by a later run.
- Timestamps are truncated to microseconds.
- No `X-Scope-OrgID` header is sent, so a multi-tenant Loki without an authenticating proxy is not supported.
"""

import base64
import json
import os
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, BasicAuthConfig, LokiConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.sources.breadcrumbs import matches, preceding

PAGE_LIMIT = 1000
SEVERITY_NUMBERS = {
    "trace": 1,
    "debug": 5,
    "info": 9,
    "notice": 10,
    "warn": 13,
    "warning": 13,
    "error": 17,
    "err": 17,
    "critical": 21,
    "crit": 21,
    "fatal": 21,
    "panic": 21,
    "alert": 21,
    "emergency": 21,
    "emerg": 21,
}
_MIN_LEVEL_NUMBERS = {"trace": 1, "debug": 5, "info": 9, "warn": 13, "error": 17, "fatal": 21}
_EXTRACTED_LEVEL = "faultline_level"
_NOT_ATTRIBUTES = {"trace_id", "span_id", _EXTRACTED_LEVEL}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Loki:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def errors(
        self, application: ApplicationConfig, since: datetime, state: ApplicationState
    ) -> AsyncGenerator[Entry, None]:
        config = _config(application)
        level = _EXTRACTED_LEVEL if config.level_field else config.level_label
        params = {
            "query": self.query(application),
            "start": str(_nanoseconds(since)),
            "end": str(_nanoseconds(datetime.now(UTC))),
            "limit": str(PAGE_LIMIT),
            "direction": "forward",
        }
        seen: set[tuple[int, tuple[tuple[str, str], ...], str]] = set()
        while True:
            response = await self._client.get("/loki/api/v1/query_range", params=params, headers=_authorization(config))
            response.raise_for_status()
            observed = datetime.now(UTC)
            page = [
                (int(timestamp), tuple(sorted(stream["stream"].items())), line)
                for stream in response.json()["data"]["result"]
                for timestamp, line in stream["values"]
            ]
            for item in page:
                if item not in seen:
                    yield _entry(item, level, observed)
            if len(page) < PAGE_LIMIT:
                return
            latest = max(timestamp for timestamp, _, _ in page)
            if latest == int(params["start"]):
                latest += 1
            seen = {item for item in page if item[0] == latest}
            params["start"] = str(latest)

    async def context(
        self, application: ApplicationConfig, entry: Entry, before: timedelta, limit: int
    ) -> Breadcrumbs | None:
        config = _config(application)
        level = _EXTRACTED_LEVEL if config.level_field else config.level_label
        selector = ", ".join(f"{name}={_quote(value)}" for name, value in config.labels.items())
        parser = f" | json {_EXTRACTED_LEVEL}={_quote(config.level_field)}" if config.level_field else ""
        for match in matches(application, entry, before, "trace_id"):
            condition = f" | {match.field}={_quote(match.value)}" if match.field else ""
            params = {
                "query": f"{{{selector}}}{parser}{condition}",
                "start": str(_nanoseconds(entry.timestamp - before)),
                "end": str(_nanoseconds(entry.timestamp + timedelta(microseconds=1))),
                "limit": str(limit + 1),
                "direction": "backward",
            }
            response = await self._client.get("/loki/api/v1/query_range", params=params, headers=_authorization(config))
            response.raise_for_status()
            observed = datetime.now(UTC)
            found = preceding(
                (
                    _entry((int(timestamp), tuple(sorted(stream["stream"].items())), line), level, observed)
                    for stream in response.json()["data"]["result"]
                    for timestamp, line in stream["values"]
                ),
                entry,
                limit,
            )
            if found:
                return Breadcrumbs(match.matched_by, found)
        return None

    def query(self, application: ApplicationConfig) -> str:
        """The LogQL query for one application's entries at or above its `min_level`."""
        config = _config(application)
        selector = ", ".join(f"{name}={_quote(value)}" for name, value in config.labels.items())
        minimum = _MIN_LEVEL_NUMBERS[config.min_level]
        levels = "|".join(name for name, number in SEVERITY_NUMBERS.items() if number >= minimum)
        parser = f" | json {_EXTRACTED_LEVEL}={_quote(config.level_field)}" if config.level_field else ""
        level = _EXTRACTED_LEVEL if config.level_field else config.level_label
        return f"{{{selector}}}{parser} | {level}=~{_quote(f'(?i)({levels})')}"


def _config(application: ApplicationConfig) -> LokiConfig:
    assert isinstance(application.source, LokiConfig)
    return application.source


def _quote(value: str) -> str:
    return json.dumps(value)


def _nanoseconds(instant: datetime) -> int:
    delta = instant.astimezone(UTC) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _authorization(config: LokiConfig) -> dict[str, str]:
    if config.auth is None:
        return {}
    if isinstance(config.auth, BasicAuthConfig):
        pair = f"{config.auth.username}:{os.environ[config.auth.password_env]}".encode()
        return {"Authorization": f"Basic {base64.b64encode(pair).decode()}"}
    return {"Authorization": f"Bearer {os.environ[config.auth.token_env]}"}


def _entry(item: tuple[int, tuple[tuple[str, str], ...], str], level: str, observed: datetime) -> Entry:
    timestamp, pairs, line = item
    labels = dict(pairs)
    severity = labels.get(level, "")
    host = labels.get("host") or labels.get("hostname")
    resource = ({"service.name": labels["service_name"]} if "service_name" in labels else {}) | (
        {"host.name": host} if host else {}
    )
    return Entry(
        timestamp=_EPOCH + timedelta(microseconds=timestamp // 1_000),
        observed_timestamp=observed,
        severity_number=SEVERITY_NUMBERS.get(severity.lower(), 0),
        severity_text=severity,
        body=line,
        attributes={name: value for name, value in labels.items() if name not in _NOT_ATTRIBUTES},
        resource=resource,
        trace_id=labels.get("trace_id"),
        span_id=labels.get("span_id"),
    )
