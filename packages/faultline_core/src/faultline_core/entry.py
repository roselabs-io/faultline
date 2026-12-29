"""Log entry on the OpenTelemetry log data model, the one shape every source yields.

Fingerprinting, excerpts and filing read `Entry` and nothing source-specific. The fields are the model's
`Timestamp`, `ObservedTimestamp`, `SeverityNumber`, `SeverityText`, `Body`, `Attributes`, `Resource`, `TraceId` and
`SpanId`. `resource` is keyed by the semantic-convention names (`service.name`, `host.name`); a key is absent when
the source does not state it.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal


@dataclass(frozen=True)
class Entry:
    timestamp: datetime
    observed_timestamp: datetime
    severity_number: int
    severity_text: str
    body: str
    attributes: dict[str, str] = field(default_factory=dict)
    resource: dict[str, str] = field(default_factory=dict)
    trace_id: str | None = None
    span_id: str | None = None


@dataclass(frozen=True)
class Breadcrumbs:
    """Entries that preceded an error, oldest first, and the attribute that tied them to it."""

    matched_by: Literal["trace", "request", "time window"]
    entries: list[Entry]
