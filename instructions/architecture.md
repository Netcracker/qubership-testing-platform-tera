# TERA Architecture Instructions

## Authoritative Documents

Do not duplicate or restate them; consult and update them:

- `docs/workflow.md` — stages, queue, resume, cancel, progress, persisted artifacts.
- `docs/design/workflow.md` — the same invariants as Mermaid diagrams.
- `docs/source-adapters.md` — source adapters and routing between local, HTTP, S3, and GitLab.
- `docs/schemas/README.md` — which rule each JSON schema enforces and which one Core enforces.
- `docs/adr/` — accepted architecture decisions. Proposed ADRs are not implementation approvals.

## Module Map

| Module | Responsibility | Boundary |
| --- | --- | --- |
| `src/mcp_server.py` | MCP transport adapter over stdio: operation routing, background workflow threads, cancellation registry. | Thin transport only. No business logic. `stdout` is reserved for the stdio protocol; diagnostics go to `stderr`. |
| `src/core/workflow.py` | `WorkflowRunner`: orchestration, queue order, statuses, checkpoint validation, resume decisions. | The only place that makes reproducible workflow decisions. |
| `src/core/source_ingestion.py` | `SummarySourceIngestor`: fetch, validate, snapshot the summary, build the manifest. | Ingestion only; it does not imply that the analysis workflow ran. |
| `src/core/workflow_events.py`, `src/core/progress_bridge.py` | Observability: event reporting, `workflow-events.jsonl`, Progress Tool state. | Display never governs orchestration or persistence; events are not replayed on resume. |
| `src/sources/adapters.py` | `SourceAdapter` protocol, `SourceAdapterRegistry`: local filesystem, HTTP(S), S3. | Strict routing; a missing file never switches the source. |
| `src/sources/test_input_resolver.py` | `TestInputResolver`: `TEST_RUN` → `TEST_CASE` (+ direct static imports) → `DESCRIPTION`. | Search stays inside the boundary fixed by the summary source. |
| `src/storage/local_store.py` | `LocalAnalysisStore`: analysis-relative refs, atomic writes, immutable snapshots. | Internal refs are opaque POSIX-style paths relative to the analysis directory. |
| `src/config/config.py` | YAML loader resolving `${VAR}` placeholders; runtime env overrides (`TERA_*`). | Secrets come from the process environment, never from `config/config.yaml`. |
| `src/agents/` | LLM client and stage prompts (`prompts/`). | One LLM stage at a time; every response is validated by Core before it is stored. |

## Boundary Rules

These invariants must survive any change. Do not weaken them without an approved decision:

1. Python Core makes every decision that has to be reproducible. The LLM judges one stage at a
   time from text Core prepared, and has no filesystem access, no internal refs, and no MCP tools.
2. Business logic stays out of the MCP adapter; workflow decisions stay in Core.
3. Internal refs (`inputRefs`, `resultRef`, `snapshotRef`, `sourceRef`, and similar) are opaque
   strings. TERA routes them to storage without normalization or containment checks; an external
   locator is not an internal ref and is resolved by the corresponding MCP, not by TERA.
4. The summary source fixes the routing of related inputs: local summary → local filesystem only;
   HTTP(S)/S3 summary → same remote source for TestRun, GitLab for TestCase and TestDescription.
   Access errors are not treated as proof that a file is missing.
5. Persist before proceeding: each step is committed under `steps/` and recorded in
   `analysis-context.json` before the next phase starts; progress events are emitted after the
   corresponding write.
6. A missing mandatory input stops the active step in `WAITING_FOR_DATA` with no LLM call; the
   queue does not skip to the next test.
7. JSON schemas in `docs/schemas/` are normative contracts. Do not add, remove, or rename fields
   without approval; `schemaVersion` stays `1.0` until a change is approved (see ADR 0002).
8. Do not invent statuses, fields, or business rules. New workflow behavior requires updating the
   authoritative documents in the same change.
9. Keep storage behavior consistent between `CLOUD_ENABLE=true` and `CLOUD_ENABLE=false` modes.
