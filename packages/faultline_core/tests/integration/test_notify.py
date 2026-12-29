"""ntfy pushes through `Notifier`, its state file in a temporary directory and ntfy served by httpx.MockTransport."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx

from faultline_core.config import NotificationsConfig
from faultline_core.notify import Notifier, Ticket

NOW = datetime(2026, 11, 12, 15, 0, tzinfo=UTC)
TOPIC = "example-topic"


def ticket(number: int, open: bool = True) -> Ticket:
    return Ticket(
        f"github:acme/infra#{number}",
        f"acme/infra#{number}",
        f"disk {number}",
        f"https://github.com/acme/infra/issues/{number}",
        open,
    )


class Ntfy:
    def __init__(self, tmp_path, digest_after: int = 2) -> None:
        self.pushes: list[dict] = []
        self.failing = False
        self.config = NotificationsConfig(digest_after=digest_after, digest_minutes=10)
        self.checkpoint = tmp_path / "checkpoint.json"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.failing:
            return httpx.Response(503)
        self.pushes.append(json.loads(request.content))
        return httpx.Response(200, json={})

    def send(self, opened: list[Ticket], seen: list[Ticket], now: datetime = NOW) -> list[dict]:
        before = len(self.pushes)

        async def run() -> None:
            transport = httpx.MockTransport(self)
            async with httpx.AsyncClient(transport=transport, base_url="https://ntfy.example.invalid") as client:
                await Notifier(client, self.config, TOPIC, self.checkpoint).send(opened, seen, now)

        asyncio.run(run())
        return self.pushes[before:]


def test_opened_pushes_are_limited_to_the_threshold_and_one_digest_per_window(tmp_path):
    ntfy = Ntfy(tmp_path)

    first = ntfy.send([ticket(1), ticket(2), ticket(3)], [])
    within = [ntfy.send([ticket(number)], [], NOW + timedelta(minutes=number + 2)) for number in (4, 5, 6)]
    closed = ntfy.send([], [ticket(6, open=False)], NOW + timedelta(minutes=9))
    after = ntfy.send([ticket(7)], [], NOW + timedelta(minutes=10))

    assert first[:2] == [
        {
            "topic": TOPIC,
            "title": "opened",
            "message": f"acme/infra#{number} disk {number}",
            "click": f"https://github.com/acme/infra/issues/{number}",
        }
        for number in (1, 2)
    ]
    assert first[2:] == [{"topic": TOPIC, "title": "opened", "message": "1 more tickets opened\nacme/infra#3 disk 3"}]
    assert within == [[], [], []]
    assert [push["title"] for push in closed] == ["closed"]
    assert [push["message"] for push in after] == [
        "acme/infra#4 disk 4",
        "acme/infra#5 disk 5",
        "1 more tickets opened\nacme/infra#7 disk 7",
    ]


def test_each_ticket_is_pushed_once_per_state_change(tmp_path):
    ntfy = Ntfy(tmp_path, digest_after=5)

    assert len(ntfy.send([ticket(1)], [])) == 1
    assert ntfy.send([ticket(1)], [ticket(1)]) == []
    assert ntfy.send([], [ticket(9)]) == []
    closed = ntfy.send([], [ticket(1, open=False), ticket(9, open=False), ticket(8, open=False)])
    again = ntfy.send([], [ticket(1, open=False), ticket(9, open=False)])

    assert [(push["title"], push["message"]) for push in closed] == [
        ("closed", "acme/infra#1 disk 1"),
        ("closed", "acme/infra#9 disk 9"),
    ]
    assert again == []
    assert json.loads((tmp_path / "notifications.json").read_text())["open"] == []
    assert (tmp_path / "notifications.json").stat().st_mode & 0o777 == 0o600


def test_a_failed_closed_push_is_pushed_again_by_the_next_sweep(tmp_path, capsys):
    ntfy = Ntfy(tmp_path)
    ntfy.send([], [ticket(1)])
    ntfy.failing = True

    assert ntfy.send([], [ticket(1, open=False)]) == []
    ntfy.failing = False
    assert [push["title"] for push in ntfy.send([], [ticket(1, open=False)])] == ["closed"]

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {"event": "error", "error": "notify", "detail": "HTTPStatusError", "tickets": ["acme/infra#1"]} in events
    assert {"event": "pushed", "title": "closed", "tickets": ["acme/infra#1"]} in events


def test_an_unreadable_state_file_is_logged_and_pushes_nothing(tmp_path, capsys):
    ntfy = Ntfy(tmp_path)
    (tmp_path / "notifications.json").write_text("not json")

    assert ntfy.send([ticket(1)], []) == []

    output = capsys.readouterr().out
    assert json.loads(output) == {"event": "error", "error": "notify", "detail": "JSONDecodeError"}
    assert TOPIC not in output
