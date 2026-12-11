# Runtime contract snapshot for analysis resume

## Status

Proposed

### Date

### Owner

@kagw95

### Participants and approvers

- @kagw95: initiator of the decision, repository owner.
- The TERA team: approval pending, the status stays `Proposed`.

### Related ADRs

- ADR 0001 (reproducible dependency installation): a related reproducibility
  concern; no dependency between the decisions.

## Context

A resume validates the saved runtime contract before continuing an analysis
(`_validate_resume_context`, `src/core/workflow.py`): `analysis-context.json`
carries a `runContext` with `CLOUD_ENABLE`, `configHash` (SHA-256 of the raw
bytes of `config/config.yaml`), `opencodeHash` (SHA-256 of the raw bytes of
`opencode.json`), and `schemaVersion` (`"1.0"`). Any mismatch of any field
rejects the resume with one generic message. The schema declares `runContext`
with `additionalProperties: false` and `schemaVersion` as `const "1.0"`, and
`schemaVersion` is hardcoded twice in the code, so any change to the
`runContext` shape is a state-contract change that requires a schema version
bump.

The intent is sound: uncommitted steps must not continue under a changed
runtime contract. The implementation has four problems:

1. **Whole-file raw-byte hashes.** Editing a comment, reformatting the YAML,
   or touching any unrelated part of `opencode.json` (watcher ignores,
   permissions, plugins) invalidates every saved analysis although the
   analysis behavior is unchanged. Because `opencode.json` is committed, a
   `git pull` that updates it silently breaks resume machine-wide.
2. **Raw bytes versus effective values.** `config/config.yaml` carries
   `${VAR}` placeholders that `src/config/config.py` resolves in-process, and
   the TERA block of `opencode.json` carries `{env:...}` and `{file:...}`
   references that OpenCode resolves at load time. Today a team member works
   around automatic substitution by running with manually substituted copies
   of both files, so the hashes cover the effective values by accident. In a
   pipeline nobody edits files: the values arrive from the deployment
   environment, and the contract snapshot must cover those effective values,
   not the placeholders.
3. **Coarse failure model.** One mismatch in any field rejects the resume
   with one generic message, without naming what drifted and without a
   distinction between behavior-relevant and cosmetic changes.
4. **The substitution itself fails silently.** A missing environment variable
   is substituted as an empty string (`config.py`), and a long-running
   OpenCode service does not see environment variables introduced after its
   start (observed with `TERA_PYTHON`; a service restart or a `{file:...}`
   indirection works around it). In a pipeline every run is a fresh process,
   so the staleness does not apply, but the silent-empty behavior must not
   carry into it.

## Decision

At analysis start, Core computes a runtime contract snapshot: a canonical
JSON object (sorted keys, no insignificant whitespace) containing

1. the effective values of the behavior-relevant `config.yaml` keys from a
   closed list (`cloud_enable`, `test_case_path`, `test_design_path`,
   `download.timeout_seconds`, `paths.analysis_root`), with `${VAR}`
   resolved against the environment;
2. the TERA-relevant slice of `opencode.json`, `mcp.servers.TERA`
   (`command`, `cwd`, `environment`), with `{env:...}` and `{file:...}`
   references resolved to their effective values;
3. `CLOUD_ENABLE` as a plain value.

The snapshot is hashed (SHA-256) into `runContext.contractHash`;
`schemaVersion` stays a separate field. The closed key list is reviewed in
the same pull request whenever `config.yaml` gains a behavior-relevant key.

Alongside the snapshot:

- missing variables fail loudly: substitution reports the missing names and
  stops the analysis before it starts, instead of substituting an empty
  string;
- `schemaVersion` moves from `"1.0"` to `"1.1"`; the schema and the examples
  are updated; the migration policy for saved `1.0` states (resume with a
  warning versus reject) is decided by the team in the review of this ADR.

### Justification

Alternatives considered:

1. **Hash the raw files (the current behavior).** Rejected: formatting and
   comment edits and unrelated `opencode.json` changes invalidate resume
   without a behavior change, and the pipeline story (values from the
   deployment environment) is not representable.
2. **Drop `opencodeHash` entirely.** Rejected: the TERA MCP block is part of
   the runtime contract. `cwd` selects which `config.yaml` the committed
   steps correspond to, and `environment` selects the credentials and storage
   the resumed run uses.
3. **A preprocessing script that materializes substituted config files before
   launch.** Viable and easy to debug, but it adds a second source of truth,
   must run before every launch (enforceable only as a wrapper around the MCP
   command), and leaves substituted secrets in a plaintext file. In-process
   substitution with loud missing-variable validation, plus fresh processes
   in pipelines, covers the need; a preprocessing script stays an optional
   local convenience, not the primary mechanism.
4. **Hash a variable list only, without canonical JSON.** Rejected: the
   canonical snapshot gives one hash and one place to extend.

## Consequences

Positive:

- resume stops rejecting on comment, formatting, and unrelated
  `opencode.json` changes;
- environment-driven deployments (pipelines) become representable in the
  contract: the snapshot covers the values that actually ran;
- the closed key list is the explicit definition of what "runtime contract"
  means.

Negative and neutral:

- the `schemaVersion` bump means saved `1.0` states stop resuming unless the
  chosen migration policy allows it;
- the closed key list is a judgment call: a missed key yields a false accept,
  mitigated by the review rule above;
- Core gains a dependency on the structure of `opencode.json` (it reads the
  TERA block);
- substitution now fails loudly, so a missing deployment variable stops the
  analysis at start instead of degrading later.
