export type InputPhase = "TEST_RUN" | "TEST_CASE" | "TEST_DESCRIPTION"

const INPUT_FLAGS: Record<InputPhase, string> = {
  TEST_RUN: "--provide_test_run",
  TEST_CASE: "--provide_test_case",
  TEST_DESCRIPTION: "--provide_test_description",
}

function quoteArgument(value: string): string {
  return JSON.stringify(value)
}

export function buildResumeArguments(
  analysisId: string,
  testCaseId?: string,
  providedInput?: { phase: InputPhase; source: string },
): string {
  const argumentsList = ["--analysis", quoteArgument(analysisId)]
  if (testCaseId !== undefined) {
    argumentsList.push("--test_case_id", quoteArgument(testCaseId))
  }
  if (providedInput !== undefined) {
    if (testCaseId === undefined) {
      throw new Error("testCaseId is required when providing a test input.")
    }
    argumentsList.push(INPUT_FLAGS[providedInput.phase], quoteArgument(providedInput.source))
  }
  return argumentsList.join(" ")
}

export function buildCancelArguments(analysisId: string): string {
  return `--analysis ${quoteArgument(analysisId)}`
}
