"""Filing a fingerprint through the GitHub client, served by httpx.MockTransport.

The fixtures of `tests/fixtures/github/*.json` are written in the shape of the recorded responses of
`tests/fixtures/github/recorded/` (`test_github.py`), with the bodies, states and times each case needs.
"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from faultline_core.checkpoint import Checkpoint
from faultline_core.config import PMHeaderConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.filer import Occurrences, file_issue, issue_content, report_suppressed
from faultline_core.fingerprint import Fingerprint
from faultline_core.trackers.base import Issue
from faultline_core.trackers.github import GitHub

FIXTURES = Path(__file__).parent.parent / "fixtures" / "github"
DIGEST = "0123456789abcdef"
MARKER = f"<!-- faultline fingerprint: {DIGEST} -->"
PM_HEADER = PMHeaderConfig(prefix="faultline", stage="Ready", work_type="Bug")
NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
FINGERPRINT = Fingerprint(DIGEST, "shop", "ValueError", "bad <n>", "")
OCCURRENCES = Occurrences(
    count=3,
    first_seen=datetime(2026, 10, 25, 11, 0, tzinfo=UTC),
    last_seen=datetime(2026, 10, 25, 11, 50, tzinfo=UTC),
    entries=["bad 42 token=" + "ghp_" + "abcdefghijklmnopqrstuvwxyz0123"],
)


def fixture(name: str) -> object:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class Recorder:
    """Serves one search fixture and the issue's comments; records the requests that write.

    A posted comment is added to the comments with `now` as its creation time, and an edited one is changed, so a
    later run reads them.
    """

    def __init__(self, search: str, comments: str = "comments_none", pages: int = 1) -> None:
        self.search = search
        self.comments: list[dict] = fixture(comments)  # type: ignore[assignment]
        self.pages = pages
        self.now = NOW
        self.writes: list[tuple[str, str, dict]] = []
        self.searches: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-token"
        path = request.url.path
        if request.method in ("POST", "PATCH"):
            body = json.loads(request.content)
            self.writes.append((request.method, path, body))
        if request.method == "POST" and path.endswith("/comments"):
            comment = {"id": 100 + len(self.writes), "body": body["body"], "created_at": _iso(self.now)}
            self.comments.append(comment)
            return httpx.Response(201, json=comment)
        if request.method == "POST":
            return httpx.Response(201, json={**fixture("search_open")["items"][0], "number": 21, **body})  # type: ignore[index]
        if request.method == "PATCH" and path.startswith("/repos/acme/shop/issues/comments/"):
            [comment] = [item for item in self.comments if item["id"] == int(path.rsplit("/", 1)[1])]
            comment["body"] = body["body"]
            return httpx.Response(200, json=comment)
        if request.method == "GET" and path == "/search/issues":
            self.searches.append(request.url.params["q"])
            return httpx.Response(200, json=fixture(self.search))
        if request.method == "GET" and path.endswith("/comments"):
            return self._comments(request)
        return httpx.Response(404)

    def _comments(self, request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        size = -(-len(self.comments) // self.pages)
        headers = {}
        if page < self.pages:
            headers["Link"] = f'<https://api.github.com{request.url.path}?page={page + 1}>; rel="next"'
        return httpx.Response(200, json=self.comments[(page - 1) * size : page * size], headers=headers)


def _iso(instant: datetime) -> str:
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def run(
    recorder: Recorder,
    excerpt_mode: str = "full",
    now: datetime = NOW,
    count: int = 3,
    breadcrumbs: Breadcrumbs | None = None,
) -> object:
    recorder.now = now

    async def go() -> object:
        transport = httpx.MockTransport(recorder)
        async with httpx.AsyncClient(base_url="https://api.github.com", transport=transport) as client:
            github = GitHub(client, "test-token", "acme/shop")
            occurrences = replace(OCCURRENCES, count=count, breadcrumbs=breadcrumbs)
            return await file_issue(
                github, FINGERPRINT, occurrences, 'app:"shop" level:error', excerpt_mode,
                PM_HEADER, "P2", timedelta(hours=1), now, Checkpoint(), 5,
            )  # fmt: skip

    return asyncio.run(go())


def test_no_issue_creates_one_with_header_excerpt_and_marker() -> None:
    recorder = Recorder("search_none")
    filed = run(recorder)
    assert (filed.action, filed.ref) == ("created", "21")  # type: ignore[attr-defined]
    assert MARKER in recorder.searches[0] and "repo:acme/shop" in recorder.searches[0]
    [(_, path, issue)] = recorder.writes
    assert path == "/repos/acme/shop/issues"
    assert issue["title"] == "shop: ValueError: bad <n>"
    body = issue["body"]
    assert body.startswith("<!-- faultline-pm\nstage: Ready\npriority: P2\nwork_type: Bug\n-->\n\n")
    assert "First seen: 2026-10-25T11:00:00Z" in body and "Last seen: 2026-10-25T11:50:00Z" in body
    assert "Count: 3" in body and 'LogsQL: app:"shop" level:error' in body
    assert "ghp_" not in body and "[REDACTED]" in body
    assert body.rstrip().endswith(MARKER)
    assert "Previous issue" not in body


def test_none_mode_title_has_error_type_only_and_body_has_no_entry_text() -> None:
    recorder = Recorder("search_none")
    run(recorder, excerpt_mode="none")
    [(_, _, issue)] = recorder.writes
    assert issue["title"] == "shop: ValueError"
    assert "bad 42" not in issue["body"]


BREADCRUMBS = Breadcrumbs(
    "request",
    [
        Entry(NOW - timedelta(minutes=5), NOW, 9, "info", "cart read\npassword=hunter2", {}, {}, None, None),
        Entry(NOW - timedelta(minutes=4), NOW, 13, "warn", "slow charge", {}, {}, None, None),
    ],
)
SECTION = (
    "Breadcrumbs (matched by request):\n"
    "2026-10-25T11:55:00Z info cart read password=[REDACTED]\n"
    "2026-10-25T11:56:00Z warn slow charge"
)


def test_new_issue_holds_breadcrumbs_after_the_header_in_full_mode_only() -> None:
    recorder = Recorder("search_none")
    run(recorder, breadcrumbs=BREADCRUMBS)
    run(recorder, excerpt_mode="none", breadcrumbs=BREADCRUMBS)
    [(_, _, full), (_, _, none)] = recorder.writes
    header, section, details = full["body"].split("\n\n")[:3]
    assert header.startswith("<!-- faultline-pm") and section == SECTION and details.startswith("Fingerprint:")
    assert "hunter2" not in full["body"]
    assert "Breadcrumbs" not in none["body"] and "cart read" not in none["body"]


def test_comment_holds_breadcrumbs_and_a_throttled_one_does_not() -> None:
    recorder = Recorder("search_open", "comments_none")
    run(recorder, breadcrumbs=BREADCRUMBS)
    [(_, _, comment)] = recorder.writes
    assert comment["body"].endswith(f"Last seen: 2026-10-25T11:50:00Z\n\n{SECTION}")
    throttled = Recorder("search_open", "comments_recent")
    run(throttled, breadcrumbs=BREADCRUMBS)
    assert "Breadcrumbs" not in throttled.writes[0][2]["body"]


@pytest.mark.parametrize(
    ("comments", "action"),
    [
        ("comments_none", "commented"),
        ("comments_old", "commented"),
        ("comments_recent", "throttled"),
    ],
)
def test_open_issue_gets_a_comment_at_most_once_per_interval(comments: str, action: str) -> None:
    recorder = Recorder("search_open", comments)
    filed = run(recorder)
    assert (filed.action, filed.ref) == (action, "7")  # type: ignore[attr-defined]
    if action == "throttled":
        [(method, path, comment)] = recorder.writes
        assert (method, path) == ("PATCH", "/repos/acme/shop/issues/comments/2")
        assert comment["body"].endswith("Last seen: 2026-10-25T11:30:00Z\n<!-- faultline pending: 3 -->")
        return
    [(method, path, comment)] = recorder.writes
    assert (method, path) == ("POST", "/repos/acme/shop/issues/7/comments")
    assert "Count since the previous comment: 3" in comment["body"]
    assert "Last seen: 2026-10-25T11:50:00Z" in comment["body"]


def test_open_issue_without_a_faultline_comment_is_throttled_from_its_creation() -> None:
    recorder = Recorder("search_open")
    assert run(recorder, now=datetime(2026, 10, 25, 6, 30, tzinfo=UTC)).action == "throttled"  # type: ignore[attr-defined]
    [(method, path, comment)] = recorder.writes
    assert (method, path) == ("POST", "/repos/acme/shop/issues/7/comments")
    assert comment["body"].startswith("<!-- faultline pending comment -->\n")
    assert comment["body"].endswith("\n<!-- faultline pending: 3 -->")


def test_pending_comment_starts_the_comment_interval() -> None:
    recorder = Recorder("search_open")
    run(recorder, now=datetime(2026, 10, 25, 6, 30, tzinfo=UTC))
    # More than one interval after the issue's creation at 06:00, less than one after the pending comment.
    assert run(recorder, now=datetime(2026, 10, 25, 7, 10, tzinfo=UTC), count=4).action == "throttled"  # type: ignore[attr-defined]
    [_, (method, path, comment)] = recorder.writes
    assert (method, path) == ("PATCH", "/repos/acme/shop/issues/comments/101")
    assert comment["body"].endswith("\n<!-- faultline pending: 7 -->")


@pytest.mark.parametrize(
    ("comments", "start"),
    [
        ("comments_recent", NOW),
        ("comments_none", datetime(2026, 10, 25, 6, 30, tzinfo=UTC)),
    ],
)
def test_throttled_counts_are_added_to_the_next_comment_without_editing_the_issue(
    comments: str, start: datetime
) -> None:
    recorder = Recorder("search_open", comments)
    assert run(recorder, now=start, count=3).action == "throttled"  # type: ignore[attr-defined]
    assert run(recorder, now=start + timedelta(minutes=10), count=4).action == "throttled"  # type: ignore[attr-defined]
    assert run(recorder, now=start + timedelta(hours=1), count=2).action == "commented"  # type: ignore[attr-defined]
    assert run(recorder, now=start + timedelta(hours=1, minutes=5), count=1).action == "throttled"  # type: ignore[attr-defined]
    assert run(recorder, now=start + timedelta(hours=2, minutes=5), count=5).action == "commented"  # type: ignore[attr-defined]
    counts = [body["body"].split("\n")[1] for method, _, body in recorder.writes if method == "POST"]
    assert counts[-2:] == ["Count since the previous comment: 9", "Count since the previous comment: 6"]
    assert "/repos/acme/shop/issues/7" not in [path for _, path, _ in recorder.writes]


def test_last_faultline_comment_is_found_on_a_later_page() -> None:
    recorder = Recorder("search_open", "comments_recent", pages=2)
    assert run(recorder).action == "throttled"  # type: ignore[attr-defined]


def test_only_a_closed_issue_creates_a_new_one_that_links_it() -> None:
    recorder = Recorder("search_closed")
    assert run(recorder).action == "created"  # type: ignore[attr-defined]
    [(_, path, issue)] = recorder.writes
    assert path == "/repos/acme/shop/issues"
    assert "Previous issue for this fingerprint: https://github.com/acme/shop/issues/4" in issue["body"]
    assert issue["body"].rstrip().endswith(MARKER)


@pytest.mark.parametrize(
    ("ref", "url"),
    [
        ("OPS-12", "https://acme.atlassian.net/browse/OPS-12"),
        ("1200000000000001", "https://app.asana.com/0/1200000000000000/1200000000000001"),
    ],
)
def test_closed_issue_link_is_its_url_for_a_non_numeric_ref(ref: str, url: str) -> None:
    closed = Issue(ref, "closed", "t", "", NOW, url, DIGEST)
    content = issue_content("full", FINGERPRINT, OCCURRENCES, "q", PM_HEADER, "P2", closed)
    assert f"Previous issue for this fingerprint: {url}" in content.body
    assert f"#{ref}" not in content.body


def test_open_issue_wins_over_a_closed_one() -> None:
    recorder = Recorder("search_open_and_closed")
    filed = run(recorder)
    assert (filed.action, filed.ref) == ("commented", "7")  # type: ignore[attr-defined]
    assert [path for _, path, _ in recorder.writes] == ["/repos/acme/shop/issues/7/comments"]


def test_marker_inside_an_excerpt_does_not_claim_the_fingerprint() -> None:
    recorder = Recorder("search_spoofed_marker")
    assert run(recorder).action == "created"  # type: ignore[attr-defined]


class Board:
    """An in-memory repository: created issues are served by the search, comments are recorded."""

    def __init__(self) -> None:
        self.issues: list[dict] = []
        self.comments: list[tuple[int, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/comments"):
            self.comments.append((int(path.split("/")[-2]), json.loads(request.content)["body"]))
            return httpx.Response(201, json={})
        if request.method == "POST":
            item = {
                **json.loads(request.content),
                "number": len(self.issues) + 1,
                "state": "open",
                "created_at": "2026-10-25T11:00:00Z",
            }
            self.issues.append(item)
            return httpx.Response(201, json=item)
        if path == "/search/issues":
            text = request.url.params["q"].split('"')[1]
            return httpx.Response(200, json={"items": [i for i in self.issues if text in i["body"]]})
        return httpx.Response(200, json=[])


def test_burst_of_distinct_fingerprints_creates_the_cap_and_one_summary_comment_per_window() -> None:
    board = Board()
    checkpoint = Checkpoint()

    async def go() -> None:
        async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(board)) as client:
            github = GitHub(client, "test-token", "acme/shop")

            async def burst(start: int, count: int, now: datetime) -> None:
                for number in range(start, start + count):
                    fingerprint = replace(FINGERPRINT, digest=f"{number:016x}")
                    await file_issue(
                        github, fingerprint, OCCURRENCES, "q", "none", PM_HEADER, "P2", timedelta(hours=1), now,
                        checkpoint, 5,
                    )  # fmt: skip

            await burst(0, 50, NOW)
            assert await report_suppressed(github, checkpoint, "shop", NOW) == "5"
            later = NOW + timedelta(minutes=30)
            await burst(50, 10, later)
            assert await report_suppressed(github, checkpoint, "shop", later) is None
            assert await report_suppressed(github, checkpoint, "shop", NOW + timedelta(hours=1)) == "5"

    asyncio.run(go())
    assert len(board.issues) == 5
    [(first, summary), (second, rest)] = board.comments
    assert (first, second) == (5, 5)
    assert "45 fingerprints, 135 occurrences" in summary
    assert "10 fingerprints, 30 occurrences" in rest
    assert checkpoint.state("shop").suppressed_fingerprints == 0


def test_summary_goes_to_the_applications_issue_in_a_shared_repository() -> None:
    """Applications that share a repository each receive their own summary."""
    board = Board()
    checkpoint = Checkpoint()

    async def go() -> None:
        async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(board)) as client:
            github = GitHub(client, "test-token", "acme/shop")
            for number, application in enumerate(["api", "api", "shop"]):
                fingerprint = replace(FINGERPRINT, digest=f"{number:016x}", application=application)
                await file_issue(
                    github, fingerprint, OCCURRENCES, "q", "none", PM_HEADER, "P2", timedelta(hours=1), NOW,
                    checkpoint, 1,
                )  # fmt: skip
            assert await report_suppressed(github, checkpoint, "api", NOW) == "1"

    asyncio.run(go())
    assert [issue["title"] for issue in board.issues] == ["api: ValueError", "shop: ValueError"]
    [(number, body)] = board.comments
    assert number == 1
    assert "for api: 1 fingerprints, 3 occurrences" in body
