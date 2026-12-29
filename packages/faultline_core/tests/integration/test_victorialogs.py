"""The VictoriaLogs adapter against a VictoriaLogs query response.

`tests/fixtures/victorialogs/query_errors.ndjson` was recorded on 2026-10-26 from VictoriaLogs v1.53.0 (the
`victoriametrics/victoria-logs:v1.53.0` image, run locally with its defaults). Six synthetic entries were sent to
`/insert/jsonline?_stream_fields=CONTAINER_NAME`: the three in the recording, an `info` entry of `example-app`, an
`error` entry of `example-app` at 09:59:59.999999999Z and an `error` entry of `example-worker`. The recording is
the response to the request `VictoriaLogs.errors` makes for `APPLICATION` from `START`; the log store left out the
other three entries.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig
from faultline_core.entry import Entry
from faultline_core.sources.victorialogs import VictoriaLogs

RECORDED = Path(__file__).parent.parent / "fixtures" / "victorialogs" / "query_errors.ndjson"
APPLICATION = ApplicationConfig(
    name="example-app",
    source={
        "type": "victorialogs",
        "url": "http://logs.example.invalid",
        "log_field": "CONTAINER_NAME",
        "log_value": "example-app",
    },
    tracker={"type": "github", "repository": "example-owner/example-repository"},
    excerpt_mode="none",
)
START = datetime(2026, 10, 25, 10, 0, tzinfo=UTC)


def collect(handler: httpx.MockTransport) -> list[Entry]:
    async def go() -> list[Entry]:
        async with httpx.AsyncClient(base_url="http://logs.example.invalid", transport=handler) as client:
            return [entry async for entry in VictoriaLogs(client).errors(APPLICATION, START, ApplicationState())]

    return asyncio.run(go())


def test_request_selects_the_application_and_the_error_levels_from_the_start() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=RECORDED.read_bytes())

    collect(httpx.MockTransport(handler))
    (request,) = requests
    form = parse_qs(request.content.decode())
    assert (request.method, request.url.path) == ("POST", "/select/logsql/query")
    assert form["start"] == ["2026-10-25T10:00:00.000000Z"]
    assert form["query"] == [
        '"CONTAINER_NAME":="example-app" level:in("error", "ERROR", "critical", "CRITICAL", "fatal", "FATAL", '
        '"panic", "PANIC", "alert", "ALERT", "emergency", "EMERGENCY")'
    ]


def test_each_line_becomes_an_entry_with_its_fields() -> None:
    entries = collect(httpx.MockTransport(lambda request: httpx.Response(200, content=RECORDED.read_bytes())))
    assert [(entry.timestamp.isoformat(), entry.severity_text, entry.severity_number) for entry in entries] == [
        ("2026-10-25T10:15:01+00:00", "fatal", 21),
        ("2026-10-25T10:15:03.123456+00:00", "error", 17),
        ("2026-10-25T10:20:00+00:00", "ERROR", 17),
    ]
    assert entries[1].body == '{"level":"error","msg":"payment failed","order":4211}'
    assert entries[1].attributes["CONTAINER_NAME"] == "example-app"
    assert entries[1].resource == {"service.name": "example-app"}
    assert entries[1].observed_timestamp.tzinfo is not None
    assert "_time" not in entries[1].attributes


def test_entries_are_yielded_before_the_response_ends() -> None:
    first = RECORDED.read_bytes().splitlines(keepends=True)[0]

    async def body() -> AsyncIterator[bytes]:
        yield first
        raise httpx.ReadError("connection lost")

    async def go() -> list[Entry]:
        seen: list[Entry] = []
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body()))
        async with httpx.AsyncClient(base_url="http://logs.example.invalid", transport=transport) as client:
            with pytest.raises(httpx.ReadError):
                async for entry in VictoriaLogs(client).errors(APPLICATION, START, ApplicationState()):
                    seen.append(entry)
        return seen

    assert len(asyncio.run(go())) == 1


def test_error_status_raises() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        collect(httpx.MockTransport(lambda request: httpx.Response(500)))


ERROR_ENTRY = Entry(
    timestamp=datetime(2026, 10, 25, 10, 15, 3, 123456, tzinfo=UTC),
    observed_timestamp=START,
    severity_number=17,
    severity_text="error",
    body="payment failed",
    attributes={"CONTAINER_NAME": "example-app", "level": "error"},
)


def lines(*records: dict[str, str]) -> bytes:
    return b"\n".join(json.dumps(record).encode() for record in records)


def record(time: str, message: str, level: str = "info", **fields: str) -> dict[str, str]:
    return {"_time": time, "_msg": message, "level": level, "CONTAINER_NAME": "example-app", **fields}


def breadcrumbs(entry: Entry, responses: list[bytes], limit: int = 20, **config: object):
    """Serves each response to one request in turn and returns the context and the forms sent."""
    forms: list[dict[str, list[str]]] = []
    application = ApplicationConfig.model_validate(
        APPLICATION.model_dump() | {"breadcrumbs": {"limit": limit, **config}}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        forms.append(parse_qs(request.content.decode()))
        return httpx.Response(200, content=responses[len(forms) - 1])

    async def go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(base_url="http://logs.example.invalid", transport=transport) as client:
            return await VictoriaLogs(client).context(application, entry, timedelta(seconds=60), limit)

    return asyncio.run(go()), forms


def test_context_matches_by_trace_first_and_orders_oldest_first() -> None:
    entry = replace(ERROR_ENTRY, trace_id="abc", attributes={**ERROR_ENTRY.attributes, "request_id": "r1"})
    found, forms = breadcrumbs(
        entry,
        [
            lines(
                record("2026-10-25T10:15:03.123456Z", "payment failed", "error", trace_id="abc", request_id="r1"),
                record("2026-10-25T10:15:02Z", "charge sent", trace_id="abc"),
                record("2026-10-25T10:15:01Z", "cart read", trace_id="abc"),
                record("2026-10-25T10:15:04Z", "after the error"),
            )
        ],
    )
    assert found is not None and found.matched_by == "trace"
    assert [item.body for item in found.entries] == ["cart read", "charge sent"]
    assert len(forms) == 1
    assert forms[0]["query"] == ['"CONTAINER_NAME":="example-app" "trace_id":="abc" | sort by (_time desc) | limit 21']
    assert forms[0]["end"] == ["2026-10-25T10:15:03.123457Z"] and "start" not in forms[0]


def test_context_falls_back_to_request_id_then_time_window() -> None:
    entry = replace(ERROR_ENTRY, trace_id="abc", attributes={**ERROR_ENTRY.attributes, "correlation_id": "c9"})
    only_itself = lines(record("2026-10-25T10:15:03.123456Z", "payment failed", "error", correlation_id="c9"))
    by_request = lines(record("2026-10-25T10:15:00Z", "request seen"))
    found, forms = breadcrumbs(entry, [only_itself, by_request])
    assert found is not None and found.matched_by == "request"
    assert forms[1]["query"] == [
        '"CONTAINER_NAME":="example-app" "correlation_id":="c9" | sort by (_time desc) | limit 21'
    ]

    found, forms = breadcrumbs(entry, [b"", b"", lines(record("2026-10-25T10:14:30Z", "slow query"))])
    assert found is not None and found.matched_by == "time window"
    assert forms[2]["query"] == ['"CONTAINER_NAME":="example-app"  | sort by (_time desc) | limit 21']
    assert forms[2]["start"] == ["2026-10-25T10:14:03.123456Z"]


def test_context_without_ids_uses_the_time_window_and_none_when_empty() -> None:
    found, forms = breadcrumbs(ERROR_ENTRY, [b""])
    assert found is None and len(forms) == 1


def test_context_keeps_the_latest_entries_up_to_the_limit() -> None:
    found, forms = breadcrumbs(
        ERROR_ENTRY,
        [lines(*(record(f"2026-10-25T10:15:0{second}Z", f"step {second}") for second in (2, 1, 0)))],
        limit=2,
    )
    assert found is not None and [item.body for item in found.entries] == ["step 1", "step 2"]
    assert forms[0]["query"][0].endswith("limit 3")


def test_context_error_status_raises() -> None:
    async def go() -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(500))
        async with httpx.AsyncClient(base_url="http://logs.example.invalid", transport=transport) as client:
            await VictoriaLogs(client).context(APPLICATION, ERROR_ENTRY, timedelta(seconds=60), 20)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(go())


@pytest.mark.parametrize(
    ("level", "number"), [("debug", 5), ("INFO", 9), ("warning", 13), ("error", 17), ("panic", 21)]
)
def test_context_entries_carry_the_severity_of_their_level(level: str, number: int) -> None:
    found, _ = breadcrumbs(ERROR_ENTRY, [lines(record("2026-10-25T10:15:00Z", "m", level))])
    assert found is not None and found.entries[0].severity_number == number
