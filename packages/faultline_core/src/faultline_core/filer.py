"""Files one fingerprint on the application's tracker: one open issue at most.

Per fingerprint, `file_issue` asks the tracker (`faultline_core.trackers.base.Tracker`) for the issues that carry it and
then:

- an open issue with the fingerprint: adds a comment with the count and last-seen time of the occurrences passed in,
  unless the issue's latest faultline comment or pending comment (or, without either, its creation) is newer than
  the comment interval. A throttled run adds its count to the pending-count line `<!-- faultline pending: <n> -->`,
  the last line of the issue's latest faultline comment; without one, it posts a pending comment that holds the
  line, and the next comment waits one interval after it. The next comment counts the pending count with its own.
  faultline does not edit an issue body after creating it, so its writes do not overwrite another program's edit
  of the body (a ticket sync moving the PM header's `stage`);
- a new issue body and each comment that reports occurrences hold the "Breadcrumbs" section of
  `Occurrences.breadcrumbs` (`excerpt.build_breadcrumbs`) when it has entries and the excerpt mode is `full`; the
  body's section follows the PM header, and a comment's follows its count and last-seen lines. A pending comment
  holds none;
- no open issue and no closed one: creates an issue whose body starts with the PM header block
  `<!-- <prefix>-pm` with `stage` and `work_type` from the configuration and the application's `priority`;
- only closed issues: creates an issue whose body links the newest closed issue.

Creating an issue counts against the application's rate cap in the checkpoint. With the cap reached in the current
hour window, no issue is created: the fingerprint and its occurrences are added to the checkpoint's suppressed
totals, and `report_suppressed` posts them, at most once per window, as one comment on the
application's newest open issue that carries a fingerprint. An issue belongs to the application whose name its
title starts with, followed by `: ` or nothing else. Comments on an existing issue are not counted against the cap.

Limits:

- A faultline comment or pending comment is recognised by its first line, so a person's comment that starts with
  the same marker is read, and edited, as faultline's.
- The issue body keeps the count of the run that created it; it is not updated.
- With several open issues for one fingerprint, the newest is commented.
- An issue whose title was edited so that it no longer starts with the application's name is not the
  application's; with application names `a` and `a: b` in one repository, `a`'s summary can go to `a: b`'s issue.
- Without an open faultline issue of the application, suppressed totals stay in the checkpoint until one exists.
- The GitHub search that finds the summary's issue returns at most the 1000 results GitHub's search allows.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from faultline_core.checkpoint import Checkpoint
from faultline_core.config import PMHeaderConfig
from faultline_core.entry import Breadcrumbs
from faultline_core.excerpt import build_breadcrumbs, build_excerpt, title_message
from faultline_core.fingerprint import Fingerprint
from faultline_core.trackers.base import Comment, Issue, NewIssue, Tracker

COMMENT_MARKER = "<!-- faultline comment -->"
PENDING_MARKER = "<!-- faultline pending comment -->"
_PENDING_COMMENT = f"{PENDING_MARKER}\nOccurrences seen within the comment interval are counted in the next comment."
_PENDING = re.compile(r"<!-- faultline pending: (\d+) -->")
SUPPRESSED_MARKER = "<!-- faultline suppressed -->"
_TITLE_LIMIT = 256


@dataclass(frozen=True)
class Occurrences:
    """The entries of one fingerprint seen since the checkpoint."""

    count: int
    first_seen: datetime
    last_seen: datetime
    entries: list[str]
    breadcrumbs: Breadcrumbs | None = None


@dataclass(frozen=True)
class IssueContent:
    title: str
    body: str


@dataclass(frozen=True)
class Filed:
    action: Literal["created", "commented", "throttled", "suppressed"]
    ref: str | None
    issue: Issue | None = None


async def file_issue(
    tracker: Tracker,
    fingerprint: Fingerprint,
    occurrences: Occurrences,
    query: str,
    excerpt_mode: str,
    pm_header: PMHeaderConfig,
    priority: str,
    comment_interval: timedelta,
    now: datetime,
    checkpoint: Checkpoint,
    rate_cap: int,
) -> Filed:
    """File `occurrences` of `fingerprint`; a new issue's PM header is built from `pm_header` and `priority`.

    The caller saves `checkpoint` after the run.
    """
    found = await tracker.find(fingerprint.digest)
    open_issues = [issue for issue in found if issue.state == "open"]
    if open_issues:
        return await _comment(tracker, open_issues[0], occurrences, excerpt_mode, comment_interval, now)
    state = checkpoint.state(fingerprint.application)
    if not state.has_room(rate_cap, now):
        state.suppress(occurrences.count)
        return Filed("suppressed", None)
    closed = found[0] if found else None
    content = issue_content(excerpt_mode, fingerprint, occurrences, query, pm_header, priority, closed)
    issue = await tracker.create(NewIssue(content.title, content.body, fingerprint.digest))
    state.record_issue(now)
    return Filed("created", issue.ref, issue)


async def report_suppressed(tracker: Tracker, checkpoint: Checkpoint, application: str, now: datetime) -> str | None:
    """Comment the application's suppressed totals on its latest open faultline issue and clear them.

    Returns the issue ref, or None when nothing was suppressed, a summary was already posted in the current
    window, or no open faultline issue exists. Totals not posted stay in the checkpoint for the next summary.
    """
    state = checkpoint.state(application)
    if not state.suppressed_fingerprints or not state.summary_due(now):
        return None
    issues = [
        issue
        for issue in await tracker.incidents()
        if issue.state == "open" and (issue.title == application or issue.title.startswith(f"{application}: "))
    ]
    if not issues:
        return None
    latest = issues[0]
    body = "\n".join(
        (
            SUPPRESSED_MARKER,
            f"Suppressed by the rate cap for {application}: {state.suppressed_fingerprints} fingerprints, "
            f"{state.suppressed_occurrences} occurrences",
        )
    )
    await tracker.comment(latest.ref, body)
    state.record_summary(now)
    return latest.ref


async def _comment(
    tracker: Tracker,
    issue: Issue,
    occurrences: Occurrences,
    excerpt_mode: str,
    comment_interval: timedelta,
    now: datetime,
) -> Filed:
    holder = _pending_holder(await tracker.comments(issue.ref))
    previous = holder.created_at if holder else issue.created_at
    content, pending = _split_pending(holder.body if holder else _PENDING_COMMENT)
    if now - previous < comment_interval:
        body = _join_pending(content, pending + occurrences.count)
        if holder:
            await tracker.edit_comment(issue.ref, holder.id, body)
        else:
            await tracker.comment(issue.ref, body)
        return Filed("throttled", issue.ref)
    body = "\n".join(
        (
            COMMENT_MARKER,
            f"Count since the previous comment: {pending + occurrences.count}",
            f"Last seen: {iso(occurrences.last_seen)}",
        )
    )
    breadcrumbs = build_breadcrumbs(excerpt_mode, occurrences.breadcrumbs)
    if breadcrumbs:
        body = f"{body}\n\n{breadcrumbs}"
    await tracker.comment(issue.ref, body)
    return Filed("commented", issue.ref)


def _pending_holder(comments: list[Comment]) -> Comment | None:
    """The latest faultline comment or pending comment; only its pending-count line is read."""
    holders = [comment for comment in comments if comment.body.startswith((COMMENT_MARKER, PENDING_MARKER))]
    return max(holders, key=lambda comment: (comment.created_at, comment.id), default=None)


def _split_pending(body: str) -> tuple[list[str], int]:
    """The body's lines without its trailing pending-count line, and the pending count."""
    lines = body.rstrip().split("\n")
    match = _PENDING.fullmatch(lines[-1])
    if match:
        lines.pop()
    return lines, int(match.group(1)) if match else 0


def _join_pending(content: list[str], pending: int) -> str:
    return "\n".join([*content, f"<!-- faultline pending: {pending} -->"])


def _title(excerpt_mode: str, fingerprint: Fingerprint) -> str:
    detail = title_message(excerpt_mode, fingerprint.error_type, fingerprint.message)
    parts = [fingerprint.application, fingerprint.error_type]
    if detail != fingerprint.error_type:
        parts.append(detail)
    return ": ".join(part for part in parts if part)[:_TITLE_LIMIT]


def issue_content(
    excerpt_mode: str,
    fingerprint: Fingerprint,
    occurrences: Occurrences,
    query: str,
    pm_header: PMHeaderConfig,
    priority: str,
    closed: Issue | None = None,
) -> IssueContent:
    """Build a new issue's title and body, linking a previous closed issue when supplied."""
    details = build_excerpt(
        excerpt_mode,
        occurrences.entries,
        fingerprint.digest,
        occurrences.count,
        iso(occurrences.first_seen),
        iso(occurrences.last_seen),
        query,
    )
    sections = [pm_block(pm_header, priority)]
    breadcrumbs = build_breadcrumbs(excerpt_mode, occurrences.breadcrumbs)
    if breadcrumbs:
        sections.append(breadcrumbs)
    sections.append(details)
    if closed:
        sections.append(f"Previous issue for this fingerprint: {closed.url}")
    return IssueContent(_title(excerpt_mode, fingerprint), "\n\n".join(sections))


def pm_block(config: PMHeaderConfig, priority: str) -> str:
    """The PM header block of a new issue: `<!-- <prefix>-pm`, the stage, priority and work type lines, `-->`."""
    return "\n".join(
        (
            f"<!-- {config.prefix}-pm",
            f"stage: {config.stage}",
            f"priority: {priority}",
            f"work_type: {config.work_type}",
            "-->",
        )
    )


def iso(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
