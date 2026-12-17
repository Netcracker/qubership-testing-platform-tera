
# Development Workflow

## 1. Understand the Task

Before implementation:

1. Read the user's request carefully.
2. Identify the expected result.
3. Inspect relevant project files.
4. Read relevant documentation.
5. Identify existing functionality related to the task.

Do not start implementation before understanding the existing behavior.

## 2. Analyze the Impact

Before making changes:

- Identify affected modules.
- Identify affected interfaces.
- Identify affected JSON schemas and data contracts.
- Identify affected tests.
- Check whether the requested change affects existing functionality.

Do not modify unrelated components.

## 3. Resolve Ambiguities

- Do not invent missing requirements.
- Do not assume undocumented behavior.
- Do not introduce new fields, statuses or conditions.
- Ask the user when a decision may affect architecture, business logic or data contracts.

For minor implementation details, follow existing project conventions.

## 4. Implementation

- Implement only the requested functionality.
- Follow all project instructions.
- Reuse existing components where appropriate.
- Keep changes focused.
- Preserve existing behavior outside the requested scope.

## 5. Verification

After implementation:

1. Check modified files.
2. Check imports and dependencies.
3. Run relevant tests.
4. Run the linters on the changed files (see Linters below).
5. Check for unintended changes.
6. Verify that implementation matches the requirements.

Do not claim successful verification without executing the corresponding checks.

### Linters

Run every linter that CI runs (super-linter, `.github/workflows/super-linter.yaml`)
against the files you changed, before you commit. Always pass the repository's own
configuration files from `.github/linters/`: tool defaults do not match CI (for
example, flake8 and ruff format keep 120 columns here, not their defaults).

For Python files, run with the project interpreter (`.venv`):

```text
python -m ruff format --config .github/linters/.ruff.toml <changed files>
python -m ruff check --config .github/linters/.ruff.toml <changed files>
python -m flake8 --config .github/linters/.flake8 <changed files>
python -m pylint --rcfile .github/linters/.python-lint <changed files>
python -m mypy --config-file .github/linters/.mypy.ini <changed files>
```

A lint failure on the PR is a defect of the change, not of CI. Report lint results
together with test results. Do not commit files that fail a linter.

## 6. Final Report

After completing the task, provide:

- Summary of implemented changes.
- List of modified and created files.
- Important implementation decisions.
- Tests executed and their results.
- Known limitations or unresolved issues.

## Restrictions

- Do not commit changes unless explicitly requested.
- Do not push changes to remote repositories unless explicitly requested.
- Do not delete project files without approval.
- Do not perform unrelated refactoring.
