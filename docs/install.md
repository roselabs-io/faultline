---
type: operations
name: install
description: "How to install and configure faultline: the configuration fields, the systemd unit and timer, the tracker credentials, logs."
scope: operations
canonical_for: "installing faultline: configuration fields, the systemd packaging, the tracker credentials and their permissions, where logs go"
---

# Install and configuration

faultline runs as a oneshot process; `packaging/systemd/` holds a unit and a timer that start it every 5 minutes.
`examples/faultline.yaml` is an example configuration with fictitious values.

## Configuration

The file is YAML. `faultline-filer --config <path>` selects it; the default is `/etc/faultline/config.yaml`.

| Field | Type | Default | Meaning |
|---|---|---|---|
| `checkpoint_path` | path | required | the checkpoint file; the process user must be able to write its directory |
| `comment_interval_seconds` | integer > 0 | 3600 | the comment interval of `docs/product.md` |
| `pm_header.prefix`, `.stage`, `.work_type` | strings | required | values written to the PM header of created issues |
| `applications[].name` | string | required | unique per file |
| `applications[].source.type` | `victorialogs` | required | the log source adapter (`docs/sources.md`) |
| `applications[].source.url` | absolute HTTP(S) URL | required | the VictoriaLogs instance to query |
| `applications[].source.log_field`, `.log_value` | strings | required | the log field and value that select the application's entries |
| `applications[].tracker` | `type` and its settings | required | where its issues are filed (`docs/trackers.md`) |
| `applications[].excerpt_mode` | `full` or `none` | required | see `docs/product.md`, Excerpts |
| `applications[].rate_cap` | integer > 0 | 5 | issues per hour |
| `applications[].priority` | string | `P1` | priority written to the PM header |
| `applications[].pm_header.prefix`, `.stage`, `.work_type` | strings | the top-level `pm_header` | replaces the top-level `pm_header` for this application's issues |
| `alerts` | section | none | the Grafana alert intake, `faultline-alerts` (`docs/alerts.md`) |
| `notifications` | section | none | ntfy pushes for opened and closed tickets (`docs/notifications.md`) |

An application without `source` is read as VictoriaLogs at the top-level `log_store_url`, with its own `log_field`
and `log_value` (`docs/sources.md`). An application with `repository` (`owner/name`) and no `tracker` is read as a GitHub
tracker on that repository (`docs/trackers.md`). An invalid file stops the run with exit code 1 and a message naming the field.

## Tracker credentials

The credential of each configured tracker type must be in the process environment; `faultline-filer` exits 1 when one
is missing.

| `tracker.type` | Variable | Permissions |
|---|---|---|
| `github` | `FAULTLINE_GITHUB_TOKEN` | read and write issues on each configured repository and nothing else; a fine-grained personal access token with the Issues permission (read and write) on those repositories does this |
| `gitlab` | `FAULTLINE_GITLAB_TOKEN` | a personal or project access token with the `api` scope on each configured project |
| `jira` | `FAULTLINE_JIRA_TOKEN` | browse, create and comment on issues, and edit its own comments, in each configured project: a Jira Cloud API token of the account named by `email`, or a Data Center personal access token |
| `asana` | `FAULTLINE_ASANA_TOKEN` | an Asana personal access token with access to each configured project |
| `intake` | the variable `token_env` names | a bearer token the intake API accepts for the configured project: it files tickets there and comments on them (`docs/trackers.md`, The intake adapter) |

With `alerts`, its tracker's credential is required as well, and `faultline-alerts` requires the shared secret
`FAULTLINE_ALERTS_SECRET`. With `notifications`, `faultline-filer` and `faultline-alerts` require the ntfy topic
`OPS_NTFY_TOPIC`; it is a secret, as anyone who knows it can read the pushes.

A repository or project the credential cannot reach makes the tracker answer 403 or 404 on the first filing, and the
run exits 3.

## systemd

| File | Install to |
|---|---|
| `packaging/systemd/faultline.service` | `/etc/systemd/system/` |
| `packaging/systemd/faultline.timer` | `/etc/systemd/system/` |

The unit runs `/usr/bin/python3 -m faultline_filer.main --config /etc/faultline/config.yaml` as the user and group
`faultline`, with `PYTHONPATH=/opt/faultline/lib`, and reads the tracker credentials from
`/etc/faultline/environment`. It sets `ProtectSystem=strict` with `/var/lib/faultline` writable, `ProtectHome`,
`PrivateTmp`, `NoNewPrivileges`, the kernel protections, `RestrictAddressFamilies=AF_INET AF_INET6` and
`MemoryMax=256M`. Paths, the user and the way the credentials reach the process can be changed with a drop-in
(`systemctl edit faultline.service`).

The timer starts the unit at every minute divisible by 5. A run still active when the timer fires is not started
twice.

Steps, as root:

1. Create the user: `useradd --system --user-group --no-create-home --shell /usr/sbin/nologin faultline`.
2. Install the `faultline-core` and `faultline-filer` packages and their dependencies into `/opt/faultline/lib`, for the Python that `/usr/bin/python3` is
   (3.13 or later): `uv export --frozen --no-dev --no-emit-workspace --package faultline-filer -o requirements.txt`,
   then `pip install --target /opt/faultline/lib --require-hashes -r requirements.txt` and
   `pip install --target /opt/faultline/lib --no-deps ./packages/faultline_core ./apps/filer`.
3. Create the directories: `install -d -o root -g faultline -m 0750 /etc/faultline` and
   `install -d -o faultline -g faultline -m 0700 /var/lib/faultline`.
4. Write `/etc/faultline/config.yaml` (owner root, group `faultline`, mode 0640) with `checkpoint_path` under
   `/var/lib/faultline/`, and `/etc/faultline/environment` (owner root, mode 0600) holding one `<variable>=<token>`
   line per configured tracker type (`FAULTLINE_GITHUB_TOKEN`, `FAULTLINE_JIRA_TOKEN`), and `OPS_NTFY_TOPIC` with
   `notifications`.
5. Install the unit and timer, then `systemctl daemon-reload` and `systemctl enable --now faultline.timer`.

The installation steps have not been run on a host from this repository. `packaging/systemd/` holds no unit for
`faultline-alerts`; the unit above sets `RestrictAddressFamilies=AF_INET AF_INET6`, which a unit for it can keep.

## Logs

faultline writes one JSON object per line on stdout; under systemd they go to the journal.

| To read | Command |
|---|---|
| the runs | `journalctl -u faultline.service` |
| the last and next start | `systemctl list-timers faultline.timer` |
| the last run's result | `systemctl status faultline.service` |
