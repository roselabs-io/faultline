"""Deployment configuration schema and YAML loader for faultline."""

import os
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path("/etc/faultline/config.yaml")


class VictoriaLogsConfig(BaseModel):
    """Read an application's entries from VictoriaLogs: those whose `log_field` equals `log_value`."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["victorialogs"]
    url: str
    log_field: str
    log_value: str

    @field_validator("log_field", "log_value")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    @field_validator("url")
    @classmethod
    def absolute_http_url(cls, value: str) -> str:
        return _absolute_http_url(value)


class JournaldConfig(BaseModel):
    """Read an application's entries from the local systemd journal: those of `unit` at `level` or more severe."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["journald"]
    unit: str
    level: Literal["emerg", "alert", "crit", "err", "warning", "notice", "info", "debug"] = "err"

    @field_validator("unit")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


class BasicAuthConfig(BaseModel):
    """HTTP basic authentication; the password is read from the environment variable `password_env`."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["basic"]
    username: str
    password_env: str

    @field_validator("password_env")
    @classmethod
    def password_set(cls, value: str) -> str:
        return _environment_variable(value)


class BearerAuthConfig(BaseModel):
    """A bearer token, read from the environment variable `token_env`."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["bearer"]
    token_env: str

    @field_validator("token_env")
    @classmethod
    def token_set(cls, value: str) -> str:
        return _environment_variable(value)


class LokiConfig(BaseModel):
    """Read an application's entries from Grafana Loki: the streams whose labels equal `labels`.

    The severity is the label `level_label`, or the field `level_field` of the JSON line when that is set; entries
    below `min_level` are not read.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["loki"]
    url: str
    labels: dict[str, str] = Field(min_length=1)
    level_label: str = "level"
    level_field: str | None = None
    min_level: Literal["trace", "debug", "info", "warn", "error", "fatal"] = "error"
    auth: Annotated[BasicAuthConfig | BearerAuthConfig, Field(discriminator="type")] | None = None

    @field_validator("url")
    @classmethod
    def absolute_http_url(cls, value: str) -> str:
        return _absolute_http_url(value)

    @field_validator("labels")
    @classmethod
    def label_names(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            _label_name(name)
        return value

    @field_validator("level_label")
    @classmethod
    def level_label_name(cls, value: str) -> str:
        return _label_name(value)

    @field_validator("level_field")
    @classmethod
    def non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be empty")
        return value


class JsonLinesConfig(BaseModel):
    """Read an application's entries from JSON lines in the file `path`, or from standard input without `path`.

    The `*_field` names select the keys of each JSON object that hold the timestamp, the severity text and the
    message. Entries below `min_level` are not read.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["jsonlines"]
    path: str | None = None
    min_level: Literal["trace", "debug", "info", "warn", "error", "fatal"] = "error"
    timestamp_field: str = "timestamp"
    level_field: str = "level"
    message_field: str = "message"

    @field_validator("path", "timestamp_field", "level_field", "message_field")
    @classmethod
    def non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be empty")
        return value


class ElasticsearchConfig(BaseModel):
    """Read an application's entries from an Elasticsearch or OpenSearch `index`: those whose `log_field` is
    `log_value`.

    `level_field` and `timestamp_field` name the fields holding the level and the time of an entry; `level` is the
    lowest level read. The credentials are read from the environment variables the config names: `api_key_env`
    holds an encoded Elasticsearch API key, `password_env` the password of `username` for basic authentication.
    Without either, requests carry no credentials.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["elasticsearch"]
    url: str
    index: str
    log_field: str
    log_value: str
    level_field: str = "log.level"
    timestamp_field: str = "@timestamp"
    level: Literal["error", "fatal"] = "error"
    api_key_env: str | None = None
    username: str | None = None
    password_env: str | None = None

    @field_validator("index", "log_field", "log_value", "level_field", "timestamp_field")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    @field_validator("url")
    @classmethod
    def absolute_http_url(cls, value: str) -> str:
        return _absolute_http_url(value)

    @model_validator(mode="after")
    def one_credential(self) -> "ElasticsearchConfig":
        if (self.username is None) != (self.password_env is None):
            raise ValueError("username and password_env are set together")
        if self.api_key_env is not None and self.username is not None:
            raise ValueError("api_key_env and username are not set together")
        return self


class DockerConfig(BaseModel):
    """Read an application's entries from the logs of Docker containers.

    `url` is the Docker Engine API: an HTTP(S) URL or `unix:///path/to/docker.sock`. The containers are those named
    `container`, or those carrying the label `label` (`key` or `key=value`); exactly one of the two is set. `level`
    is the lowest severity yielded. A JSON line states its severity in the field `level_field`; another line states it
    in the group `level` of the regular expression `level_pattern`, searched in the line.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["docker"]
    url: str
    container: str | None = None
    label: str | None = None
    level: Literal["warn", "error", "fatal"] = "error"
    level_field: str = "level"
    level_pattern: str | None = None

    @field_validator("url")
    @classmethod
    def engine_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme == "unix" and parsed.path.startswith("/") and not parsed.netloc:
            return value
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("must be an absolute HTTP or HTTPS URL or unix:///path")
        return value

    @field_validator("container", "label", "level_field")
    @classmethod
    def non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be empty")
        return value

    @field_validator("level_pattern")
    @classmethod
    def pattern_with_level_group(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            compiled = re.compile(value)
        except re.error as error:
            raise ValueError(f"must be a regular expression: {error}") from error
        if "level" not in compiled.groupindex:
            raise ValueError("must have a group named level")
        return value

    @model_validator(mode="after")
    def one_selector(self) -> "DockerConfig":
        if (self.container is None) == (self.label is None):
            raise ValueError("set exactly one of container and label")
        return self


def _absolute_http_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("must be an absolute HTTP or HTTPS URL")
    return value


def _label_name(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", value):
        raise ValueError(f"label name {value!r} must match [a-zA-Z_][a-zA-Z0-9_]*")
    return value


def _environment_variable(value: str) -> str:
    if value not in os.environ:
        raise ValueError(f"environment variable {value!r} is not set")
    return value


# One member per adapter in `faultline_core.sources`.
SourceConfig = Annotated[
    VictoriaLogsConfig | LokiConfig | JsonLinesConfig | ElasticsearchConfig | DockerConfig | JournaldConfig,
    Field(discriminator="type"),
]


class GitHubConfig(BaseModel):
    """File issues on a GitHub repository, `owner/name`."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["github"]
    repository: str

    @field_validator("repository")
    @classmethod
    def owner_repository(cls, value: str) -> str:
        parts = value.split("/")
        if len(parts) != 2 or any(not part for part in parts):
            raise ValueError("must use owner/name format")
        return value


class GitLabConfig(BaseModel):
    """File issues on a GitLab project, by path (`group/project`) or numeric ID, on gitlab.com or at `url`."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["gitlab"]
    project: str
    url: str = "https://gitlab.com"
    labels: list[str] = []

    @field_validator("project", mode="before")
    @classmethod
    def numeric_project_id(cls, value: object) -> object:
        # YAML reads an unquoted `project: 12345` as an int.
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value

    @field_validator("project")
    @classmethod
    def non_empty_project(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    @field_validator("url")
    @classmethod
    def absolute_http_url(cls, value: str) -> str:
        return _absolute_http_url(value)


class JiraConfig(BaseModel):
    """File issues in a Jira project. `email` selects basic authentication with the API token; without it the
    token is sent as a bearer credential. `deployment` selects the REST API: v3 on Jira Cloud, v2 on Data Center."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["jira"]
    url: str
    project: str
    issue_type: str = "Bug"
    email: str | None = None
    deployment: Literal["cloud", "data_center"] = "cloud"

    @field_validator("url")
    @classmethod
    def absolute_http_url(cls, value: str) -> str:
        return _absolute_http_url(value).rstrip("/")

    @field_validator("project")
    @classmethod
    def project_key(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", value):
            raise ValueError("must be a Jira project key")
        return value

    @field_validator("issue_type", "email")
    @classmethod
    def non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be empty")
        return value


class AsanaConfig(BaseModel):
    """File issues as tasks of an Asana project, and of one section of it when `section` is set."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["asana"]
    project: str
    section: str | None = None

    @field_validator("project", "section")
    @classmethod
    def gid(cls, value: str | None) -> str | None:
        if value is not None and not value.isdecimal():
            raise ValueError("must be an Asana gid, a decimal string")
        return value


class IntakeConfig(BaseModel):
    """File tickets through an HTTP intake API (`docs/trackers.md`): `url` is the address tickets are posted to,
    `project` the project they are filed in, and the bearer token is read from the environment variable `token_env`
    names. `metadata` is sent with each new ticket and `body_suffix` is appended to its body."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["intake"]
    url: str
    project: str
    token_env: str
    metadata: dict[str, str] = {}
    body_suffix: str = ""

    @field_validator("url")
    @classmethod
    def absolute_http_url(cls, value: str) -> str:
        return _absolute_http_url(value)

    @field_validator("project", "token_env")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


# One member per adapter in `faultline_core.trackers`.
TrackerConfig = Annotated[
    GitHubConfig | GitLabConfig | JiraConfig | AsanaConfig | IntakeConfig, Field(discriminator="type")
]


class BreadcrumbsConfig(BaseModel):
    """Which entries before an error are filed with it: at most `limit` (0 turns breadcrumbs off).

    Entries are matched by trace ID, then by the first of `request_id_fields` the error entry carries, then by
    the application's entries in the `before_seconds` before the error.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=20, ge=0)
    before_seconds: int = Field(default=60, gt=0)
    request_id_fields: list[str] = ["request_id", "correlation_id"]

    @field_validator("request_id_fields")
    @classmethod
    def non_empty_names(cls, value: list[str]) -> list[str]:
        if any(not name.strip() for name in value):
            raise ValueError("names must not be empty")
        return value


class PMHeaderConfig(BaseModel):
    """Values written to the PM header of created issues."""

    model_config = ConfigDict(extra="forbid", strict=True)

    prefix: str
    stage: str
    work_type: str

    @field_validator("prefix", "stage", "work_type")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


class ApplicationConfig(BaseModel):
    """Select log entries for one application and route issues to its tracker."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    source: SourceConfig
    tracker: TrackerConfig
    excerpt_mode: Literal["full", "none"]
    rate_cap: int = Field(default=5, gt=0)
    priority: str = "P1"
    breadcrumbs: BreadcrumbsConfig = Field(default_factory=BreadcrumbsConfig)
    pm_header: PMHeaderConfig | None = None

    @field_validator("name", "priority")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


class AlertsConfig(BaseModel):
    """Grafana alert intake (`faultline-alerts`): the address it listens on and where alert tickets are filed.

    `pm_header` replaces the top-level `pm_header` for alert tickets; `priority` is written to their PM header.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    host: str = "127.0.0.1"
    port: int = Field(default=9095, gt=0, lt=65536)
    tracker: TrackerConfig
    priority: str = "P1"
    pm_header: PMHeaderConfig | None = None

    @field_validator("host", "priority")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


class NotificationsConfig(BaseModel):
    """ntfy pushes for the tickets faultline opens and sees closed, sent to the ntfy server at `url`.

    When more than `digest_after` tickets open within `digest_minutes`, the further ones of a run or a webhook
    request are pushed as one digest.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    url: str = "https://ntfy.sh"
    digest_after: int = Field(default=5, gt=0)
    digest_minutes: int = Field(default=10, gt=0)

    @field_validator("url")
    @classmethod
    def absolute_http_url(cls, value: str) -> str:
        return _absolute_http_url(value)


class FaultlineConfig(BaseModel):
    """Settings shared by one faultline deployment."""

    model_config = ConfigDict(extra="forbid", strict=True)

    applications: list[ApplicationConfig] = Field(min_length=1)
    pm_header: PMHeaderConfig
    comment_interval_seconds: int = Field(default=3600, gt=0)
    checkpoint_path: Path
    alerts: AlertsConfig | None = None
    notifications: NotificationsConfig | None = None

    @field_validator("checkpoint_path", mode="before")
    @classmethod
    def path_from_yaml(cls, value: object) -> Path:
        if not isinstance(value, str):
            raise ValueError("must be a path string")
        return Path(value)

    @model_validator(mode="before")
    @classmethod
    def default_source(cls, data: object) -> object:
        """Read a file without per-application `source` as VictoriaLogs at `log_store_url`.

        Such an application names its selector in `log_field` and `log_value`; both keys and `log_store_url`
        are consumed here. An application with `repository` and no `tracker` is read as a GitHub tracker.
        """
        if not isinstance(data, dict) or not isinstance(data.get("applications"), list):
            return data
        url = data.get("log_store_url")
        data = {name: value for name, value in data.items() if name != "log_store_url"}
        data["applications"] = [_with_tracker(_with_source(item, url)) for item in data["applications"]]
        return data

    @field_validator("applications")
    @classmethod
    def unique_application_names(cls, value: list[ApplicationConfig]) -> list[ApplicationConfig]:
        names = [application.name for application in value]
        if len(names) != len(set(names)):
            raise ValueError("application names must be unique")
        return value


def _with_source(application: object, url: object) -> object:
    if not isinstance(application, dict) or "source" in application:
        return application
    legacy = {"log_field", "log_value"}
    source = {"type": "victorialogs", "url": url, **{key: application[key] for key in legacy if key in application}}
    return {key: value for key, value in application.items() if key not in legacy} | {"source": source}


def _with_tracker(application: object) -> object:
    if not isinstance(application, dict) or "tracker" in application or "repository" not in application:
        return application
    rest = {key: value for key, value in application.items() if key != "repository"}
    return rest | {"tracker": {"type": "github", "repository": application["repository"]}}


class ConfigError(ValueError):
    """Invalid or unreadable faultline configuration."""


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> FaultlineConfig:
    """Load and validate a YAML configuration file, naming invalid fields in errors."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise ConfigError(f"config: cannot read {path}: {error}") from error

    try:
        return FaultlineConfig.model_validate(data)
    except ValidationError as error:
        details = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'config'}: {item['msg']}"
            for item in error.errors()
        )
        raise ConfigError(details) from error
