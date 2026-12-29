"""Issue tracker adapters and the registry that opens the tracker of each configured application.

`ADAPTERS` maps a tracker config's `type` to a function that builds the adapter from a shared `httpx.AsyncClient`,
the credential read from the environment and the tracker config. `docs/trackers.md` states how to add one.
"""

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager

import httpx

from faultline_core.config import (
    AsanaConfig,
    FaultlineConfig,
    GitHubConfig,
    GitLabConfig,
    IntakeConfig,
    JiraConfig,
    TrackerConfig,
)
from faultline_core.trackers.asana import Asana
from faultline_core.trackers.base import Tracker
from faultline_core.trackers.github import GitHub
from faultline_core.trackers.gitlab import GitLab
from faultline_core.trackers.intake import Intake
from faultline_core.trackers.jira import Jira

GITHUB_API = "https://api.github.com"
GITLAB_URL = "https://gitlab.com"
ASANA_API = "https://app.asana.com/api/1.0"
TOKEN_NAMES = {
    "github": "FAULTLINE_GITHUB_TOKEN",
    "gitlab": "FAULTLINE_GITLAB_TOKEN",
    "jira": "FAULTLINE_JIRA_TOKEN",
    "asana": "FAULTLINE_ASANA_TOKEN",
}


def _github(client: httpx.AsyncClient, token: str, config: GitHubConfig) -> GitHub:
    return GitHub(client, token, config.repository)


def _gitlab(client: httpx.AsyncClient, token: str, config: GitLabConfig) -> GitLab:
    return GitLab(client, token, f"{config.url.rstrip('/')}/api/v4", config.project, config.labels)


def _jira(client: httpx.AsyncClient, token: str, config: JiraConfig) -> Jira:
    return Jira(client, token, config)


def _asana(client: httpx.AsyncClient, token: str, config: AsanaConfig) -> Asana:
    return Asana(client, token, config.project, config.section)


def _intake(client: httpx.AsyncClient, token: str, config: IntakeConfig) -> Intake:
    return Intake(client, token, config)


ADAPTERS = {"github": _github, "gitlab": _gitlab, "jira": _jira, "asana": _asana, "intake": _intake}
BASE_URLS: dict[str, Callable[[TrackerConfig], str]] = {
    "github": lambda config: GITHUB_API,
    "gitlab": lambda config: GITLAB_URL,
    "jira": lambda config: config.url,
    "asana": lambda config: ASANA_API,
    "intake": lambda config: config.url,
}


def token_variable(config: TrackerConfig) -> str:
    """The environment variable that holds the tracker's credential: the name the configuration gives an
    intake tracker, the fixed name of every other type."""
    return config.token_env if isinstance(config, IntakeConfig) else TOKEN_NAMES[config.type]


def missing_credentials(config: FaultlineConfig, environment: Mapping[str, str]) -> list[str]:
    """Names of the credential variables that the configured trackers need and `environment` lacks."""
    names = {token_variable(application.tracker) for application in config.applications}
    if config.alerts is not None:
        names.add(token_variable(config.alerts.tracker))
    return sorted(name for name in names if not environment.get(name))


def tracker_label(config: TrackerConfig) -> str:
    """The repository or project a tracker files into, as a person reads it: `owner/name` on GitHub."""
    return config.repository if isinstance(config, GitHubConfig) else config.project


def tracker_key(config: TrackerConfig) -> str:
    """An identifier of the tracker that differs between tracker types and between the instances of Jira, GitLab or
    an intake API."""
    if isinstance(config, JiraConfig | GitLabConfig | IntakeConfig):
        return f"{config.type}:{config.url}/{config.project}"
    return f"{config.type}:{tracker_label(config)}"


@asynccontextmanager
async def open_trackers(
    config: FaultlineConfig, environment: Mapping[str, str], transport: httpx.AsyncBaseTransport | None = None
) -> AsyncIterator[Mapping[str, Tracker]]:
    """The tracker of each application by name; trackers with one API root share one client, closed on exit."""
    configs = {application.name: application.tracker for application in config.applications}
    async with open_by_name(configs, environment, transport) as trackers:
        yield trackers


@asynccontextmanager
async def open_by_name(
    configs: Mapping[str, TrackerConfig],
    environment: Mapping[str, str],
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[Mapping[str, Tracker]]:
    """The tracker of each config under its name; trackers with one API root share one client, closed on exit."""
    async with AsyncExitStack() as stack:
        clients: dict[str, httpx.AsyncClient] = {}
        trackers: dict[str, Tracker] = {}
        for name, tracker_config in configs.items():
            kind = tracker_config.type
            root = BASE_URLS[kind](tracker_config)
            if root not in clients:
                options = {} if transport is None else {"transport": transport}
                clients[root] = await stack.enter_async_context(httpx.AsyncClient(base_url=root, **options))
            trackers[name] = ADAPTERS[kind](clients[root], environment[token_variable(tracker_config)], tracker_config)
        yield trackers
