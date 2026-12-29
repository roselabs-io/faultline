import json
import subprocess
import sys
from pathlib import Path

import httpx
from faultline_filer import main as cli

import pytest


@pytest.mark.parametrize(
    ("config_text", "exit_code", "error_field"),
    [
        ("log_store_url: /relative\n", 1, "log_store_url"),
        (None, 1, "config: cannot read"),
    ],
)
def test_cli_validates_selected_configuration(tmp_path, config_text, exit_code, error_field):
    config_path = tmp_path / "deployment.yaml"
    if config_text is not None:
        config_path.write_text(config_text, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "faultline_filer.main", "--config", str(config_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == exit_code
    event = json.loads(result.stdout)
    assert event["event"] == "error" and event["error"] == "configuration"
    if error_field:
        assert error_field in event["detail"]
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("failure", "exit_code", "error"),
    [
        (None, 0, None),
        ("log_json", 2, "log_store"),
        ("checkpoint_json", 2, "checkpoint"),
        ("checkpoint_fields", 2, "checkpoint"),
        ("github_json", 3, "tracker"),
        ("dry_run", 0, None),
        ("log_5xx", 2, "log_store"),
        ("later_log_5xx", 2, "log_store"),
        ("github_5xx", 3, "tracker"),
        ("app_header", 0, None),
        ("notify", 0, None),
        ("notify_no_topic", 1, "configuration"),
        ("notify_github_5xx", 3, "tracker"),
    ],
)
def test_run_files_entries_from_recorded_services_and_saves_checkpoint(
    tmp_path, monkeypatch, capsys, failure, exit_code, error
):
    fixture_root = Path(__file__).parent.parent / "fixtures"
    logs = (fixture_root / "victorialogs" / "query_errors.ndjson").read_bytes()
    search = json.loads((fixture_root / "github" / "search_none.json").read_text())
    writes = []
    write_paths = []
    github_requests = []
    log_requests = []
    pushes = []
    client_type = httpx.AsyncClient

    def ntfy_handler(request):
        pushes.append(json.loads(request.content))
        return httpx.Response(200, json={})

    def log_handler(request):
        log_requests.append(request)
        assert request.url.path == "/select/logsql/query"
        if failure == "log_5xx" or (failure == "later_log_5xx" and len(log_requests) == 2):
            return httpx.Response(503)
        return httpx.Response(200, content=b"invalid json" if failure == "log_json" else logs)

    def github_handler(request):
        github_requests.append(request)
        assert request.headers["authorization"] == "Bearer recorded-token"
        if request.method == "GET" and request.url.path == "/search/issues":
            return httpx.Response(200, json=search)
        if request.method == "POST":
            if failure == "github_5xx" or (failure == "notify_github_5xx" and writes):
                return httpx.Response(503)
            if failure == "github_json":
                return httpx.Response(201, content=b"invalid json")
            body = json.loads(request.content)
            writes.append(body)
            write_paths.append(request.url.path)
            return httpx.Response(
                201,
                json={
                    "number": len(writes),
                    "state": "open",
                    "title": body["title"],
                    "body": body["body"],
                    "created_at": "2026-10-25T11:00:00Z",
                },
            )
        return httpx.Response(404)

    def client_factory(*, base_url, **kwargs):
        handler = github_handler
        if "logs." in str(base_url):
            handler = log_handler
        elif "ntfy." in str(base_url):
            handler = ntfy_handler
        return client_type(base_url=base_url, transport=httpx.MockTransport(handler), **kwargs)

    config_path = tmp_path / "config.yaml"
    checkpoint_path = tmp_path / "checkpoint.json"
    config_path.write_text(
        f'''log_store_url: https://logs.example.invalid
applications:
  - name: example-app
    log_field: CONTAINER_NAME
    log_value: example-app
    repository: example-owner/example-repository
    excerpt_mode: none
pm_header:
  prefix: example
  stage: Ready
  work_type: Bug
checkpoint_path: {checkpoint_path}
''',
        encoding="utf-8",
    )
    if failure in {"dry_run", "app_header"}:
        config_path.write_text(config_path.read_text().replace(
            "    excerpt_mode: none\n",
            "    excerpt_mode: none\n    pm_header: {prefix: appheader, stage: Backlog, work_type: Feature}\n",
        ))
    if failure in {"notify", "notify_no_topic", "notify_github_5xx"}:
        config_path.write_text(config_path.read_text() + "notifications: {url: https://ntfy.example.invalid}\n")
        if failure != "notify_no_topic":
            monkeypatch.setenv("OPS_NTFY_TOPIC", "recorded-topic")
        else:
            monkeypatch.delenv("OPS_NTFY_TOPIC", raising=False)
    if failure in {"later_log_5xx", "app_header"}:
        config_path.write_text(config_path.read_text().replace(
            "\npm_header:",
            "\n  - name: later-app\n"
            "    log_field: CONTAINER_NAME\n"
            "    log_value: later-app\n"
            "    repository: example-owner/later-repository\n"
            "    excerpt_mode: none\n"
            "pm_header:",
        ))
    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(sys, "argv", ["faultline-filer", "--config", str(config_path)])
    if failure == "dry_run":
        monkeypatch.setattr(sys, "argv", [*sys.argv, "--dry-run"])
        monkeypatch.delenv("FAULTLINE_GITHUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("FAULTLINE_GITHUB_TOKEN", "recorded-token")

    checkpoint_text = None
    if failure in {"checkpoint_json", "checkpoint_fields"}:
        checkpoint_text = "invalid json" if failure == "checkpoint_json" else '{"applications":{"app":{}}}'
        checkpoint_path.write_text(checkpoint_text)

    assert cli.main() == exit_code
    if failure is None:
        assert writes and all("<!-- example-pm\nstage: Ready" in write["body"] for write in writes)
    if failure == "app_header":
        repositories = {path.split("/")[3] for path in write_paths}
        assert repositories == {"example-repository", "later-repository"}
        for path, write in zip(write_paths, writes, strict=True):
            header = "appheader-pm\nstage: Backlog" if "/example-repository/" in path else "example-pm\nstage: Ready"
            assert f"<!-- {header}" in write["body"]

    output = capsys.readouterr()
    assert output.err == ""
    assert "recorded-token" not in output.out
    assert "recorded-topic" not in output.out
    if failure == "notify":
        assert [push["title"] for push in pushes] == ["opened"] * 3
        assert all(push["topic"] == "recorded-topic" for push in pushes)
        assert all(push["message"].startswith("example-owner/example-repository#") for push in pushes)
    elif failure == "notify_github_5xx":
        assert [(push["title"], push["message"]) for push in pushes] == [
            ("opened", f"example-owner/example-repository#1 {writes[0]['title']}")
        ]
    else:
        assert not pushes
    events = [json.loads(line) for line in output.out.splitlines()]
    if failure == "dry_run":
        assert not github_requests
        assert not checkpoint_path.exists()
        previews = [event for event in events if event["event"] == "would_file"]
        assert len(previews) == 3
        assert all(event["title"] and event["body"] for event in previews)
        assert all("<!-- appheader-pm\nstage: Backlog" in event["body"] for event in previews)
        assert all(text not in output.out for text in ("payment failed", "cannot reach database", "timeout"))
        assert events[-1]["event"] == "complete"
        return
    if error:
        if failure == "later_log_5xx":
            assert len(log_requests) == 2
            assert not github_requests
        assert events[-1] == {"event": "error", "error": error, "detail": events[-1]["detail"]}
        if checkpoint_text is None:
            assert not checkpoint_path.exists()
        else:
            assert checkpoint_path.read_text() == checkpoint_text
        return
    assert len(writes) == (6 if failure == "app_header" else 3)
    assert all(
        text not in write["body"]
        for write in writes
        for text in ("payment failed", "cannot reach database", "timeout")
    )
    assert any(event["event"] == "complete" for event in events)
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert checkpoint["applications"]["example-app"]["processed_until"].startswith("2026-10-25T10:20:00.000001")


@pytest.mark.parametrize("arguments", [["--dryrun"], ["--dry-run", "extra"]])
def test_cli_usage_errors_are_configuration_errors(monkeypatch, capsys, arguments):
    monkeypatch.setattr(sys, "argv", ["faultline-filer", *arguments])

    assert cli.main() == 1

    output = capsys.readouterr()
    assert json.loads(output.out)["error"] == "configuration"
    assert output.err == ""


@pytest.mark.parametrize("token", ["asana-token", None])
def test_run_files_into_asana_through_the_tracker_registry(tmp_path, monkeypatch, capsys, token):
    logs = (Path(__file__).parent.parent / "fixtures" / "victorialogs" / "query_errors.ndjson").read_bytes()
    asana_requests = []
    client_type = httpx.AsyncClient

    def asana_handler(request):
        asana_requests.append(request)
        assert request.headers["authorization"] == "Bearer asana-token"
        if request.method == "GET" and request.url.path == "/api/1.0/projects/1200000000000001/tasks":
            return httpx.Response(200, json={"data": [], "next_page": None})
        if request.method == "POST" and request.url.path == "/api/1.0/tasks":
            data = json.loads(request.content)["data"]
            task = {**data, "gid": str(len(asana_requests)), "completed": False, "permalink_url": "u"}
            return httpx.Response(201, json={"data": {**task, "created_at": "2026-10-25T11:00:00.000Z"}})
        return httpx.Response(404)

    def client_factory(*, base_url, **kwargs):
        if "logs." in str(base_url):
            transport = httpx.MockTransport(lambda request: httpx.Response(200, content=logs))
        else:
            transport = httpx.MockTransport(asana_handler)
        return client_type(base_url=base_url, transport=transport, **kwargs)

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f'''log_store_url: https://logs.example.invalid
applications:
  - name: example-app
    log_field: CONTAINER_NAME
    log_value: example-app
    tracker:
      type: asana
      project: "1200000000000001"
    excerpt_mode: none
pm_header:
  prefix: example
  stage: Ready
  work_type: Bug
checkpoint_path: {tmp_path / "checkpoint.json"}
''',
        encoding="utf-8",
    )
    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(sys, "argv", ["faultline-filer", "--config", str(config_path)])
    if token:
        monkeypatch.setenv("FAULTLINE_ASANA_TOKEN", token)
    else:
        monkeypatch.delenv("FAULTLINE_ASANA_TOKEN", raising=False)

    if token is None:
        assert cli.main() == 1
        assert "FAULTLINE_ASANA_TOKEN" in json.loads(capsys.readouterr().out)["detail"]
        assert not asana_requests
        return
    assert cli.main() == 0
    assert {request.url.host for request in asana_requests} == {"app.asana.com"}
    assert sum(request.method == "POST" for request in asana_requests) == 3


@pytest.mark.parametrize("make_path", [lambda tmp_path: tmp_path / "missing.jsonl", lambda tmp_path: tmp_path])
def test_run_reports_an_unreadable_jsonlines_path_as_a_log_store_failure(tmp_path, monkeypatch, capsys, make_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""applications:
  - name: example-app
    source:
      type: jsonlines
      path: {make_path(tmp_path)}
    tracker:
      type: github
      repository: example-owner/example-repository
    excerpt_mode: none
pm_header:
  prefix: example
  stage: Ready
  work_type: Bug
checkpoint_path: {tmp_path / "checkpoint.json"}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["faultline-filer", "--dry-run", "--config", str(config_path)])

    assert cli.main() == 2
    event = json.loads(capsys.readouterr().out)
    assert event["error"] == "log_store"
    assert event["detail"] in {"FileNotFoundError", "IsADirectoryError"}
    assert not (tmp_path / "checkpoint.json").exists()
