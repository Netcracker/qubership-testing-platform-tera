
# Python Development Rules

## Python Version

- Follow the Python version defined in `.python-version` and `pyproject.toml`.
- Do not use APIs incompatible with the configured Python version.
- Do not change the Python version without explicit approval.

## Code Style

- Follow PEP 8.
- Use descriptive names for variables, functions and classes.
- Prefer readable and explicit code.
- Avoid overly complex expressions.
- Keep functions small and focused.
- Avoid unnecessary abstractions.

## Type Hints

- Add type hints to function parameters and return values.
- Use appropriate types from the standard typing module when necessary.
- Avoid `Any` unless there is a valid reason.
- Do not use type hints that misrepresent actual runtime values.

## Functions and Classes

- Each function should have one clear responsibility.
- Use classes when they represent meaningful entities or responsibilities.
- Prefer composition over inheritance.
- Avoid unnecessary static methods and class hierarchies.
- Do not create classes containing only unrelated utility methods.

## Error Handling

- Handle expected exceptions explicitly.
- Do not silently ignore exceptions.
- Avoid broad exception handling without justification.
- Preserve the original exception context when re-raising exceptions.
- Return errors using existing project conventions.

## Logging

- Use the standard Python logging module.
- Do not use print() for application logging.
- Use appropriate log levels.
- Include useful context in log messages.
- Never log secrets or sensitive data.

## Filesystem

- Prefer pathlib over os.path.
- Use context managers when working with files.
- Handle missing files and filesystem errors explicitly.
- Do not assume that a file or directory exists.

## Dependencies

- Prefer existing dependencies and Python standard library.
- Do not add dependencies without a clear reason.
- Do not upgrade dependencies unless explicitly requested.
- Keep dependency definitions consistent with pyproject.toml and uv.lock.
