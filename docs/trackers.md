---
type: operations
name: trackers
description: "Use when adding or changing a faultline issue tracker adapter: the Tracker protocol, where the fingerprint is stored, the configuration and the registry."
---

# Issue trackers

An application's `tracker` block in the configuration selects the adapter that files its issues:

```yaml
applications:
  - name: example-app
    tracker:
      type: github
      repository: example-owner/example-repository
```

An application with `repository` and no `tracker` is read as `tracker: {type: github, repository: ...}`.

The credential is read from the environment, never from the configuration:

| `type` | Variable | Settings |
|---|---|---|
| `github` | `FAULTLINE_GITHUB_TOKEN` | `repository`, `owner/name` |
| `gitlab` | `FAULTLINE_GITLAB_TOKEN` | `project`, a path or numeric ID, quoted or not; `url`, default `https://gitlab.com`; `labels`, default none |
| `jira` | `FAULTLINE_JIRA_TOKEN` | `url`, `project`, `issue_type`, `email`, `deployment` (below) |
| `asana` | `FAULTLINE_ASANA_TOKEN` | `project`, a project gid; `section`, optional, a section gid of that project |
| `intake` | the variable `token_env` names | `url`, the address tickets are posted to; `project`; `token_env`; `metadata` and `body_suffix`, optional |

`faultline-filer` and `faultline-mcp` exit 1 when a variable that a configured tracker needs is missing; a dry run does
not read it.

## Interface

`packages/faultline_core/src/faultline_core/trackers/base.py` defines `Tracker`, `Issue` (`ref`, `state`, `title`, `body`, `created_at`, `url`,
`fingerprint`), `Comment` and `NewIssue` (`title`, `body`, `fingerprint`). `ref` is the tracker's own identifier of an
issue, a string.

| Method | Contract |
|---|---|
| `find(fingerprint)` | issues, open and closed, that carry the fingerprint, newest first |
| `incidents()` | issues, open and closed, that carry any fingerprint, newest first |
| `create(issue)` | creates the issue and stores `issue.fingerprint` where the tracker allows; returns it |
| `comment(ref, text)` | adds a comment |
| `comments(ref)` | the issue's comments |
| `edit_comment(ref, comment_id, text)` | replaces the text of a comment |

An adapter stores the fingerprint itself (a hidden comment, a label, a custom field) and returns `Issue.body` without
it. A request that fails raises; the caller (`apps/filer/src/faultline_filer/main.py`) treats `httpx.HTTPError`, `ValueError` and
`KeyError` as a tracker failure, exit 3. The caller does not retry.

The filer relies on these behaviours: a comment's `created_at` is when it was posted, and the first line of a comment
text is kept as written.

## The GitHub adapter

`packages/faultline_core/src/faultline_core/trackers/github.py` stores the fingerprint as the last line of the issue body,
`<!-- faultline fingerprint: <hash> -->`, and finds issues with GitHub's issue search. The search index updates
after an issue is created, and search returns at most 1000 issues. Refs are issue numbers; `incidents()` and `find`
order by number.

The MCP tools read `Issue.ref` as an integer (`issue_number`, `number`), so an adapter whose refs are not decimal
numbers cannot be served through them.

## The GitLab adapter

`packages/faultline_core/src/faultline_core/trackers/gitlab.py` uses the REST v4 issues API of gitlab.com or of a self-managed instance
(`<url>/api/v4`). The token is a personal or project access token with the `api` scope, sent as `PRIVATE-TOKEN`.

```yaml
applications:
  - name: example-app
    tracker:
      type: gitlab
      project: example-group/example-project
      url: https://gitlab.example.com
      labels: [faultline]
```

The fingerprint is the last line of the issue description, `<!-- faultline fingerprint: <hash> -->`, and issues are
found with GitLab's description search (`state=all`). `labels` are set on each created issue. Refs are project issue
numbers (`iid`); GitLab's `opened` state is reported as `open`. Comments are issue notes; system notes are skipped.
Pages follow the `Link` header. There is no retry and no rate-limit handling. The rate cap, one issue per
fingerprint and comments for new occurrences are the filer's and behave as with GitHub.

The adapter has not been run against a GitLab instance. It is unchecked whether GitLab's description search
(`search=<!-- faultline fingerprint: <hash> -->` with `in=description`) returns the issue that carries the marker. If
it does not, `find` returns no issue for the fingerprint and each run opens a new issue.

The tests (`packages/faultline_core/tests/integration/test_gitlab.py`) run against responses written from GitLab's API documentation, not
recorded from an instance, because no GitLab account was available. The mocked transport checks the search
parameters the adapter sends and returns its fixture, so the tests do not check what GitLab's search matches.

## The Jira adapter

```yaml
applications:
  - name: example-app
    tracker:
      type: jira
      url: https://example.atlassian.net
      project: OPS
      issue_type: Bug
      email: faultline@example.com
```

| Setting | Default | Meaning |
|---|---|---|
| `url` | required | the Jira site root, absolute HTTP or HTTPS |
| `project` | required | the project key |
| `issue_type` | `Bug` | the name of the issue type created |
| `email` | none | with it, the token is sent as basic authentication with this email (Jira Cloud API token); without it, as a bearer credential (Data Center personal access token) |
| `deployment` | `cloud` | `cloud` uses REST v3; `data_center` uses REST v2 |

`packages/faultline_core/src/faultline_core/trackers/jira.py` stores the fingerprint as the label `faultline-<hash>` and adds the label `faultline` to
every issue it creates; `find` searches the first and `incidents()` the second, with JQL restricted to the project.
Refs are issue keys (`OPS-12`), so the MCP tools, which read refs as integers, do not serve a Jira application.
An issue is closed when its status category is Done. The summary is cut to 255 characters.

On Jira Cloud the description and comments are Atlassian Document Format: one paragraph per line of text. On Data
Center the text is sent as written and Jira renders it as wiki markup, so Markdown formatting is not rendered there.

Limits:

- Jira's search index updates after an issue is created, so a search made seconds after a creation may not return it.
- The issue body keeps the `<!-- <prefix>-pm ... -->` header as visible text; Jira has no comment syntax for it.
- The tests use responses written from Atlassian's REST reference, not captures from a Jira site
  (`packages/faultline_core/tests/integration/test_jira.py`).
- The adapter does not set a custom field and does not retry a rate-limited request.

## The Asana adapter

```yaml
applications:
  - name: example-app
    tracker:
      type: asana
      project: "1200000000000001"
      section: "1200000000000009"   # optional
```

`packages/faultline_core/src/faultline_core/trackers/asana.py` files each issue as a task of the project, placed in the section when `section` is set;
a task is closed when it is completed. The credential is an Asana personal access token. The fingerprint is the last
line of the task's notes, `<!-- faultline fingerprint: <hash> -->`, which Asana shows as text in the description.
Comments are the task's `comment_added` stories. Refs and comment ids are gids, decimal strings.

Limits:

- `find` and `incidents()` list every task of the project, 100 per request, and filter on the marker, because
  Asana's task search needs a paid workspace. With `section` set, the project is still listed, so a task moved to
  another section stays the issue of its fingerprint. Each fingerprint looked up costs the requests of one full
  listing, and Asana's rate limits apply without retry.
- `edit_comment` succeeds only for a story the token's user wrote.
- The adapter's tests run against responses written from Asana's API reference, not recorded from a workspace
  (`packages/faultline_core/tests/integration/test_asana.py`). Whether the project task listing includes completed tasks has not been
  checked against a live workspace.

## The intake adapter

```yaml
applications:
  - name: example-app
    tracker:
      type: intake
      url: https://intake.example.com/tickets
      project: example-project
      token_env: FAULTLINE_INTAKE_TOKEN
      metadata: {stage: Ready, priority: P1}
```

| Setting | Default | Meaning |
|---|---|---|
| `url` | required | the address tickets are posted to, absolute HTTP or HTTPS |
| `project` | required | the project name sent with each new ticket |
| `token_env` | required | the environment variable holding the bearer token; its value is never logged |
| `metadata` | none | keys and values, both strings, sent with each new ticket |
| `body_suffix` | none | text appended to the body of each new ticket after a blank line, for a service that requires certain sections |

`packages/faultline_core/src/faultline_core/trackers/intake.py` files through an HTTP service that serves these two
routes. It is for a ticket system without an adapter of its own, behind a service that translates the requests.

| Request | Body | Answer the adapter reads |
|---|---|---|
| `POST <url>` | `project`, `title`, `body`, `external_key` (the fingerprint), `metadata` | 2xx with `number`, the ticket's number |
| `POST <url>/<number>/comments` | `body` | any 2xx |

Both carry `Authorization: Bearer <token>`. The service deduplicates: when the project holds an open ticket with the
same `external_key`, it adds a comment to that ticket and answers its number instead of opening a new one. A response
other than 2xx raises `httpx.HTTPStatusError`, as it does for every adapter; there is no retry and no rate-limit
handling. The fingerprint is sent as `external_key` only; the body carries no marker.

Limits:

- The contract has no read route: `find`, `incidents()` and `comments()` return no issue and `edit_comment`
  raises `NotImplementedError`. Every filing goes through `create` and counts against the application's rate cap;
  the comment interval does not apply, and a repeat is commented by the service, not throttled by the filer.
- A repeat of an open fingerprint counts against the rate cap although the service only comments on its ticket. The
  cap is per application, so one error that recurs every run fills the window (with `rate_cap` 5 and a run every
  5 minutes, in its first five runs), and every other fingerprint of that application is then suppressed until the
  window ends: it is not filed, and nothing on the tracker shows it.
- The rate-cap summary reads `incidents()`, so it posts nothing and the suppressed totals stay in the checkpoint.
  The MCP tools and the ntfy sweep read `incidents()` too, so they see no ticket of an application with this tracker.
- The answer holds no issue URL and no creation time: `Issue.url` is empty, so notification pushes carry no link,
  and `Issue.created_at` is the time of the response.
- An alert's episode deduplication reads comments; with none, every firing notification of an episode posts a
  comment, and a resolved notification with no open ticket does nothing.
- The tests run against responses written from this contract, not recorded from a service
  (`packages/faultline_core/tests/integration/test_intake.py`).

## Adding an adapter

1. Add a config model with `type: Literal["<name>"]` and the adapter's settings to `packages/faultline_core/src/faultline_core/config.py`, and add it
   to the `TrackerConfig` union, which is discriminated on `type`.
2. Add `packages/faultline_core/src/faultline_core/trackers/<name>.py` with a class implementing `Tracker`.
3. In `packages/faultline_core/src/faultline_core/trackers/__init__.py`, add the builder to `ADAPTERS`, a function from the tracker config to the API root to
   `BASE_URLS` and the credential variable to `TOKEN_NAMES`, each keyed by `type`. `tracker_label` reads the config's
   `project` field for every type but GitHub; a config without one needs its own case there.
4. Test it against recorded responses of the real service, with the recording's origin stated in the test module.
   A gate test does not call a live service.
