---
type: operations
name: alerts
description: "Use when configuring or changing faultline's Grafana alert intake: the endpoint, its authentication, the alert digest, the ticket and comments it writes."
scope: operations
canonical_for: "the Grafana alert intake: the `faultline-alerts` endpoint, its authentication, the deduplication of alerts, the alert ticket and its comments"
---

# Alert intake

`faultline-alerts` is a long-running HTTP server that receives Grafana alert webhooks and files each alert as a
ticket in the tracker of the `alerts` section of the configuration. `apps/alerts/src/faultline_alerts/intake.py` implements it.

## Configuration

```yaml
alerts:
  host: 127.0.0.1
  port: 9095
  tracker:
    type: github
    repository: example-owner/example-infra
  priority: P1
  pm_header:
    prefix: example-infra
    stage: Ready
    work_type: Bug
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `alerts.host` | string | `127.0.0.1` | the address the server binds; set it to the host's internal network address that Grafana reaches |
| `alerts.port` | integer 1–65535 | 9095 | the port the server binds |
| `alerts.tracker` | `type` and its settings | required | where alert tickets are filed (`trackers.md`) |
| `alerts.priority` | string | `P1` | priority written to the PM header |
| `alerts.pm_header.prefix`, `.stage`, `.work_type` | strings | the top-level `pm_header` | the PM header block of alert tickets |

| Variable | Holds |
|---|---|
| `FAULTLINE_ALERTS_SECRET` | the shared secret a request must carry |
| the tracker's credential (`trackers.md`) | as for log tickets |
| `OPS_NTFY_TOPIC` | the ntfy topic, when `notifications` is configured (`notifications.md`) |

`faultline-alerts` exits 1, before it binds, when the configuration has no `alerts` section or a variable is missing.
It serves until it is stopped. No systemd unit for it is in `packaging/systemd/`.

## Endpoint

| Item | Value |
|---|---|
| Method and path | `POST /alerts` |
| Authentication | `Authorization: Bearer <FAULTLINE_ALERTS_SECRET>`, compared in constant time |
| Body | the JSON of Grafana's webhook contact point; faultline reads `alerts[]` and, of each alert, `status`, `labels`, `annotations`, `startsAt`, `endsAt`, `generatorURL` and `valueString` |

In Grafana's webhook contact point, the URL is `http://<alerts.host>:<alerts.port>/alerts`, the authorization header
scheme is `Bearer` and its credentials are the secret.

| Response | When |
|---|---|
| 200 `{"alerts": <n>, "opened": <n>}` | every alert of the request was handled |
| 400 `{"error": "invalid_payload"}` | the body is not a Grafana webhook |
| 401 | the authorization header is missing or wrong; nothing is read |
| 502 | a tracker request failed; Grafana retries the notification, and the alerts handled before the failure stay filed |

Requests are handled one at a time. Each alert writes one JSON line on stdout: `{"event": "alert", "status",
"digest", "action", "ref"}`, `action` being `created`, `commented`, `unchanged` or `ignored`. A tracker failure writes
`{"event": "error", "error": "tracker", "detail": <exception type>}`, and a 401 or 400 `{"event": "rejected",
"status"}`. uvicorn's access log is off; its startup and shutdown messages go to stderr.

## Deduplication

An alert is identified by its label set. Grafana's labels hold the rule's name (`alertname`), its folder
(`grafana_folder`) and the labels of the series that fired. The digest is the first 16 hexadecimal characters of the
SHA-256 of the labels as `name=value` lines in name order. The ticket carries the digest as a log ticket carries its
fingerprint (`trackers.md`), and faultline finds the alert's tickets with the tracker's `find`.

An episode is one firing of the alert, identified by its `startsAt`. Grafana repeats the notification of an episode
(its repeat interval, a change in the alert's group); faultline writes once per episode.

| Alert | Open ticket of the digest | Action |
|---|---|---|
| firing | none | a new ticket; when the alert has a closed ticket, the new one links the newest |
| firing | yes, and its body or a firing comment names this episode | nothing |
| firing | yes, for another episode | a firing comment |
| resolved | yes, without a resolved comment for this episode | a resolved comment; the ticket stays open |
| resolved | yes, with one | nothing |
| resolved | none | nothing |

faultline does not close an alert ticket. A resolved alert means the condition stopped, not that its cause was
fixed; the ticket is closed by the pull request that fixes it.

## Ticket

Title: `<alertname>: <summary annotation>`, at most 256 characters. Body:

```text
<!-- <prefix>-pm
stage: Ready
priority: P1
work_type: Bug
-->

Alert: <alertname>
Firing since: <startsAt, UTC>
Summary: <summary annotation>
Description: <description annotation>
Values: <valueString>
Source: <generatorURL>
Labels:
- <name>=<value>

Previous issue for this alert: <URL of the newest closed ticket>
```

Lines whose value the alert does not carry are left out. The tracker adds the digest marker after the body.

Comments:

| Comment | Lines |
|---|---|
| firing | `<!-- faultline alert firing -->`, `Firing since: <startsAt>`, the summary and description |
| resolved | `<!-- faultline alert resolved -->`, `Resolved: <endsAt>`, `Firing since: <startsAt>` |

## Limits

- A label whose value changes between notifications makes another digest and another ticket.
- A tracker's search index can add a new ticket after a delay (GitHub, Jira); a notification repeated within that
  delay can open a second ticket for the same alert.
- No rate cap applies to alert tickets; Grafana's grouping and repeat interval bound them.
- A comment is recognised as faultline's by its first line; a person's comment that starts with the same marker is
  read as faultline's.
- The test payloads (`apps/alerts/tests/fixtures/grafana/`) were recorded from Grafana 12.0.2; other versions have not been run.
