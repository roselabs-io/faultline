"""The intake tracker against answers written from the contract in `docs/trackers.md`, not recorded from a service.

The handler checks the request the adapter sends and answers as the contract states.
"""

import asyncio
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from faultline_core.checkpoint import Checkpoint
from faultline_core.config import IntakeConfig, PMHeaderConfig, load_config
from faultline_core.filer import Occurrences, file_issue, report_suppressed
from faultline_core.fingerprint import Fingerprint
from faultline_core.trackers import missing_credentials, open_trackers
from faultline_core.trackers.base import NewIssue
from faultline_core.trackers.intake import Intake

API = "https://intake.example.invalid/tickets"
DIGEST = "0123456789abcdef"
FINGERPRINT = Fingerprint(DIGEST, "shop", "ValueError", "bad <n>", "")
PM_HEADER = PMHeaderConfig(prefix="faultline", stage="Ready", work_type="Bug")
NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
OCCURRENCES = Occurrences(
    count=3,
    first_seen=datetime(2026, 10, 25, 11, 0, tzinfo=UTC),
    last_seen=datetime(2026, 10, 25, 11, 50, tzinfo=UTC),
    entries=["bad 42"],
)


def settings(**extra: object) -> IntakeConfig:
    return IntakeConfig(type="intake", url=API, project="example-project", token_env="UNUSED", **extra)


def call(
    handler: httpx.MockTransport | object, method: str, *args: object, **extra: object
) -> object:
    transport = handler if isinstance(handler, httpx.MockTransport) else httpx.MockTransport(handler)  # type: ignore[arg-type]

    async def go() -> object:
        async with httpx.AsyncClient(base_url=API, transport=transport) as client:
            return await getattr(Intake(client, "test-token", settings(**extra)), method)(*args)

    return asyncio.run(go())


def ticket_handler(replies: list[tuple[int, dict]], posted: list[dict]) -> httpx.MockTransport:
    """A handler that answers the create route with `replies` in order and records the bodies it reads in `posted`."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-token"
        assert request.url.path == "/tickets"
        posted.append(json.loads(request.content))
        status, payload = replies.pop(0)
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler)


def test_create_posts_the_ticket_with_the_fingerprint_as_external_key() -> None:
    posted: list[dict] = []
    handler = ticket_handler([(201, {"number": 42, "action": "created"})], posted)
    issue = call(
        handler,
        "create",
        NewIssue("shop: ValueError", "details", DIGEST),
        metadata={"stage": "Ready", "priority": "P1", "work_type": "Bug", "paths": "packages/**"},
    )
    assert posted == [
        {
            "project": "example-project",
            "title": "shop: ValueError",
            "body": "details",
            "external_key": DIGEST,
            "metadata": {"stage": "Ready", "priority": "P1", "work_type": "Bug", "paths": "packages/**"},
        }
    ]
    assert (issue.ref, issue.state, issue.title, issue.body, issue.fingerprint) == (  # type: ignore[attr-defined]
        "42",
        "open",
        "shop: ValueError",
        "details",
        DIGEST,
    )
    assert issue.created_at.tzinfo is not None  # type: ignore[attr-defined]


def test_body_suffix_is_appended_to_the_body_sent_and_not_to_the_issue_returned() -> None:
    posted: list[dict] = []
    handler = ticket_handler([(201, {"number": 42, "action": "created"})], posted)
    issue = call(
        handler, "create", NewIssue("shop: ValueError", "details", DIGEST), body_suffix="## Dependencies\n\nNone.\n"
    )
    assert posted[0]["body"] == "details\n\n## Dependencies\n\nNone."
    assert issue.body == "details"  # type: ignore[attr-defined]


def test_the_create_or_comment_answer_gives_the_ticket_number_as_ref_for_both_actions() -> None:
    posted: list[dict] = []
    handler = ticket_handler(
        [(201, {"number": 42, "action": "created"}), (200, {"number": 42, "action": "commented"})], posted
    )
    first = call(handler, "create", NewIssue("shop: ValueError", "details", DIGEST))
    second = call(handler, "create", NewIssue("shop: ValueError", "details", DIGEST))
    assert [(issue.ref, issue.state) for issue in (first, second)] == [  # type: ignore[attr-defined]
        ("42", "open"),
        ("42", "open"),
    ]
    assert len(posted) == 2


def test_comment_posts_to_the_comment_route_of_the_ticket() -> None:
    seen: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(201, json={"number": 42, "action": "commented"})

    call(httpx.MockTransport(handler), "comment", "42", "new occurrences")
    assert seen == [("POST", "/tickets/42/comments", {"body": "new occurrences"})]


def test_the_filer_files_every_time_through_create_and_the_api_dedups_it() -> None:
    posted: list[dict] = []
    handler = ticket_handler(
        [(201, {"number": 42, "action": "created"}), (200, {"number": 42, "action": "commented"})], posted
    )

    async def go() -> object:
        async with httpx.AsyncClient(base_url=API, transport=handler) as client:
            tracker = Intake(client, "test-token", settings())
            checkpoint = Checkpoint()
            first = await file_issue(
                tracker, FINGERPRINT, OCCURRENCES, 'app:"shop" level:error', "none",
                PM_HEADER, "P1", timedelta(hours=1), NOW, checkpoint, 5,
            )  # fmt: skip
            second = await file_issue(
                tracker, FINGERPRINT, OCCURRENCES, 'app:"shop" level:error', "none",
                PM_HEADER, "P1", timedelta(hours=1), NOW, checkpoint, 5,
            )  # fmt: skip
            return first, second

    first, second = asyncio.run(go())
    assert (first.action, first.ref) == ("created", "42")  # type: ignore[attr-defined]
    assert (second.action, second.ref) == ("created", "42")  # type: ignore[attr-defined]
    assert [body["external_key"] for body in posted] == [DIGEST, DIGEST]


def test_a_suppressed_filing_stays_in_the_checkpoint_when_the_api_reads_no_ticket() -> None:
    posted: list[dict] = []
    handler = ticket_handler([(201, {"number": 42, "action": "created"})], posted)

    async def go() -> object:
        async with httpx.AsyncClient(base_url=API, transport=handler) as client:
            tracker = Intake(client, "test-token", settings())
            checkpoint = Checkpoint()
            first = await file_issue(
                tracker, FINGERPRINT, OCCURRENCES, 'app:"shop" level:error', "none",
                PM_HEADER, "P1", timedelta(hours=1), NOW, checkpoint, 1,
            )  # fmt: skip
            second = await file_issue(
                tracker, FINGERPRINT, OCCURRENCES, 'app:"shop" level:error', "none",
                PM_HEADER, "P1", timedelta(hours=1), NOW, checkpoint, 1,
            )  # fmt: skip
            summary = await report_suppressed(tracker, checkpoint, "shop", NOW)
            return first, second, summary

    first, second, summary = asyncio.run(go())
    assert (first.action, first.ref) == ("created", "42")  # type: ignore[attr-defined]
    assert (second.action, second.ref) == ("suppressed", None)  # type: ignore[attr-defined]
    assert summary is None
    assert len(posted) == 1


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_a_failed_response_raises_on_create_and_comment(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "refused"})

    with pytest.raises(httpx.HTTPStatusError) as created:
        call(httpx.MockTransport(handler), "create", NewIssue("shop: ValueError", "details", DIGEST))
    assert created.value.response.status_code == status
    with pytest.raises(httpx.HTTPStatusError) as commented:
        call(httpx.MockTransport(handler), "comment", "42", "text")
    assert commented.value.response.status_code == status


def test_the_token_reaches_the_request_and_nothing_written_holds_it() -> None:
    seen: list[httpx.Request] = []
    out, err = io.StringIO(), io.StringIO()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"number": 42, "action": "created"})

    with redirect_stdout(out), redirect_stderr(err):
        call(httpx.MockTransport(handler), "create", NewIssue("shop: ValueError", "details", DIGEST))
    assert seen[0].headers["authorization"] == "Bearer test-token"
    assert "test-token" not in out.getvalue() + err.getvalue()


def test_registry_builds_the_intake_tracker_from_its_config_and_variable(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "log_store_url: http://localhost:9428\n"
        "applications:\n"
        "  - name: shop\n"
        "    log_field: app\n"
        "    log_value: shop\n"
        "    excerpt_mode: none\n"
        "    tracker:\n"
        "      type: intake\n"
        "      url: 'https://intake.example.invalid/tickets/'\n"
        "      project: example-project\n"
        "      token_env: FAULTLINE_INTAKE_TOKEN\n"
        "      metadata: {stage: Ready}\n"
        "pm_header: {prefix: faultline, stage: Ready, work_type: Bug}\n"
        f"checkpoint_path: {tmp_path / 'checkpoint.json'}\n"
    )
    loaded = load_config(path)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"number": 42, "action": "created"})

    async def go() -> None:
        async with open_trackers(
            loaded, {"FAULTLINE_INTAKE_TOKEN": "secret"}, httpx.MockTransport(handler)
        ) as trackers:
            await trackers["shop"].create(NewIssue("shop: ValueError", "details", DIGEST))

    assert missing_credentials(loaded, {}) == ["FAULTLINE_INTAKE_TOKEN"]
    asyncio.run(go())

    assert str(seen[0].url) == "https://intake.example.invalid/tickets"
    assert seen[0].headers["authorization"] == "Bearer secret"
    assert json.loads(seen[0].content)["metadata"] == {"stage": "Ready"}