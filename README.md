# faultline

A process that reads application logs from VictoriaLogs, Loki, Elasticsearch or OpenSearch, JSON lines files, Docker or journald (`docs/sources.md`), finds errors, groups repeats of the same error,
and files one issue per error in the application's tracker, GitHub, GitLab, Jira, Asana or an HTTP intake API (`docs/trackers.md`). The issue carries a PM header block
(`pm_header` in the configuration) for a pipeline that reads such blocks.

`faultline-alerts` serves an HTTP endpoint for Grafana alert webhooks and files each alert as a ticket (`docs/alerts.md`). With `notifications` configured, faultline sends an ntfy push for each ticket it opens and each it sees closed (`docs/notifications.md`).

`faultline-filer` reads log entries since the checkpoint and groups them by fingerprint for all applications before making any tracker requests. It then files or comments on issues and saves the checkpoint after the run completes. It does not run as a daemon; `packaging/systemd/` holds a systemd unit and a timer that start it every 5 minutes (`docs/install.md`).

## Layout

| Path | What it is | Command |
|---|---|---|
| `apps/filer/` | the batch that reads log entries, fingerprints them and files incidents (`faultline_filer`) | `faultline-filer` |
| `apps/mcp/` | the read-only incident tools (`faultline_mcp`) | `faultline-mcp` |
| `apps/alerts/` | the Grafana alert webhook (`faultline_alerts`) | `faultline-alerts` |
| `packages/faultline_core/` | configuration, log sources, trackers, fingerprints, excerpts, checkpoint and notifications that the processes share (`faultline_core`) | none |

Each directory has its own `pyproject.toml`, `justfile` and `tests/`; the repository has one `uv.lock`. `just <process> test`
runs the tests of one process.

## Configuration

Requires Python 3.13 or later and the locked dependencies installed with `uv sync --frozen --all-packages`.
The configuration path defaults to `/etc/faultline/config.yaml`; `docs/install.md` lists its fields and `examples/faultline.yaml` is an example.
Normal runs require the credential of each configured tracker, the alert tracker's included, in the process environment: `FAULTLINE_GITHUB_TOKEN` for `type: github`, `FAULTLINE_GITLAB_TOKEN` for `type: gitlab`, `FAULTLINE_JIRA_TOKEN` for `type: jira`, `FAULTLINE_ASANA_TOKEN` for `type: asana`, the variable `token_env` names for `type: intake` (`docs/trackers.md`).
The MCP server uses the same credentials to read the configured trackers.

| Command | Effect |
|---|---|
| `uv run --frozen --package faultline-filer faultline-filer` | Process one batch and save the checkpoint after all configured applications finish |
| `uv run --frozen --package faultline-filer faultline-filer --config <path>` | Use a configuration file other than the default |
| `uv run --frozen --package faultline-filer faultline-filer --dry-run` | Read log entries and print JSON issue previews; do not call the tracker or save the checkpoint |
| `uv run --frozen --package faultline-mcp faultline-mcp` | Serve read-only incident tools over stdio |
| `uv run --frozen --package faultline-mcp faultline-mcp --transport streamable-http` | Serve read-only incident tools over HTTP at `127.0.0.1:8000` |
| `uv run --frozen --package faultline-alerts faultline-alerts` | Serve `POST /alerts` for Grafana webhooks at `alerts.host`:`alerts.port`; requires `FAULTLINE_ALERTS_SECRET` |

Each `faultline-filer` output line is a JSON object on stdout. The `none` excerpt mode omits log entry text from issue previews and MCP responses.

The HTTP server writes its bearer token to `mcp-token` beside the configured checkpoint file with mode `0600`, then removes it at shutdown. It requires that token on each request and rejects `Origin` values outside `http://localhost` and `http://127.0.0.1` (ports are allowed). Both transports expose `list_incidents` and `read_incident`; `read_incident` returns excerpt text and breadcrumbs only when the application's excerpt mode is `full`.

| Exit code | Meaning |
|---|---|
| 0 | Run completed |
| 1 | Command usage or configuration is invalid, or the credential of a configured tracker, `OPS_NTFY_TOPIC` (with `notifications`) or `FAULTLINE_ALERTS_SECRET` (for `faultline-alerts`) is missing |
| 2 | Log store request, `journalctl` run or response decoding failed, a source file could not be read, or the checkpoint could not be read, decoded or saved |
| 3 | Tracker request or response decoding failed |

On exit 2 or 3, the checkpoint is not saved. A log store failure produces no tracker writes. On exit 3, earlier successful tracker writes in the same run are not rolled back: every retry can count those occurrences again and lose the unsaved rate-cap state until the tracker recovers. A checkpoint save failure after filing also leaves the prior checkpoint in place, so a retry can repeat those writes.

## Documents

| Path | What it is |
|---|---|
| `docs/product.md` | the product: input, detection, grouping, filing, excerpts, rate cap, limits |
| `docs/install.md` | configuration fields, the systemd packaging, the tracker credentials, logs |
| `docs/sources.md` | log source adapters: the `source` configuration, the `Source` protocol, `Entry`, adding an adapter |
| `docs/trackers.md` | issue tracker adapters: the `tracker` configuration, the `Tracker` protocol, adding an adapter |
| `docs/alerts.md` | the Grafana alert intake: the endpoint, its authentication, deduplication, the alert ticket |
| `docs/notifications.md` | the ntfy pushes: what is pushed and when, the digest, the state file |
| `examples/faultline.yaml` | an example configuration |
| `packaging/systemd/` | a systemd unit and timer |
| `CHANGELOG.md` | the changes of each version |
| `CONTRIBUTING.md` | issues, pull requests and the local checks |

## Licence

MIT ([LICENSE](LICENSE)).
