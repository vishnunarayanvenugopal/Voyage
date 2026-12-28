# Voyage Configuration

Voyage ships an open-source core and a deployable per-team overlay.

## Core vs overlay boundary

- **Core defaults** (`config/defaults/*.yaml`, `config/workspaces/*.yaml`) are generic, portable baselines with no host paths or personal identifiers.
- **Overlay** (`$VOYAGE_CONFIG_DIR`, defaulting to `./config`) holds your deployment's `org.yaml`, `program.yaml`, `governance.yaml`, `projects/*.yaml`, `mcp_servers.yaml`, and team context.

## Environment variables

- `VOYAGE_CONFIG_DIR` — overlay config directory (preferred).
- `VOYAGE_DEFAULT_USER`, `VOYAGE_AUTH_MODE`, `VOYAGE_BOOTSTRAP_ADMIN` — identity and bootstrap.
- `VOYAGE_MCP_ALLOW_PRIVATE=1` — allow outbound MCP servers on private/loopback networks (metadata endpoints stay blocked).
- Legacy `DIRECTOR_*` variables are read as deprecated aliases.

## Workspace templates

Add `template: <id>` to a project YAML or to an entry in `program.yaml` `projects[]`. Built-in templates live in `config/workspaces/`:

- `software-engineering`
- `operations-sre`
- `research-analysis`
- `general-project` (default fallback)

A template defines terminology, ordered stages, generic protected/allowed resources, and required artifacts. Override a template by placing a file with the same `id` under `$VOYAGE_CONFIG_DIR/workspaces/`.

## Governance rules

Rules live in `config/defaults/governance.yaml` (baseline) plus `config/governance.yaml` (overlay). Every rule has an id, category (`gate`, `guardrail`, `escalation`, `way_of_working`), mode (`enforce`, `advisory`, `off`) and optional `locked: true` (cannot be disabled). Runtime overrides are stored in the database (`governance_rule_overrides`) and managed from the Voyage Control Center.
