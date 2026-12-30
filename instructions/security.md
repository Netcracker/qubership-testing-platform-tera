# TERA Security Instructions

## Secrets and Credentials

- Secrets (`GITLAB_TOKEN`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `LLM_API_KEY`) enter only through the
  process environment. `config/config.yaml` holds `${VAR}` placeholders; never write real values
  into configuration files, code, prompts, documentation, or tests.
- An unset `${VAR}` currently resolves to an empty string in `src/config/config.py`. Do not treat
  an empty resolved value as a safe or valid default for a secret; flag it loudly in reviews.
- Never log secrets, tokens, or credential material. Log messages must not contain values of
  environment variables, request headers, or S3 credentials.
- `GITLAB_TOKEN` is sent only to the GitLab host. It is never sent to an Allure host or any other
  HTTP(S) endpoint.
- S3 credentials come from the environment or the standard AWS credentials chain, never from
  committed files.

## Transport Checks

- The HTTP(S) adapter rejects a request redirected from HTTPS to HTTP. Preserve this check.
- Do not disable or weaken TLS/SSL verification in new code. The existing `s3.verify_ssl: false`
  setting in `config/config.yaml` is a known decision; do not propagate it to other adapters.

## Untrusted Data

- LLM responses are untrusted data. Validate every response against the applicable schema in
  `docs/schemas/` before storing or publishing it; never pass a raw response through.
- Keep the `LocalAnalysisStore` path checks intact: absolute paths, `.`/`..` components, and
  symlink escapes are rejected. Do not bypass them when resolving internal refs.
- Input file contents and full LLM responses are not logged, echoed to the console, or written to
  stdout; `stdout` is reserved for the MCP stdio protocol.

## Repository Hygiene

- `analysis/` artifacts, `logs/`, and generated state are not committed to Git.
- Test data must not contain real credentials or sensitive information; use fixtures.
- Machine-specific paths outside the repository (for example
  `~/.config/opencode/tera-python.txt`) must not contain secrets.

## Reporting

Report security issues per [`SECURITY.md`](../SECURITY.md):
`opensourcegroup@netcracker.com`.
