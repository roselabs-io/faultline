"""Doc lists of adapters name every source and tracker type the configuration accepts.

Each list is the text from its anchor to the next blank line (a table row or column for the
`errors` row and the credential table), searched case-insensitively for the type name or its
display name. Known misses:

- A name anywhere in that text counts, inside or outside the list: the "The adapters are"
  paragraph of `docs/product.md` names every source again in its last sentence and in a path,
  so a source dropped from the list itself still passes; only VictoriaLogs is guarded there.
- The match is a substring: a name inside another word, or in a negated sentence
  ("no Docker adapter"), counts as named.
- Sentences outside the named lists are not read ("the only adapter is X").
"""

from pathlib import Path
from typing import get_args

import pytest

from faultline_core.config import SourceConfig, TrackerConfig

ROOT = Path(__file__).resolve().parents[4]

DISPLAY = {
    "victorialogs": "VictoriaLogs",
    "jsonlines": "JSON lines",
    "github": "GitHub",
    "gitlab": "GitLab",
    "elasticsearch": "Elasticsearch",
}


def type_names(union: object) -> list[str]:
    members = get_args(get_args(union)[0])
    return [get_args(member.model_fields["type"].annotation)[0] for member in members]


SOURCES = type_names(SourceConfig)
TRACKERS = type_names(TrackerConfig)


def paragraph(text: str, start: int) -> str:
    end = text.find("\n\n", start)
    return text[start : end if end != -1 else len(text)]


def anchored(path: str, anchor: str, after: str | None = None) -> str:
    text = (ROOT / path).read_text()
    base = text.index(after) if after and after in text else 0
    if after and after not in text:
        pytest.fail(f"{path}: anchor {after!r} not found")
    index = text.find(anchor, base)
    if index == -1:
        pytest.fail(f"{path}: anchor {anchor!r} not found")
    return paragraph(text, index)


def credential_table_types() -> str:
    text = (ROOT / "docs/trackers.md").read_text()
    index = text.find("| `type` |")
    if index == -1:
        pytest.fail("docs/trackers.md: anchor '| `type` |' not found")
    rows = paragraph(text, index).splitlines()
    return " ".join(row.split("|")[1] for row in rows)


def lists() -> list[tuple[str, str, list[str]]]:
    return [
        ("docs/sources.md Source types", anchored("docs/sources.md", "Source types:"), SOURCES),
        (
            "docs/sources.md errors row",
            anchored("docs/sources.md", "| `errors(application, since, state)`").split("\n")[0],
            SOURCES,
        ),
        ("docs/trackers.md credential table", credential_table_types(), TRACKERS),
        (
            "README.md first paragraph",
            anchored("README.md", "A process that reads"),
            SOURCES + TRACKERS,
        ),
        (
            "docs/product.md What it is",
            anchored("docs/product.md", "A process that turns", "## What it is"),
            SOURCES + TRACKERS,
        ),
        (
            "docs/product.md Log source adapters",
            anchored("docs/product.md", "The adapters are", "## Log source"),
            SOURCES,
        ),
    ]


def test_adapter_types_are_read_from_the_configuration() -> None:
    assert SOURCES and TRACKERS
    assert "journald" in SOURCES and "asana" in TRACKERS


@pytest.mark.parametrize("name", [entry[0] for entry in lists()])
def test_list_names_every_adapter_type(name: str) -> None:
    _, text, types = next(entry for entry in lists() if entry[0] == name)
    haystack = text.lower()
    missing = [t for t in types if t not in haystack and DISPLAY.get(t, t).lower() not in haystack]
    assert not missing, f"{name} does not name {missing}"
