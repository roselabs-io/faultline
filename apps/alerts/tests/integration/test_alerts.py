"""Grafana alert intake: `Intake`'s app driven over HTTP, with GitHub and ntfy served by httpx.MockTransport.

`webhook_firing.json` and `webhook_resolved.json` of `tests/fixtures/grafana/` were recorded from Grafana 12.0.2: one
rule fired, then resolved, and its webhook contact point posted to a local listener.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from faultline_alerts.intake import FIRING_MARKER, RESOLVED_MARKER, Intake, alert_digest
from faultline_core.config import AlertsConfig, NotificationsConfig, PMHeaderConfig
from faultline_core.notify import Notifier
from faultline_core.trackers.github import GitHub, marker

FIXTURES = Path(__file__).parent.parent / "fixtures" / "grafana"
LABELS = {"alertname": "root-disk-over-85", "grafana_folder": "box", "instance": "box-1"}
DIGEST = alert_digest(LABELS)
SECRET = "example-secret"
CONFIG = AlertsConfig(tracker={"type": "github", "repository": "acme/infra"})
PM_HEADER = PMHeaderConfig(prefix="infra", stage="Ready", work_type="Bug")
SINCE = "Firing since: 2026-11-12T14:28:40Z"


def webhook(name: str) -> bytes:
    return (FIXTURES / f"webhook_{name}.json").read_bytes()


class GitHubFake:
    """Serves the issues given for the alert's search and their comments; records the requests that write."""

    def __init__(self, issues: list[dict], comments: list[str]) -> None:
        self.issues = issues
        self.comments = [
            {"id": number, "body": body, "created_at": "2026-11-12T14:30:00Z"} for number, body in enumerate(comments)
        ]
        self.writes: list[tuple[str, str, dict]] = []
        self.requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        assert request.headers["authorization"] == "Bearer test-token"
        if request.method == "GET" and request.url.path == "/search/issues":
            assert DIGEST in request.url.params["q"]
            return httpx.Response(200, json={"total_count": len(self.issues), "items": self.issues})
        if request.method == "GET" and request.url.path.endswith("/comments"):
            return httpx.Response(200, json=self.comments)
        body = json.loads(request.content)
        self.writes.append((request.method, request.url.path, body))
        if request.url.path.endswith("/comments"):
            return httpx.Response(201, json={"id": 99, **body, "created_at": "2026-11-12T14:31:00Z"})
        return httpx.Response(201, json={"number": 70, "state": "open", "created_at": "2026-11-12T14:31:00Z", **body})


def issue(number: int, state: str, body: str) -> dict:
    return {
        "number": number,
        "state": state,
        "title": "root-disk-over-85: Root disk above 85%",
        "body": f"{body}\n\n{marker(DIGEST)}",
        "created_at": "2026-11-12T14:28:50Z",
    }


async def post(github: GitHubFake, content: bytes, tmp_path: Path, authorization: str | bytes = f"Bearer {SECRET}"):
    pushes: list[dict] = []

    def ntfy(request: httpx.Request) -> httpx.Response:
        pushes.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(github), base_url="https://api.github.com") as github_client,
        httpx.AsyncClient(transport=httpx.MockTransport(ntfy), base_url="https://ntfy.example.invalid") as ntfy_client,
    ):
        notifier = Notifier(ntfy_client, NotificationsConfig(), "example-topic", tmp_path / "checkpoint.json")
        intake = Intake(CONFIG, PM_HEADER, GitHub(github_client, "test-token", "acme/infra"), SECRET, notifier)
        transport = httpx.ASGITransport(app=intake.app())
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            response = await client.post("/alerts", content=content, headers={"Authorization": authorization})
    return response, pushes


def test_a_firing_alert_without_a_ticket_opens_one_with_the_pm_header_and_pushes_it(tmp_path, capsys):
    github = GitHubFake([issue(69, "closed", f"Alert: root-disk-over-85\n{SINCE}")], [])

    response, pushes = asyncio.run(post(github, webhook("firing"), tmp_path))

    assert response.status_code == 200
    [(method, path, body)] = github.writes
    assert (method, path) == ("POST", "/repos/acme/infra/issues")
    assert body["title"] == "root-disk-over-85: Root disk above 85%"
    assert body["body"].startswith("<!-- infra-pm\nstage: Ready\npriority: P1\nwork_type: Bug\n-->\n\n")
    for line in (SINCE, "Summary: Root disk above 85%", "- instance=box-1", "Values: [ var='A' labels={} value=91 ]"):
        assert line in body["body"]
    assert "Previous issue for this alert: https://github.com/acme/infra/issues/69" in body["body"]
    assert body["body"].endswith(marker(DIGEST))
    assert pushes == [
        {
            "topic": "example-topic",
            "title": "opened",
            "message": "acme/infra#70 root-disk-over-85: Root disk above 85%",
            "click": "https://github.com/acme/infra/issues/70",
        }
    ]
    assert "example-topic" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("payload", "body", "comments", "comment"),
    [
        (
            "firing",
            "Firing since: 2026-11-12T10:00:00Z",
            [],
            [
                FIRING_MARKER,
                SINCE,
                "Summary: Root disk above 85%",
                "Description: The root filesystem is above 85% full.",
            ],
        ),
        ("firing", SINCE, [], None),
        ("firing", "Firing since: 2026-11-12T10:00:00Z", [f"{FIRING_MARKER}\n{SINCE}"], None),
        ("resolved", SINCE, [], [RESOLVED_MARKER, "Resolved: 2026-11-12T14:29:30Z", SINCE]),
        ("resolved", SINCE, [f"{RESOLVED_MARKER}\nResolved: 2026-11-12T14:29:30Z\n{SINCE}"], None),
    ],
)
def test_an_alert_with_an_open_ticket_comments_once_per_episode_and_leaves_it_open(
    tmp_path, payload, body, comments, comment
):
    github = GitHubFake([issue(69, "open", body)], comments)

    response, pushes = asyncio.run(post(github, webhook(payload), tmp_path))

    assert response.status_code == 200
    assert not pushes
    if comment is None:
        assert not github.writes
        return
    assert github.writes == [("POST", "/repos/acme/infra/issues/69/comments", {"body": "\n".join(comment)})]


def test_a_resolved_alert_without_an_open_ticket_writes_nothing(tmp_path):
    github = GitHubFake([issue(69, "closed", SINCE)], [])

    response, pushes = asyncio.run(post(github, webhook("resolved"), tmp_path))

    assert response.status_code == 200
    assert not github.writes and not pushes


@pytest.mark.parametrize(
    ("content", "authorization", "status"),
    [
        (webhook("firing"), "Bearer wrong", 401),
        (webhook("firing"), "", 401),
        (webhook("firing"), "Bearer \u00e9secret".encode("latin-1"), 401),
        (b"not json", f"Bearer {SECRET}", 400),
        (b'{"alerts": [{"status": "pending"}]}', f"Bearer {SECRET}", 400),
    ],
)
def test_a_request_without_the_secret_or_a_webhook_body_reaches_no_tracker(
    tmp_path, capsys, content, authorization, status
):
    github = GitHubFake([], [])

    response, pushes = asyncio.run(post(github, content, tmp_path, authorization))

    assert response.status_code == status
    assert github.requests == 0 and not pushes
    assert json.loads(capsys.readouterr().out) == {"event": "rejected", "status": status}


def test_a_tracker_failure_answers_502(tmp_path, capsys):
    response, pushes = asyncio.run(post(lambda request: httpx.Response(503), webhook("firing"), tmp_path))

    assert response.status_code == 502
    assert not pushes
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
        "event": "error",
        "error": "tracker",
        "detail": "HTTPStatusError",
    }
