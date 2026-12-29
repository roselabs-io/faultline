"""Elasticsearch and OpenSearch adapter: error entries of one application from the `_search` API.

`Elasticsearch` sends `POST <url>/<index>/_search` requests on a shared `httpx.AsyncClient` whose `base_url` is the
source's URL. The query selects the entries whose `log_field` is `log_value` (a `term` query), whose `level_field`
holds one of the level names at or above the configured `level` (a `terms` query) and whose `timestamp_field` is at
or after the `since` instant. Hits are sorted on `timestamp_field` ascending and read in pages of `PAGE_SIZE` with
`search_after`. A response other than 2xx raises `httpx.HTTPStatusError`, as does a 2xx response whose `_shards.failed`
is not zero: both engines answer 200 with the hits of the shards that answered when others fail, and yielding them
would move the read position past entries of the failed shards. There is no retry.

Credentials: an `api_key_env` sends `Authorization: ApiKey <value>`; a `username` sends basic authentication with
the password in `password_env`. A variable that is unset or empty raises `ConfigError` when the first request is
built.

Mapping to `Entry`: `timestamp_field` is the timestamp, read from the hit's `fields` in nanosecond ISO 8601; the
`message` field the body; the level field's value the severity text, and its name the severity number (`SEVERITIES`);
`trace.id` and `span.id` the trace and span IDs, `host.name` the `host.name` resource attribute and `log_value` the
`service.name`. The other fields of `_source` are attributes, nested objects flattened to dotted names and values
that are not strings written as JSON. The observed timestamp is the time the page was received.

`context` sends one `_search` request per match attempt, sorted on `timestamp_field` descending with `size` of the
breadcrumb limit plus one, and a range on `timestamp_field` up to the error's timestamp (and, for the time window
only, from the start of the `before` window). The query is the application's `log_field` term and one of a `term` on
`trace.id`, a `term` on the first configured request ID field the error entry has, or nothing more. It reads entries of
any level and drops the error entry itself, the one with the same timestamp, body and attributes. A trace or request
match has no lower time bound.

Limits:
- A request ID field is matched exactly, so it must be a `keyword` field.
- An entry without `level_field` or with a level not listed in `LEVELS` is a breadcrumb with severity number 0.
- `log_field` and `level_field` are matched exactly, so they must be `keyword` fields. With a dynamic mapping that
  indexes strings as `text` with a `keyword` sub-field (OpenSearch, Elasticsearch outside the `logs-*-*` data
  streams), the config names the sub-field: `log.level.keyword`.
- Only the lower-case, upper-case and capitalised spellings of each level name are matched (`error`, `ERROR`,
  `Error`); short forms such as `err` or `crit` and numeric levels are not.
- An entry without `timestamp_field` or `level_field` is not selected. An entry without `message` has an empty body.
- When more than `PAGE_SIZE` entries share one timestamp, those past the first page are not read.
- An entry that reaches the index after a run read past its timestamp, or that is not yet searchable (refresh
  interval) when a run reads, is not read by a later run.
"""

import json
import os
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, ConfigError, ElasticsearchConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.sources.breadcrumbs import matches, preceding

SEVERITIES = {"error": 17, "critical": 21, "fatal": 21, "panic": 21, "alert": 21, "emergency": 21}
PAGE_SIZE = 1000
_LEVELS = SEVERITIES | {"trace": 1, "debug": 5, "info": 9, "warn": 13, "warning": 13}
_LOWEST = {"error": 17, "fatal": 21}
_NOT_ATTRIBUTES = {"message", "trace.id", "span.id"}


class Elasticsearch:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def errors(
        self, application: ApplicationConfig, since: datetime, state: ApplicationState
    ) -> AsyncGenerator[Entry, None]:
        config = _config(application)
        since_range = {"range": {config.timestamp_field: {"gte": since.astimezone(UTC).isoformat()}}}
        timestamp = {"field": config.timestamp_field, "format": "strict_date_optional_time_nanos"}
        body: dict[str, object] = {
            "size": PAGE_SIZE,
            "sort": [{config.timestamp_field: "asc"}],
            "query": {"bool": {"filter": [*_filters(config), since_range]}},
            "fields": [config.level_field, timestamp],
            "track_total_hits": False,
        }
        while True:
            hits = await self._search(config, body)
            observed = datetime.now(UTC)
            full = len(hits) == PAGE_SIZE
            if full:
                last = hits[-1]["sort"][0]
                if hits[0]["sort"][0] == last:
                    body["search_after"] = [last]
                else:
                    # The next page starts at the last timestamp again, so entries sharing it are read once, there.
                    hits = [hit for hit in hits if hit["sort"][0] != last]
                    body["search_after"] = [last - 1]
            for hit in hits:
                entry = _entry(hit, config, observed)
                # The range on a `date` field compares milliseconds, so it lets through entries just before `since`.
                if entry.timestamp >= since:
                    yield entry
            if not full:
                return

    async def context(
        self, application: ApplicationConfig, entry: Entry, before: timedelta, limit: int
    ) -> Breadcrumbs | None:
        config = _config(application)
        timestamp = {"field": config.timestamp_field, "format": "strict_date_optional_time_nanos"}
        for match in matches(application, entry, before, "trace.id"):
            until = {"lte": entry.timestamp.astimezone(UTC).isoformat()}
            if match.start:
                until["gte"] = match.start.astimezone(UTC).isoformat()
            filters: list[dict[str, object]] = [
                {"term": {config.log_field: config.log_value}},
                {"range": {config.timestamp_field: until}},
            ]
            if match.field:
                filters.append({"term": {match.field: match.value}})
            body: dict[str, object] = {
                "size": limit + 1,
                "sort": [{config.timestamp_field: "desc"}],
                "query": {"bool": {"filter": filters}},
                "fields": [config.level_field, timestamp],
                "track_total_hits": False,
            }
            observed = datetime.now(UTC)
            found = preceding((_entry(hit, config, observed) for hit in await self._search(config, body)), entry, limit)
            if found:
                return Breadcrumbs(match.matched_by, found)
        return None

    async def _search(self, config: ElasticsearchConfig, body: dict[str, object]) -> list[dict[str, dict]]:
        response = await self._client.post(f"/{config.index}/_search", json=body, **_credentials(config))
        response.raise_for_status()
        result = response.json()
        if result["_shards"]["failed"]:
            raise httpx.HTTPStatusError(
                f"{result['_shards']['failed']} shards failed", request=response.request, response=response
            )
        return result["hits"]["hits"]

    def query(self, application: ApplicationConfig) -> str:
        """The `_search` query for one application's error entries, as JSON."""
        return json.dumps({"query": {"bool": {"filter": _filters(_config(application))}}})


def _config(application: ApplicationConfig) -> ElasticsearchConfig:
    assert isinstance(application.source, ElasticsearchConfig)
    return application.source


def _filters(config: ElasticsearchConfig) -> list[dict[str, object]]:
    names = [name for name, severity in SEVERITIES.items() if severity >= _LOWEST[config.level]]
    levels = [spelling for name in names for spelling in (name, name.upper(), name.capitalize())]
    return [{"term": {config.log_field: config.log_value}}, {"terms": {config.level_field: levels}}]


def _credentials(config: ElasticsearchConfig) -> dict[str, object]:
    if config.api_key_env is not None:
        return {"headers": {"Authorization": f"ApiKey {_secret(config.api_key_env)}"}}
    if config.username is not None and config.password_env is not None:
        return {"auth": httpx.BasicAuth(config.username, _secret(config.password_env))}
    return {}


def _secret(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ConfigError(f"missing environment variable {name}")
    return value


def _flatten(document: dict[str, object], prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for name, value in document.items():
        key = f"{prefix}{name}"
        if isinstance(value, dict):
            flat |= _flatten(value, f"{key}.")
        else:
            flat[key] = value if isinstance(value, str) else json.dumps(value)
    return flat


def _entry(hit: dict[str, dict], config: ElasticsearchConfig, observed: datetime) -> Entry:
    level = hit["fields"].get(config.level_field, [""])[0]
    source = _flatten(hit.get("_source", {}))
    host = source.get("host.name")
    resource = {"service.name": config.log_value} | ({"host.name": host} if host else {})
    return Entry(
        timestamp=datetime.fromisoformat(hit["fields"][config.timestamp_field][0]),
        observed_timestamp=observed,
        severity_number=_LEVELS.get(level.lower(), 0),
        severity_text=level,
        body=source.get("message", ""),
        attributes={
            name: value for name, value in source.items() if name not in _NOT_ATTRIBUTES | {config.timestamp_field}
        },
        resource=resource,
        trace_id=source.get("trace.id"),
        span_id=source.get("span.id"),
    )
