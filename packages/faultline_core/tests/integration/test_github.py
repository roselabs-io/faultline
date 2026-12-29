"""The GitHub client against responses recorded from GitHub's API with `gh api -i` on 2026-10-25.

Each file of `tests/fixtures/github/recorded/` holds the request URL, the status, the `Link` header and the JSON
body of one response. The repository, the account, the ids and the titles and bodies were replaced with fictitious ones
and each account object keeps its login and id only;
the rest of each file is as recorded. The search pages were
recorded with `per_page=5` and the comment pages with `per_page=1`, so both follow GitHub's `Link` header to a
second page; the second comments page is under `/repositories/<id>/`, as GitHub returns it.
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path

import httpx

from faultline_core.trackers.base import NewIssue
from faultline_core.trackers.github import GitHub

RECORDED = Path(__file__).parent.parent / "fixtures" / "github" / "recorded"


def recording(name: str) -> dict:
    return json.loads((RECORDED / f"{name}.json").read_text())


def serve(*names: str) -> httpx.MockTransport:
    """Serves each recording at its path and `page` parameter, whatever the other parameters."""
    records = {}
    for name in names:
        record = recording(name)
        url = httpx.URL(record["url"])
        records[(url.path, url.params.get("page", "1"))] = record

    def handler(request: httpx.Request) -> httpx.Response:
        record = records[(request.url.path, request.url.params.get("page", "1"))]
        headers = {"Link": record["link"]} if record["link"] else {}
        return httpx.Response(record["status"], json=record["body"], headers=headers)

    return httpx.MockTransport(handler)


def call(transport: httpx.MockTransport, method: str, *args: object) -> object:
    async def go() -> object:
        async with httpx.AsyncClient(base_url="https://api.github.com", transport=transport) as client:
            return await getattr(GitHub(client, "test-token", "example-org/example-app"), method)(*args)

    return asyncio.run(go())


def test_search_follows_the_link_header_and_reads_each_item() -> None:
    items = recording("search_page1")["body"]["items"] + recording("search_page2")["body"]["items"]
    found = call(serve("search_page1", "search_page2"), "search_issues", "example-pm")
    assert [item["number"] for item in found] == [item["number"] for item in items]  # type: ignore[attr-defined]


def test_create_stores_the_fingerprint_as_the_last_body_line_and_returns_the_issue_without_it() -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            201, json={**sent[0], "number": 9, "state": "open", "created_at": "2026-10-25T11:00:00Z"}
        )

    issue = call(httpx.MockTransport(handler), "create", NewIssue("shop: ValueError", "details", "0123456789abcdef"))
    assert sent[0]["body"] == "details\n\n<!-- faultline fingerprint: 0123456789abcdef -->"
    assert (issue.ref, issue.body, issue.fingerprint) == ("9", "details", "0123456789abcdef")  # type: ignore[attr-defined]
    assert issue.url == "https://github.com/example-org/example-app/issues/9"  # type: ignore[attr-defined]


def test_comments_follow_the_link_header_to_the_repository_id_path() -> None:
    items = recording("comments_page1")["body"] + recording("comments_page2")["body"]
    comments = call(serve("comments_page1", "comments_page2"), "comments", 15)
    assert [(comment.id, comment.body, comment.created_at) for comment in comments] == [  # type: ignore[attr-defined]
        (str(item["id"]), item["body"], datetime.fromisoformat(item["created_at"])) for item in items
    ]

