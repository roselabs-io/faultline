"""The GitLab client against responses shaped as GitLab's REST v4 documentation describes them.

The files of `tests/fixtures/gitlab/` were written by hand from that documentation, not recorded from a GitLab
instance: no GitLab account was available. `issues_page2.json` holds an issue whose description mentions a marker
in the middle of its text.
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path

import httpx

from faultline_core.config import load_config
from faultline_core.trackers import missing_credentials, open_trackers
from faultline_core.trackers.base import NewIssue
from faultline_core.trackers.gitlab import MARKER_PREFIX, GitLab, marker

FIXTURES = Path(__file__).parent.parent / "fixtures" / "gitlab"
API = "https://gitlab.example.com/api/v4"
ISSUES_PATH = "/api/v4/projects/group%2Fsub%2Fshop/issues"


def fixture(name: str) -> list[dict]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def call(handler: httpx.MockTransport | object, method: str, *args: object, labels: list[str] | None = None) -> object:
    transport = handler if isinstance(handler, httpx.MockTransport) else httpx.MockTransport(handler)  # type: ignore[arg-type]

    async def go() -> object:
        async with httpx.AsyncClient(base_url="https://gitlab.com", transport=transport) as client:
            return await getattr(GitLab(client, "test-token", API, "group/sub/shop", labels or []), method)(*args)

    return asyncio.run(go())


def paged_issues(search: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["PRIVATE-TOKEN"] == "test-token"
        assert request.url.raw_path.split(b"?")[0] == ISSUES_PATH.encode()
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=fixture("issues_page2"))
        assert request.url.params["state"] == "all"
        assert request.url.params["search"] == search
        assert request.url.params["in"] == "description"
        link = f'<{API}/projects/group%2Fsub%2Fshop/issues?page=2&per_page=100>; rel="next"'
        return httpx.Response(200, json=fixture("issues_page1"), headers={"Link": link})

    return httpx.MockTransport(handler)


def test_find_follows_pages_and_returns_matching_issues_newest_first_without_the_marker() -> None:
    found = call(paged_issues(marker("aaaaaaaaaaaaaaaa")), "find", "aaaaaaaaaaaaaaaa")
    assert [(issue.ref, issue.state, issue.body) for issue in found] == [  # type: ignore[attr-defined]
        ("3", "closed", "details"),
        ("1", "open", "details"),
    ]
    assert found[0].url == "https://gitlab.example.com/group/sub/shop/-/issues/3"  # type: ignore[index]
    assert found[0].created_at == datetime.fromisoformat("2026-11-03T10:00:00Z")  # type: ignore[index]


def test_incidents_lists_every_fingerprinted_issue_and_skips_a_mid_text_marker() -> None:
    issues = call(paged_issues(MARKER_PREFIX), "incidents")
    assert [(issue.ref, issue.fingerprint) for issue in issues] == [  # type: ignore[attr-defined]
        ("3", "aaaaaaaaaaaaaaaa"),
        ("2", "bbbbbbbbbbbbbbbb"),
        ("1", "aaaaaaaaaaaaaaaa"),
    ]


def test_create_stores_the_fingerprint_in_the_description_and_sends_the_labels() -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(201, json={**fixture("issues_page1")[1], "description": sent[0]["description"]})

    issue = call(
        httpx.MockTransport(handler),
        "create",
        NewIssue("shop: ValueError", "details", "aaaaaaaaaaaaaaaa"),
        labels=["faultline", "bug"],
    )
    assert sent[0] == {
        "title": "shop: ValueError",
        "description": "details\n\n<!-- faultline fingerprint: aaaaaaaaaaaaaaaa -->",
        "labels": "faultline,bug",
    }
    assert (issue.ref, issue.body, issue.state) == ("1", "details", "open")  # type: ignore[attr-defined]


def test_comments_skip_system_notes() -> None:
    comments = call(lambda request: httpx.Response(200, json=fixture("notes")), "comments", "1")
    assert [(comment.id, comment.body) for comment in comments] == [  # type: ignore[attr-defined]
        ("71", "3 new occurrences"),
        ("72", "5 new occurrences"),
    ]
    assert comments[0].created_at == datetime.fromisoformat("2026-11-01T11:00:00Z")  # type: ignore[index]


def test_comment_and_edit_comment_write_notes_of_the_issue() -> None:
    requests: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    call(transport, "comment", "7", "new")
    call(transport, "edit_comment", "7", "71", "edited")
    base = "/api/v4/projects/group/sub/shop/issues/7/notes"
    assert requests == [("POST", base, {"body": "new"}), ("PUT", f"{base}/71", {"body": "edited"})]


def test_a_failed_response_raises() -> None:
    try:
        call(lambda request: httpx.Response(401, json={"message": "401 Unauthorized"}), "incidents")
    except httpx.HTTPStatusError as error:
        assert error.response.status_code == 401
    else:
        raise AssertionError("no error raised")


def test_registry_builds_gitlab_from_its_config_and_variable(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "log_store_url: http://localhost:9428\n"
        "applications:\n"
        "  - {name: shop, log_field: app, log_value: shop, excerpt_mode: none,\n"
        "     tracker: {type: gitlab, url: 'https://gitlab.example.com/', project: group/sub/shop}}\n"
        "pm_header: {prefix: faultline, stage: Ready, work_type: Bug}\n"
        f"checkpoint_path: {tmp_path / 'checkpoint.json'}\n"
    )
    loaded = load_config(path)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    async def go() -> None:
        async with open_trackers(
            loaded, {"FAULTLINE_GITLAB_TOKEN": "secret"}, httpx.MockTransport(handler)
        ) as trackers:
            await trackers["shop"].find("aaaaaaaaaaaaaaaa")

    assert missing_credentials(loaded, {}) == ["FAULTLINE_GITLAB_TOKEN"]
    asyncio.run(go())

    assert str(seen[0].url).split("?")[0] == "https://gitlab.example.com/api/v4/projects/group%2Fsub%2Fshop/issues"
    assert seen[0].headers["PRIVATE-TOKEN"] == "secret"
