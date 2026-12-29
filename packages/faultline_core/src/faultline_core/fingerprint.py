"""Fingerprint of a log entry: occurrences of the same error share a digest.

The digest covers the application, the error type, the message with its variable parts replaced by
placeholders, and the first traceback frame in the application's own code. The normalised message is
kept for the issue title.

Heuristics over free text, with known misses:

- A hex id is recognised when it has at least 8 characters and at least one letter a-f, so a word of
  8 or more letters a-f is replaced too. An id whose value is all digits is replaced as a number
  (`<n>`), so it differs from a value of the same id that has a letter (`<hex>`).
- A value in quotes is replaced; a value that is not quoted and is not a number, hex id, UUID or
  timestamp (a name, a path, an address) stays in the message.
- The error type is read from the first unindented line after the last frame of the last traceback
  block; the lines after it continue its message. A traceback cut short before that line gives no
  type.
- An entry without a traceback has an empty error type; a message such as `ValueError: bad input` is
  not split into type and message.
- The first frame is the first one in traceback order whose path starts with the configured prefix.
  Frames are identified by path and function name, not line number.
"""

import hashlib
import json
import re
from dataclasses import dataclass

_TRACEBACK = "Traceback (most recent call last):"
_MESSAGE_KEYS = ("message", "msg", "event")
_FRAME = re.compile(r'^\s*File "([^"]+)", line \d+, in (.+?)\s*$', re.MULTILINE)
_EXCEPTION_LINE = re.compile(r"^([A-Za-z_][\w.]*)(?::\s*(.*))?$")

# Applied in order; an earlier placeholder contains no character a later pattern matches.
_PLACEHOLDERS = (
    (
        re.compile(
            r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?"
            r"|\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
        ),
        "<ts>",
    ),
    (re.compile(r"(?<!\w)'[^'\n]*'|(?<!\w)\"[^\"\n]*\""), "<str>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE), "<uuid>"),
    (re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE), "<hex>"),
    (re.compile(r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b", re.IGNORECASE), "<hex>"),
    (re.compile(r"(?<![A-Za-z])\d+(?:\.\d+)?"), "<n>"),
)


@dataclass(frozen=True)
class Fingerprint:
    digest: str
    application: str
    error_type: str
    message: str
    frame: str


def normalise_message(message: str) -> str:
    """Replace timestamps, quoted values, UUIDs, hex ids and numbers with placeholders."""
    for pattern, placeholder in _PLACEHOLDERS:
        message = pattern.sub(placeholder, message)
    return " ".join(message.split())


def fingerprint(application: str, entry: str, code_prefix: str | None = None) -> Fingerprint:
    """Fingerprint one log entry given as the text of its message.

    `entry` is a JSON object (message in `message`, `msg` or `event`, traceback in `exc_info`) or plain
    text, optionally followed by a Python traceback. `code_prefix` is the path prefix of the
    application's own code; without it the frame is empty.
    """
    message, traceback = _split(entry)
    error_type, exception_message = _exception(traceback)
    frame = _first_frame(traceback, code_prefix)
    normalised = normalise_message(message or exception_message)
    fields = (application, error_type, normalised, frame)
    digest = hashlib.sha256("\x1f".join(fields).encode()).hexdigest()[:16]
    return Fingerprint(digest, application, error_type, normalised, frame)


def _split(entry: str) -> tuple[str, str]:
    """The log message and the traceback text of an entry; either may be empty."""
    if entry.lstrip().startswith("{"):
        try:
            data = json.loads(entry)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            message = next((data[key] for key in _MESSAGE_KEYS if isinstance(data.get(key), str)), "")
            exc_info = data.get("exc_info")
            return message, exc_info if isinstance(exc_info, str) else ""
    head, marker, tail = entry.partition(_TRACEBACK)
    if not marker:
        return entry, ""
    return head.strip(), marker + tail


def _exception(traceback: str) -> tuple[str, str]:
    """The type and message of the last traceback block's exception.

    The exception line is the first unindented line after the block's last frame; frame source lines
    are indented, and the lines after the exception line continue its message.
    """
    block = traceback.rsplit(_TRACEBACK, 1)[-1]
    frames = list(_FRAME.finditer(block))
    lines = block[frames[-1].end() :].splitlines() if frames else block.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() and not line[0].isspace()), None)
    match = _EXCEPTION_LINE.match(lines[start].strip()) if start is not None else None
    if not match:
        return "", ""
    message = "\n".join([match.group(2) or "", *lines[start + 1 :]])
    return match.group(1), message.strip()


def _first_frame(traceback: str, code_prefix: str | None) -> str:
    if not code_prefix:
        return ""
    block = traceback.rsplit(_TRACEBACK, 1)[-1]
    for path, function in _FRAME.findall(block):
        if path.startswith(code_prefix):
            return f"{path}:{function}"
    return ""
