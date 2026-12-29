"""The Asana adapter against responses shaped as Asana's API reference documents them.

The files of `tests/fixtures/asana/` were written from the reference (`GET /projects/{gid}/tasks`,
`GET /tasks/{gid}/stories`, pagination by `next_page.offset`); they were not recorded from a live workspace,
because recording needs an Asana account and token. Behaviour that only a live workspace shows, such as whether
the task listing includes completed tasks, is not covered.
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path

import httpx

from faultline_core.trackers.asana import Asana
from faultline_core.trackers.base import NewIssue

FIXTURES = Path(__file__).parent.parent / "fixtures" / "asana"
FINGERPRINT = "0123456789abcdef"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def call(handler: httpx.MockTransport | object, method: str, *args: object, section: str | None = None) -> object:
    transport = handler if isinstance(handler, httpx.MockTransport) else httpx.MockTransport(handler)  # type: ignore[arg-type]

    async def go() -> object:
        async with httpx.AsyncClient(base_url="https://app.asana.com/api/1.0", transport=transport) as client:
            return await getattr(Asana(client, "test-token", "1200000000000001", section), method)(*args)

    return asyncio.run(go())


def listing(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = "tasks_page2" if request.url.params.get("offset") else "tasks_page1"
        return httpx.Response(200, json=fixture(page))

    return httpx.MockTransport(handler)


def test_find_follows_next_page_and_returns_issues_with_the_fingerprint_newest_first() -> None:
    requests: list[httpx.Request] = []
    issues = call(listing(requests), "find", FINGERPRINT)
    assert [(issue.ref, issue.state, issue.body) for issue in issues] == [  # type: ignore[attr-defined]
        ("1200000000000101", "open", "details"),
        ("1200000000000102", "closed", "older"),
    ]
    assert [request.url.path for request in requests] == ["/api/1.0/projects/1200000000000001/tasks"] * 2
    assert requests[1].url.params["offset"] == "eyJ0eXAiOiJKV1QifQ"
    assert requests[0].headers["Authorization"] == "Bearer test-token"


def test_incidents_skip_tasks_without_the_marker_as_last_line() -> None:
    issues = call(listing([]), "incidents")
    assert [issue.ref for issue in issues] == ["1200000000000104", "1200000000000101", "1200000000000102"]  # type: ignore[attr-defined]


def test_with_a_section_the_project_is_still_listed() -> None:
    requests: list[httpx.Request] = []
    call(listing(requests), "incidents", section="1200000000000009")
    assert requests[0].url.path == "/api/1.0/projects/1200000000000001/tasks"


def test_create_posts_the_task_to_the_project_with_the_marker_and_returns_it_without_it() -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        data = sent[0]["data"]
        task = {**data, "gid": "1200000000000300", "completed": False, "created_at": "2026-10-25T11:00:00.000Z"}
        return httpx.Response(201, json={"data": {**task, "permalink_url": "https://app.asana.com/0/1/1200000000000300"}})

    issue = call(handler, "create", NewIssue("shop: ValueError", "details", FINGERPRINT))
    assert sent[0]["data"]["notes"] == f"details\n\n<!-- faultline fingerprint: {FINGERPRINT} -->"
    assert sent[0]["data"]["projects"] == ["1200000000000001"]
    assert (issue.ref, issue.state, issue.body) == ("1200000000000300", "open", "details")  # type: ignore[attr-defined]
    assert issue.url == "https://app.asana.com/0/1/1200000000000300"  # type: ignore[attr-defined]


def test_create_in_a_section_sends_the_membership() -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        task = {**sent[0]["data"], "gid": "1", "completed": False, "created_at": "2026-10-25T11:00:00.000Z"}
        return httpx.Response(201, json={"data": {**task, "permalink_url": "u"}})

    call(handler, "create", NewIssue("t", "b", FINGERPRINT), section="1200000000000009")
    assert sent[0]["data"]["memberships"] == [{"project": "1200000000000001", "section": "1200000000000009"}]
    assert "projects" not in sent[0]["data"]


def test_comments_are_the_comment_added_stories() -> None:
    comments = call(httpx.MockTransport(lambda request: httpx.Response(200, json=fixture("stories"))), "comments", "7")
    assert [(comment.id, comment.created_at) for comment in comments] == [  # type: ignore[attr-defined]
        ("1200000000000201", datetime.fromisoformat("2026-10-21T10:00:00.000Z")),
        ("1200000000000203", datetime.fromisoformat("2026-10-22T10:00:00.000Z")),
    ]


def test_comment_and_edit_write_story_text() -> None:
    seen: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"data": {}})

    call(handler, "comment", "7", "hello")
    call(handler, "edit_comment", "7", "201", "edited")
    assert seen == [
        ("POST", "/api/1.0/tasks/7/stories", {"data": {"text": "hello"}}),
        ("PUT", "/api/1.0/stories/201", {"data": {"text": "edited"}}),
    ]


def test_a_failed_response_raises() -> None:
    try:
        call(httpx.MockTransport(lambda request: httpx.Response(401, json={"errors": []})), "incidents")
    except httpx.HTTPStatusError as error:
        assert error.response.status_code == 401
    else:
        raise AssertionError("expected HTTPStatusError")
