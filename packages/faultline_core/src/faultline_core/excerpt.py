"""Build issue excerpts and title details under the configured content mode.

The full-mode scan recognizes GitHub tokens, tokens of the form
`0.<id>.<secret>:<base64 key>`, JWT-shaped values and complete private-key blocks.
Assignment labels are api_key, access_token, auth_token (also with a hyphen or
no separator), password, passwd and secret, optionally prefixed or suffixed by
word characters (SECRET_KEY, aws_secret_access_key; also password_hint). Labels
may have a closing quote, and values may be single- or double-quoted, including
spaces.

Known misses include bare key/token labels, opaque Authorization: Bearer values,
unrecognized token prefixes or labels, truncated or transformed credentials,
values split across lines, escaped quote delimiters in quoted assignments and
private-key blocks without an END line. Breadcrumb messages are scanned the same way. The scan does not
de-identify personal data; none mode excludes entry text and uses only the error type for titles.
"""

import re
from collections.abc import Iterable
from datetime import UTC

from faultline_core.entry import Breadcrumbs
from faultline_core.fingerprint import normalise_message

_SECRET_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b0\.[A-Za-z0-9-]{20,}\.[A-Za-z0-9-]{20,}\b(?::[A-Za-z0-9+/=]+)?"),
    re.compile(r"\b[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"""(?i)\b\w*(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret)\w*["']?"""
        r"""\s*[:=]\s*("[^"\n]*"|'[^'\n]*'|[^\s,;]+)"""
    ),
)


def redact_secrets(text: str) -> str:
    """Replace recognized credential values in log text."""
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            text = pattern.sub(lambda match: match.group(0)[: match.start(1) - match.start()] + "[REDACTED]", text)
        else:
            text = pattern.sub("[REDACTED]", text)
    return text


def build_excerpt(
    mode: str,
    entries: Iterable[str],
    fingerprint: str,
    count: int,
    first_seen: str,
    last_seen: str,
    query: str,
) -> str:
    """Return issue body content for `full` or `none` excerpt mode."""
    details = [
        f"Fingerprint: {fingerprint}",
        f"Count: {count}",
        f"First seen: {first_seen}",
        f"Last seen: {last_seen}",
        f"LogsQL: {query}",
    ]
    if mode == "none":
        return "\n".join(details)
    if mode != "full":
        raise ValueError(f"unknown excerpt mode: {mode}")
    lines: list[str] = []
    for entry in entries:
        lines.extend(redact_secrets(entry).splitlines())
        if len(lines) >= 20:
            break
    details.extend(("", "Excerpt:", "\n".join(lines[:20])))
    return "\n".join(details)


def build_breadcrumbs(mode: str, breadcrumbs: Breadcrumbs | None) -> str | None:
    """Return the "Breadcrumbs" section, or None when there is none to show or `mode` is `none`.

    The heading names how the entries were matched; each entry is one line, `<time> <level> <message>`, oldest
    first. The message is scanned for secrets, then its whitespace is collapsed to single spaces. An entry
    without a level shows `-`.
    """
    if mode == "none" or breadcrumbs is None or not breadcrumbs.entries:
        return None
    if mode != "full":
        raise ValueError(f"unknown excerpt mode: {mode}")
    lines = [f"Breadcrumbs (matched by {breadcrumbs.matched_by}):"]
    for entry in breadcrumbs.entries:
        time = entry.timestamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        level = "".join(entry.severity_text.split()) or "-"
        message = " ".join(redact_secrets(entry.body).split())
        lines.append(f"{time} {level} {message}".rstrip())
    return "\n".join(lines)


def title_message(mode: str, error_type: str, message: str) -> str:
    """Select issue title detail according to the excerpt mode.

    `message` is the raw log message. In `full` mode it is scanned before it is normalised, because
    normalisation rewrites the digits and UUIDs inside credentials into placeholders the scan does not
    recognize.
    """
    if mode == "none":
        return error_type
    if mode == "full":
        return normalise_message(redact_secrets(message))
    raise ValueError(f"unknown excerpt mode: {mode}")
