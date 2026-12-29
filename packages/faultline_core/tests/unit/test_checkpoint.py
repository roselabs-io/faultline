"""The rate-cap window and the checkpoint file."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from faultline_core.checkpoint import Checkpoint

START = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("issues", "elapsed", "room"),
    [
        (4, timedelta(minutes=59), True),
        (5, timedelta(minutes=59), False),
        (5, timedelta(hours=1), True),
    ],
)
def test_window_has_room_until_the_cap_and_resets_after_an_hour(issues: int, elapsed: timedelta, room: bool) -> None:
    state = Checkpoint().state("shop")
    for _ in range(issues):
        state.record_issue(START)
    assert state.has_room(5, START + elapsed) is room


@pytest.mark.parametrize(
    ("summarized", "now", "due"),
    [
        (None, START + timedelta(minutes=30), True),
        (START - timedelta(minutes=10), START + timedelta(minutes=30), True),
        (START + timedelta(minutes=10), START + timedelta(minutes=30), False),
        (START + timedelta(minutes=10), START + timedelta(hours=1), True),
    ],
)
def test_summary_is_due_once_per_window_and_after_it_ends(
    summarized: datetime | None, now: datetime, due: bool
) -> None:
    state = Checkpoint().state("shop")
    state.record_issue(START)
    state.summarized_at = summarized
    assert state.summary_due(now) is due


def test_checkpoint_round_trips_through_a_private_file(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint"
    assert Checkpoint.load(path).applications == {}
    checkpoint = Checkpoint()
    checkpoint.state("shop").record_issue(START)
    checkpoint.state("shop").record_summary(START)
    checkpoint.state("shop").suppress(7)
    checkpoint.state("shop").journal_cursor = "s=a;i=1"
    checkpoint.state("idle")
    checkpoint.save(path)
    loaded = Checkpoint.load(path)
    assert loaded == checkpoint
    assert path.stat().st_mode & 0o777 == 0o600


def test_read_position_only_moves_forward() -> None:
    state = Checkpoint().state("shop")
    state.advance(START)
    state.advance(START - timedelta(minutes=5))
    assert state.since(START + timedelta(hours=3)) == START + timedelta(microseconds=1)


def test_file_written_before_the_read_position_existed_loads_with_it_unset(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint"
    checkpoint = Checkpoint()
    checkpoint.state("shop").record_issue(START)
    checkpoint.save(path)
    legacy = json.loads(path.read_text())
    del legacy["applications"]["shop"]["processed_until"]
    del legacy["applications"]["shop"]["journal_cursor"]
    path.write_text(json.dumps(legacy))
    loaded = Checkpoint.load(path).state("shop")
    assert (loaded.processed_until, loaded.journal_cursor) == (None, None)
