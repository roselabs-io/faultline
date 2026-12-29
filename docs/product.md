---
type: direction
name: product
description: "What faultline is and does: log input, error detection, fingerprints, issue filing, excerpts, rate cap, limits."
scope: direction
canonical_for: "what faultline is and does: log input, error detection, fingerprints, issue filing, excerpts, rate cap and limits"
---

# Product

Status: incident detection and filing are implemented; the read-only MCP server is available through `faultline-mcp`;
Grafana alerts are filed through `faultline-alerts`; ntfy pushes report opened and closed tickets.

## What it is

A process that turns application errors, read from VictoriaLogs, Loki, Elasticsearch, JSON lines files, Docker or journald (`docs/sources.md`), into issues in a tracker, GitHub, GitLab, Jira, Asana or an HTTP intake API. It runs once per
invocation (`packaging/systemd/` holds a timer that starts it every 5 minutes) and keeps no state of its own beyond a
checkpoint: the issues in the trackers are its record.

## Input

- Log entries stored in VictoriaLogs. Each entry carries a field that identifies the application (for example
  `CONTAINER_NAME` for a container, `_SYSTEMD_UNIT` for a host process); the configuration names that field and
  value per application.
- Applications log JSON with a `level` field. An application that does not is not covered.
- A configuration file maps each application to its tracker and sets its excerpt mode (see
  Excerpts).

## One run

1. Query the log store for entries at level `error` or above since the last checkpoint, per
   configured application.
2. Compute a fingerprint for each entry: application, error type, the message with numbers, ids
   and UUIDs replaced by placeholders, and the first stack frame inside the application's code.
3. For each fingerprint, look in the application's tracker for an open issue that carries it
   (on GitHub a hidden marker in the issue body, on Jira a label).
4. No open issue: create one (see Issue). An open issue: add one comment with the count and the
   time of the last occurrence since the previous comment, at most one comment per issue per hour.
5. Store the checkpoint.

## Issue

| Field | Value |
|---|---|
| Tracker | the application's, from the configuration |
| Title | application, error type, normalised message |
| Body | first and last seen, count, the LogsQL query that returns the entries, the excerpt (see Excerpts), the fingerprint marker |
| Stage | the `pm_header.stage` of the configuration, in the issue's PM header block |
| Work type | Bug |


## Filing

`packages/faultline_core/src/faultline_core/filer.py` files one fingerprint through the application's tracker, an adapter behind the `Tracker` protocol of `packages/faultline_core/src/faultline_core/trackers/base.py`, selected by `tracker.type` in the configuration (`docs/trackers.md`). The adapters are GitHub (`packages/faultline_core/src/faultline_core/trackers/github.py`), GitLab (`packages/faultline_core/src/faultline_core/trackers/gitlab.py`), Jira (`packages/faultline_core/src/faultline_core/trackers/jira.py`), Asana (`packages/faultline_core/src/faultline_core/trackers/asana.py`) and an HTTP intake API (`packages/faultline_core/src/faultline_core/trackers/intake.py`), clients on `httpx.AsyncClient`; `docs/trackers.md` describes each.

| Case | Action |
|---|---|
| Open issue with the marker | one comment with the count and last-seen time passed in, plus the pending count; none while the issue's latest faultline comment or pending comment, or its creation when it has neither, is newer than the comment interval. A throttled run on an issue with neither posts the pending comment (below), once per issue |
| No issue with the marker | a new issue: the PM header, the excerpt block, the marker as the last line. The PM header is `<!-- <prefix>-pm`, then `stage`, `priority` and `work_type` lines, then `-->`: `prefix`, `stage` and `work_type` from the application's `pm_header` when it sets one, else from the top-level `pm_header`, `priority` from the application |
| Only closed issues with the marker | a new issue as above, with a line naming the closed issue of the highest number |

The marker of an issue is where its adapter stores the fingerprint (`docs/trackers.md`). On GitHub and GitLab it is
the line `<!-- faultline fingerprint: <hash> -->`, and an issue carries a fingerprint only when its body ends with that
line; the search is the tracker's own issue search. On Jira it is the label `faultline-<hash>`, and the search is JQL.
An intake tracker stores the fingerprint as the ticket's `external_key` and its API offers no read: the run finds no
issue and files every time through the API, whose create-or-comment turns a repeat into a comment on the open ticket.
GitHub's and Jira's search indexes add a new issue after a delay; a repeat seen before then may open a second issue.
The issue body keeps the count of the run that created it.

A run that is throttled adds its count to the line `<!-- faultline pending: <n> -->`, the last line of the issue's
latest faultline comment, which it edits. On an issue without a faultline comment it posts a pending comment, first
line `<!-- faultline pending comment -->`, that holds the line, and the next comment waits one comment interval
after the pending comment. The next comment counts the pending count with its own. faultline does not edit an issue
body after creating it, so a pipeline that rewrites the body to move the PM header's `stage` and
faultline do not overwrite each other. A comment is recognised as faultline's by its first line; a person's comment
that starts with the same marker is read and edited as faultline's.

## Excerpts

| Mode | What the issue holds |
|---|---|
| `full` | up to 20 lines from the entries, after the secret scan; the title uses the normalised message |
| `none` | no log content: fingerprint, counts, times and the LogsQL query only |

An application whose logs may contain personal data uses `none`. Its excerpts never reach
the tracker; a reader queries the entries in the log store.

The `full` scan replaces GitHub tokens, tokens of the form `0.<id>.<secret>:<base64 key>` (including the
key), JWT-shaped values and complete private-key blocks with `[REDACTED]`. It also replaces values
assigned to `api_key`, `access_token`, `auth_token`, `password`, `passwd` and `secret` labels. The
first three labels also accept a hyphen or no separator; all labels accept word-character prefixes
and suffixes, such as `DB_PASSWORD`, `client_secret`, `SECRET_KEY` and `aws_secret_access_key`, so
a value assigned to a name such as `password_hint` is also replaced. Labels may have a closing quote, as in JSON, and values
may be single- or double-quoted, including spaces. It scans each entry before selecting the first
20 lines, and scans the message used in the title before normalising it, since
normalisation rewrites digits and UUIDs inside a credential.

Known misses include bare `key` and `token` labels, opaque `Authorization: Bearer` values,
unrecognized token prefixes or assignment labels, truncated or transformed credentials, values split
across lines, escaped quote delimiters in quoted assignments and private-key blocks without an `END`
line. The scan does not de-identify personal data. In `none`, the title uses only the error type.

## Breadcrumbs

Each new issue body and each comment that reports occurrences holds a "Breadcrumbs" section: the log entries that
preceded the error, from the same source, one line each, oldest first, as `<time> <level> <message>` (a missing level
is `-`). Its heading, `Breadcrumbs (matched by trace|request|time window):`, says how they were matched. `faultline
run` asks the source (`Source.context`) for the latest occurrence of each fingerprint, and the source tries, in order:
entries of the application with the error's `trace_id`; entries with the same value of the first configured request ID
attribute the error carries; entries of the application in the `before_seconds` before the error. The first that
yields entries is used. An issue body places the section after the PM header and before the fingerprint details; a
comment places it after its last-seen line. A throttled run's pending comment holds none.

| Application setting `breadcrumbs` | Default | Meaning |
|---|---|---|
| `limit` | 20 | most entries filed; `0` turns breadcrumbs off |
| `before_seconds` | 60 | length of the time window |
| `request_id_fields` | `request_id`, `correlation_id` | attribute names tried in order for the request match |

Messages pass through the secret scan of the `full` mode and have their whitespace collapsed to one line. In `none`
mode the run does not read breadcrumbs and no section is written. `read_incident` returns the section as
`breadcrumbs` (`matched_by` and `entries` of `time`, `level`, `message`) for an application in `full` mode, `null`
when the issue has none.

Limits: breadcrumbs are the log entries the source holds, not events inside the application; a trace or request match
reads the log store without a lower time bound, except for Loki, which reads the `before_seconds` window; entries sharing the error's timestamp, body and attributes are taken
as the error itself; when more than `limit` entries match, the latest `limit` are kept; the section of an
issue body is written once, with the occurrence that created it. Every adapter implements `context`; JSON lines
reads no breadcrumbs from standard input, and journald has no trace IDs. Per-adapter details are in `sources.md`.

## Rate cap

At most N new issues per application per hour (`rate_cap` in the configuration, default 5). The hour window
starts with the first issue created after the previous window ended; its start and issue count are kept per
application in the checkpoint file (`checkpoint_path`, JSON, mode 0600) by `packages/faultline_core/src/faultline_core/checkpoint.py`.

With the cap reached, `file_issue` creates no issue for a new fingerprint and adds the fingerprint and its
occurrences to the application's suppressed totals in the checkpoint. `report_suppressed` posts the totals, with
the application's name, as one comment on the application's open issue with the highest number that carries a
fingerprint marker, then clears them and records the time of the comment. It posts at most once per window: when
no summary was posted since the window started, or when the window has ended; totals suppressed after a window's
summary are posted by the next one. An issue is the application's when its title is the application's name or
starts with the name followed by `: `. Comments on existing issues are not counted against the cap.

Limits: an issue whose title was edited away from the application's name is not found; with no open faultline
issue of the application the totals stay in the checkpoint.

## Credentials

A credential per configured tracker type, in the environment: `FAULTLINE_GITHUB_TOKEN` for GitHub,
`FAULTLINE_JIRA_TOKEN` for Jira, and the variable `token_env` names for an intake API. Each can read and create
issues and comments in the configured repositories or projects (`docs/install.md`, Tracker credentials).

## Deployment

`packaging/systemd/` holds a systemd unit and timer that run `faultline-filer` every 5 minutes; installation is in
[install.md](install.md).

## Limits

- Only errors an application logs are seen. A process that dies without logging is not seen here;
  an uptime check is a separate tool.
- No rule on metrics (disk, memory, restarts) of its own: metric alerts reach faultline as Grafana webhooks
  ([alerts.md](alerts.md)).
- A person is told by ntfy push that a ticket was opened or closed ([notifications.md](notifications.md)); the
  issue on the board holds the detail.

## Sharing

Values specific to a deployment (repositories, application names, the log store's address, the PM header
format) live only in the configuration, not in the code.

## Log source

A source is an adapter behind the `Source` protocol of `packages/faultline_core/src/faultline_core/sources/base.py`, selected per application by
`source.type` in the configuration. Every source yields `Entry` values (`packages/faultline_core/src/faultline_core/entry.py`) shaped like the
OpenTelemetry log data model: timestamp, observed timestamp, severity number and text, body, attributes, resource
(`service.name`, `host.name`), and trace and span IDs when the source has them. Fingerprinting, excerpts and filing
read only `Entry`. `docs/sources.md` states how to write an adapter. The adapters are VictoriaLogs
(`type: victorialogs`), below, Grafana Loki (`type: loki`), Elasticsearch (`type: elasticsearch`), which also
reads OpenSearch, JSON lines (`type: jsonlines`), Docker (`type: docker`, `packages/faultline_core/src/faultline_core/sources/docker.py`) and journald
(`type: journald`); the configuration and limits of Loki, Elasticsearch and OpenSearch, JSON lines, Docker and journald
are in `docs/sources.md`.

`packages/faultline_core/src/faultline_core/sources/victorialogs.py` reads one application's entries with one POST to the log store's
`/select/logsql/query`. The query is `"<log_field>":="<log_value>" level:in(...)` with the levels `error`,
`critical`, `fatal`, `panic`, `alert` and `emergency` in lower and upper case, and the `start` argument is the
application's read position. The response is read line by line as it arrives. A status other than 2xx raises.
`_time` is the entry's timestamp, `_msg` its body, `level` its severity text (`error` is severity number 17, the
other levels 21), `trace_id` and `span_id` its IDs, `host` or `hostname` its `host.name`, `log_value` its
`service.name`; the other fields are attributes. The observed timestamp is the time the line was read.

The read position is `processed_until` in the application's checkpoint entry. A first run, or an application without
one, starts one hour before the run. `faultline-filer` reads every configured application, one after the other from
its position, before it makes any tracker request; each entry it groups advances the position to one microsecond past
its timestamp (`ApplicationState.advance`), and an application whose read returned no entry keeps no position. The
file is saved once, after the run has filed for every application; a run that fails before saving leaves the file as
it was and the next run reads the same entries again.

`read_since_checkpoint` (`packages/faultline_core/src/faultline_core/read.py`) performs a read for a handler: it loads the checkpoint file, reads the
configured applications one after the other from their positions, and passes each application's entries as a stream,
with the checkpoint, to the handler. An application without a position is given the start of its read as its
position, and each entry the handler takes advances it. The file is saved once, after the handler has returned for
every application; an error from the source or from the handler propagates before the save. `faultline-filer` does not
call it.

Limits of the VictoriaLogs adapter: an entry without a `level` field is not selected; only lower-case and upper-case
spellings of a level match; entries arrive unordered; an entry that reaches the log store after a run read past its
timestamp is not read by a later run; timestamps are truncated to microseconds. The query and the `start` argument
have been checked against VictoriaLogs v1.53.0 run locally with synthetic entries, not against another log store.
The issue body labels the source's query `LogsQL` whatever the source; for journald the text is the `journalctl`
command without `--since` or `--after-cursor`.

`packages/faultline_core/src/faultline_core/sources/journald.py` runs `journalctl -o json --all --no-pager --utc -u <unit> --priority <level>
--after-cursor <journal_cursor>` once per application and reads its output line by line; until the application's
`journal_cursor` checkpoint field is set, it passes `--since <read position>` instead. A nonzero exit or a missing
`journalctl` is a log store failure (exit 2). `PRIORITY` maps to severity numbers 24 (emerg), 23, 22, 17 (err), 13,
10, 9 and 5 (debug), `__REALTIME_TIMESTAMP` is the timestamp, `MESSAGE` the body, `_HOSTNAME` the `host.name` and
the configured unit the `service.name`. The `__CURSOR` of each entry read is stored in `journal_cursor`, which the
checkpoint saves. Its test fixture is written by hand in the documented `journalctl -o json` format, not recorded
from a journal.

## MCP server

`faultline-mcp` serves the tools `list_incidents` and `read_incident` over stdio. The optional
`--transport streamable-http` serves the same tools at `127.0.0.1:8000`. The HTTP server writes a random bearer
token to `mcp-token` beside `checkpoint_path`, with mode `0600`, and removes it when the server stops. It rejects
requests with an `Origin` other than `http://localhost` or `http://127.0.0.1`; either origin may include a port.

`list_incidents` takes an application name and returns issue summaries in descending issue-number order. Its
`cursor` is a one-based page number, and `limit` is from 1 to 100. `read_incident` takes an application name and
issue number and returns the fingerprint, count, first and last seen, LogsQL query and GitHub issue fields. It
returns the excerpt and breadcrumbs only for an application in `full` mode. In `none` mode, the response contains no excerpt text.
Listing and reading use the tracker; on GitHub that is its issue search; a new issue may be absent until GitHub indexes it, and search returns
at most 1000 issues.
