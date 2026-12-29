from datetime import UTC, datetime

import pytest

from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.excerpt import build_breadcrumbs, build_excerpt, redact_secrets, title_message


@pytest.mark.parametrize(
    "secret, expected",
    [
        ("ghp_" + "abcdefghijklmnopqrstuvwxyz1234567890", "[REDACTED]"),
        ("github_pat_abcdefghijklmnopqrstuvwxyz1234567890", "[REDACTED]"),
        (
            "0.ec2c1d46-6a4b-4751-a310-af9601317f2d.C2IgxjjLF7qSshsbwe8JGcbM075YXw:X8vbvA0bduihIDe/qrzIQQ==",
            "[REDACTED]",
        ),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123", "[REDACTED]"),
        ("api_key=abcdef123456", "api_key=[REDACTED]"),
        ("password: hunter2", "password: [REDACTED]"),
        ('{"level":"error","password":"hunter2"}', '{"level":"error","password":[REDACTED]}'),
        ('{"password": "correct horse"}', '{"password": [REDACTED]}'),
        ("DB_PASSWORD=hunter2", "DB_PASSWORD=[REDACTED]"),
        ("client_secret=hunter2", "client_secret=[REDACTED]"),
        ("SECRET_KEY=hunter2", "SECRET_KEY=[REDACTED]"),
        ("aws_secret_access_key=hunter2", "aws_secret_access_key=[REDACTED]"),
        ('password="correct horse"', "password=[REDACTED]"),
        ("password='correct horse'", "password=[REDACTED]"),
        ("-----BEGIN RSA " + "PRIVATE KEY-----\nprivate-material\n-----END RSA PRIVATE KEY-----", "[REDACTED]"),
    ],
)
def test_redacts_secret_patterns(secret: str, expected: str) -> None:
    result = redact_secrets(f"before {secret} after")
    assert result == f"before {expected} after"


def test_none_excerpt_contains_metadata_without_entry_text() -> None:
    entry = "private-log-content-unique-7d31"
    result = build_excerpt("none", [entry], "abc123", 4, "first", "last", "_error:true")
    assert result == (
        "Fingerprint: abc123\nCount: 4\nFirst seen: first\nLast seen: last\nLogsQL: _error:true"
    )
    assert entry not in result


def test_full_excerpt_redacts_before_limiting_to_twenty_lines() -> None:
    entries = ["password=secret-value\nsecond", *(f"line {n}" for n in range(30))]
    result = build_excerpt("full", entries, "abc123", 1, "first", "last", "query")
    excerpt = result.split("Excerpt:\n", 1)[1]
    assert "secret-value" not in excerpt
    assert "[REDACTED]" in excerpt
    assert len(excerpt.splitlines()) == 20


@pytest.mark.parametrize(
    "message, expected",
    [
        ("retry 3 of 5 failed", "retry <n> of <n> failed"),
        ("login failed password=hunter2", "login failed password=[REDACTED]"),
        ("token " + "ghp_" + "A12bcdefghijklmnopqrstuvwxyz123456 rejected", "token [REDACTED] rejected"),
        (
            "key 0.00000000-0000-4000-8000-000000000000.ExampleSecretExampleSecret0000:ZXhhbXBsZS1rZXktMDAwMA== denied",
            "key [REDACTED] denied",
        ),
    ],
)
def test_title_message_depends_on_excerpt_mode(message: str, expected: str) -> None:
    assert title_message("full", "ValueError", message) == expected
    assert title_message("none", "ValueError", message) == "ValueError"


def _breadcrumbs(*bodies: str, level: str = "info") -> Breadcrumbs:
    return Breadcrumbs(
        "trace",
        [
            Entry(datetime(2026, 10, 25, 10, 0, second, tzinfo=UTC), datetime(2026, 10, 25, tzinfo=UTC), 9, level, body)
            for second, body in enumerate(bodies)
        ],
    )


def test_breadcrumbs_section_is_one_redacted_line_per_entry() -> None:
    token = "ghp_" + "abcdefghijklmnopqrstuvwxyz1234567890"
    section = build_breadcrumbs("full", _breadcrumbs(f"sent\ntoken {token}", "done"))
    assert section == (
        "Breadcrumbs (matched by trace):\n"
        "2026-10-25T10:00:00Z info sent token [REDACTED]\n"
        "2026-10-25T10:00:01Z info done"
    )


@pytest.mark.parametrize(
    ("mode", "crumbs"), [("none", _breadcrumbs("sent")), ("full", None), ("full", Breadcrumbs("request", []))]
)
def test_breadcrumbs_section_is_absent_without_entries_or_in_none_mode(mode: str, crumbs: Breadcrumbs | None) -> None:
    assert build_breadcrumbs(mode, crumbs) is None


def test_breadcrumbs_section_marks_a_missing_level() -> None:
    assert build_breadcrumbs("full", _breadcrumbs("sent", level="")).endswith("Z - sent")  # type: ignore[union-attr]
