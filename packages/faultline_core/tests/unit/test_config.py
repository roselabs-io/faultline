"""Configuration loading behavior not covered by the package import test."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from faultline_core.config import (
    ApplicationConfig,
    ConfigError,
    FaultlineConfig,
    LokiConfig,
    PMHeaderConfig,
    load_config,
)

VALID_CONFIG = """
log_store_url: https://logs.example.invalid
applications:
  - name: example-app
    log_field: CONTAINER_NAME
    log_value: example-app
    repository: example-owner/example-repository
    excerpt_mode: none
    rate_cap: 5
pm_header:
  prefix: example
  stage: Ready
  work_type: Bug
comment_interval_seconds: 3600
checkpoint_path: /var/lib/faultline/checkpoint
"""


def test_loads_valid_configuration_and_defaults(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(VALID_CONFIG, encoding="utf-8")

    config = load_config(config_file)

    assert isinstance(config, FaultlineConfig)
    assert config.applications[0].rate_cap == 5
    assert config.applications[0].priority == "P1"
    assert config.applications[0].pm_header is None
    assert config.comment_interval_seconds == 3600
    assert config.applications[0].breadcrumbs.model_dump() == {
        "limit": 20,
        "before_seconds": 60,
        "request_id_fields": ["request_id", "correlation_id"],
    }


def test_source_block_and_legacy_keys_give_the_same_source(tmp_path: Path) -> None:
    explicit = VALID_CONFIG.replace("log_store_url: https://logs.example.invalid\n", "").replace(
        "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
        "    source:\n      type: victorialogs\n      url: https://logs.example.invalid\n"
        "      log_field: CONTAINER_NAME\n      log_value: example-app\n",
    )
    legacy_file, explicit_file = tmp_path / "legacy.yaml", tmp_path / "explicit.yaml"
    legacy_file.write_text(VALID_CONFIG, encoding="utf-8")
    explicit_file.write_text(explicit, encoding="utf-8")

    assert load_config(explicit_file).applications[0].source == load_config(legacy_file).applications[0].source


def test_loads_an_asana_tracker_with_an_optional_section(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        VALID_CONFIG.replace(
            "repository: example-owner/example-repository", "tracker: {type: asana, project: '1200', section: '1300'}"
        ),
        encoding="utf-8",
    )

    tracker = load_config(config_file).applications[0].tracker

    assert (tracker.type, tracker.project, tracker.section) == ("asana", "1200", "1300")  # type: ignore[union-attr]


def test_loads_an_intake_tracker_with_optional_metadata(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        VALID_CONFIG.replace(
            "repository: example-owner/example-repository",
            "tracker: {type: intake, url: 'https://intake.example.invalid', project: example-project,\n"
            "           token_env: FAULTLINE_INTAKE_TOKEN, metadata: {stage: Ready, paths: 'packages/**'}}",
        ),
        encoding="utf-8",
    )

    tracker = load_config(config_file).applications[0].tracker

    assert tracker.type == "intake"  # type: ignore[union-attr]
    assert (tracker.url, tracker.project, tracker.token_env) == (  # type: ignore[union-attr]
        "https://intake.example.invalid",
        "example-project",
        "FAULTLINE_INTAKE_TOKEN",
    )
    assert tracker.metadata == {"stage": "Ready", "paths": "packages/**"}  # type: ignore[union-attr]

    plain_file = tmp_path / "plain.yaml"
    plain_file.write_text(
        VALID_CONFIG.replace(
            "repository: example-owner/example-repository",
            "tracker: {type: intake, url: 'https://intake.example.invalid', project: example-project,\n"
            "           token_env: FAULTLINE_INTAKE_TOKEN}",
        ),
        encoding="utf-8",
    )

    assert load_config(plain_file).applications[0].tracker.metadata == {}  # type: ignore[union-attr]


def test_application_pm_header_is_optional_and_loaded(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        VALID_CONFIG.replace(
            "rate_cap: 5", "rate_cap: 5\n    pm_header: {prefix: other, stage: Backlog, work_type: Feature}"
        ),
        encoding="utf-8",
    )

    config = load_config(config_file)

    assert config.applications[0].pm_header == PMHeaderConfig(prefix="other", stage="Backlog", work_type="Feature")
    assert config.pm_header.prefix == "example"


def test_loads_a_loki_source_with_authentication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAULTLINE_TEST_LOKI_PASSWORD", "unused")
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        VALID_CONFIG.replace(
            "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
            "    source:\n      type: loki\n      url: https://loki.example.invalid\n"
            "      labels: {app: example-app, env: prod}\n      level_field: log.level\n"
            "      auth: {type: basic, username: faultline, password_env: FAULTLINE_TEST_LOKI_PASSWORD}\n",
        ),
        encoding="utf-8",
    )

    source = load_config(config_file).applications[0].source

    assert isinstance(source, LokiConfig)
    assert (source.labels, source.level_field, source.min_level) == (
        {"app": "example-app", "env": "prod"},
        "log.level",
        "error",
    )


@pytest.mark.parametrize(
    ("original", "replacement", "field"),
    [
        (
            "log_store_url: https://logs.example.invalid",
            "log_store_url: /relative",
            "applications.0.source.victorialogs.url",
        ),
        (
            "repository: example-owner/example-repository",
            "repository: invalid",
            "applications.0.tracker.github.repository",
        ),
        (
            "repository: example-owner/example-repository",
            "tracker: {type: asana, project: abc}",
            "applications.0.tracker.asana.project",
        ),
        (
            "repository: example-owner/example-repository",
            "tracker: {type: asana, project: '1', section: abc}",
            "applications.0.tracker.asana.section",
        ),
        (
            "repository: example-owner/example-repository",
            "tracker: {type: intake, url: /relative, project: p, token_env: FAULTLINE_INTAKE_TOKEN}",
            "applications.0.tracker.intake.url",
        ),
        (
            "repository: example-owner/example-repository",
            "tracker: {type: intake, url: 'https://intake.example.invalid', project: '', token_env: V}",
            "applications.0.tracker.intake.project",
        ),
        (
            "repository: example-owner/example-repository",
            "tracker: {type: intake, url: 'https://intake.example.invalid', project: p, token_env: ''}",
            "applications.0.tracker.intake.token_env",
        ),
        ("excerpt_mode: none", "excerpt_mode: summary", "applications.0.excerpt_mode"),
        ("rate_cap: 5", "rate_cap: 0", "applications.0.rate_cap"),
        ("name: example-app", "name: ''", "applications.0.name"),
        ("log_field: CONTAINER_NAME", "log_field: ''", "applications.0.source.victorialogs.log_field"),
        ("log_value: example-app", "log_value: ''", "applications.0.source.victorialogs.log_value"),
        ("rate_cap: 5", "priority: ''", "applications.0.priority"),
        ("prefix: example", "prefix: ''", "pm_header.prefix"),
        ("stage: Ready", "stage: ''", "pm_header.stage"),
        ("work_type: Bug", "work_type: ''", "pm_header.work_type"),
        ("comment_interval_seconds: 3600", "comment_interval_seconds: 0", "comment_interval_seconds"),
        ("checkpoint_path: /var/lib/faultline/checkpoint", "checkpoint_path: 123", "checkpoint_path"),
        (
            VALID_CONFIG.split("applications:\n")[1].split("pm_header:")[0],
            "  []\n",
            "applications",
        ),
        (
            "pm_header:",
            VALID_CONFIG.split("applications:\n")[1].split("pm_header:")[0] + "pm_header:",
            "applications",
        ),
        ("rate_cap: 5", "breadcrumbs: {limit: -1}", "applications.0.breadcrumbs.limit"),
        ("rate_cap: 5", "breadcrumbs: {before_seconds: 0}", "applications.0.breadcrumbs.before_seconds"),
        ("rate_cap: 5", "breadcrumbs: {request_id_fields: ['']}", "applications.0.breadcrumbs.request_id_fields"),
        ("checkpoint_path:", "unknown: value\ncheckpoint_path:", "unknown"),
        (
            "checkpoint_path:",
            "alerts: {port: 0, tracker: {type: github, repository: a/b}}\ncheckpoint_path:",
            "alerts.port",
        ),
        (
            "checkpoint_path:",
            "alerts: {tracker: {type: github, repository: a}}\ncheckpoint_path:",
            "alerts.tracker.github.repository",
        ),
        ("checkpoint_path:", "notifications: {url: /relative}\ncheckpoint_path:", "notifications.url"),
        ("checkpoint_path:", "notifications: {digest_after: 0}\ncheckpoint_path:", "notifications.digest_after"),
        ("rate_cap: 5", "unknown: value", "applications.0.unknown"),
        ("rate_cap: 5", "source: {type: unknown}", "applications.0.source"),
        (
            "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
            "    source: {type: loki, url: https://loki.example.invalid, labels: {bad-name: x}}\n",
            "applications.0.source.loki.labels",
        ),
        (
            "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
            "    source: {type: loki, url: https://loki.example.invalid, labels: {}}\n",
            "applications.0.source.loki.labels",
        ),
        (
            "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
            "    source: {type: loki, url: https://loki.example.invalid, labels: {app: x}, level_label: bad-name}\n",
            "applications.0.source.loki.level_label",
        ),
        (
            "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
            "    source: {type: loki, url: https://loki.example.invalid, labels: {app: x}, min_level: notice}\n",
            "applications.0.source.loki.min_level",
        ),
        (
            "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
            "    source: {type: loki, url: https://loki.example.invalid, labels: {app: x},\n"
            "      auth: {type: bearer, token_env: FAULTLINE_TEST_UNSET}}\n",
            "applications.0.source.loki.auth.bearer.token_env",
        ),
        ("stage: Ready", "unknown: value", "pm_header.unknown"),
        ("rate_cap: 5", "pm_header: {prefix: '', stage: Ready, work_type: Bug}", "applications.0.pm_header.prefix"),
        ("rate_cap: 5", "pm_header: {prefix: a, stage: '', work_type: Bug}", "applications.0.pm_header.stage"),
        ("rate_cap: 5", "pm_header: {prefix: a, stage: Ready, work_type: ''}", "applications.0.pm_header.work_type"),
        (
            "rate_cap: 5",
            "pm_header: {prefix: a, stage: Ready, work_type: Bug, unknown: x}",
            "applications.0.pm_header.unknown",
        ),
        ("rate_cap: 5", "source: {type: journald, unit: ''}", "applications.0.source.journald.unit"),
        (
            "rate_cap: 5",
            "source: {type: journald, unit: a.service, level: loud}",
            "applications.0.source.journald.level",
        ),
    ],
)
def test_invalid_configuration_names_field(tmp_path: Path, original: str, replacement: str, field: str) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(VALID_CONFIG.replace(original, replacement), encoding="utf-8")

    with pytest.raises(ConfigError) as error:
        load_config(config_file)

    assert f"{field}:" in str(error.value)


@pytest.mark.parametrize("source", [{"type": "jsonlines", "min_level": "loud"}, {"type": "jsonlines", "path": " "}])
def test_jsonlines_source_rejects_invalid_values(source: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        ApplicationConfig(name="a", source=source, tracker={"type": "github", "repository": "o/r"}, excerpt_mode="none")


GITLAB_CONFIG = VALID_CONFIG.replace(
    "    repository: example-owner/example-repository\n",
    "    tracker:\n      type: gitlab\n      project: group/sub/shop\n      url: https://gitlab.example.com\n"
    "      labels: [faultline]\n",
)


def test_gitlab_tracker_block_is_read(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(GITLAB_CONFIG, encoding="utf-8")

    tracker = load_config(config_file).applications[0].tracker

    assert (tracker.type, tracker.project, tracker.url, tracker.labels) == (  # type: ignore[union-attr]
        "gitlab",
        "group/sub/shop",
        "https://gitlab.example.com",
        ["faultline"],
    )


@pytest.mark.parametrize(
    ("project_line", "expected"),
    [("project: 12345", "12345"), ("project: '12345'", "12345")],
)
def test_gitlab_numeric_project_id_is_read_as_a_string(tmp_path: Path, project_line: str, expected: str) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(GITLAB_CONFIG.replace("project: group/sub/shop", project_line), encoding="utf-8")

    tracker = load_config(config_file).applications[0].tracker

    assert tracker.project == expected  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("original", "replacement", "field"),
    [
        ("project: group/sub/shop", "project: ''","applications.0.tracker.gitlab.project"),
        ("url: https://gitlab.example.com", "url: gitlab.example.com", "applications.0.tracker.gitlab.url"),
    ],
)
def test_invalid_gitlab_tracker_names_the_field(tmp_path: Path, original: str, replacement: str, field: str) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(GITLAB_CONFIG.replace(original, replacement), encoding="utf-8")

    with pytest.raises(ConfigError, match=field):
        load_config(config_file)


ELASTICSEARCH_CONFIG = VALID_CONFIG.replace("log_store_url: https://logs.example.invalid\n", "").replace(
    "    log_field: CONTAINER_NAME\n    log_value: example-app\n",
    "    source:\n      type: elasticsearch\n      url: https://search.example.invalid:9200\n      index: logs-*\n"
    "      log_field: service.name\n      log_value: example-app\n",
)


@pytest.mark.parametrize(
    ("settings", "error"),
    [
        ("", None),
        ("      api_key_env: EXAMPLE_API_KEY\n", None),
        ("      username: example\n      password_env: EXAMPLE_PASSWORD\n", None),
        ("      username: example\n", "username and password_env are set together"),
        ("      password_env: EXAMPLE_PASSWORD\n", "username and password_env are set together"),
        (
            "      api_key_env: EXAMPLE_API_KEY\n      username: example\n      password_env: EXAMPLE_PASSWORD\n",
            "api_key_env and username are not set together",
        ),
        ("      level: warn\n", "applications.0.source.elasticsearch.level:"),
        ("      level_field: ''\n", "applications.0.source.elasticsearch.level_field:"),
    ],
)
def test_elasticsearch_source(tmp_path: Path, settings: str, error: str | None) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        ELASTICSEARCH_CONFIG.replace("      log_value: example-app\n", "      log_value: example-app\n" + settings),
        encoding="utf-8",
    )

    if error is None:
        source = load_config(config_file).applications[0].source
        assert (source.level_field, source.timestamp_field, source.level) == ("log.level", "@timestamp", "error")
    else:
        with pytest.raises(ConfigError) as raised:
            load_config(config_file)
        assert error in str(raised.value)


LEGACY_SELECTOR = "    log_field: CONTAINER_NAME\n    log_value: example-app\n"


def with_source(source: str) -> str:
    return VALID_CONFIG.replace(LEGACY_SELECTOR, f"    source: {source}\n")


def test_docker_source_loads_with_defaults(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    source = "{type: docker, url: 'unix:///var/run/docker.sock', container: example-app}"
    config_file.write_text(with_source(source), encoding="utf-8")

    source = load_config(config_file).applications[0].source

    assert (source.container, source.label, source.level, source.level_field, source.level_pattern) == (
        "example-app", None, "error", "level", None,
    )

PATTERN_FIELD = "applications.0.source.docker.level_pattern"


@pytest.mark.parametrize(
    ("source", "field"),
    [
        ("{type: docker, url: 'unix:///var/run/docker.sock'}", "applications.0.source.docker"),
        ("{type: docker, url: 'unix:///s', container: a, label: b}", "applications.0.source.docker"),
        ("{type: docker, url: 'unix://host/s', container: a}", "applications.0.source.docker.url"),
        ("{type: docker, url: 'http://d', container: a, level: info}", "applications.0.source.docker.level"),
        ("{type: docker, url: 'http://d', container: a, level_pattern: '('}", PATTERN_FIELD),
        ("{type: docker, url: 'http://d', container: a, level_pattern: 'ERROR'}", PATTERN_FIELD),
        ("{type: docker, url: 'http://d', container: ''}", "applications.0.source.docker.container"),
    ],
)
def test_invalid_docker_source_names_field(tmp_path: Path, source: str, field: str) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(with_source(source), encoding="utf-8")

    with pytest.raises(ConfigError) as error:
        load_config(config_file)

    assert f"{field}:" in str(error.value)
