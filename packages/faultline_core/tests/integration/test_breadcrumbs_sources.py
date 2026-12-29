"""`context` of the Loki, Elasticsearch, Docker, JSON lines and journald adapters.

The responses are written by hand in the shapes the recorded responses of `test_loki.py`, `test_elasticsearch.py`
and `test_docker.py` have, and the stand-in `journalctl` of `test_journald.py`. Each adapter is asked for the
breadcrumbs of one error entry, whose own line the source also returns.
"""

import asyncio
import json
import stat
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from faultline_core.config import ApplicationConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.sources import loki
from faultline_core.sources.docker import Docker
from faultline_core.sources.elasticsearch import Elasticsearch
from faultline_core.sources.journald import Journald
from faultline_core.sources.jsonlines import JsonLines
from faultline_core.sources.loki import Loki

ERROR_TIME = datetime(2026, 10, 25, 10, 15, 3, 123456, tzinfo=UTC)
BEFORE = timedelta(seconds=60)
CONTAINER_ID = "305781c01d2a134f13f130971a0db85dd5206c1cd12ab4bbda0aaf8375b2b60c"


def application(source: dict[str, object], **settings: object) -> ApplicationConfig:
    return ApplicationConfig(
        name="example-app",
        source=source,
        tracker={"type": "github", "repository": "example-owner/example-repository"},
        excerpt_mode="full",
        **settings,
    )


def error_entry(**fields: object) -> Entry:
    return Entry(
        timestamp=ERROR_TIME,
        observed_timestamp=ERROR_TIME,
        severity_number=17,
        severity_text="error",
        body="payment failed",
        **fields,
    )


def serve(transport: httpx.MockTransport, source_class, app: ApplicationConfig, entry: Entry, limit: int):
    async def go():
        async with httpx.AsyncClient(base_url="http://logs.example.invalid", transport=transport) as client:
            return await source_class(client).context(app, entry, BEFORE, limit)

    return asyncio.run(go())


def iso(offset_seconds: float) -> str:
    return (ERROR_TIME + timedelta(seconds=offset_seconds)).isoformat().replace("+00:00", "Z")


# Loki

LOKI_SOURCE = {"type": "loki", "url": "http://loki.example.invalid", "labels": {"app": "example-app"}}


def loki_response(*entries: tuple[float, str, dict[str, str]]) -> httpx.Response:
    result = [
        {
            "stream": {"app": "example-app", **labels},
            "values": [[str(loki._nanoseconds(ERROR_TIME) + int(offset * 1e9)), line]],
        }
        for offset, line, labels in entries
    ]
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams", "result": result}})


def loki_context(entry: Entry, responses: list[httpx.Response], source: dict[str, object] = LOKI_SOURCE):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses[len(requests) - 1]

    found = serve(httpx.MockTransport(handler), Loki, application(source), entry, 20)
    return found, requests


def test_loki_context_matches_by_trace_and_orders_oldest_first() -> None:
    entry = error_entry(attributes={"app": "example-app", "level": "error"}, trace_id="abc")
    found, requests = loki_context(
        entry,
        [
            loki_response(
                (0, "payment failed", {"level": "error", "trace_id": "abc"}),
                (-1, "charge sent", {"level": "info", "trace_id": "abc"}),
                (-2, "cart read", {"level": "debug", "trace_id": "abc"}),
            )
        ],
    )
    assert found is not None and found.matched_by == "trace"
    assert [(item.body, item.severity_text, item.severity_number) for item in found.entries] == [
        ("cart read", "debug", 5),
        ("charge sent", "info", 9),
    ]
    assert len(requests) == 1
    params = requests[0].url.params
    assert params["query"] == '{app="example-app"} | trace_id="abc"'
    assert params["direction"] == "backward" and params["limit"] == "21"
    assert params["end"] == str(loki._nanoseconds(ERROR_TIME) + 1000)
    assert params["start"] == str(loki._nanoseconds(ERROR_TIME - BEFORE))


def test_loki_context_falls_back_to_the_time_window_and_reads_json_levels() -> None:
    entry = error_entry(attributes={"app": "example-app", "request_id": "r1"})
    own = loki_response((0, "payment failed", {"request_id": "r1"}))
    window = loki_response((-3, '{"level":"warn"}', {"faultline_level": "warn"}), (-4, "no level", {}))
    found, requests = loki_context(entry, [own, window], LOKI_SOURCE | {"level_field": "level"})
    assert found is not None and found.matched_by == "time window"
    assert [(item.body, item.severity_number) for item in found.entries] == [("no level", 0), ('{"level":"warn"}', 13)]
    assert [request.url.params["query"] for request in requests] == [
        '{app="example-app"} | json faultline_level="level" | request_id="r1"',
        '{app="example-app"} | json faultline_level="level"',
    ]


def test_loki_context_none_and_error_status() -> None:
    assert loki_context(error_entry(), [loki_response()])[0] is None
    with pytest.raises(httpx.HTTPStatusError):
        loki_context(error_entry(), [httpx.Response(500)])


# Elasticsearch

SEARCH_SOURCE = {
    "type": "elasticsearch",
    "url": "http://search.example.invalid",
    "index": "logs-example",
    "log_field": "service.name",
    "log_value": "example-app",
}


def hit(offset: float, message: str, level: str | None, **source: str) -> dict[str, object]:
    fields: dict[str, list[str]] = {"@timestamp": [iso(offset)]}
    if level:
        fields["log.level"] = [level]
    return {"fields": fields, "_source": {"message": message, "service": {"name": "example-app"}, **source}}


def search_response(*hits: dict[str, object], failed: int = 0) -> httpx.Response:
    shards = {"total": 1, "successful": 1, "skipped": 0, "failed": failed}
    return httpx.Response(200, json={"_shards": shards, "hits": {"hits": list(hits)}})


def search_context(entry: Entry, responses: list[httpx.Response]):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return responses[len(bodies) - 1]

    found = serve(httpx.MockTransport(handler), Elasticsearch, application(SEARCH_SOURCE), entry, 20)
    return found, bodies


def test_elasticsearch_context_matches_by_request_id_then_filters_on_it() -> None:
    entry = error_entry(attributes={"service.name": "example-app", "request_id": "r1"})
    found, bodies = search_context(
        entry,
        [
            search_response(
                hit(0, "payment failed", "error", request_id="r1"),
                hit(-1, "charge sent", "info", request_id="r1"),
                hit(-2, "cart read", None, request_id="r1"),
            )
        ],
    )
    assert found is not None and found.matched_by == "request"
    assert [(item.body, item.severity_number) for item in found.entries] == [("cart read", 0), ("charge sent", 9)]
    assert bodies[0]["size"] == 21 and bodies[0]["sort"] == [{"@timestamp": "desc"}]
    assert bodies[0]["query"]["bool"]["filter"] == [
        {"term": {"service.name": "example-app"}},
        {"range": {"@timestamp": {"lte": ERROR_TIME.isoformat()}}},
        {"term": {"request_id": "r1"}},
    ]


def test_elasticsearch_context_trace_then_time_window() -> None:
    entry = error_entry(attributes={"service.name": "example-app"}, trace_id="abc")
    found, bodies = search_context(
        entry, [search_response(), search_response(hit(-5, "slow query", "warn"), hit(0, "payment failed", "error"))]
    )
    assert found is not None and found.matched_by == "time window"
    assert [item.body for item in found.entries] == ["slow query"]
    assert {"term": {"trace.id": "abc"}} in bodies[0]["query"]["bool"]["filter"]
    window = bodies[1]["query"]["bool"]["filter"][1]["range"]["@timestamp"]
    assert window == {"lte": ERROR_TIME.isoformat(), "gte": (ERROR_TIME - BEFORE).isoformat()}


def test_elasticsearch_context_failed_shards_raise() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        search_context(error_entry(), [search_response(failed=1)])


# Docker

DOCKER_SOURCE = {"type": "docker", "url": "http://docker.example.invalid", "container": "faultline-fixture"}


def docker_line(offset: float, **fields: object) -> bytes:
    data = f"{iso(offset)} {json.dumps(fields)}\n".encode()
    return bytes([1, 0, 0, 0]) + struct.pack(">I", len(data)) + data


def docker_context(entry: Entry, logs: list[bytes]):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=[{"Id": CONTAINER_ID, "Names": ["/faultline-fixture"]}])
        requests.append(request)
        return httpx.Response(200, content=logs[len(requests) - 1])

    return serve(httpx.MockTransport(handler), Docker, application(DOCKER_SOURCE), entry, 20), requests


def test_docker_context_matches_by_trace_over_all_levels() -> None:
    entry = error_entry(
        attributes={"level": "error", "log.iostream": "stdout"},
        trace_id="abc",
        resource={"service.name": "faultline-fixture", "container.id": CONTAINER_ID},
    )
    logs = b"".join(
        [
            docker_line(-3, level="info", msg="other trace", trace_id="zzz"),
            docker_line(-2, level="debug", msg="cart read", trace_id="abc"),
            docker_line(-1, msg="charge sent", trace_id="abc"),
            docker_line(0, level="error", msg="payment failed", trace_id="abc"),
            docker_line(1, level="info", msg="after", trace_id="abc"),
        ]
    )
    found, requests = docker_context(entry, [logs])
    assert found is not None and found.matched_by == "trace"
    assert [(item.body, item.severity_number) for item in found.entries] == [("cart read", 5), ("charge sent", 0)]
    params = requests[0].url.params
    assert params["since"] == "0.000000"
    assert float(params["until"]) == pytest.approx(ERROR_TIME.timestamp() + 1e-6, abs=1e-6)


def test_docker_context_time_window_reads_from_the_window_start() -> None:
    entry = error_entry(attributes={"level": "error", "log.iostream": "stdout"})
    logs = docker_line(-30, level="warn", msg="slow query") + docker_line(-90, msg="early")
    found, requests = docker_context(entry, [logs])
    assert found is not None and found.matched_by == "time window"
    assert [item.body for item in found.entries] == ["slow query"]
    assert float(requests[0].url.params["since"]) == pytest.approx((ERROR_TIME - BEFORE).timestamp())


# JSON lines


def jsonl(offset: float, message: str, level: str = "info", **fields: object) -> str:
    return json.dumps({"timestamp": iso(offset), "level": level, "message": message, **fields}) + "\n"


def jsonl_context(entry: Entry, path: Path | None, limit: int = 20) -> Breadcrumbs | None:
    source: dict[str, object] = {"type": "jsonlines"} | ({"path": str(path)} if path else {})
    return asyncio.run(JsonLines().context(application(source), entry, BEFORE, limit))


def test_jsonlines_context_matches_by_request_then_time_window_and_skips_later_lines(tmp_path: Path) -> None:
    path = tmp_path / "app.jsonl"
    path.write_text(
        jsonl(-100, "boot", request_id="r2")
        + jsonl(-20, "cart read", request_id="r1")
        + jsonl(-10, "charge sent", "debug", request_id="r1")
        + jsonl(-5, "no request id")
        + "not json\n"
        + jsonl(0, "payment failed", "error", request_id="r1")
        + jsonl(5, "after", request_id="r1")
    )
    entry = error_entry(attributes={"request_id": "r1"}, resource={"service.name": "example-app"})
    found = jsonl_context(entry, path)
    assert found is not None and found.matched_by == "request"
    assert [item.body for item in found.entries] == ["cart read", "charge sent"]


    lines = [jsonl(-100, "boot"), jsonl(-20, "cart read"), jsonl(-10, "charge sent", "debug")]
    path.write_text("".join([*lines, jsonl(0, "payment failed", "error")]))
    found = jsonl_context(error_entry(), path, limit=2)
    assert found is not None and found.matched_by == "time window"
    assert [item.body for item in found.entries] == ["cart read", "charge sent"]


def test_jsonlines_context_is_none_for_standard_input_and_without_matches(tmp_path: Path) -> None:
    assert jsonl_context(error_entry(), None) is None
    path = tmp_path / "app.jsonl"
    path.write_text(jsonl(-500, "long ago"))
    assert jsonl_context(error_entry(), path) is None


# journald


def install_journalctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outputs: list[list[dict[str, object]]]) -> Path:
    """A `journalctl` that appends its arguments to the returned file and prints the next of `outputs`."""
    calls = tmp_path / "calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for index, records in enumerate(outputs):
        (tmp_path / f"out{index}").write_text("".join(json.dumps(record) + "\n" for record in records))
    script = bin_dir / "journalctl"
    script.write_text(
        f"#!/bin/sh\nn=$(cat {tmp_path}/count 2>/dev/null || echo 0)\necho $((n + 1)) > {tmp_path}/count\n"
        f'echo "$@" >> {calls}\ncat {tmp_path}/out$n\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:/bin:/usr/bin")
    return calls


def journal(offset: float, message: str, priority: str | None = "6", **fields: str) -> dict[str, object]:
    microseconds = int((ERROR_TIME + timedelta(seconds=offset)).timestamp() * 1_000_000)
    level = {} if priority is None else {"PRIORITY": priority}
    return {"__REALTIME_TIMESTAMP": str(microseconds), **level, "MESSAGE": message, **fields}


def test_journald_context_matches_by_request_field_then_time_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = journal(0, "payment failed", "3", REQUEST_ID="r1")
    calls = install_journalctl(
        tmp_path,
        monkeypatch,
        [
            [
                journal(-3, "native send", None, REQUEST_ID="r1"),
                journal(-2, "cart read", REQUEST_ID="r1"),
                journal(-1, "other", REQUEST_ID="r2"),
                own,
            ],
            [own],
            [journal(-30, "slow query", "4"), own],
        ],
    )
    app = application(
        {"type": "journald", "unit": "example-app.service"}, breadcrumbs={"request_id_fields": ["REQUEST_ID"]}
    )
    entry = error_entry(attributes={"REQUEST_ID": "r1"}, resource={"service.name": "example-app.service"})
    found = asyncio.run(Journald().context(app, entry, BEFORE, 20))
    assert found is not None and found.matched_by == "request"
    crumbs = [(item.body, item.severity_text) for item in found.entries]
    assert crumbs == [("native send", "info"), ("cart read", "info")]

    (tmp_path / "count").write_text("1")
    found = asyncio.run(Journald().context(app, entry, BEFORE, 20))
    assert found is not None and found.matched_by == "time window"
    assert [item.body for item in found.entries] == ["slow query"]
    first, _, second = calls.read_text().splitlines()
    until = "--until 2026-10-25 10:15:03.123457 UTC"
    assert first == f"-o json --all --no-pager --utc -u example-app.service {until}"
    since = "--since 2026-10-25 10:14:03.123456 UTC"
    assert second == f"-o json --all --no-pager --utc -u example-app.service {since} {until}"


def test_journald_context_failure_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "journalctl"
    script.write_text("#!/bin/sh\necho no access >&2\nexit 1\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(tmp_path))
    app = application({"type": "journald", "unit": "example-app.service"})
    with pytest.raises(OSError, match="no access"):
        asyncio.run(Journald().context(app, error_entry(), BEFORE, 20))
