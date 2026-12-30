
# Testing Rules

## General

- Use pytest if it is the existing project testing framework.
- Follow existing test organization and naming conventions.
- Inspect existing tests before creating new ones.
- Do not introduce another testing framework without approval.

## Test Design

- Test one specific behavior per test where practical.
- Use descriptive test names.
- Keep tests independent.
- Avoid dependencies on test execution order.
- Avoid unnecessary mocks.
- Prefer testing observable behavior rather than internal implementation details.

## Test Coverage

When implementing functionality:

- Add tests for new behavior.
- Update tests affected by implementation changes.
- Cover normal execution scenarios.
- Cover expected error scenarios.
- Cover boundary conditions where relevant.

## TERA-Specific Testing

Pay particular attention to:

- Analysis workflow execution.
- Analysis state persistence.
- Checkpoint creation and restoration.
- Resuming interrupted analysis.
- Handling missing input artifacts.
- Handling invalid or unavailable test data.
- Processing multiple test executions in the correct order.
- Storage behavior in CLOUD_ENABLE=true and CLOUD_ENABLE=false modes.

Do not invent additional business scenarios or statuses.

## Test Data

- Use fixtures for reusable test data.
- Keep test data isolated from production artifacts.
- Do not use real credentials or sensitive information.
- Keep JSON test fixtures consistent with approved schemas.

## Test Execution

- Run relevant tests after implementation changes.
- Run the full test suite when changes affect shared components or architecture.
- Report tests that were executed.
- Report test failures honestly.
- Do not modify tests merely to hide implementation defects.

## Important

- Do not remove existing tests without explicit approval.
- Do not weaken assertions to make tests pass.
- Do not claim that tests passed if they were not executed.
