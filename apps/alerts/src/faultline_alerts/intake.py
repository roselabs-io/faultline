"""Grafana alert intake: `faultline-alerts` serves `POST /alerts` and files each alert of a webhook as a ticket.

A request carries `Authorization: Bearer <secret>`, the secret being the environment variable `FAULTLINE_ALERTS_SECRET`
(Grafana's webhook contact point sends it with the authorization scheme `Bearer` and the secret as credentials). A
request without it answers 401 and reads nothing; a body that is not a Grafana webhook answers 400.

An alert is identified by its label set, which holds the rule's `alertname` and `grafana_folder`: its digest is the
first 16 hexadecimal characters of the SHA-256 of the labels as sorted `name=value` lines, stored on the ticket as a
log fingerprint is (`docs/trackers.md`). An episode is one `startsAt` of the alert. Per alert:

- firing, with an open ticket: one comment per episode, `<!-- faultline alert firing -->` then `Firing since:`; an
  episode the ticket body or a firing comment already names adds nothing, so Grafana's repeated notifications of
  one episode write once;
- firing, without an open ticket: a new ticket, its body starting with the PM header block, linking the newest
  closed ticket of the alert when there is one;
- resolved, with an open ticket: one comment per episode, `<!-- faultline alert resolved -->` then `Resolved:` and
  `Firing since:`. The ticket stays open; it is closed by the pull request that fixes it;
- resolved, without an open ticket: nothing.

Requests are handled one at a time. A tracker failure answers 502, so Grafana retries the notification; alerts of the
request handled before the failure stay filed.

Limits:

- A label that changes between notifications (a value in a label) makes another alert and another ticket.
- GitHub's search index adds a new ticket after a delay, so a notification of a new alert repeated within that delay
  can open a second ticket.
- No rate cap applies to alert tickets; Grafana's grouping and repeat interval bound them.
"""

import asyncio
import hashlib
import hmac
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from faultline_core.config import AlertsConfig, PMHeaderConfig
from faultline_core.filer import iso, pm_block
from faultline_core.log import log
from faultline_core.notify import Notifier, ticket
from faultline_core.trackers.base import Comment, Issue, NewIssue, Tracker

SECRET_VARIABLE = "FAULTLINE_ALERTS_SECRET"
FIRING_MARKER = "<!-- faultline alert firing -->"
RESOLVED_MARKER = "<!-- faultline alert resolved -->"
_TITLE_LIMIT = 256


class GrafanaAlert(BaseModel):
    """One alert of a Grafana webhook; the fields faultline reads."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = {}
    starts_at: datetime = Field(alias="startsAt")
    ends_at: datetime = Field(alias="endsAt")
    generator_url: str = Field(default="", alias="generatorURL")
    value_string: str = Field(default="", alias="valueString")


class GrafanaWebhook(BaseModel):
    model_config = ConfigDict(extra="ignore")

    alerts: list[GrafanaAlert]


@dataclass(frozen=True)
class Handled:
    digest: str
    action: Literal["created", "commented", "unchanged", "ignored"]
    issue: Issue | None


def alert_digest(labels: dict[str, str]) -> str:
    lines = "\n".join(f"{name}={value}" for name, value in sorted(labels.items()))
    return hashlib.sha256(lines.encode()).hexdigest()[:16]


async def handle(tracker: Tracker, alert: GrafanaAlert, pm_header: PMHeaderConfig, priority: str) -> Handled:
    """Open, comment on or leave the alert's ticket, as the module states."""
    digest = alert_digest(alert.labels)
    found = await tracker.find(digest)
    current = next((issue for issue in found if issue.state == "open"), None)
    since = f"Firing since: {iso(alert.starts_at)}"
    if alert.status == "firing" and current is None:
        content = _ticket(alert, pm_header, priority, found[0] if found else None)
        issue = await tracker.create(NewIssue(_title(alert), content, digest))
        return Handled(digest, "created", issue)
    if current is None:
        return Handled(digest, "ignored", None)
    comments = await tracker.comments(current.ref)
    if alert.status == "firing":
        if since in current.body.splitlines() or _names(comments, FIRING_MARKER, since):
            return Handled(digest, "unchanged", current)
        await tracker.comment(current.ref, "\n".join((FIRING_MARKER, since, *_annotations(alert))))
        return Handled(digest, "commented", current)
    if _names(comments, RESOLVED_MARKER, since):
        return Handled(digest, "unchanged", current)
    await tracker.comment(current.ref, "\n".join((RESOLVED_MARKER, f"Resolved: {iso(alert.ends_at)}", since)))
    return Handled(digest, "commented", current)


def _names(comments: list[Comment], marker: str, line: str) -> bool:
    return any(comment.body.startswith(marker) and line in comment.body.splitlines() for comment in comments)


def _title(alert: GrafanaAlert) -> str:
    parts = [alert.labels.get("alertname", "alert"), " ".join(alert.annotations.get("summary", "").split())]
    return ": ".join(part for part in parts if part)[:_TITLE_LIMIT]


def _annotations(alert: GrafanaAlert) -> list[str]:
    names = [name for name in ("summary", "description") if name in alert.annotations]
    return [f"{name.capitalize()}: {alert.annotations[name]}" for name in names]


def _ticket(alert: GrafanaAlert, pm_header: PMHeaderConfig, priority: str, closed: Issue | None) -> str:
    details = [f"Alert: {alert.labels.get('alertname', '')}", f"Firing since: {iso(alert.starts_at)}"]
    details += _annotations(alert)
    if alert.value_string:
        details.append(f"Values: {alert.value_string}")
    if alert.generator_url:
        details.append(f"Source: {alert.generator_url}")
    details.append("Labels:")
    details += [f"- {name}={value}" for name, value in sorted(alert.labels.items())]
    sections = [pm_block(pm_header, priority), "\n".join(details)]
    if closed:
        sections.append(f"Previous issue for this alert: {closed.url}")
    return "\n\n".join(sections)


class Intake:
    """The `POST /alerts` endpoint: checks the secret, files each alert, pushes the tickets it opened."""

    def __init__(
        self,
        config: AlertsConfig,
        pm_header: PMHeaderConfig,
        tracker: Tracker,
        secret: str,
        notifier: Notifier | None,
    ) -> None:
        self._config = config
        self._pm_header = pm_header
        self._tracker = tracker
        self._secret = f"Bearer {secret}".encode()
        self._notifier = notifier
        self._lock = asyncio.Lock()

    def app(self) -> Starlette:
        return Starlette(routes=[Route("/alerts", self.receive, methods=["POST"])])

    async def receive(self, request: Request) -> Response:
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), self._secret):
            log("rejected", status=401)
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        try:
            webhook = GrafanaWebhook.model_validate_json(await request.body())
        except ValidationError:
            log("rejected", status=400)
            return JSONResponse({"error": "invalid_payload"}, status_code=400)
        async with self._lock:
            return await self._file(webhook)

    async def _file(self, webhook: GrafanaWebhook) -> Response:
        opened = []
        status = 200
        try:
            for alert in webhook.alerts:
                handled = await handle(self._tracker, alert, self._pm_header, self._config.priority)
                log(
                    "alert",
                    status=alert.status,
                    digest=handled.digest,
                    action=handled.action,
                    ref=handled.issue.ref if handled.issue else None,
                )
                if handled.action == "created" and handled.issue:
                    opened.append(ticket(self._config.tracker, handled.issue))
        except (httpx.HTTPError, ValueError, KeyError) as error:
            log("error", error="tracker", detail=type(error).__name__)
            status = 502
        if self._notifier and opened:
            await self._notifier.send(opened, [], datetime.now(UTC))
        return JSONResponse({"alerts": len(webhook.alerts), "opened": len(opened)}, status_code=status)
