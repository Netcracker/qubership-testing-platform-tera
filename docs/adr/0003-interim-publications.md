# Interim publications for WAITING_FOR_DATA and CANCELLED analyses

## Status

Proposed

### Date

### Owner

@kagw95

### Participants and approvers

- @kagw95: initiator of the decision, repository owner.
- The TERA team: approval pending, the status stays `Proposed`.

### Related ADRs

- ADR 0002 (runtime contract snapshot for analysis resume): both decisions
  touch state-contract versioning; the coordination is described below. No
  hard dependency between the decisions themselves.

## Context

The analysis-result contract already defines two additional variants of the
published artifact, with examples and a schema-level `if/then` rule:

- **Interim `WAITING_FOR_DATA`** (`analysis-result.waiting-for-data.json`):
  processed tests carry their full committed results, the interrupted test is
  `IN_PROGRESS` with its `missingInformation[]`, and the root-level
  `missingInformation[]` carries the stop reasons.
- **Partial `CANCELLED`** (`analysis-result.cancelled.json`): the same shape,
  except the interrupted test has an empty `missingInformation[]`, and
  cancellation reasons do not enter the artifact.

Core never produces them. A `WAITING_FOR_DATA` stop returns
`analysisResult: None` without a publication, and a cancellation restores the
last committed state and returns status and resume information without an
artifact. The only publication today is the final `PUBLISH`, which is an LLM
stage: it requires `targetAnalysisStatus: "COMPLETED"` and the full eligible
queue in order, so an `analysisResult` exists only after the queue completes.

## Decision

1. **The interim result is assembled deterministically in Core, not by an LLM
   call.** It is a projection of the saved state: committed test results
   verbatim, the interrupted test as `IN_PROGRESS` with its
   `missingInformation[]`, and the root `missingInformation[]` filled per the
   schema's `if/then` rule (stop reasons on `WAITING_FOR_DATA`, empty on
   `CANCELLED`). The result is validated against
   `analysis-result.schema.json` before it is stored or returned. The LLM
   phase `PUBLISH` remains the final publication only.
2. **Interim artifacts go to a dedicated file, `analysis_result.interim.json`,
   in the analysis directory.** `analysis_result.json` stays the final,
   LLM-published artifact that `REPORT` and the report delivery read, and is
   never overwritten by an interim snapshot. The interim publication is
   recorded as an artifact in `state["artifacts"]` and as a dedicated state
   field, and the MCP responses (`start`/`resume`/`cancel`) carry the interim
   result content.
3. **An interim publication is not an orchestration step.** The resume
   invariant "continue from the first uncommitted step" is untouched: the
   waiting or interrupted step remains the resume point.

Both stop paths hook into the mechanism: the `WAITING_FOR_DATA` return path
and the cancellation path.

### Justification

Alternatives considered:

1. **An LLM stage for the interim result.** Rejected: the content is fully
   determined by the saved state, so the call adds latency at the exact
   moment of a stop, costs a request, and risks drifting committed data.
   Reusing `PUBLISH` with a different `targetAnalysisStatus` was rejected for
   the same reason plus its validation hardcoding `COMPLETED` and the full
   queue.
2. **Overwriting `analysis_result.json` with the interim snapshot.**
   Rejected: that file is the final artifact by contract — `REPORT` reads it
   and the report-delivery path treats it as final; overwriting would either
   break those consumers or force them to distinguish interim states.
3. **Returning the interim result in the MCP response and state only, without
   a file.** Rejected: the contract calls it a publication, the artifact
   record expects a reference, and a consumer that wants to inspect an
   interrupted analysis on disk needs somewhere to look.
4. **Committing the interim publication as an orchestration step.** Rejected:
   the publish step is committed once at the end, and an interim committed
   publish step would collide with the resume ordering while tests are still
   pending.

The state field and the artifact record require additions to
`analysis-context.schema.json`. If ADR 0002 is accepted, they ride its
`1.0` → `1.1` bump; if it is not, they require a separate bump of their own.

## Consequences

Positive:

- every interrupted analysis leaves a schema-valid result on disk and in the
  MCP responses, so consumers present partial results without inventing a
  private format;
- resume semantics, `REPORT`, and the monitor behavior are unchanged;
- the root `missingInformation[]` semantics get an implementation behind the
  schema rule that so far existed only in examples.

Negative and neutral:

- a new file appears in the analysis directory; the persisted-layout
  documentation (`docs/workflow.md`) and the schema README gain it;
- Core gains assembly code with its own tests: both statuses, both storage
  modes (`CLOUD_ENABLE=true/false`), and a resume after an interim
  publication;
- the interim file is superseded by `analysis_result.json` at completion;
  consumers must prefer the final file when it exists, which the
  documentation states;
- if ADR 0002 is not accepted, the state-field addition needs its own schema
  bump.
