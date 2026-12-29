import json
import sys

import pytest
from faultline_alerts import main as cli


ALERTS = "alerts: {host: 127.0.0.1, port: 9095, tracker: {type: github, repository: example-owner/infra}}\n"


@pytest.mark.parametrize(
    ("alerts", "secret", "detail"),
    [
        (False, "example-secret", "alerts: not configured"),
        (True, None, "missing environment variable FAULTLINE_ALERTS_SECRET"),
    ],
)
def test_alerts_command_requires_its_configuration_and_secret(tmp_path, monkeypatch, capsys, alerts, secret, detail):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""applications:
  - name: example-app
    source: {{type: journald, unit: example.service}}
    tracker: {{type: github, repository: example-owner/example-repository}}
    excerpt_mode: none
pm_header: {{prefix: example, stage: Ready, work_type: Bug}}
checkpoint_path: {tmp_path / "checkpoint.json"}
""" + (ALERTS if alerts else ""),
        encoding="utf-8",
    )
    monkeypatch.setenv("FAULTLINE_GITHUB_TOKEN", "recorded-token")
    if secret:
        monkeypatch.setenv("FAULTLINE_ALERTS_SECRET", secret)
    else:
        monkeypatch.delenv("FAULTLINE_ALERTS_SECRET", raising=False)
    monkeypatch.setattr(sys, "argv", ["faultline-alerts", "--config", str(config_path)])

    assert cli.main() == 1
    assert json.loads(capsys.readouterr().out) == {"event": "error", "error": "configuration", "detail": detail}
