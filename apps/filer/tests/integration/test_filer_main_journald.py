"""`faultline-filer` against a failing or missing `journalctl`, the log source of `journald` configurations."""

import json
import stat
import sys
from pathlib import Path

import pytest
from faultline_filer import main as cli


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    script = tmp_path / "bin" / "journalctl"
    script.parent.mkdir()
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(script.parent))


@pytest.mark.parametrize("journalctl", ["echo 'no journal access' >&2; exit 1", None])
def test_run_reports_a_failing_or_missing_journalctl_as_a_log_store_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], journalctl: str | None
) -> None:
    if journalctl is None:
        monkeypatch.setenv("PATH", str(tmp_path))
    else:
        _install(tmp_path, monkeypatch, journalctl)
    checkpoint = tmp_path / "checkpoint.json"
    config = tmp_path / "config.yaml"
    config.write_text(
        "applications:\n"
        "  - name: example-app\n"
        "    source: {type: journald, unit: example-app.service}\n"
        "    repository: example-owner/example-repository\n"
        "    excerpt_mode: none\n"
        "pm_header: {prefix: example, stage: Ready, work_type: Bug}\n"
        f"checkpoint_path: {checkpoint}\n"
    )
    monkeypatch.setattr(sys, "argv", ["faultline-filer", "--dry-run", "--config", str(config)])

    assert cli.main() == 2

    output = capsys.readouterr()
    assert json.loads(output.out.splitlines()[-1])["error"] == "log_store"
    assert output.err == ""
    assert not checkpoint.exists()
