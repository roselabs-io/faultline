---
type: operations
name: sources
description: "Use when adding or changing a faultline log source adapter: the Source protocol, the Entry mapping, the configuration and the registry."
---

# Log sources

An application's `source` block in the configuration selects the adapter that reads its error entries:

```yaml
applications:
  - name: example-app
    source:
      type: victorialogs
      url: http://127.0.0.1:9428
      log_field: CONTAINER_NAME
      log_value: example-app
```

Source types: `victorialogs`, `loki`, `jsonlines`, `docker`, `elasticsearch`, `journald`.

A configuration without `source` on an application is read as VictoriaLogs: the top-level `log_store_url` becomes
`source.url` and the application's `log_field` and `log_value` move into `source`. Those keys are not accepted
alongside `source`.

## Grafana Loki

`type: loki` reads an application's entries from Loki's `/loki/api/v1/query_range`:

```yaml
applications:
  - name: example-app
    source:
      type: loki
      url: https://loki.example.invalid
      labels:
        app: example-app
        env: prod
      level_label: level
      min_level: error
      auth:
        type: basic
        username: faultline
        password_env: FAULTLINE_LOKI_PASSWORD
```

| Key | Default | Meaning |
|---|---|---|
| `url` | required | the base URL of Loki's HTTP API |
| `labels` | required | the stream selector: each label must equal its value (`{app="example-app", env="prod"}`) |
| `level_label` | `level` | the label that holds the severity: a stream label, structured metadata or Loki's `detected_level` |
| `level_field` | none | when set, the severity is this field of the line parsed as JSON (Loki's `json` parser; `log.level` names a nested field), and `level_label` is not read |
| `min_level` | `error` | the lowest level read: `trace`, `debug`, `info`, `warn`, `error` or `fatal` |
| `auth` | none | `{type: basic, username, password_env}` or `{type: bearer, token_env}`; the password or token is read from the named environment variable, which must be set when the configuration is loaded |

The query keeps the entries whose severity, compared case-insensitively, is one of the names of `SEVERITY_NUMBERS`
in `packages/faultline_core/src/faultline_core/sources/loki.py` with a number at or above `min_level`'s: `trace` 1, `debug` 5, `info` 9, `notice` 10,
`warn` and `warning` 13, `error` and `err` 17, `critical`, `crit`, `fatal`, `panic`, `alert`, `emergency` and
`emerg` 21. That number is the entry's OpenTelemetry severity number. The query for the example above is
`{app="example-app", env="prod"} | level=~"(?i)(error|err|critical|crit|fatal|panic|alert|emergency|emerg)"`.

Each request reads forward from the application's read position to the instant the read began, 1000 entries at a
time; a full page is followed by a request from its latest timestamp, skipping the entries already read. A status
other than 2xx raises; there is no retry.

`Entry` mapping: the line is the body, the level the severity text, the `trace_id` and `span_id` labels the trace and
span IDs, `service_name` the `service.name` and `host` or `hostname` the `host.name`; every other label is an
attribute.

Limits:

- An entry whose severity is a number (pino's `50`), a name not listed above, or absent is not read.
- When more than 1000 entries share one nanosecond, those beyond the first page are not read.
- No `X-Scope-OrgID` header is sent; a multi-tenant Loki is read only through a proxy that sets it.
- Timestamps are truncated to microseconds.
- The adapter has been checked against Loki 3.5.5 run locally with synthetic entries
  (`packages/faultline_core/tests/integration/test_loki.py`), not against a hosted Loki.
- Breadcrumbs (`context`): one `query_range` request per match attempt, `direction=backward`, from the start of the
  `before` window to one microsecond past the error. A trace or request match reads only that window, because
  `query_range` needs a start, and needs `trace_id` or the request ID field to be a label or structured metadata. An
  entry without a level label has severity number 0.

## JSON lines

`type: jsonlines` reads newline-delimited JSON objects from a file, or from standard input when `path` is absent.
Any shipper that can write JSON lines can feed it.

```yaml
applications:
  - name: example-app
    source:
      type: jsonlines
      path: /var/log/example-app/app.jsonl
      min_level: error
      timestamp_field: time
      level_field: severity
      message_field: msg
    tracker:
      type: github
      repository: example-owner/example-repository
    excerpt_mode: none
```

| Key | Default | Meaning |
|---|---|---|
| `path` | none: standard input | file to read |
| `min_level` | `error` | lowest severity read: `trace`, `debug`, `info`, `warn`, `error` or `fatal` |
| `timestamp_field` | `timestamp` | key of the timestamp: an ISO 8601 string, or seconds since the epoch; a string without a zone is read as UTC |
| `level_field` | `level` | key of the severity text |
| `message_field` | `message` | key of the body |

Severity text is matched case-insensitively and mapped to OpenTelemetry severity numbers: `trace` 1, `debug` 5,
`info` 9, `warn` and `warning` 13, `error` 17, and `fatal`, `critical`, `panic`, `alert` and `emergency` 21. An
entry is read when its number is at least that of `min_level`. `trace_id` and `span_id` keys become the trace and
span IDs, `host` or `hostname` the `host.name` resource attribute, and the application's `name` the `service.name`;
the other keys, `host` included, are attributes, with non-string values written as JSON.

Behaviour and limits:

- The file is read from `file_position` in the application's checkpoint entry: the file's inode and the byte offset
  past the last line read. The position is saved with the checkpoint, so a run that fails before saving reads the
  same lines again. A first run, without a position, reads the file from its start and drops entries before the
  application's read position; later runs read every line past the offset, whatever its timestamp.
- When the file at `path` has another inode than the stored one (rotated by a rename), the file with the stored
  inode in the same directory is read from the offset to its end, then the file at `path` from its start. A rotated
  file that was compressed, moved to another directory or removed before the next run is not read past the offset.
- When the file at `path` has the stored inode and is shorter than the offset (truncated in place), it is read from
  its start. A new file that reuses the stored inode and is at least as long as the offset is read from the offset.
- logrotate's `copytruncate` copies the file to a new file, then truncates the original, which keeps its inode. The
  copy is not read, so the lines written past the offset before the copy are not read. When the truncated file has
  grown back to at least the offset by the next run, it is read from the offset and its lines before the offset are
  not read either.
- A file's last line is read once it ends with a newline. The unterminated last line of standard input is read.
- Standard input is read once per process, from its start with entries before the read position dropped, so one
  application can use it. It keeps no file position.
- A line that is not a JSON object, has no usable timestamp, or has a level text not listed above is skipped without
  a message. Numeric levels are not mapped.
- The issue body's query line is the input and level filter, for example `/var/log/example-app/app.jsonl level>=error`.
- Breadcrumbs (`context`): `path` is read from its start once for each match attempt, with no level minimum. A rotated
  file is not read, a line whose level text is not listed above is not a breadcrumb, and standard input has none.
- The adapter is tested against fixtures written by hand, since no service is involved.

## Docker

`type: docker` reads the logs of Docker containers through the Docker Engine API (`GET /containers/json`, then
`GET /containers/{id}/logs?since=` per container; stopped containers are included).

```yaml
applications:
  - name: example-app
    source:
      type: docker
      url: unix:///var/run/docker.sock
      container: example-app
      level: error
      level_pattern: '\b(?P<level>ERROR|WARN|FATAL)\b'
```

| Key | Default | Meaning |
|---|---|---|
| `url` | required | the Engine API: an HTTP(S) URL, or `unix:///path/to/docker.sock` |
| `container` | | the exact container name; exactly one of `container` and `label` is set |
| `label` | | `key` or `key=value`; selects the containers carrying that label |
| `level` | `error` | lowest severity yielded: `warn`, `error` or `fatal` |
| `level_field` | `level` | the field of a JSON line that holds the severity |
| `level_pattern` | none | a regular expression with a group named `level`, searched in lines that are not JSON |

A JSON line takes its body from `message`, `msg` or `body` (else the whole line), `trace_id` and `span_id` from
those fields, and its other fields as attributes. A line that is not JSON is the body. Severity text maps to the
OpenTelemetry numbers (trace 1, debug 5, info 9, warn 13, error 17, fatal 21; `warning`, `err`, `critical`,
`panic`, `alert` and `emergency` map to the nearest); the match is case-insensitive. `service.name` is the container name, `container.id` its ID and
`log.iostream` the stream of a container without a TTY.

Limits:

- A line with no severity is not yielded. A line that is not JSON is yielded only when `level_pattern` matches it.
- Each line is one entry; a multi-line message is several entries and its continuation lines are not yielded.
- Numeric levels (`30`, `50`) are not mapped.
- Containers are read one after the other; there is no authentication, and a TCP `url` is as open as the Engine
  API it points at.
- A logging driver that cannot be read back (`none`, `syslog`) makes the logs endpoint answer with an error, which
  stops the run.
- The tests use responses recorded from Docker Engine 28.1.1, and one hand-written log stream with a line at each
  level; both are described in `packages/faultline_core/tests/integration/test_docker.py`. The `unix://` test serves a socket of its own.
- Breadcrumbs (`context`): the container logs are read with `since` and `until` for each match attempt, and a trace or
  request match reads every line of the log up to the error. A line without a severity is a breadcrumb with severity
  number 0.

## journald

`type: journald` reads one systemd unit's entries from the local journal with `journalctl`
(`packages/faultline_core/src/faultline_core/sources/journald.py`):

```yaml
applications:
  - name: example-app
    source:
      type: journald
      unit: example-app.service
      level: err
```

| Key | Default | Meaning |
|---|---|---|
| `unit` | required | systemd unit whose entries are read (`journalctl -u`) |
| `level` | `err` | `emerg`, `alert`, `crit`, `err`, `warning`, `notice`, `info` or `debug`; entries at that level or more severe are yielded |

The adapter runs `journalctl` on the host faultline runs on, as its user, which must be able to read the journal. It
has no `url`. It stores the `__CURSOR` of the last entry it read in the application's `journal_cursor` checkpoint field and reads
with `--after-cursor` from the next run on. Until the field is set (a first run, or a checkpoint written before the
field existed) it passes the application's read position as `--since`. Other sources do not use the field. Severity
mapping and limits are in `packages/faultline_core/src/faultline_core/sources/journald.py`.

Limits:

- Breadcrumbs (`context`): `journalctl` runs with `--until` (and `--since` for the time window) and no `--priority`.
  A record without a `PRIORITY` field is read as info. There are no trace IDs; a request match compares the first configured request ID field the error has with the
  journal field of that exact spelling, and reads the unit's journal up to the error.
- The adapter is tested against a fixture written by hand in the documented `journalctl -o json` format, not
  recorded from a journal.

## Interface

`packages/faultline_core/src/faultline_core/sources/base.py` defines `Source`:

| Method | Contract |
|---|---|
| `errors(application, since, state)` | an async generator of `Entry` for the application's entries at or above the source's lowest level (error for VictoriaLogs, the configured `min_level` for Loki and JSON lines, the configured `level` for Docker, Elasticsearch and journald), timestamp at or after `since`, streamed as they arrive; a failure to read raises. `state` is the application's checkpoint entry (`ApplicationState`) |
| `query(application)` | the source's own query for those entries, as text printed in the issue body |
| `context(application, entry, before, limit)` | an async method returning `Breadcrumbs` (`packages/faultline_core/src/faultline_core/entry.py`): up to `limit` entries of the application preceding `entry`, oldest first, with how they were matched, or `None` when none match. It tries in order: entries with the same `trace_id`; entries with the same value of the first of `application.breadcrumbs.request_id_fields` that `entry.attributes` holds; entries in the `before` that precedes `entry.timestamp`. The first that yields entries is returned. Entries are at or before `entry.timestamp`, any level, and exclude `entry` itself. A failure to read raises. |

The caller advances the application's read position to one microsecond past `Entry.timestamp` of each entry it
takes, so an adapter does not track a position and may yield entries out of order. An adapter that keeps a position
of its own sets it on `state`, which the caller saves with the checkpoint; the `jsonlines` adapter keeps its file
position there and the `journald` adapter its journal cursor, and each reads from it instead of `since`.

## Entry

`packages/faultline_core/src/faultline_core/entry.py` defines `Entry` on the OpenTelemetry log data model. An adapter sets `timestamp` and
`observed_timestamp` (timezone-aware), `severity_number` (13 to 16 for warn, 17 to 20 for error, 21 to 24 for
fatal), `severity_text`, `body`, `attributes` (string values), `resource` (`service.name`, `host.name` when known)
and `trace_id` and `span_id` when the source has them. `body` is the text fingerprinting and excerpts read.

## Adding an adapter

1. Add a config model with `type: Literal["<name>"]` and the adapter's settings to `packages/faultline_core/src/faultline_core/config.py`, and add it
   to the `SourceConfig` union, which is discriminated on `type`. A validation error names the field under the
   model's `type` (`applications.0.source.victorialogs.url`).
2. Add `packages/faultline_core/src/faultline_core/sources/<name>.py` with a class implementing `Source`, built over an `httpx.AsyncClient` whose
   `base_url` is `source.url`. An adapter without a URL, as `jsonlines` and `journald` are, is built in `open_sources` instead.
3. Add the class to `ADAPTERS` in `packages/faultline_core/src/faultline_core/sources/__init__.py`, keyed by `type`.
4. Implement `context` as well as `errors` to file breadcrumbs; the caller passes `before` and `limit` from the application's `breadcrumbs` settings.
5. Test it against recorded responses of the real service, with the recording's origin stated in the test module.
   A gate test does not call a live service.

## Elasticsearch and OpenSearch

`type: elasticsearch` reads an Elasticsearch or OpenSearch index through `POST <url>/<index>/_search`
(`packages/faultline_core/src/faultline_core/sources/elasticsearch.py`):

```yaml
applications:
  - name: example-app
    source:
      type: elasticsearch
      url: https://search.example.com:9200
      index: logs-*
      log_field: service.name
      log_value: example-app
      api_key_env: FAULTLINE_ELASTICSEARCH_API_KEY
    repository: example-owner/example-app
    excerpt_mode: none
```

| Key | Default | Meaning |
|---|---|---|
| `url` | required | the cluster's HTTP or HTTPS URL |
| `index` | required | the index, alias, data stream or pattern searched (`logs-*`) |
| `log_field`, `log_value` | required | the entries of the application are those whose `log_field` is `log_value` |
| `level_field` | `log.level` | the field holding the level name (ECS) |
| `timestamp_field` | `@timestamp` | the field holding the entry's time (ECS); a `date` or `date_nanos` field |
| `level` | `error` | the lowest level read: `error` or `fatal` |
| `api_key_env` | none | the environment variable holding an encoded Elasticsearch API key, sent as `Authorization: ApiKey` |
| `username`, `password_env` | none | basic authentication: the user, and the environment variable holding its password |

`api_key_env` and `username` are not set together; `username` needs `password_env`. With neither, requests carry
no credentials. A variable that is unset or empty fails the run when the first request is built; `faultline-filer`
logs it as a `log_store` error and exits 2. The credentials need the `read` privilege on the index.

The query filters on `log_field` with a `term` query, on `level_field` with a `terms` query and on `timestamp_field`
with a `range` from the application's read position. The level names and their severity numbers:

| Names | Severity number | Read at `level` |
|---|---|---|
| `error` | 17 | `error` |
| `critical`, `fatal`, `panic`, `alert`, `emergency` | 21 | `error`, `fatal` |

Each name matches in lower case, upper case and capitalised (`error`, `ERROR`, `Error`). Hits are sorted on
`timestamp_field` ascending and read in pages of 1000 with `search_after`; when a full page ends inside a run of
entries with one timestamp, the next page starts at that timestamp, so each entry is read once. An entry whose
timestamp is before the read position is dropped: a `date` field holds milliseconds and the range compares the read
position at that precision.

A response other than 2xx fails the run, as does a 2xx response whose `_shards.failed` is not zero: when some
shards fail, Elasticsearch and OpenSearch answer 200 with the hits of the other shards. `faultline-filer` logs either
as a `log_store` error and exits 2 without moving the read position.

Mapping to `Entry`: `timestamp_field` is the timestamp, `message` the body, the level value the severity text,
`trace.id` and `span.id` the trace and span IDs, `host.name` the `host.name` resource attribute and `log_value` the
`service.name`. The other fields of `_source` are attributes: nested objects are flattened to dotted names
(`labels.region`), and values that are not strings are written as JSON (`4211`, `["checkout", "retry"]`). The
observed timestamp is the time the page was received.

Limits:

- `log_field` and `level_field` are matched exactly, so they must be `keyword` fields. With a dynamic mapping that
  indexes strings as `text` with a `keyword` sub-field (OpenSearch, and Elasticsearch outside the `logs-*-*` data
  streams), the config names the sub-field: `level_field: log.level.keyword`.
- Short level names (`err`, `crit`, `emerg`), other spellings and numeric levels are not matched.
- An entry without `timestamp_field` or `level_field` is not selected. An entry without `message` has an empty body.
- When more than 1000 entries share one timestamp, those past the first page are not read.
- An entry that reaches the index after a run read past its timestamp, or that is not yet searchable when a run reads
  (the index's refresh interval), is not read by a later run.
- `api_key_env` sends Elasticsearch's `ApiKey` header; an OpenSearch cluster is read with basic authentication or
  without credentials.
- The requests and responses were checked against Elasticsearch 8.19.4 (security on, API key) and OpenSearch 2.19.3
  (security plugin off), each run locally with synthetic entries; basic authentication was not checked against a
  live cluster.
- Breadcrumbs (`context`): one `_search` request per match attempt, sorted by `timestamp_field` descending. A request
  ID field must be a `keyword` field. An entry without `level_field` has severity number 0.
