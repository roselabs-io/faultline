"""The JSON lines adapter against hand-written fixtures in `tests/fixtures/jsonlines/`.

`app.jsonl` holds lines of the shapes a shipper writes, including ones the adapter skips; `unterminated.jsonl` ends
without a newline, as a file does while a line is being written. The file position tests write their files under
`tmp_path` and read them with one checkpoint entry, as consecutive runs do.
"""

import asyncio
import io
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from faultline_core.checkpoint import ApplicationState, Checkpoint
from faultline_core.config import ApplicationConfig, FaultlineConfig
from faultline_core.entry import Entry
from faultline_core.sources import open_sources
from faultline_core.sources.jsonlines import JsonLines

FIXTURES = Path(__file__).parent.parent / "fixtures" / "jsonlines"
START = datetime(2026, 10, 25, 10, 0, tzinfo=UTC)


def application(**source: object) -> ApplicationConfig:
    return ApplicationConfig(
        name="example-app",
        source={"type": "jsonlines", **source},
        tracker={"type": "github", "repository": "example-owner/example-repository"},
        excerpt_mode="none",
    )


def collect(config: ApplicationConfig, state: ApplicationState | None = None, since: datetime = START) -> list[Entry]:
    async def go() -> list[Entry]:
        return [entry async for entry in JsonLines().errors(config, since, state or ApplicationState())]

    return asyncio.run(go())


def line(message: str, timestamp: str = "2026-10-25T10:00:01Z") -> str:
    return f'{{"timestamp":"{timestamp}","level":"error","message":"{message}"}}\n'


def append(path: Path, *lines: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write("".join(lines))


def bodies(path: Path, state: ApplicationState) -> list[str]:
    """One run's bodies, read from the state's position as `faultline run` reads, each taken entry advancing it."""
    entries = collect(application(path=str(path)), state, state.since(START))
    for entry in entries:
        state.advance(entry.timestamp)
    return [entry.body for entry in entries]


def test_next_run_reads_lines_appended_after_the_position_whatever_their_timestamp(tmp_path: Path) -> None:
    path = tmp_path / "app.jsonl"
    append(path, line("first", "2026-10-25T10:00:05Z"))
    state = ApplicationState()
    assert bodies(path, state) == ["first"]
    append(path, line("late batch", "2026-10-25T10:00:02Z"), line("second", "2026-10-25T10:00:06Z"))
    assert bodies(path, state) == ["late batch", "second"]
    assert bodies(path, state) == []
    assert state.file_position is not None
    assert state.file_position.offset == path.stat().st_size


def test_position_saved_in_the_checkpoint_is_read_from_by_the_next_run(tmp_path: Path) -> None:
    path, saved = tmp_path / "app.jsonl", tmp_path / "checkpoint"
    append(path, line("first"))
    checkpoint = Checkpoint()
    assert bodies(path, checkpoint.state("example-app")) == ["first"]
    checkpoint.save(saved)
    append(path, line("second"))
    assert bodies(path, Checkpoint.load(saved).state("example-app")) == ["second"]


def test_renamed_file_is_read_to_its_end_before_the_new_file(tmp_path: Path) -> None:
    path = tmp_path / "app.jsonl"
    append(path, line("before rotation"))
    state = ApplicationState()
    assert bodies(path, state) == ["before rotation"]
    append(path, line("unread at rotation"))
    path.rename(tmp_path / "app.jsonl.1")
    append(path, line("after rotation"))
    assert bodies(path, state) == ["unread at rotation", "after rotation"]
    append(path, line("next"))
    assert bodies(path, state) == ["next"]


def test_file_truncated_in_place_is_read_from_its_start(tmp_path: Path) -> None:
    path = tmp_path / "app.jsonl"
    append(path, line("one"), line("two"))
    state = ApplicationState()
    assert bodies(path, state) == ["one", "two"]
    path.write_text(line("after truncation"), encoding="utf-8")
    assert bodies(path, state) == ["after truncation"]


def test_unterminated_last_line_is_read_on_the_run_after_it_is_completed(tmp_path: Path) -> None:
    path = tmp_path / "app.jsonl"
    path.write_text(line("partial").rstrip("\n"), encoding="utf-8")
    state = ApplicationState()
    assert bodies(path, state) == []
    append(path, "\n")
    assert bodies(path, state) == ["partial"]


def test_file_entries_map_to_the_entry_model() -> None:
    entries = collect(application(path=str(FIXTURES / "app.jsonl")))
    assert [entry.body for entry in entries] == ["db down", "no zone", "epoch seconds"]
    first = entries[0]
    assert first.timestamp == datetime(2026, 10, 25, 10, 0, 2, 250000, tzinfo=UTC)
    assert (first.severity_number, first.severity_text) == (17, "ERROR")
    assert first.attributes == {"host": "web-1", "code": "500", "route": "/pay"}
    assert first.resource == {"service.name": "example-app", "host.name": "web-1"}
    assert (first.trace_id, first.span_id) == ("abc", "def")
    assert entries[1].timestamp == datetime(2026, 10, 25, 10, 0, 3, tzinfo=UTC)
    assert entries[2].timestamp == datetime.fromtimestamp(1792922404, UTC)
    assert [entry.severity_number for entry in entries] == [17, 21, 21]


@pytest.mark.parametrize(
    ("min_level", "bodies"),
    [
        ("info", ["below level", "db down", "no zone", "epoch seconds"]),
        ("fatal", ["no zone", "epoch seconds"]),
    ],
)
def test_min_level_selects_entries_at_or_above_it(min_level: str, bodies: list[str]) -> None:
    entries = collect(application(path=str(FIXTURES / "app.jsonl"), min_level=min_level))
    assert [entry.body for entry in entries] == bodies


def test_configured_field_names_select_the_mapped_keys(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_text('{"ts":"2026-10-25T10:00:00Z","severity":"error","msg":"boom","level":"info"}\n', encoding="utf-8")
    (entry,) = collect(application(path=str(path), timestamp_field="ts", level_field="severity", message_field="msg"))
    assert (entry.body, entry.severity_text, entry.attributes) == ("boom", "error", {"level": "info"})


def test_file_without_a_final_newline_is_read_up_to_its_last_complete_line() -> None:
    assert collect(application(path=str(FIXTURES / "unterminated.jsonl"))) == []


def test_missing_file_raises() -> None:
    with pytest.raises(FileNotFoundError):
        collect(application(path=str(FIXTURES / "absent.jsonl")))


def test_stdin_is_read_including_an_unterminated_last_line(monkeypatch: pytest.MonkeyPatch) -> None:
    data = (FIXTURES / "unterminated.jsonl").read_bytes()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    (entry,) = collect(application())
    assert entry.body == "unterminated"


def test_query_names_the_input_and_level() -> None:
    assert JsonLines().query(application(path="/var/log/app.jsonl")) == "/var/log/app.jsonl level>=error"
    assert JsonLines().query(application(min_level="warn")) == "stdin level>=warn"


def test_registry_builds_the_adapter_without_a_url(tmp_path: Path) -> None:
    config = FaultlineConfig.model_validate(
        {
            "applications": [application(path="x.jsonl").model_dump()],
            "pm_header": {"prefix": "Faultline", "stage": "Ready", "work_type": "Bug"},
            "checkpoint_path": str(tmp_path / "checkpoint.json"),
        }
    )

    async def go() -> object:
        async with open_sources(config) as sources:
            return sources["example-app"]

    assert isinstance(asyncio.run(go()), JsonLines)
