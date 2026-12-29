---
type: operations
name: notifications
description: "Use when configuring or changing faultline's ntfy pushes: what is pushed, when, the digest, the state file and the topic."
scope: operations
canonical_for: "faultline's ntfy pushes: the opened and closed pushes, the digest, the state file, the topic variable"
---

# Notifications

With a `notifications` section in the configuration, faultline sends an ntfy push for each ticket it opens and each
ticket it sees closed: log tickets (`faultline-filer`) and alert tickets (`faultline-alerts`, `alerts.md`).
`packages/faultline_core/src/faultline_core/notify.py` implements it.

## Configuration

```yaml
notifications:
  url: https://ntfy.sh
  digest_after: 5
  digest_minutes: 10
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `notifications.url` | absolute HTTP(S) URL | `https://ntfy.sh` | the ntfy server |
| `notifications.digest_after` | integer > 0 | 5 | `opened` pushes sent one by one within `digest_minutes` |
| `notifications.digest_minutes` | integer > 0 | 10 | the window of `digest_after` and of the digest |

The topic is read from the environment variable `OPS_NTFY_TOPIC`; `faultline-filer` and `faultline-alerts` exit 1 when
the section is set and the variable is not. The topic is sent in the request body, never in a URL, and is not logged.
Without the section, nothing is pushed.

## Pushes

Each push is one JSON publish to the server's root URL (`{"topic", "title", "message", "click"}`).

| Title | Message | `click` | When |
|---|---|---|---|
| `opened` | `<repository>#<number> <ticket title>` | the ticket's URL | faultline created the ticket, while fewer than `digest_after` `opened` pushes were sent in the last `digest_minutes` |
| `opened` | `<n> more tickets opened`, then one `<repository>#<number> <ticket title>` line per ticket | none | the tickets beyond that count, in one push, when no digest was sent in the last `digest_minutes`; otherwise they are held (below) |
| `closed` | `<repository>#<number> <ticket title>` | the ticket's URL | a sweep reads as closed a ticket faultline recorded as open |

`<repository>` is the tracker's repository or project as configured: `repository` on GitHub, `project` on GitLab,
Jira, Asana and an intake API.

A run or a webhook request is one batch. `faultline-filer`, after it saves the checkpoint, sweeps every configured
tracker (those of the applications and of `alerts`) with `incidents()`, the tickets that carry a faultline
fingerprint, and sends the batch: the tickets it created and the states the sweep read. `faultline-alerts` sends the
tickets each request created; closures of alert tickets are seen by the next `faultline-filer`.

Within any `digest_minutes`, at most `digest_after` tickets are pushed one by one and one digest is sent, whatever the
number of batches. A ticket created when neither is available is held in the state file. Each later batch pushes the
held tickets first, one by one or in a digest as the counts allow; `faultline-filer` sends a batch on every run, so a
held ticket waits until the first run after its window ends. A held ticket that a sweep reads closed is pushed
`closed` and no longer held.

## State

`notifications.json` beside `checkpoint_path`, mode 0600, holds the tickets recorded as open, the held tickets, and
the times of the one-by-one `opened` pushes and of the digests of the last `digest_minutes`. Both commands write it, each batch under `flock` on
`notifications.lock` beside it.

- A ticket is pushed `opened` once, when faultline creates it, and `closed` once, when a sweep reads it closed after it
  was recorded open; then it is no longer recorded.
- An open ticket a sweep reads that is not recorded (one opened before notifications were configured, or reopened by
  a person) is recorded without a push. faultline does not reopen tickets: an error or alert whose ticket is closed
  gets a new ticket.

## Failures

| Failure | Effect |
|---|---|
| a push answers non-2xx or does not connect | `{"event": "error", "error": "notify", "detail", "tickets"}` on stdout; an `opened` push is not sent again; a `closed` ticket stays recorded open and the next sweep pushes it |
| the sweep's tracker request fails | a `notify` error; the batch's created tickets are still pushed |
| a tracker request of `faultline-filer` fails while it files (exit 3) | the tickets the run created before the failure are pushed `opened`, without a sweep |
| the state file cannot be read, decoded or written | a `notify` error; nothing is pushed for the batch |

A notification failure does not change the exit code of `faultline-filer` and does not change the response of
`faultline-alerts`. Each sent push writes `{"event": "pushed", "title", "tickets"}`.

## Limits

- Closures are seen only by `faultline-filer`, at its next run (every 5 minutes under the systemd timer).
- A sweep reads what the tracker's search returns: on GitHub at most 1000 tickets per repository, and a ticket closed
  outside them is not seen.
- A ticket recorded open that is deleted or moved to another repository stays recorded.
- A held ticket is pushed only by a later batch; with `faultline-alerts` running and no `faultline-filer`, it waits for
  the next webhook request that creates a ticket.
