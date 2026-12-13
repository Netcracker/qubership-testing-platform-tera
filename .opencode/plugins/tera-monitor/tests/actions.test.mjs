import assert from "node:assert/strict"
import test from "node:test"
import { buildCancelArguments, buildResumeArguments } from "../actions.ts"

test("builds full-analysis resume command arguments", () => {
  assert.equal(
    buildResumeArguments("12345678-1234-5678-1234-567812345678"),
    '--analysis "12345678-1234-5678-1234-567812345678"',
  )
})

test("builds addressed resume command arguments for a test case", () => {
  assert.equal(
    buildResumeArguments("analysis-id", "test case id"),
    '--analysis "analysis-id" --test_case_id "test case id"',
  )
})

test("builds addressed resume command arguments for the selected input phase", () => {
  const cases = [
    ["TEST_RUN", "--provide_test_run", "run.json"],
    ["TEST_CASE", "--provide_test_case", "case.ts"],
    ["TEST_DESCRIPTION", "--provide_test_description", 'C:\\test "description".md'],
  ]
  for (const [phase, flag, source] of cases) {
    assert.equal(
      buildResumeArguments("analysis-id", "test-id", { phase, source }),
      `--analysis "analysis-id" --test_case_id "test-id" ${flag} ${JSON.stringify(source)}`,
    )
  }
})

test("requires a test case when adding an input locator", () => {
  assert.throws(
    () => buildResumeArguments("analysis-id", undefined, { phase: "TEST_RUN", source: "run.json" }),
    /testCaseId is required/,
  )
})

test("builds cancellation command arguments", () => {
  assert.equal(buildCancelArguments("analysis-id"), '--analysis "analysis-id"')
})
