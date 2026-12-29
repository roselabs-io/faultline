"""The Loki adapter, opened through the source registry, against recorded Loki `query_range` responses.

The files of `tests/fixtures/loki/` were recorded on 2026-11-04 from Grafana Loki 3.5.5 (the `grafana/loki:3.5.5`
image, run locally with `/etc/loki/local-config.yaml`), with the `stats` object of each response removed. Synthetic
entries were pushed to `/loki/api/v1/push` from 2026-11-03T23:00:00Z (`START`) on:

- streams `{app="example-app"}` with the `level` labels `error` (one entry one second before `START`, one with the
  structured metadata `trace_id` and `span_id`), `FATAL` and `critical` (one entry each at `START` + 4 s), `info`
  and `warn`, and an `error` stream of `{app="example-worker"}`;
- a stream `{app="example-json"}` whose lines are JSON with `level` set to `error`, `info`, `Critical` and `warn`,
  one JSON line without `level` and one line that is not JSON.

Each recording is the response to a request `Loki.errors` made from `START`: `labels_page1.json` for
`APPLICATION`, `json_page1.json` for `JSON_APPLICATION`, and `paged_page1.json` to `paged_page4.json` for
`APPLICATION` with `PAGE_LIMIT` set to 2. Loki left out the other entries.
"""

import asyncio
import base64
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, FaultlineConfig, PMHeaderConfig
from faultline_core.entry import Entry
from faultline_core.sources import loki, open_sources

FIXTURES = Path(__file__).parent.parent / "fixtures" / "loki"
START = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
ERROR_LEVELS = "error|err|critical|crit|fatal|panic|alert|emergency|emerg"


def application(**source: object) -> ApplicationConfig:
    return ApplicationConfig(
        name="example-app",
        source={"type": "loki", "url": "http://loki.example.invalid", "labels": {"app": "example-app"}} | source,
        tracker={"type": "github", "repository": "example-owner/example-repository"},
        excerpt_mode="none",
    )


APPLICATION = application()
JSON_APPLICATION = application(labels={"app": "example-json"}, level_field="level")


def recorded(*names: str) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """A transport answering each request with the next of the recorded `names`."""
    requests: list[httpx.Request] = []
    pages = iter(names)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=(FIXTURES / f"{next(pages)}.json").read_bytes())

    return httpx.MockTransport(handler), requests


def collect(app: ApplicationConfig, transport: httpx.MockTransport) -> list[Entry]:
    config = FaultlineConfig(
        applications=[app],
        pm_header=PMHeaderConfig(prefix="example", stage="Ready", work_type="Bug"),
        checkpoint_path="/nonexistent/checkpoint",
    )

    async def go() -> list[Entry]:
        async with open_sources(config, transport) as sources:
            return [entry async for entry in sources[app.name].errors(app, START, ApplicationState())]

    return asyncio.run(go())


@pytest.mark.parametrize(
    ("app", "query"),
    [
        (APPLICATION, f'{{app="example-app"}} | level=~"(?i)({ERROR_LEVELS})"'),
        (
            application(labels={"app": "example-app", "env": 'prod "eu"'}, level_label="severity", min_level="warn"),
            '{app="example-app", env="prod \\"eu\\""} | severity=~"(?i)(warn|warning|' + ERROR_LEVELS + ')"',
        ),
        (
            application(min_level="fatal"),
            '{app="example-app"} | level=~"(?i)(critical|crit|fatal|panic|alert|emergency|emerg)"',
        ),
        (
            JSON_APPLICATION,
            f'{{app="example-json"}} | json faultline_level="level" | faultline_level=~"(?i)({ERROR_LEVELS})"',
        ),
    ],
)
def test_query_selects_the_labels_and_the_levels_at_or_above_the_minimum(app: ApplicationConfig, query: str) -> None:
    assert loki.Loki(httpx.AsyncClient()).query(app) == query


def test_request_reads_forward_from_the_start_with_the_query() -> None:
    transport, requests = recorded("labels_page1")
    collect(APPLICATION, transport)
    (request,) = requests
    params = request.url.params
    assert (request.method, request.url.path) == ("GET", "/loki/api/v1/query_range")
    assert (params["query"], params["start"], params["limit"], params["direction"]) == (
        loki.Loki(httpx.AsyncClient()).query(APPLICATION),
        "1793746800000000000",
        "1000",
        "forward",
    )
    assert int(params["end"]) > int(params["start"])
    assert "Authorization" not in request.headers


def test_each_value_becomes_an_entry_with_its_labels() -> None:
    entries = collect(APPLICATION, recorded("labels_page1")[0])
    assert sorted((entry.timestamp.isoformat(), entry.severity_text, entry.severity_number) for entry in entries) == [
        ("2026-11-03T23:00:01+00:00", "error", 17),
        ("2026-11-03T23:00:02.123456+00:00", "error", 17),
        ("2026-11-03T23:00:04+00:00", "FATAL", 21),
        ("2026-11-03T23:00:04+00:00", "critical", 21),
        ("2026-11-03T23:00:07+00:00", "error", 17),
    ]
    traced = next(entry for entry in entries if entry.trace_id)
    assert (traced.body, traced.trace_id, traced.span_id) == (
        "database timeout after 30s",
        "4bf92f3577b34da6a3ce929d0e0e4736",
        "00f067aa0ba902b7",
    )
    assert traced.resource == {"service.name": "example-app", "host.name": "box-1"}
    assert traced.attributes == {
        "app": "example-app",
        "detected_level": "error",
        "host": "box-1",
        "level": "error",
        "service_name": "example-app",
    }
    assert traced.observed_timestamp.tzinfo is not None


def test_severity_from_a_json_field() -> None:
    entries = collect(JSON_APPLICATION, recorded("json_page1")[0])
    assert sorted((entry.body, entry.severity_text, entry.severity_number) for entry in entries) == [
        ('{"level": "Critical", "msg": "disk full"}', "Critical", 21),
        ('{"level": "error", "msg": "payment failed", "order": 4211}', "error", 17),
    ]
    assert all("faultline_level" not in entry.attributes for entry in entries)


def test_a_full_page_is_followed_from_its_latest_timestamp_without_repeating_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loki, "PAGE_LIMIT", 2)
    transport, requests = recorded("paged_page1", "paged_page2", "paged_page3", "paged_page4")
    entries = collect(APPLICATION, transport)
    assert [request.url.params["start"] for request in requests] == [
        "1793746800000000000",
        "1793746802123456789",
        "1793746804000000000",
        "1793746804000000001",
    ]
    assert len({request.url.params["end"] for request in requests}) == 1
    assert sorted(entry.body for entry in entries) == [
        "cache unreachable",
        "database timeout after 30s",
        "disk full",
        "out of memory",
        "payment failed for order 4211",
    ]


@pytest.mark.parametrize(
    ("auth", "header"),
    [
        (
            {"type": "basic", "username": "faultline", "password_env": "FAULTLINE_TEST_LOKI_SECRET"},
            "Basic " + base64.b64encode(b"faultline:s3cret").decode(),
        ),
        ({"type": "bearer", "token_env": "FAULTLINE_TEST_LOKI_SECRET"}, "Bearer s3cret"),
    ],
)
def test_auth_reads_the_secret_from_the_named_environment_variable(
    monkeypatch: pytest.MonkeyPatch, auth: dict[str, str], header: str
) -> None:
    monkeypatch.setenv("FAULTLINE_TEST_LOKI_SECRET", "s3cret")
    transport, requests = recorded("labels_page1")
    collect(application(auth=auth), transport)
    assert requests[0].headers["Authorization"] == header


def test_error_status_raises() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        collect(APPLICATION, httpx.MockTransport(lambda request: httpx.Response(401, content=json.dumps({}))))
