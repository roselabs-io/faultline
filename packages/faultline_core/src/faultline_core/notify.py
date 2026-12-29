"""ntfy pushes for the tickets faultline opens and the tickets it sees closed.

`Notifier.send` takes one batch (the tickets a `faultline-filer` run or one alert webhook request opened, and the
tickets a run's sweep read from the trackers) and pushes:

- `opened`, once per ticket it opened, while fewer than `digest_after` such pushes were sent in the last
  `digest_minutes`; the further opened tickets are pushed together as one digest when no digest was sent in the last
  `digest_minutes`, else held for a later batch;
- `closed`, once per ticket it recorded as open that a sweep reads as closed.

Within any `digest_minutes`, at most `digest_after` tickets are pushed one by one and one digest is sent, across
batches. The state, the tickets recorded as open, the held tickets and the times of the recent `opened` pushes and
digests, is the JSON file `notifications.json` beside the checkpoint, mode 0600. `faultline-filer` and
`faultline-alerts` both write it, so each batch reads and writes it under `flock` on `notifications.lock` beside it.
An open ticket a sweep reads that is not recorded (a ticket opened before notifications were configured, or reopened
by a person) is recorded without a push. A failed `opened` push is logged and not retried; a failed `closed` push leaves
the ticket recorded as open, so the next sweep pushes it again.

The topic is a secret: it is sent in the request body, not the URL, and is never logged.
"""

import fcntl
import json
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx

from faultline_core.config import NotificationsConfig, TrackerConfig
from faultline_core.filer import iso
from faultline_core.log import log
from faultline_core.trackers import tracker_key, tracker_label
from faultline_core.trackers.base import Issue

TOPIC_VARIABLE = "OPS_NTFY_TOPIC"


@dataclass(frozen=True)
class Ticket:
    """A ticket as a push names it: `key` identifies it across trackers, `label` is `<repository>#<ref>`."""

    key: str
    label: str
    summary: str
    url: str
    open: bool


def ticket(config: TrackerConfig, issue: Issue) -> Ticket:
    return Ticket(
        f"{tracker_key(config)}#{issue.ref}",
        f"{tracker_label(config)}#{issue.ref}",
        " ".join(issue.title.split()),
        issue.url,
        issue.state == "open",
    )


class Notifier:
    def __init__(
        self, client: httpx.AsyncClient, config: NotificationsConfig, topic: str, checkpoint_path: Path
    ) -> None:
        """`client` has the ntfy server as its `base_url`."""
        self._client = client
        self._config = config
        self._topic = topic
        self._state_path = checkpoint_path.with_name("notifications.json")
        self._lock_path = checkpoint_path.with_name("notifications.lock")

    async def send(self, opened: list[Ticket], seen: list[Ticket], now: datetime) -> None:
        """Push the batch's opened tickets and the closures among `seen`, then save the state.

        A state file that cannot be read, decoded or written is logged as a `notify` error and pushes nothing more.
        """
        try:
            with _locked(self._lock_path):
                await self._send(opened, seen, now)
        except (OSError, ValueError, KeyError) as error:
            log("error", error="notify", detail=type(error).__name__)

    async def _send(self, opened: list[Ticket], seen: list[Ticket], now: datetime) -> None:
        recorded, held, pushes, digests = self._load()
        window = timedelta(minutes=self._config.digest_minutes)
        pushes = [instant for instant in pushes if now - instant < window]
        digests = [instant for instant in digests if now - instant < window]
        fresh = {item.key: item for item in opened if item.key not in recorded}
        queue = list({**{item.key: item for item in held}, **fresh}.values())
        recorded.update(fresh)
        room = max(self._config.digest_after - len(pushes), 0)
        for item in queue[:room]:
            await self._push("opened", f"{item.label} {item.summary}", [item.label], item.url)
            pushes.append(now)
        held = queue[room:]
        if held and not digests:
            lines = [f"{len(held)} more tickets opened", *(f"{item.label} {item.summary}" for item in held)]
            await self._push("opened", "\n".join(lines), [item.label for item in held])
            digests.append(now)
            held = []
        for item in seen:
            if item.open:
                recorded.add(item.key)
            elif item.key in recorded and await self._push(
                "closed", f"{item.label} {item.summary}", [item.label], item.url
            ):
                recorded.discard(item.key)
                held = [entry for entry in held if entry.key != item.key]
        self._save(recorded, held, pushes, digests)

    async def _push(self, title: Literal["opened", "closed"], message: str, labels: list[str], url: str = "") -> bool:
        payload = {"topic": self._topic, "title": title, "message": message}
        if url:
            payload["click"] = url
        try:
            response = await self._client.post("", json=payload)
            response.raise_for_status()
        except httpx.HTTPError as error:
            log("error", error="notify", detail=type(error).__name__, tickets=labels)
            return False
        log("pushed", title=title, tickets=labels)
        return True

    def _load(self) -> tuple[set[str], list[Ticket], list[datetime], list[datetime]]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return set(), [], [], []
        return (
            set(data["open"]),
            [Ticket(**item) for item in data["held"]],
            [datetime.fromisoformat(item) for item in data["pushes"]],
            [datetime.fromisoformat(item) for item in data["digests"]],
        )

    def _save(self, recorded: set[str], held: list[Ticket], pushes: list[datetime], digests: list[datetime]) -> None:
        data = {
            "open": sorted(recorded),
            "held": [asdict(item) for item in held],
            "pushes": [iso(instant) for instant in pushes],
            "digests": [iso(instant) for instant in digests],
        }
        temporary = self._state_path.with_name(f"{self._state_path.name}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        temporary.replace(self._state_path)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


@asynccontextmanager
async def open_notifier(notifications: NotificationsConfig, checkpoint_path: Path) -> AsyncIterator[Notifier]:
    """A `Notifier` over a client of the ntfy server, with the topic read from the environment."""
    async with httpx.AsyncClient(base_url=notifications.url, timeout=10) as client:
        yield Notifier(client, notifications, os.environ[TOPIC_VARIABLE], checkpoint_path)
