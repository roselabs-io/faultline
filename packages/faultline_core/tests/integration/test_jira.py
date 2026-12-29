"""The Jira client and the filer, served by httpx.MockTransport.

No Jira account was available, so the responses are not captures: each shape (issue, search page, comment page,
create response) is written from Atlassian's published REST v3 and v2 reference. A change in what Jira returns is
not detected by these tests.
"""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from faultline_core.checkpoint import Checkpoint
from faultline_core.config import JiraConfig, PMHeaderConfig, load_config
from faultline_core.filer import Occurrences, file_issue
from faultline_core.fingerprint import Fingerprint
from faultline_core.trackers import missing_credentials, open_trackers
from faultline_core.trackers.base import NewIssue
from faultline_core.trackers.jira import Jira

DIGEST = "0123456789abcdef"
URL = "https://example.atlassian.net"
NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def config(**changes: object) -> JiraConfig:
    return JiraConfig.model_validate({"type": "jira", "url": URL, "project": "OPS", **changes})


def adf(*lines: str) -> dict:
    paragraphs = [{"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []} for line in lines]
    return {"version": 1, "type": "doc", "content": paragraphs}


def raw_issue(number: int, category: str, created: str, description: object, labels: list[str]) -> dict:
    return {
        "id": str(10000 + number),
        "key": f"OPS-{number}",
        "fields": {
            "summary": f"shop: ValueError {number}",
            "description": description,
            "status": {"name": "Done" if category == "done" else "To Do", "statusCategory": {"key": category}},
            "created": created,
            "labels": labels,
        },
    }


class FakeJira:
    """An in-memory Jira project serving the endpoints the adapter calls, for either deployment."""

    def __init__(self, cloud: bool = True) -> None:
        self.cloud = cloud
        self.issues: list[dict] = []
        self.comments: dict[str, list[dict]] = {}
        self.requests: list[httpx.Request] = []
        self.clock = NOW

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        api = "/rest/api/3" if self.cloud else "/rest/api/2"
        path = request.url.path.removeprefix(api)
        params = request.url.params
        body = json.loads(request.content) if request.content else None
        if path in {"/search/jql", "/search"}:
            return self._search(params)
        if path == "/issue" and request.method == "POST":
            number = len(self.issues) + 1
            fields = body["fields"]
            self.issues.append(
                {
                    "id": str(10000 + number),
                    "key": f"OPS-{number}",
                    "fields": {
                        "summary": fields["summary"],
                        "description": fields["description"],
                        "status": {"name": "To Do", "statusCategory": {"key": "new"}},
                        "created": self.clock.strftime("%Y-%m-%dT%H:%M:%S.000+0000"),
                        "labels": fields["labels"],
                    },
                    "request": body,
                }
            )
            return httpx.Response(201, json={"id": str(10000 + number), "key": f"OPS-{number}", "self": "x"})
        parts = path.removeprefix("/issue/").split("/")
        if len(parts) == 1:
            issue = next(item for item in self.issues if item["key"] == parts[0])
            return httpx.Response(200, json={key: issue[key] for key in ("id", "key", "fields")})
        stored = self.comments.setdefault(parts[0], [])
        if len(parts) == 2 and request.method == "POST":
            stored.append({"id": str(100 + len(stored)), "body": body["body"], "created": self._stamp()})
            return httpx.Response(201, json=stored[-1])
        if len(parts) == 2:
            start, size = int(params["startAt"]), int(params["maxResults"])
            page = stored[start : start + size]
            total = len(stored)
            return httpx.Response(200, json={"startAt": start, "maxResults": size, "total": total, "comments": page})
        comment = next(item for item in stored if item["id"] == parts[2])
        comment["body"] = body["body"]
        return httpx.Response(200, json=comment)

    def _stamp(self) -> str:
        return self.clock.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    def _search(self, params: httpx.QueryParams) -> httpx.Response:
        jql = params["jql"]
        label = jql.split('labels = "')[1].split('"')[0]
        hits = [item for item in self.issues if label in item["fields"]["labels"]]
        hits.sort(key=lambda item: item["fields"]["created"], reverse=True)
        view = [{key: item[key] for key in ("id", "key", "fields")} for item in hits]
        size = int(params["maxResults"])
        if self.cloud:
            start = int(params.get("nextPageToken", "0"))
            page = view[start : start + size]
            last = start + size >= len(view)
            payload: dict = {"issues": page, "isLast": last}
            if not last:
                payload["nextPageToken"] = str(start + size)
            return httpx.Response(200, json=payload)
        start = int(params["startAt"])
        page = view[start : start + size]
        return httpx.Response(200, json={"startAt": start, "maxResults": size, "total": len(view), "issues": page})


def run(fake: FakeJira, work: object, **changes: object) -> object:
    settings = config(deployment="cloud" if fake.cloud else "data_center", **changes)

    async def go() -> object:
        async with httpx.AsyncClient(base_url=URL, transport=fake.transport()) as client:
            return await work(Jira(client, "secret", settings))  # type: ignore[operator]

    return asyncio.run(go())


@pytest.fixture(params=[True, False], ids=["cloud", "data_center"])
def fake(request: pytest.FixtureRequest) -> FakeJira:
    return FakeJira(cloud=request.param)


def test_create_labels_the_issue_and_find_returns_it_open_without_a_marker(fake: FakeJira) -> None:
    async def work(jira: Jira) -> tuple:
        created = await jira.create(NewIssue("shop: ValueError", "line one\n\nline three", DIGEST))
        return created, await jira.find(DIGEST), await jira.find("ffffffffffffffff")

    created, found, other = run(fake, work)  # type: ignore[misc]
    sent = fake.issues[0]["request"]["fields"]
    assert sent["labels"] == ["faultline", f"faultline-{DIGEST}"]
    assert sent["project"] == {"key": "OPS"} and sent["issuetype"] == {"name": "Bug"}
    assert found == [created] and other == []
    assert (created.ref, created.state, created.fingerprint) == ("OPS-1", "open", DIGEST)
    assert created.body == "line one\n\nline three"
    assert created.url == f"{URL}/browse/OPS-1"
    assert created.created_at == NOW


def test_data_center_description_is_the_text() -> None:
    fake = FakeJira(cloud=False)

    async def work(jira: Jira) -> None:
        await jira.create(NewIssue("t", "a\n\nb", DIGEST))

    run(fake, work)
    assert fake.issues[0]["request"]["fields"]["description"] == "a\n\nb"


def test_summary_is_cut_to_jiras_limit() -> None:
    fake = FakeJira()

    async def work(jira: Jira) -> None:
        await jira.create(NewIssue("x" * 300, "b", DIGEST))

    run(fake, work, issue_type="Task")
    assert len(fake.issues[0]["request"]["fields"]["summary"]) == 255
    assert fake.issues[0]["request"]["fields"]["issuetype"] == {"name": "Task"}


def test_issues_are_read_newest_first_with_status_category_and_fingerprint(fake: FakeJira) -> None:
    description = adf("body") if fake.cloud else "body"
    fake.issues = [
        raw_issue(1, "done", "2026-10-01T10:00:00.000+0000", description, ["faultline", "faultline-aaaa"]),
        raw_issue(2, "indeterminate", "2026-10-02T10:00:00.000+0000", description, ["faultline", "faultline-bbbb"]),
        raw_issue(3, "new", "2026-10-03T10:00:00.000+0000", None, ["faultline"]),
    ]

    async def work(jira: Jira) -> list:
        return await jira.incidents()

    issues = run(fake, work)
    assert [(issue.ref, issue.state, issue.fingerprint, issue.body) for issue in issues] == [  # type: ignore[attr-defined]
        ("OPS-2", "open", "bbbb", "body"),
        ("OPS-1", "closed", "aaaa", "body"),
    ]


def test_search_follows_pages(fake: FakeJira, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("faultline_core.trackers.jira._PAGE_SIZE", 2)
    description = adf("b") if fake.cloud else "b"
    fake.issues = [
        raw_issue(n, "new", f"2026-10-0{n}T10:00:00.000+0000", description, ["faultline", f"faultline-{n}"])
        for n in range(1, 6)
    ]

    async def work(jira: Jira) -> list:
        return await jira.incidents()

    assert [issue.ref for issue in run(fake, work)] == [f"OPS-{n}" for n in range(5, 0, -1)]  # type: ignore[attr-defined]
    assert len(fake.requests) == 3


def test_comments_keep_their_lines_and_pages_and_can_be_edited(fake: FakeJira, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("faultline_core.trackers.jira._PAGE_SIZE", 2)
    fake.issues = [raw_issue(1, "new", "2026-10-01T10:00:00.000+0000", None, ["faultline"])]

    async def work(jira: Jira) -> list:
        for index in range(3):
            await jira.comment("OPS-1", f"<!-- faultline comment -->\ncount {index}\n\nlast")
        await jira.edit_comment("OPS-1", "101", "<!-- faultline pending: 4 -->")
        return await jira.comments("OPS-1")

    comments = run(fake, work)
    assert [comment.body for comment in comments] == [  # type: ignore[attr-defined]
        "<!-- faultline comment -->\ncount 0\n\nlast",
        "<!-- faultline pending: 4 -->",
        "<!-- faultline comment -->\ncount 2\n\nlast",
    ]
    assert comments[0].created_at == NOW  # type: ignore[attr-defined]


def test_cloud_comment_reads_hard_breaks_as_newlines() -> None:
    fake = FakeJira()
    body = {"version": 1, "type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "a"}, {"type": "hardBreak"}, {"type": "text", "text": "b"}]}]}
    fake.comments["OPS-1"] = [{"id": "1", "body": body, "created": "2026-10-01T10:00:00.000+0000"}]

    async def work(jira: Jira) -> list:
        return await jira.comments("OPS-1")

    assert run(fake, work)[0].body == "a\nb"  # type: ignore[index]


@pytest.mark.parametrize(
    ("email", "expected"),
    [("bot@example.com", "Basic " + base64.b64encode(b"bot@example.com:secret").decode()), (None, "Bearer secret")],
)
def test_authorization(email: str | None, expected: str) -> None:
    fake = FakeJira()

    async def work(jira: Jira) -> None:
        await jira.find(DIGEST)

    run(fake, work, email=email)
    assert fake.requests[0].headers["Authorization"] == expected


def test_a_failed_request_raises() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"errorMessages": ["no"]}))

    async def go() -> None:
        async with httpx.AsyncClient(base_url=URL, transport=transport) as client:
            await Jira(client, "secret", config()).find(DIGEST)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(go())


def test_filer_creates_then_comments_then_throttles_through_jira(fake: FakeJira) -> None:
    fingerprint = Fingerprint(DIGEST, "shop", "ValueError", "bad", "")
    occurrences = Occurrences(2, NOW, NOW, ["ValueError: bad"])
    header = PMHeaderConfig(prefix="faultline", stage="Ready", work_type="Bug")
    checkpoint = Checkpoint()

    async def work(jira: Jira) -> list:
        results = []
        for minutes in (0, 10, 90):
            now = NOW + timedelta(minutes=minutes)
            fake.clock = now
            results.append(
                await file_issue(
                    jira, fingerprint, occurrences, "q", "full", header, "P1", timedelta(hours=1), now, checkpoint, 5
                )
            )
        return results

    created, throttled, commented = run(fake, work)  # type: ignore[misc]
    assert (created.action, throttled.action, commented.action) == ("created", "throttled", "commented")
    assert len(fake.issues) == 1
    assert len(fake.comments["OPS-1"]) == 2


def test_registry_builds_jira_from_its_config_and_variable(tmp_path) -> None:  # noqa: ANN001
    path = tmp_path / "config.yaml"
    path.write_text(
        "log_store_url: http://localhost:9428\n"
        "applications:\n"
        "  - {name: shop, log_field: app, log_value: shop, excerpt_mode: none,\n"
        "     tracker: {type: jira, url: 'https://example.atlassian.net/', project: OPS}}\n"
        "pm_header: {prefix: faultline, stage: Ready, work_type: Bug}\n"
        f"checkpoint_path: {tmp_path / 'checkpoint.json'}\n"
    )
    loaded = load_config(path)
    assert loaded.applications[0].tracker == config(issue_type="Bug")
    assert missing_credentials(loaded, {}) == ["FAULTLINE_JIRA_TOKEN"]

    async def go() -> object:
        async with open_trackers(loaded, {"FAULTLINE_JIRA_TOKEN": "t"}, fake_transport()) as trackers:
            return type(trackers["shop"])

    assert asyncio.run(go()) is Jira


def fake_transport() -> httpx.MockTransport:
    return FakeJira().transport()
