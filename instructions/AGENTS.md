
# TERA Project Instructions

## Project Context

TERA (Test Execution Result Analyzer) is a Python application
for analyzing QA test execution results.

## Mandatory Requirements

- Follow the approved project documentation.
- Follow all instructions configured in opencode.json.
- Preserve the existing architecture and implementation contracts.
- Do not invent requirements, fields, statuses or business rules.
- Do not modify unrelated functionality.
- Ask for clarification when requirements are ambiguous.

## Source of Truth

Use the following priority when implementing functionality:

1. Explicit user requirements.
2. Approved project specifications and documentation.
3. Existing implementation and contracts.
4. These development instructions.
5. General programming conventions.

If sources conflict, do not silently choose a new behavior.
Identify the conflict and ask for clarification.

## Development

- Inspect existing code before modifying it.
- Prefer minimal changes.
- Preserve existing functionality.
- Verify changes with relevant tests and the CI linters (see workflow.md,
  Verification) before committing.
- Report modified files and test results.
