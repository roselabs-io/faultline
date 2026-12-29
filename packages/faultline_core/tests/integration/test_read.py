"""The run's read from the checkpoint through the source registry, against recorded VictoriaLogs responses.

The responses are `tests/fixtures/victorialogs/query_errors.ndjson`, described in `test_victorialogs.py`.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from faultline_core.checkpoint import Checkpoint
from faultline_core.config import ApplicationConfig, FaultlineConfig, PMHeaderConfig
from faultline_core.entry import Entry
from faultline_core.read import Handler, read_since_checkpoint
from faultline_core.sources import open_sources

RECORDED = Path(__file__).parent.parent / "fixtures" / "victorialogs" / "query_errors.ndjson"
START = datetime(2026, 10, 25, 10, 0, tzinfo=UTC)


def application(name: str) -> ApplicationConfig:
    return ApplicationConfig(
        name=name,
        source={
            "type": "victorialogs",
            "url": "http://logs.example.invalid",
            "log_field": "CONTAINER_NAME",
            "log_value": name,
        },
        tracker={"type": "github", "repository": "example-owner/example-repository"},
        excerpt_mode="none",
    )


CONFIG_APPLICATIONS = [application("example-app"), application("example-worker")]


def config(tmp_path: Path) -> FaultlineConfig:
    return FaultlineConfig(
        applications=CONFIG_APPLICATIONS,
        pm_header=PMHeaderConfig(prefix="example", stage="Ready", work_type="Bug"),
        checkpoint_path=str(tmp_path / "checkpoint"),
    )


def log_store(starts: dict[str, str], worker: httpx.Response | None = None) -> httpx.MockTransport:
    """`example-app` answers with the recorded entries and `example-worker` with `worker`, or no entries."""

    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        application = "example-worker" if '"example-worker"' in form["query"][0] else "example-app"
        starts[application] = form["start"][0]
        if application == "example-app":
            return httpx.Response(200, content=RECORDED.read_bytes())
        return worker or httpx.Response(200, content=b"")

    return httpx.MockTransport(handler)


def read(
    settings: FaultlineConfig, transport: httpx.MockTransport, handle: Handler | None = None, now: datetime = START
) -> dict[str, list[Entry]]:
    seen: dict[str, list[Entry]] = {}

    async def collect(application: ApplicationConfig, entries: AsyncIterator[Entry], checkpoint: Checkpoint) -> None:
        seen[application.name] = [entry async for entry in entries]

    async def go() -> None:
        async with open_sources(settings, transport) as sources:
            await read_since_checkpoint(settings, sources, handle or collect, now)

    asyncio.run(go())
    return seen


def test_a_completed_run_saves_each_position_and_the_next_run_starts_after_the_latest_entry(tmp_path: Path) -> None:
    settings = config(tmp_path)
    starts: dict[str, str] = {}
    seen = read(settings, log_store(starts))
    assert [len(seen[name]) for name in ("example-app", "example-worker")] == [3, 0]
    assert starts == {"example-app": "2026-10-25T09:00:00.000000Z", "example-worker": "2026-10-25T09:00:00.000000Z"}
    saved = Checkpoint.load(settings.checkpoint_path)
    assert saved.state("example-app").processed_until == datetime(2026, 10, 25, 10, 20, 0, 1, tzinfo=UTC)
    assert saved.state("example-worker").processed_until == datetime(2026, 10, 25, 9, 0, tzinfo=UTC)

    read(settings, log_store(starts), now=START + timedelta(hours=3))
    assert starts == {"example-app": "2026-10-25T10:20:00.000001Z", "example-worker": "2026-10-25T09:00:00.000000Z"}


async def failing_handle(
    application: ApplicationConfig, entries: AsyncIterator[Entry], checkpoint: Checkpoint
) -> None:
    async for _ in entries:
        raise RuntimeError("filing failed")


@pytest.mark.parametrize(
    ("worker", "handle", "error"),
    [
        (httpx.Response(500), None, httpx.HTTPStatusError),
        (None, failing_handle, RuntimeError),
    ],
    ids=["log store error on the second application", "handler error"],
)
def test_an_interrupted_run_leaves_the_checkpoint_file_as_it_was(
    tmp_path: Path, worker: httpx.Response | None, handle: Handler | None, error: type[Exception]
) -> None:
    settings = config(tmp_path)
    before = Checkpoint()
    before.state("example-app").advance(datetime(2026, 10, 25, 9, 30, tzinfo=UTC))
    before.save(settings.checkpoint_path)
    saved = settings.checkpoint_path.read_bytes()

    with pytest.raises(error):
        read(settings, log_store({}, worker), handle)
    assert settings.checkpoint_path.read_bytes() == saved
