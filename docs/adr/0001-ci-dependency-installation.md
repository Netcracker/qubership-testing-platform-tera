# Reproducible dependency installation: uv.lock and CI

## Status

Proposed

### Date

### Owner

@kagw95

### Participants and approvers

- @kagw95: initiator of the decision, repository owner.
- The TERA team: approval pending, the status stays `Proposed`.

### Related ADRs

None: this is the repository's first ADR.

## Context

`pyproject.toml` pins dependencies only as version ranges (`boto3>=1.28`,
`mcp[cli]>=2,<3`, `openai>=1.66`, `PyYAML>=6.0`, `jsonschema>=4.18`; dev
tooling: `pytest>=8.0`). Every install resolves the dependency graph again,
so development machines and CI end up with different actual versions inside
the declared ranges. The stack is version-sensitive: one example is the MCP
SDK protocol behavior, where SDK 2.3.0 does not support the `2026-07-28`
protocol revision; that surfaced while configuring the server launch through
OpenCode.

To remove the irreproducibility, the repository now carries `uv.lock`
(commit `55feeda`): uv resolves the full dependency tree with exact versions
and SHA-256 artifact hashes, the lock is cross-platform (one file serves
Windows and Unix), and Renovate updates it together with `pyproject.toml`.
The initial lockfile came from another team member's machine and was stale
against the current `pyproject.toml`: it predated the `openai` dependency,
so `uv lock` re-resolved it, adding only `openai 3.66.0`, `jiter`, and
`sniffio`; every other locked version stayed. The environment built strictly
from the lock (`uv sync --frozen --extra dev`) passes the full test suite
(120 tests).

Meanwhile, CI (`tests.yaml`) still installs through `pip install -e ".[dev]"`
(Python from `actions/setup-python` per `.python-version`, pip cache keyed
on `pyproject.toml`): the lock is neither used nor checked in CI. The switch
is not a one-line change: it brings uv into CI (choosing and SHA-pinning the
`astral-sh/setup-uv` action, as this repository pins its actions), changes
the cache strategy and the way tests run, and needs the Linux resolution
checked; so far it has been verified on Windows only.

## Decision

CI installs the dependencies strictly from `uv.lock` through
`uv sync --frozen --extra dev` and runs the tests through
`uv run pytest tests -q`; uv itself arrives in CI through the SHA-pinned
`astral-sh/setup-uv` action.

Until this decision is approved, an interim state is already in effect:
`uv.lock` is committed and serves local environments, and CI keeps installing
through `pip install -e ".[dev]"`.

### Justification

Three options were considered for installing dependencies in CI:

1. **`uv sync --frozen` (proposed).** The lock becomes the single source of
   truth for local environments and CI alike; `--frozen` forbids
   re-resolution, so a lock out of sync with `pyproject.toml` breaks the
   build instead of passing silently; the uv cache speeds up installs; pip
   leaves CI. Downsides: a new third-party tool and action in CI; the Linux
   resolution needs checking (the first CI run of this change settles it);
   the pip cache in `setup-python` becomes pointless.
2. **`uv export --frozen` plus pip (rejected for now).** CI gains no new
   tools, but two source files appear (`uv.lock` and the generated
   `requirements.txt`) that a separate step has to keep in sync; installs
   are slower than uv's cache; two installation mechanisms (uv locally, pip
   in CI) create two ways for the environments to drift.
3. **pip without a lock (the current interim state, rejected by this ADR).**
   Irreproducible within the declared ranges; version drift between machines
   and CI remains.

The alternative of not pinning the dependencies at all was rejected by
commit `55feeda`.

## Consequences

Positive:

- every participant and CI run the same pinned versions; version upgrades
  happen deliberately (`uv lock --upgrade`) and are visible in the commit
  diff;
- artifact hashes are verified on every install (supply chain);
- Renovate updates `uv.lock` together with `pyproject.toml` without manual
  syncing.

Negative and neutral:

- uv becomes a required tool for development and CI; a pinned action enters
  CI;
- until the switch lands, CI does not check the lock against
  `pyproject.toml` and does not exercise the Linux resolution;
- a local `.venv` built with pip outside the lock can drift from the pinned
  versions; the reproducible environment is built with `uv sync --frozen`;
- once approved, the change lands in one commit to `tests.yaml`; the
  rollback is trivial (back to `pip install -e ".[dev]"`).
