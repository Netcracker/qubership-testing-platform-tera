# TERA

TERA (Test Execution Result Analyzer) is an MCP server that analyzes QA test execution results. It
reads a test-run summary, takes the tests that failed, and asks an LLM for a suspected cause and a
recommended next action for each of them. One analysis publishes one JSON report.

Python Core makes every decision that has to be reproducible: queue order, test and workflow
statuses, coverage, schema validation, and checkpoints. The LLM judges one stage at a time from text
that Core prepared and returns a structured response, which Core validates before storing it. The
LLM has no access to the filesystem, to internal refs, or to MCP tools.

## What an analysis does

1. `start` fetches the summary from a local path, a `file://` URI, an HTTP(S) URL, or an S3 locator,
   keeps an immutable copy, and writes the initial `analysis-context.json`.
2. Tests with execution status `FAILED`, `PARTIAL`, or `STOPPED` enter the queue in their original
   order. Every other status is ignored.
3. For each test, Core collects the Allure test run (`TEST_RUN`), the TestCase and its direct static
   imports (`TEST_CASE`), and the TestDescription (`DESCRIPTION`). Each step depends on the previous
   one, and a missing mandatory input stops the workflow in `WAITING_FOR_DATA`.
4. Three LLM stages run on the collected inputs: `VALIDATE_TEST_CASE` compares the TestCase with its
   description, `ANALYZE_EXECUTION` summarizes the failure, and `CLASSIFY_FAILURE` names its cause.
5. After the queue is processed, `PUBLISH` builds the full report once. Core validates it against
   [`docs/schemas/analysis-result.schema.json`](docs/schemas/analysis-result.schema.json) and saves
   it as `analysis_result.json`.
6. `REPORT` writes the human-readable `analysis_report.md`.

Every step is stored on disk and recorded in `analysis-context.json`, so an interrupted analysis
resumes from its first uncommitted step. The lifecycle status alone does not decide the resume point.

## Requirements

- Python 3.10 or newer, as declared by `requires-python` in `pyproject.toml`. The repository pins
  3.14 in `.python-version`.
- An OpenAI-compatible endpoint that implements the Responses API and strict structured outputs.
  TERA calls `responses.create` and validates each answer against
  [`docs/schemas/llm-stage-response.schema.json`](docs/schemas/llm-stage-response.schema.json).
- Access to the sources the summary refers to: a local directory, an HTTP(S) host, or S3, plus the
  GitLab repository for a shallow clone when the summary is remote.

## Installation

```bash
python -m venv .venv
source .venv/bin/activate     # Windows: .venv\Scripts\activate
mkdir -p build
pip install -e ".[dev]"
python scripts/write_tera_python_path.py
```

`setup.cfg` sets `egg_base = build`, so pip needs the `build` directory to exist before it can
install the project. Create it once after cloning. On Windows PowerShell, use
`New-Item -ItemType Directory build`.

The last command records the interpreter in `~/.config/opencode/tera-python.txt`, the file that
`opencode.json` reads to start the TERA MCP server (see
[Running the server](#running-the-server)). The script checks that the environment has TERA's
runtime dependencies and exits with an error when it does not. Re-run it after switching to a
different environment, or edit the file by hand.

## Configuration

`config/config.yaml` holds the runtime settings and already references the environment variables it
needs. A value written as `${NAME}` is replaced by the value of `NAME`, and a variable that is not
set resolves to an empty string.

| Variable | Used for |
| --- | --- |
| `LLM_API_KEY`, `LLM_HOST`, `LLM_MODEL` | Endpoint, API key, and model name. `TERA_LLM_API_KEY`, `TERA_LLM_HOST`, and `TERA_LLM_MODEL` override the file values. |
| `GITLAB_URL`, `GITLAB_TOKEN`, `GITLAB_PROJECT_PATH`, `GITLAB_BRANCH` | Доступ к репозиторию GitLab. Для удалённого summary создаётся shallow clone в каталоге анализа; токен не отправляется на хост Allure. |
| `S3_ENDPOINT_URL`, `S3_REGION`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET` | Reading the summary and the test run from S3. |
| `PROGRESS_STATE_PATH` | Progress state file. The default is `~/.opencode-progress-state.json`. |

The other settings in the file control file logging (`log.enable`, `log.level`, written to
`logs/tera.log`), the GitLab directories searched for a TestCase and a TestDescription
(`test_case_path`, `test_design_path`), and the HTTP timeout of the remote adapters
(`download.timeout_seconds`).

## Running the server

The server speaks MCP over stdio, so run it from the repository root:

```bash
python -m src.mcp_server
```

Core imports modules as `src.*` and locates `config/`, `docs/schemas/`, and `analysis/` relative to
the repository root, so the working directory matters.

`opencode.json` starts the server with the interpreter path read from the file
`~/.config/opencode/tera-python.txt`. The file must contain exactly the absolute path to the
interpreter, with no quotes and no trailing newline: the content becomes the first element of the
server command line. [Installation](#installation) writes it with
`scripts/write_tera_python_path.py`, which records the interpreter it runs under and refuses to
record one that lacks TERA's runtime dependencies. To write the file by hand, put the absolute
path of the installed environment's interpreter there: `.venv\Scripts\python.exe` on Windows,
`.venv/bin/python` on Unix. The file holds that one line and nothing else:

```text
C:\Users\alice\qubership-testing-platform-tera\.venv\Scripts\python.exe
```

```text
/home/alice/qubership-testing-platform-tera/.venv/bin/python
```

OpenCode reads the file when the server starts and on every reload, so switching the interpreter
means writing the new path into the file and running `/reload`. The server starts in the workspace
directory, so the configuration file holds no machine-specific paths. If the file is missing or
empty, the TERA server fails to start. The `plugins` entry points at `.opencode/plugins/tera-monitor`,
which is part of this repository.

## MCP operations

| Operation | Behavior |
| --- | --- |
| `start(summary_source)` | Creates an analysis from the given summary locator and returns `analysisId` and the current status after the initial context is written. The queue is processed in the background. |
| `resume(analysis_id)` | Continues from the checkpoint after validating the saved state. A workflow that is already `IN_PROGRESS` is not resumed twice. |
| `status(analysis_id)` | Returns the saved status, the tests that left `PENDING`, and whether a resume is allowed. |
| `cancel(analysis_id)` | Cancels an `IN_PROGRESS` workflow running in this process. Committed steps stay, and a resume continues from the first uncommitted step. |
| `provide_description`, `continue_with_fallback`, `resolve_task` | Declared, but return `CORE_NOT_IMPLEMENTED`. |

## Analysis artifacts

```text
analysis/{YYYY-MM-DD}/{analysisId}/
  analysis-context.json      # state and checkpoint, source of truth for resume
  analysis_result.json      # written after PUBLISH
  analysis_report.md        # written after REPORT
  clone/                    # shallow clone; удаляется после REPORT, если входные шаги завершены
  workflow-events.jsonl     # observability journal, not replayed on resume
  inputs/
    {summary file name}
    manifest.json           # external sources and saved snapshots with hashes
    tests/{test key}/
  steps/
    {step id}.json
```

The date directory is fixed in UTC when the analysis directory is created. `analysis/` is ignored by
Git.

## Documentation

| Document | Content |
| --- | --- |
| [`docs/workflow.md`](docs/workflow.md) | Stages, queue, resume, cancel, progress, and the boundary of input search |
| [`docs/design/workflow.md`](docs/design/workflow.md) | The same invariants as a Mermaid diagram |
| [`docs/schemas/README.md`](docs/schemas/README.md) | Which rule a JSON schema enforces and which one Core enforces |
| [`docs/source-adapters.md`](docs/source-adapters.md) | Routing between local, HTTP, S3, and GitLab sources |

The project documentation, requirements, and plans are maintained in Russian. The JSON schemas,
the prompts in `src/agents/prompts/`, and `docs/design/workflow.md` are in English.

## Development

```bash
pytest
```

`pyproject.toml` sets `testpaths = ["tests"]`. The suite covers the workflow, checkpoint and resume
behavior, the input resolver, the source adapters, the MCP server, the progress bridge, workflow
events, and logging.

## License

Licensed under the Apache License 2.0. See [`LICENSE`](LICENSE).
