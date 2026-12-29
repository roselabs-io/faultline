"""Checkpoint file: the per-application rate-cap state that persists between runs.

The file is JSON. For each application it holds the start of the current one-hour window, the number of issues
created in it, the fingerprints and occurrences suppressed by the cap that no comment has reported yet, and the
time of the last summary comment, `processed_until`, the instant from which the next run reads log entries, and
`file_position`, the inode and byte offset a JSON lines source reads its file from, and `journal_cursor`, the
`__CURSOR` of the last journal entry the journald source read.
A window starts with the first issue created after the previous window ended and
lasts one hour. A summary is due once per window: when none was posted since the window started, or when the
window has ended.

`processed_until` is set in memory by `advance`, and by `faultline_core.read.read_since_checkpoint` to the start of a
first read; `file_position` is set in memory by the JSON lines source and `journal_cursor` by the journald source.
They reach the file only when the caller saves, which `faultline-filer` and `read_since_checkpoint` do after a run
completes. A file without one of these fields (written before it existed) reads it as unset.
"""

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

WINDOW = timedelta(hours=1)
FIRST_RUN_LOOKBACK = timedelta(hours=1)
LOG_TIME_UNIT = timedelta(microseconds=1)


@dataclass(frozen=True)
class FilePosition:
    """The end of the last line read from the file whose inode is `inode`, as a byte offset."""

    inode: int
    offset: int


@dataclass
class ApplicationState:
    window_start: datetime | None = None
    issues: int = 0
    suppressed_fingerprints: int = 0
    suppressed_occurrences: int = 0
    summarized_at: datetime | None = None
    processed_until: datetime | None = None
    file_position: FilePosition | None = None
    journal_cursor: str | None = None

    def since(self, now: datetime) -> datetime:
        """The instant to read log entries from: the checkpoint, or one hour before `now` on a first run."""
        return self.processed_until or now - FIRST_RUN_LOOKBACK

    def advance(self, latest_entry: datetime) -> None:
        """Move the read position one microsecond past the latest entry processed, never backwards.

        `datetime` holds microseconds and the log store's timestamps have nanoseconds, so the position is
        past the truncated time of that entry and the next run does not read it again.
        """
        position = latest_entry + LOG_TIME_UNIT
        if self.processed_until is None or position > self.processed_until:
            self.processed_until = position

    def has_room(self, cap: int, now: datetime) -> bool:
        return self._expired(now) or self.issues < cap

    def record_issue(self, now: datetime) -> None:
        if self._expired(now):
            self.window_start, self.issues = now, 0
        self.issues += 1

    def suppress(self, occurrences: int) -> None:
        self.suppressed_fingerprints += 1
        self.suppressed_occurrences += occurrences

    def summary_due(self, now: datetime) -> bool:
        return self._expired(now) or self.summarized_at is None or self.summarized_at < self.window_start

    def record_summary(self, now: datetime) -> None:
        self.suppressed_fingerprints = 0
        self.suppressed_occurrences = 0
        self.summarized_at = now

    def _expired(self, now: datetime) -> bool:
        return self.window_start is None or now - self.window_start >= WINDOW


@dataclass
class Checkpoint:
    applications: dict[str, ApplicationState] = field(default_factory=dict)

    def state(self, application: str) -> ApplicationState:
        return self.applications.setdefault(application, ApplicationState())

    @classmethod
    def load(cls, path: Path) -> "Checkpoint":
        """Read the file; a missing file is an empty checkpoint, an unreadable one raises."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        return cls(
            {
                name: ApplicationState(
                    datetime.fromisoformat(item["window_start"]) if item["window_start"] else None,
                    item["issues"],
                    item["suppressed_fingerprints"],
                    item["suppressed_occurrences"],
                    datetime.fromisoformat(item["summarized_at"]) if item["summarized_at"] else None,
                    datetime.fromisoformat(item["processed_until"]) if item.get("processed_until") else None,
                    FilePosition(**item["file_position"]) if item.get("file_position") else None,
                    item.get("journal_cursor"),
                )
                for name, item in data["applications"].items()
            }
        )

    def save(self, path: Path) -> None:
        """Write the file through a temporary file in the same directory, mode 0600."""
        data = {
            "applications": {
                name: {
                    "window_start": _iso(state.window_start),
                    "issues": state.issues,
                    "suppressed_fingerprints": state.suppressed_fingerprints,
                    "suppressed_occurrences": state.suppressed_occurrences,
                    "summarized_at": _iso(state.summarized_at),
                    "processed_until": _iso(state.processed_until, "microseconds"),
                    "file_position": asdict(state.file_position) if state.file_position else None,
                    "journal_cursor": state.journal_cursor,
                }
                for name, state in self.applications.items()
            }
        }
        temporary = path.with_name(f"{path.name}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        temporary.replace(path)


def _iso(instant: datetime | None, timespec: str = "seconds") -> str | None:
    return instant.astimezone(UTC).isoformat(timespec=timespec).replace("+00:00", "Z") if instant else None
