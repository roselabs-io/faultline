"""The match attempts and the selection of breadcrumbs, shared by the adapters' `context`.

An adapter turns each `Match` into a read of its own store, then passes what it read to `preceding`. A source that
cannot filter on a field reads the entries and keeps those for which `selects` is true.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from faultline_core.config import ApplicationConfig
from faultline_core.entry import Entry


@dataclass(frozen=True)
class Match:
    """One attempt: the entries tied to the error by `field` equal to `value`, or, for a time window, `start` on."""

    matched_by: Literal["trace", "request", "time window"]
    field: str | None
    value: str | None
    start: datetime | None


def matches(application: ApplicationConfig, entry: Entry, before: timedelta, trace_field: str | None) -> list[Match]:
    """The attempts in order: the trace (when the source has `trace_field` and `entry` a trace ID), the first of the
    configured request ID fields that `entry` has, then the window of `before` preceding `entry`."""
    attempts = []
    if trace_field and entry.trace_id:
        attempts.append(Match("trace", trace_field, entry.trace_id, None))
    field = next((name for name in application.breadcrumbs.request_id_fields if name in entry.attributes), None)
    if field:
        attempts.append(Match("request", field, entry.attributes[field], None))
    attempts.append(Match("time window", None, None, entry.timestamp - before))
    return attempts


def selects(item: Entry, match: Match, entry: Entry) -> bool:
    """Whether `item`, read without a filter, is at or before `entry` and meets `match`."""
    if item.timestamp > entry.timestamp:
        return False
    if match.matched_by == "trace":
        return item.trace_id == match.value
    if match.matched_by == "request":
        return match.field is not None and item.attributes.get(match.field) == match.value
    return match.start is not None and item.timestamp >= match.start


def preceding(found: Iterable[Entry], entry: Entry, limit: int) -> list[Entry]:
    """The latest `limit` of `found` at or before `entry`, oldest first, without `entry` itself (the one with the
    same timestamp, body and attributes)."""
    return sorted(
        (
            item
            for item in found
            if item.timestamp <= entry.timestamp
            and (item.timestamp, item.body, item.attributes) != (entry.timestamp, entry.body, entry.attributes)
        ),
        key=lambda item: item.timestamp,
    )[-limit:]
