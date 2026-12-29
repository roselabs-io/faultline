# Changelog

Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Before 1.0, a minor version may hold breaking changes.

## [0.1.0] - 2026-12-29

First published version.

### Added

- `faultline-filer`: reads error entries since the checkpoint, groups them by fingerprint and files one issue per error.
- Log sources: VictoriaLogs, Loki, Elasticsearch and OpenSearch, JSON lines, Docker, journald.
- Trackers: GitHub, GitLab, Jira, Asana and an HTTP intake API.
- `faultline-alerts`: files Grafana alert webhooks as tickets.
- `faultline-mcp`: read-only MCP tools over the filed incidents.
- ntfy pushes for opened and closed tickets.
