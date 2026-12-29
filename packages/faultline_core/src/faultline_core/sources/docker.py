"""Docker adapter: error entries of containers from the Docker Engine API.

`Docker` lists the containers of the application (`GET /containers/json?all=true`, filtered on the configured name
or label; stopped containers are included) and reads `GET /containers/{id}/logs?since=` of each, one after the other,
on a shared `httpx.AsyncClient` whose `base_url` is the Engine API (a `unix://` URL is reached through the socket).
A response other than 2xx raises `httpx.HTTPStatusError`; there is no retry. The Engine API is not authenticated.

The log stream is read as it arrives. A container without a TTY multiplexes stdout and stderr in frames with an
eight-byte header; a container with a TTY sends the raw text. Each line starts with the RFC 3339 timestamp Docker
recorded when it read the line.

Mapping to `Entry`: a line that is a JSON object takes its severity from `level_field` and its body from
`message`, `msg` or `body`, else the line; `trace_id` and `span_id` are the trace and span IDs and the other fields are
attributes. Any other line is the body and takes its severity from the `level` group of `level_pattern`. The
severity number follows the OpenTelemetry names: trace 1, debug 5, info 9, warn 13, error 17 and fatal 21, with
`warning`, `err`, `critical`, `panic`, `alert` and `emergency` read as their nearest name. `service.name` is the
container name and `container.id` its ID; `log.iostream` is the stream of a multiplexed line. The timestamp is the one
Docker recorded.

`context` reads the logs of the same containers with `since` the start of the match attempt (the beginning of the
`before` window; none for a trace or request match) and `until` one microsecond past the error's timestamp, for each of
the attempts: a `trace_id` equal to the error's, the first configured request ID field the error has, or the time
window. Lines are parsed as above, whatever their severity; the matching is done on the parsed fields, so a trace or
request match reads every line of the container's log up to the error. A line without a severity has severity text
empty and number 0. It drops the error entry itself, the one with the same timestamp, body and attributes.

Limits:
- A line without a severity, or with a severity below `level`, is not yielded: a plain line is yielded only when
  `level_pattern` matches it, and a continuation line of a stack trace carries no severity.
- Each line is an entry; a multi-line message is several entries.
- A numeric `level` field (30, 50) is not mapped.
- The `container` name must equal the container's name; a label is matched as Docker matches `--filter label`.
- Entries come one container at a time, each in the order Docker holds them.
- Docker keeps logs per its logging driver; a driver that does not support reading (`none`, `syslog`) makes the
  logs endpoint answer with an error.
"""

import json
import re
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx

from faultline_core.checkpoint import ApplicationState
from faultline_core.config import ApplicationConfig, DockerConfig
from faultline_core.entry import Breadcrumbs, Entry
from faultline_core.sources.breadcrumbs import matches, preceding, selects

_SEVERITY_NUMBERS = {
    "trace": 1,
    "debug": 5,
    "info": 9,
    "warn": 13,
    "warning": 13,
    "err": 17,
    "error": 17,
    "critical": 21,
    "fatal": 21,
    "panic": 21,
    "alert": 21,
    "emergency": 21,
}
_MINIMUM = {"warn": 13, "error": 17, "fatal": 21}
_BODY_FIELDS = ("message", "msg", "body")
_HEADER = 8
_STREAMS = {1: "stdout", 2: "stderr"}


class Docker:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def errors(
        self, application: ApplicationConfig, since: datetime, state: ApplicationState
    ) -> AsyncGenerator[Entry, None]:
        config = _config(application)
        pattern = re.compile(config.level_pattern) if config.level_pattern else None
        for container_id, name in await self._containers(config):
            params = {"stdout": "true", "stderr": "true", "timestamps": "true", "since": f"{since.timestamp():.6f}"}
            async with self._client.stream("GET", f"/containers/{container_id}/logs", params=params) as response:
                response.raise_for_status()
                async for stream, line in _lines(response.aiter_bytes()):
                    entry = _entry(
                        line, stream, container_id, name, config, pattern, datetime.now(UTC), _MINIMUM[config.level]
                    )
                    if entry is not None and entry.timestamp >= since:
                        yield entry

    async def context(
        self, application: ApplicationConfig, entry: Entry, before: timedelta, limit: int
    ) -> Breadcrumbs | None:
        config = _config(application)
        pattern = re.compile(config.level_pattern) if config.level_pattern else None
        containers = await self._containers(config)
        for match in matches(application, entry, before, "trace_id"):
            params = {
                "stdout": "true",
                "stderr": "true",
                "timestamps": "true",
                "since": f"{match.start.timestamp() if match.start else 0:.6f}",
                "until": f"{(entry.timestamp + timedelta(microseconds=1)).timestamp():.6f}",
            }
            found = []
            for container_id, name in containers:
                async with self._client.stream("GET", f"/containers/{container_id}/logs", params=params) as response:
                    response.raise_for_status()
                    async for stream, line in _lines(response.aiter_bytes()):
                        item = _entry(line, stream, container_id, name, config, pattern, datetime.now(UTC), None)
                        if item is not None and selects(item, match, entry):
                            found.append(item)
            if crumbs := preceding(found, entry, limit):
                return Breadcrumbs(match.matched_by, crumbs)
        return None

    def query(self, application: ApplicationConfig) -> str:
        """The `docker` command that reads one application's container logs."""
        config = _config(application)
        selector = f"docker logs --timestamps {config.container}" if config.container else (
            f"docker ps --all --filter label={config.label}, then docker logs --timestamps <container>"
        )
        return f"{selector} (severity {config.level} or above)"

    async def _containers(self, config: DockerConfig) -> list[tuple[str, str]]:
        filters = {"name": [config.container]} if config.container else {"label": [config.label]}
        response = await self._client.get(
            "/containers/json", params={"all": "true", "filters": json.dumps(filters)}
        )
        response.raise_for_status()
        containers = [(item["Id"], item["Names"][0].removeprefix("/")) for item in response.json()]
        return [item for item in containers if config.container is None or item[1] == config.container]


def _config(application: ApplicationConfig) -> DockerConfig:
    assert isinstance(application.source, DockerConfig)
    return application.source


async def _lines(chunks: AsyncIterator[bytes]) -> AsyncGenerator[tuple[str | None, str], None]:
    """Complete lines of a log stream with their stream name; `None` for a TTY, which does not state one."""
    buffer = b""
    multiplexed: bool | None = None
    partial: dict[str | None, bytes] = {}

    def feed(stream: str | None, data: bytes) -> list[tuple[str | None, str]]:
        *complete, partial[stream] = (partial.get(stream, b"") + data).split(b"\n")
        return [(stream, _text(line)) for line in complete]

    async for chunk in chunks:
        buffer += chunk
        if multiplexed is None:
            if len(buffer) < _HEADER:
                continue
            multiplexed = buffer[0] in (0, 1, 2) and buffer[1:4] == b"\0\0\0"
        if not multiplexed:
            for item in feed(None, buffer):
                yield item
            buffer = b""
            continue
        while len(buffer) >= _HEADER:
            end = _HEADER + int.from_bytes(buffer[4:_HEADER], "big")
            if len(buffer) < end:
                break
            stream, frame, buffer = _STREAMS.get(buffer[0]), buffer[_HEADER:end], buffer[end:]
            for item in feed(stream, frame):
                yield item
    if multiplexed is None:
        for item in feed(None, buffer):
            yield item
    for stream, rest in partial.items():
        if rest:
            yield stream, _text(rest)


def _text(line: bytes) -> str:
    return line.decode(errors="replace").rstrip("\r")


def _entry(
    line: str,
    stream: str | None,
    container_id: str,
    name: str,
    config: DockerConfig,
    pattern: re.Pattern[str] | None,
    observed: datetime,
    lowest: int | None,
) -> Entry | None:
    stamp, _, text = line.partition(" ")
    timestamp = datetime.fromisoformat(stamp)
    fields = _json_object(text)
    if fields is None:
        match = pattern.search(text) if pattern else None
        level, body, attributes = (match["level"] if match else None), text, {}
    else:
        value = fields.get(config.level_field)
        level = value if isinstance(value, str) else None
        used = next((key for key in _BODY_FIELDS if isinstance(fields.get(key), str)), None)
        body = fields[used] if used else text
        attributes = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in fields.items()
            if key not in {used, "trace_id", "span_id"}
        }
    number = _SEVERITY_NUMBERS.get((level or "").lower())
    if lowest is not None and (number is None or number < lowest):
        return None
    if stream:
        attributes["log.iostream"] = stream
    return Entry(
        timestamp=timestamp,
        observed_timestamp=observed,
        severity_number=number or 0,
        severity_text=level or "",
        body=body,
        attributes=attributes,
        resource={"service.name": name, "container.id": container_id},
        trace_id=_string(fields, "trace_id"),
        span_id=_string(fields, "span_id"),
    )


def _json_object(text: str) -> dict[str, object] | None:
    if not text.startswith("{"):
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _string(fields: dict[str, object] | None, key: str) -> str | None:
    value = fields.get(key) if fields else None
    return value if isinstance(value, str) else None
