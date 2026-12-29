"""The journald adapter against a `journalctl` on `PATH`.

`tests/fixtures/journald/errors.jsonl` is written by hand in the format `journalctl -o json` documents
(systemd.journal-fields(7), journalctl(1)); it is not a recording, because no journal was available where the
test was written. A stand-in `journalctl` script records its arguments and prints the fixture.
"""

import asyncio
import json
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig
from faultline_core.entry import Entry
from faultline_core.sources.journald import Journald

FIXTURE = Path(__file__).parent.parent / "fixtures" / "journald" / "errors.jsonl"
START = datetime(2026, 10, 25, 10, 0, tzinfo=UTC)


def application(**source: str) -> ApplicationConfig:
    return ApplicationConfig(
        name="example-app",
        source={"type": "journald", "unit": "example-app.service", **source},
        tracker={"type": "github", "repository": "example-owner/example-repository"},
        excerpt_mode="none",
    )


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    arguments = tmp_path / "arguments"
    script = tmp_path / "bin" / "journalctl"
    script.parent.mkdir()
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {arguments}\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(script.parent))
    return arguments


def collect(config: ApplicationConfig, state: ApplicationState | None = None) -> list[Entry]:
    async def go() -> list[Entry]:
        return [entry async for entry in Journald().errors(config, START, state or ApplicationState())]

    return asyncio.run(go())


def test_command_selects_the_unit_the_level_and_the_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    arguments = install(tmp_path, monkeypatch, f"/bin/cat {FIXTURE}")
    collect(application(level="warning"))
    assert arguments.read_text().split("\n")[:-1] == [
        "-o", "json", "--all", "--no-pager", "--utc", "-u", "example-app.service", "--priority", "warning",
        "--since", "2026-10-25 10:00:00.000000 UTC",
    ]  # fmt: skip


def test_cursor_of_the_last_entry_is_kept_and_replaces_since_on_the_next_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arguments = install(tmp_path, monkeypatch, f"/bin/cat {FIXTURE}")
    state = ApplicationState()
    collect(application(), state)
    assert state.journal_cursor == "s=a;i=3;b=b;m=1;t=1;x=1"
    assert "--since" in arguments.read_text().split("\n")

    collect(application(), state)
    command = arguments.read_text().split("\n")[:-1]
    assert command[-2:] == ["--after-cursor", "s=a;i=3;b=b;m=1;t=1;x=1"]
    assert "--since" not in command


def test_entries_map_priority_message_and_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(tmp_path, monkeypatch, f"/bin/cat {FIXTURE}")
    first, second, third = collect(application())
    assert first.timestamp == datetime(2026, 10, 25, 10, 0, 1, 123456, tzinfo=UTC)
    assert (first.severity_number, first.severity_text, first.body) == (17, "err", "database connection refused")
    assert first.resource == {"service.name": "example-app.service", "host.name": "box"}
    assert first.attributes["_PID"] == "812"
    assert "MESSAGE" not in first.attributes
    assert (second.severity_number, second.severity_text, second.body) == (22, "crit", "crash �")
    assert (third.severity_number, third.body, third.resource) == (24, "", {"service.name": "example-app.service"})


def test_cursor_is_not_an_attribute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(tmp_path, monkeypatch, f"/bin/cat {FIXTURE}")
    assert all("__CURSOR" not in entry.attributes for entry in collect(application()))


def test_a_line_over_the_default_stream_limit_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    message = "x" * 100_000
    output = tmp_path / "long.jsonl"
    output.write_text(json.dumps({"__REALTIME_TIMESTAMP": "1792922401123456", "PRIORITY": "3", "MESSAGE": message}))
    install(tmp_path, monkeypatch, f"/bin/cat {output}")
    (entry,) = collect(application())
    assert entry.body == message


def test_nonzero_exit_raises_with_the_standard_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(tmp_path, monkeypatch, "echo 'no journal access' >&2; exit 1")
    with pytest.raises(OSError, match="exited 1: no journal access"):
        collect(application())


def test_query_is_the_command_without_the_start() -> None:
    assert Journald().query(application()) == (
        "journalctl -o json --all --no-pager --utc -u example-app.service --priority err"
    )
