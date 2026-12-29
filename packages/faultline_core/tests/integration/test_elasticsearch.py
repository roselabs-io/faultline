"""The Elasticsearch adapter against Elasticsearch and OpenSearch `_search` exchanges.

The fixtures of `tests/fixtures/elasticsearch/` were recorded on 2026-11-03 from Elasticsearch 8.19.4 (the
`docker.elastic.co/elasticsearch/elasticsearch:8.19.4` image, single node, security on, read through an API key)
and OpenSearch 2.19.3 (the `opensearchproject/opensearch:2.19.3` image, single node, security plugin off), each run
locally. Eight synthetic entries were indexed into `logs-example`, mapped with `@timestamp` as `date` and `log.level`
and `service.name` as `keyword`: the four `example-app` entries the recordings return (two of them at the same
millisecond, one with dotted field names), an `info` and a `warn` entry of `example-app`, an `error` entry of
`example-app` at 09:59:59.999Z and an `error` entry of `example-worker`. Each file holds the requests
`Elasticsearch.errors` made for `APPLICATION` with `PAGE_SIZE` set to 2 and the response to each:
`search_errors.json` and `opensearch_search_errors.json` from `START`, `search_since_microseconds.json` from
10:15:01.000001Z.
"""

import asyncio
import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, ConfigError
from faultline_core.entry import Entry
from faultline_core.sources import elasticsearch
from faultline_core.sources.elasticsearch import Elasticsearch

FIXTURES = Path(__file__).parent.parent / "fixtures" / "elasticsearch"
START = datetime(2026, 10, 25, 10, 0, tzinfo=UTC)
SOURCE = {
    "type": "elasticsearch",
    "url": "http://search.example.invalid",
    "index": "logs-example",
    "log_field": "service.name",
    "log_value": "example-app",
}
EMPTY = {"_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0}, "hits": {"hits": []}}


def application(**settings: str) -> ApplicationConfig:
    return ApplicationConfig(
        name="example-app",
        source=SOURCE | settings,
        tracker={"type": "github", "repository": "example-owner/example-repository"},
        excerpt_mode="none",
    )


def replay(name: str, since: datetime, monkeypatch: pytest.MonkeyPatch) -> list[Entry]:
    """The entries `errors` yields over a recording; each request must equal the recorded one."""
    exchanges = json.loads((FIXTURES / name).read_text())
    monkeypatch.setattr(elasticsearch, "PAGE_SIZE", 2)

    def handler(request: httpx.Request) -> httpx.Response:
        exchange = exchanges.pop(0)
        assert (request.method, request.url.path) == ("POST", "/logs-example/_search")
        assert json.loads(request.content) == exchange["request"]
        return httpx.Response(exchange["status"], json=exchange["response"])

    entries = collect(application(), since, httpx.MockTransport(handler))
    assert exchanges == []
    return entries


def collect(config: ApplicationConfig, since: datetime, transport: httpx.MockTransport) -> list[Entry]:
    async def go() -> list[Entry]:
        async with httpx.AsyncClient(base_url="http://search.example.invalid", transport=transport) as client:
            return [entry async for entry in Elasticsearch(client).errors(config, since, ApplicationState())]

    return asyncio.run(go())


@pytest.mark.parametrize("name", ["search_errors.json", "opensearch_search_errors.json"])
def test_pages_yield_each_error_entry_once(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    entries = replay(name, START, monkeypatch)
    assert [(entry.timestamp.isoformat(), entry.severity_text, entry.severity_number) for entry in entries] == [
        ("2026-10-25T10:15:01+00:00", "fatal", 21),
        ("2026-10-25T10:15:03.123000+00:00", "error", 17),
        ("2026-10-25T10:15:03.123000+00:00", "Error", 17),
        ("2026-10-25T10:20:00+00:00", "ERROR", 17),
    ]


def test_each_hit_becomes_an_entry_with_its_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    fatal, error, _, timeout = replay("search_errors.json", START, monkeypatch)
    assert fatal.body == "cannot reach database"
    assert fatal.resource == {"service.name": "example-app", "host.name": "example-host"}
    assert (fatal.trace_id, fatal.span_id) == ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7")
    assert error.attributes == {
        "log.level": "error",
        "service.name": "example-app",
        "order": "4211",
        "labels.region": "eu",
    }
    assert timeout.attributes["tags"] == '["checkout", "retry"]'
    assert error.observed_timestamp.tzinfo is not None


def test_entries_before_since_within_its_millisecond_are_not_yielded(monkeypatch: pytest.MonkeyPatch) -> None:
    since = datetime(2026, 10, 25, 10, 15, 1, 1, tzinfo=UTC)
    entries = replay("search_since_microseconds.json", since, monkeypatch)
    assert [entry.body for entry in entries] == ["payment failed", "payment failed", "timeout"]


@pytest.mark.parametrize(
    ("settings", "authorization"),
    [
        ({}, None),
        ({"api_key_env": "EXAMPLE_API_KEY"}, "ApiKey example-key"),
        (
            {"username": "example", "password_env": "EXAMPLE_PASSWORD"},
            "Basic " + base64.b64encode(b"example:example-password").decode(),
        ),
    ],
)
def test_requests_carry_the_configured_credentials(
    settings: dict[str, str], authorization: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", "example-key")
    monkeypatch.setenv("EXAMPLE_PASSWORD", "example-password")
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=EMPTY)

    collect(application(**settings), START, httpx.MockTransport(handler))
    assert seen == [authorization]


def test_unset_credential_variable_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EXAMPLE_API_KEY", raising=False)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=EMPTY))
    with pytest.raises(ConfigError, match="EXAMPLE_API_KEY"):
        collect(application(api_key_env="EXAMPLE_API_KEY"), START, transport)


@pytest.mark.parametrize(
    ("level", "names"),
    [
        ("error", ["error", "critical", "fatal", "panic", "alert", "emergency"]),
        ("fatal", ["critical", "fatal", "panic", "alert", "emergency"]),
    ],
)
def test_query_selects_the_application_and_the_levels_from_the_configured_one(level: str, names: list[str]) -> None:
    query = json.loads(Elasticsearch(httpx.AsyncClient()).query(application(level=level)))
    term, terms = query["query"]["bool"]["filter"]
    assert term == {"term": {"service.name": "example-app"}}
    assert terms == {"terms": {"log.level": [form for name in names for form in (name, name.upper(), name.title())]}}


def shard_failure() -> httpx.Response:
    """A 200 answer of a search where one of two shards failed, carrying the hits of the other."""
    hit = json.loads((FIXTURES / "search_errors.json").read_text())[0]["response"]["hits"]["hits"][0]
    shards = {"total": 2, "successful": 1, "skipped": 0, "failed": 1}
    return httpx.Response(200, json={"_shards": shards, "hits": {"hits": [hit]}})


@pytest.mark.parametrize("response", [lambda: httpx.Response(401), shard_failure], ids=["status", "shard-failure"])
def test_failed_read_raises(response: Callable[[], httpx.Response]) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        collect(application(), START, httpx.MockTransport(lambda request: response()))
