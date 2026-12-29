"""`faultline-filer`: one batch of log entries, read from the checkpoint, fingerprinted and filed as incidents."""

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from faultline_core.checkpoint import Checkpoint
from faultline_core.cli import ArgumentParser, report_missing, topic_variables
from faultline_core.config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    FaultlineConfig,
    NotificationsConfig,
    PMHeaderConfig,
    load_config,
)
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.filer import Occurrences, file_issue, issue_content, report_suppressed
from faultline_core.fingerprint import Fingerprint, fingerprint
from faultline_core.log import log as _log
from faultline_core.notify import Ticket, open_notifier, ticket
from faultline_core.sources import open_sources
from faultline_core.trackers import open_by_name, open_trackers, tracker_key
from faultline_core.trackers.base import Tracker


@dataclass
class Group:
    fingerprint: Fingerprint
    entries: list[Entry]
    breadcrumbs: Breadcrumbs | None = None


def main() -> int:
    parser = ArgumentParser(prog="faultline-filer")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--dry-run", action="store_true", help="print issue content without calling GitHub")
    try:
        args = parser.parse_args()
        config = load_config(args.config)
    except ConfigError as error:
        _log("error", error="configuration", detail=str(error))
        return 1
    try:
        return asyncio.run(_run(config, args.dry_run))
    except httpx.HTTPError as error:
        _log("error", error="log_store", detail=type(error).__name__)
        return 2
    except OSError as error:
        _log("error", error="checkpoint", detail=type(error).__name__)
        return 2


async def _run(config: FaultlineConfig, dry_run: bool) -> int:
    if not dry_run and report_missing(config, topic_variables(config)):
        return 1

    now = datetime.now(UTC)
    try:
        checkpoint = Checkpoint.load(config.checkpoint_path)
    except (ValueError, KeyError) as error:
        _log("error", error="checkpoint", detail=type(error).__name__)
        return 2
    async with open_sources(config) as sources, _open_trackers(config, dry_run) as trackers:
        batches = []
        for application in config.applications:
            settings = application.breadcrumbs
            try:
                state = checkpoint.state(application.name)
                start = state.since(now)
                entries = [entry async for entry in sources[application.name].errors(application, start, state)]
                groups = _groups(application.name, entries, checkpoint)
                source = sources[application.name]
                reads_breadcrumbs = settings.limit and application.excerpt_mode == "full"
                for group in groups if reads_breadcrumbs else []:
                    group.breadcrumbs = await source.context(
                        application, _latest(group), timedelta(seconds=settings.before_seconds), settings.limit
                    )
            except (httpx.HTTPError, OSError, ValueError, KeyError) as error:
                _log("error", error="log_store", detail=type(error).__name__)
                return 2
            batches.append((application, groups))

        opened: list[Ticket] = []
        for application, groups in batches:
            if dry_run:
                for group in groups:
                    _preview(
                        group,
                        application.excerpt_mode,
                        sources[application.name].query(application),
                        application.pm_header or config.pm_header,
                        application.priority,
                    )
                continue
            tracker = trackers[application.name]
            try:
                for group in groups:
                    occurrences = _occurrences(group)
                    result = await file_issue(
                        tracker,
                        group.fingerprint,
                        occurrences,
                        sources[application.name].query(application),
                        application.excerpt_mode,
                        application.pm_header or config.pm_header,
                        application.priority,
                        timedelta(seconds=config.comment_interval_seconds),
                        now,
                        checkpoint,
                        application.rate_cap,
                    )
                    _log(
                        "filed",
                        application=application.name,
                        fingerprint=group.fingerprint.digest,
                        action=result.action,
                        ref=result.ref,
                        count=occurrences.count,
                    )
                    if result.issue is not None:
                        opened.append(ticket(application.tracker, result.issue))
                summary_issue = await report_suppressed(tracker, checkpoint, application.name, now)
                if summary_issue is not None:
                    _log("filed", application=application.name, action="suppressed_summary", ref=summary_issue)
            except (httpx.HTTPError, ValueError, KeyError) as error:
                # The checkpoint is not saved, so the next run finds these tickets open and no longer reports them
                # as created: they are pushed now or never.
                if opened and config.notifications is not None:
                    async with open_notifier(config.notifications, config.checkpoint_path) as notifier:
                        await notifier.send(opened, [], now)
                _log("error", error="tracker", detail=type(error).__name__)
                return 3

        if not dry_run:
            checkpoint.save(config.checkpoint_path)
            if config.notifications is not None:
                await _notify(config, config.notifications, opened, now)
    _log("complete", dry_run=dry_run, applications=len(config.applications))
    return 0


async def _notify(
    config: FaultlineConfig, notifications: NotificationsConfig, opened: list[Ticket], now: datetime
) -> None:
    """Push the tickets the run opened and those its sweep of every configured tracker reads as closed."""
    configs = [application.tracker for application in config.applications]
    if config.alerts is not None:
        configs.append(config.alerts.tracker)
    swept = {tracker_key(item): item for item in configs}
    seen: list[Ticket] = []
    try:
        async with open_by_name(swept, os.environ) as trackers:
            for key, tracker in trackers.items():
                seen += [ticket(swept[key], issue) for issue in await tracker.incidents()]
    except (httpx.HTTPError, ValueError, KeyError) as error:
        _log("error", error="notify", detail=type(error).__name__)
    async with open_notifier(notifications, config.checkpoint_path) as notifier:
        await notifier.send(opened, seen, now)


@asynccontextmanager
async def _open_trackers(config: FaultlineConfig, dry_run: bool) -> AsyncIterator[Mapping[str, Tracker]]:
    if dry_run:
        yield {}
        return
    async with open_trackers(config, os.environ) as trackers:
        yield trackers


def _groups(application: str, entries: list[Entry], checkpoint: Checkpoint) -> list[Group]:
    grouped: dict[str, Group] = {}
    for entry in entries:
        item = fingerprint(application, entry.body)
        group = grouped.setdefault(item.digest, Group(item, []))
        group.entries.append(entry)
        checkpoint.state(application).advance(entry.timestamp)
    return sorted(grouped.values(), key=lambda group: group.fingerprint.digest)


def _latest(group: Group) -> Entry:
    return max(group.entries, key=lambda entry: entry.timestamp)


def _occurrences(group: Group) -> Occurrences:
    ordered = sorted(group.entries, key=lambda entry: entry.timestamp)
    return Occurrences(
        count=len(ordered),
        first_seen=ordered[0].timestamp,
        last_seen=ordered[-1].timestamp,
        entries=[entry.body for entry in ordered],
        breadcrumbs=group.breadcrumbs,
    )


def _preview(
    group: Group, excerpt_mode: str, log_query: str, pm_header: PMHeaderConfig, priority: str
) -> None:
    occurrences = _occurrences(group)
    content = issue_content(
        excerpt_mode, group.fingerprint, occurrences, log_query, pm_header, priority
    )
    _log(
        "would_file",
        application=group.fingerprint.application,
        fingerprint=group.fingerprint.digest,
        title=content.title,
        body=content.body,
        count=occurrences.count,
    )


if __name__ == "__main__":
    sys.exit(main())
