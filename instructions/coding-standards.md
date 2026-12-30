
# Coding Standards

## General

- Make minimal and focused changes.
- Follow existing coding conventions.
- Avoid code duplication.
- Avoid unnecessary refactoring.
- Do not introduce dead code.
- Do not implement functionality that was not requested.

## SOLID Principles

- Apply SOLID principles where they improve maintainability.
- Keep classes and modules focused on their responsibilities.
- Avoid unnecessary interfaces and abstractions.
- Do not overengineer simple functionality.

## Existing Code

- Inspect existing implementation before creating new functionality.
- Reuse existing functions, classes and utilities when appropriate.
- Do not create alternative implementations of existing functionality.
- Do not change public interfaces without a clear requirement.
- Preserve existing behavior unless explicitly requested otherwise.

## Data Contracts

- Preserve existing JSON structures and formats.
- Do not add, remove or rename fields without explicit approval.
- Do not change existing status values or their meanings.
- Preserve compatibility with existing artifacts.
- Do not change serialization behavior without approval.

## Configuration

- Do not hardcode environment-specific values.
- Use existing configuration mechanisms.
- Do not introduce duplicate configuration parameters.
- Keep configuration behavior consistent across storage modes.

## Code Changes

- Remove unused imports introduced by changes.
- Update affected code when changing an interface.
- Do not leave incomplete implementations.
- Do not use placeholder implementations as finished functionality.

## Comments and Documentation

- Write comments explaining non-obvious decisions.
- Avoid comments that simply repeat the code.
- Update relevant documentation when implementation changes affect documented behavior.
