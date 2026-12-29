"""The Docker adapter against Docker Engine API responses.

The files of `tests/fixtures/docker/` were recorded on 2026-11-04 from Docker Engine 28.1.1 over its unix socket.
`alpine:3.20` containers `faultline-fixture` (label `app=faultline-fixture`, no TTY) and `faultline-fixture-tty`
(TTY) printed the lines below; `containers_by_*.json` answer `GET /containers/json?all=true` for the name and the
label filter, `logs_multiplexed.bin` and `logs_tty.bin` answer `GET /containers/{id}/logs?timestamps=true&since=0`:

    {"level":"info","msg":"started"}                           stdout
    {"level":"error","msg":"payment failed","order":4211}      stdout
    plain line ERROR: disk full                                stderr
    plain line INFO: ok                                        stdout
    {"level":"fatal","message":"cannot continue"}              stdout

`logs_levels.bin` is written by hand in the TTY format of `logs_tty.bin`, with one JSON line at each of info, warn,
error and fatal.
"""

import asyncio
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, FaultlineConfig
from faultline_core.entry import Entry
from faultline_core.sources import open_sources
from faultline_core.sources.docker import Docker

FIXTURES = Path(__file__).parent.parent / "fixtures" / "docker"
CONTAINER_ID = "305781c01d2a134f13f130971a0db85dd5206c1cd12ab4bbda0aaf8375b2b60c"
START = datetime(2026, 11, 4, 0, 0, tzinfo=UTC)
PATTERN = r"\b(?P<level>ERROR|INFO)\b"


def application(**source: object) -> ApplicationConfig:
    return ApplicationConfig(
        name="example-app",
        source={"type": "docker", "url": "http://docker.example.invalid", "container": "faultline-fixture", **source},
        tracker={"type": "github", "repository": "example-owner/example-repository"},
        excerpt_mode="none",
    )


def engine(logs: str = "logs_multiplexed.bin", listing: str = "containers_by_name.json", requests=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if request.url.path == "/containers/json":
            return httpx.Response(200, content=(FIXTURES / listing).read_bytes())
        assert request.url.path == f"/containers/{CONTAINER_ID}/logs"
        return httpx.Response(200, content=(FIXTURES / logs).read_bytes())

    return httpx.MockTransport(handler)


def collect(config: ApplicationConfig, transport: httpx.AsyncBaseTransport, since: datetime = START) -> list[Entry]:
    async def go() -> list[Entry]:
        async with httpx.AsyncClient(base_url="http://docker.example.invalid", transport=transport) as client:
            return [entry async for entry in Docker(client).errors(config, since, ApplicationState())]

    return asyncio.run(go())


def test_requests_list_the_containers_then_read_their_logs_from_the_start() -> None:
    requests: list[httpx.Request] = []
    collect(application(), engine(requests=requests))
    listing, logs = requests
    assert parse_qs(listing.url.query.decode()) == {"all": ["true"], "filters": ['{"name": ["faultline-fixture"]}']}
    assert parse_qs(logs.url.query.decode()) == {
        "stdout": ["true"],
        "stderr": ["true"],
        "timestamps": ["true"],
        "since": [f"{START.timestamp():.6f}"],
    }


def test_label_selects_containers_by_label() -> None:
    requests: list[httpx.Request] = []
    by_label = application(container=None, label="app=faultline-fixture")
    collect(by_label, engine(listing="containers_by_label.json", requests=requests))
    assert parse_qs(requests[0].url.query.decode())["filters"] == ['{"label": ["app=faultline-fixture"]}']
    assert len(requests) == 2


def test_container_name_must_match_exactly() -> None:
    assert collect(application(container="fixture"), engine()) == []


def test_json_lines_at_error_or_above_become_entries() -> None:
    entries = collect(application(), engine())
    assert [(entry.timestamp.isoformat(), entry.severity_text, entry.severity_number) for entry in entries] == [
        ("2026-11-04T00:09:17.014444+00:00", "error", 17),
        ("2026-11-04T00:09:17.014447+00:00", "fatal", 21),
    ]
    assert entries[0].body == "payment failed"
    assert entries[0].attributes == {"level": "error", "order": "4211", "log.iostream": "stdout"}
    assert entries[0].resource == {"service.name": "faultline-fixture", "container.id": CONTAINER_ID}
    assert entries[1].body == "cannot continue"
    assert entries[0].observed_timestamp.tzinfo is not None


def test_plain_lines_take_their_severity_from_the_pattern() -> None:
    entries = collect(application(level_pattern=PATTERN), engine())
    assert [(entry.body, entry.severity_number, entry.attributes["log.iostream"]) for entry in entries] == [
        ("plain line ERROR: disk full", 17, "stderr"),
        ("payment failed", 17, "stdout"),
        ("cannot continue", 21, "stdout"),
    ]


@pytest.mark.parametrize(("level", "numbers"), [("warn", [13, 17, 21]), ("error", [17, 21]), ("fatal", [21])])
def test_level_is_the_lowest_severity_yielded(level: str, numbers: list[int]) -> None:
    entries = collect(application(level=level), engine("logs_levels.bin"))
    assert [entry.severity_number for entry in entries] == numbers


def test_tty_logs_are_read_as_raw_text() -> None:
    (entry,) = collect(application(), engine("logs_tty.bin"))
    assert (entry.body, entry.severity_number) == ("tty failure", 17)
    assert "log.iostream" not in entry.attributes


def test_entries_before_since_are_not_yielded() -> None:
    since = datetime(2026, 11, 4, 0, 9, 17, 14447, tzinfo=UTC)
    assert [entry.severity_number for entry in collect(application(), engine(), since)] == [21]


def test_a_stream_split_inside_a_frame_gives_the_same_entries() -> None:
    data = (FIXTURES / "logs_multiplexed.bin").read_bytes()

    async def chunks():
        for index in range(0, len(data), 5):
            yield data[index : index + 5]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, content=(FIXTURES / "containers_by_name.json").read_bytes())
        return httpx.Response(200, content=chunks())

    split, whole = (collect(application(), transport) for transport in (httpx.MockTransport(handler), engine()))
    assert [replace(entry, observed_timestamp=START) for entry in split] == [
        replace(entry, observed_timestamp=START) for entry in whole
    ]


def test_error_status_raises() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        collect(application(), httpx.MockTransport(lambda request: httpx.Response(500)))


def test_query_names_the_docker_command() -> None:
    assert Docker(httpx.AsyncClient()).query(application()) == (
        "docker logs --timestamps faultline-fixture (severity error or above)"
    )


def test_unix_url_is_opened_through_the_socket() -> None:
    requests: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]")
        await writer.drain()
        writer.close()

    # An AF_UNIX path is limited to about 104 bytes, which pytest's `tmp_path` exceeds on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        socket = Path(directory) / "docker.sock"
        config = FaultlineConfig.model_validate(
            {
                "applications": [application(url=f"unix://{socket}").model_dump()],
                "pm_header": {"prefix": "example", "stage": "Ready", "work_type": "Bug"},
                "checkpoint_path": str(Path(directory) / "checkpoint"),
            }
        )

        async def go() -> list[Entry]:
            async with await asyncio.start_unix_server(serve, path=str(socket)):
                async with open_sources(config) as sources:
                    entries = sources["example-app"].errors(config.applications[0], START, ApplicationState())
                    return [entry async for entry in entries]

        assert asyncio.run(go()) == []
    (request,) = requests
    assert request.startswith(b"GET /containers/json?all=true&")
