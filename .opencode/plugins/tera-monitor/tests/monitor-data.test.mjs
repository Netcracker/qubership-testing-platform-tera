import assert from "node:assert/strict"
import { mkdtemp, mkdir, rename, rm, writeFile } from "node:fs/promises"
import os from "node:os"
import path from "node:path"
import test from "node:test"
import {
  formatDuration,
  listAnalyses,
  phaseDurationMs,
  readAnalysisSnapshot,
  readBridgeRevision,
  readSnapshotRevision,
} from "../monitor-data.ts"

const DATED_ID = "12345678-1234-5678-1234-567812345678"
const LEGACY_ID = "22345678-1234-5678-1234-567812345678"
const OTHER_ID = "32345678-1234-5678-1234-567812345678"

function testState(testCaseId, analysisStatus, steps = [], executionOrder = 1) {
  const workflowSteps = steps.map((item) => ({
    ...item,
    stepCommitted: item.stepCommitted ?? ["COMPLETED", "SKIPPED"].includes(item.stepStatus),
    stepId: `step-${String(executionOrder).padStart(4, "0")}-${item.stepType.toLowerCase()}`,
  }))
  const currentStep = workflowSteps.find((item) =>
    ["IN_PROGRESS", "WAITING_FOR_DATA", "FAILED"].includes(item.stepStatus),
  ) ?? workflowSteps.at(-1)
  return {
    testCaseId,
    analysisStatus,
    executionOrder,
    workflow: { steps: workflowSteps },
    checkpoint: { resumeFromStepId: workflowSteps[1]?.stepId ?? null },
    progress: { currentStepId: currentStep?.stepId ?? null },
    inputs: {
      testRunReport: null,
      testCase: null,
      testDescription: null,
      testCaseDependencies: [],
    },
    error: analysisStatus === "FAILED" ? { code: "WORKFLOW_FAILED", message: "Step failed" } : null,
  }
}

function step(stepType, stepStatus, stepId = `step-${stepType.toLowerCase()}`) {
  return { stepId, stepType, stepStatus, missingInformation: [] }
}

function state(analysisId, tests, overrides = {}) {
  const activeTest = tests[1] ?? tests[0]
  const processStatus = overrides.status === "FAILED" ? "FAILED" : "IN_PROGRESS"
  return {
    schemaVersion: "1.0",
    identity: { analysisId, testRunExecutionId: `run-${analysisId}` },
    status: "IN_PROGRESS",
    createdAt: "2026-12-04T10:00:00Z",
    updatedAt: "2026-12-04T10:01:00Z",
    queue: { order: tests.map((item) => item.testCaseId), currentIndex: tests.length > 1 ? 1 : 0 },
    progress: {
      totalTests: tests.length,
      completedTests: tests.filter((item) => item.analysisStatus === "COMPLETED").length,
      currentTestId: activeTest?.testCaseId ?? null,
      currentStepId: activeTest?.progress.currentStepId ?? null,
      lastUpdatedAt: "2026-12-04T10:01:00Z",
    },
    checkpoint: {
      checkpointId: "checkpoint-1",
      activeTestCaseId: activeTest?.testCaseId ?? null,
      activeStepId: activeTest?.progress.currentStepId ?? null,
      lastCompletedStepId: null,
    },
    resume: {
      allowed: false,
      reason: null,
      resumeFromTestCaseId: null,
      resumeFromStepId: null,
      lastResumeAt: null,
      invalidatedSteps: [],
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", processStatus, "step-process-tests"),
        step("PUBLISH", "PENDING", "step-publish"),
        ...(overrides.orchestration?.steps?.slice(3) ?? []),
      ],
    },
    tests,
    error: null,
    ...overrides,
  }
}

test("calculates completed, active, and PREPARE phase durations", () => {
  const now = Date.parse("2026-12-13T10:03:00Z")
  const prepare = {
    phase: "PREPARE",
    status: "COMPLETED",
    substeps: [
      {
        phase: "TEST_RUN",
        status: "COMPLETED",
        startedAt: "2026-12-13T10:00:00Z",
        completedAt: "2026-12-13T10:00:30Z",
      },
      {
        phase: "TEST_CASE",
        status: "COMPLETED",
        startedAt: "2026-12-13T10:00:30Z",
        completedAt: "2026-12-13T10:01:00Z",
      },
      {
        phase: "TEST_DESCRIPTION",
        status: "COMPLETED",
        startedAt: "2026-12-13T10:01:00Z",
        completedAt: "2026-12-13T10:01:30Z",
      },
    ],
  }
  const active = {
    phase: "ANALYZE_EXECUTION",
    status: "IN_PROGRESS",
    startedAt: "2026-12-13T10:02:00Z",
  }

  assert.equal(phaseDurationMs(prepare, now), 90_000)
  assert.equal(phaseDurationMs(active, now), 60_000)
  assert.equal(phaseDurationMs(active, Date.parse("2026-12-13T10:02:15Z")), 15_000)
  assert.equal(
    phaseDurationMs({
      phase: "PUBLISH",
      status: "IN_PROGRESS",
      startedAt: "2026-12-13T10:00:00Z",
    }, now),
    180_000,
  )
  assert.equal(formatDuration(phaseDurationMs(prepare, now)), "1m 30s")
  assert.equal(formatDuration(61_000), "1m 01s")
  assert.equal(formatDuration(30_000), "30s")
  assert.equal(
    phaseDurationMs({
      phase: "TEST_CASE",
      status: "WAITING_FOR_DATA",
      startedAt: "2026-12-13T10:00:00Z",
    }, now),
    undefined,
  )
})

async function writeState(directory, value) {
  await mkdir(directory, { recursive: true })
  await writeFile(path.join(directory, "analysis-context.json"), JSON.stringify(value), "utf8")
}

test("lists dated and legacy analyses and ignores a mismatched state identity", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  await writeState(path.join(root, "2026-12-04", DATED_ID), state(DATED_ID, []))
  await writeState(path.join(root, LEGACY_ID), state(LEGACY_ID, []))
  await writeState(path.join(root, "2026-12-04", OTHER_ID), state(DATED_ID, []))

  const found = await listAnalyses(root)
  assert.deepEqual(found.map((item) => item.analysisId).sort(), [DATED_ID, LEGACY_ID].sort())
})

test("projects counts, current phase, waiting state, and only matching Bridge event metadata", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const directory = path.join(root, "2026-12-04", DATED_ID)
  const tests = [
    testState("finished-test", "COMPLETED", [step("TEST_RUN", "COMPLETED")], 1),
    testState("active-test", "IN_PROGRESS", [
      step("TEST_RUN", "COMPLETED"),
      step("TEST_CASE", "WAITING_FOR_DATA"),
      step("TEST_DESCRIPTION", "PENDING"),
      step("VALIDATE_TEST_CASE", "PENDING"),
      step("ANALYZE_EXECUTION", "PENDING"),
      step("CLASSIFY_FAILURE", "PENDING"),
    ], 2),
    testState("failed-test", "FAILED", [step("VALIDATE_TEST_CASE", "FAILED")], 3),
  ]
  const value = state(DATED_ID, tests, {
    status: "WAITING_FOR_DATA",
    progress: {
      totalTests: 3,
      completedTests: 1,
      currentTestId: "active-test",
      currentStepId: "step-0002-test_case",
    },
    checkpoint: { activeTestCaseId: "active-test", activeStepId: "step-0002-test_case" },
  })
  await writeState(directory, value)
  await writeFile(
    path.join(directory, "workflow-events.jsonl"),
    [
      JSON.stringify({ analysisId: OTHER_ID, eventType: "PHASE_STARTED", occurredAt: "2026-12-04T10:00:00Z" }),
      JSON.stringify({ analysisId: DATED_ID, eventType: "LLM_REQUEST_STARTED", occurredAt: "2026-12-04T10:01:00Z", message: "must not be rendered" }),
    ].join("\n"),
    "utf8",
  )

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.ok(view)
  assert.equal(view.analysisId, DATED_ID)
  assert.equal(view.completedTests, 1)
  assert.equal(view.currentTestId, "active-test")
  assert.equal(view.currentPhase, "PREPARE")
  assert.equal(view.currentPhaseStatus, "WAITING_FOR_DATA")
  assert.equal(view.bridgeRevision, "2026-12-04T10:01:00Z:LLM_REQUEST_STARTED")
  assert.equal(view.tests.find((item) => item.testCaseId === "active-test")?.detail, undefined)
  assert.equal(view.tests.find((item) => item.testCaseId === "active-test")?.status, "WAITING_FOR_DATA")
  assert.equal(view.tests.find((item) => item.testCaseId === "failed-test")?.status, "FAILED")
  assert.equal("message" in view, false)
})

test("exposes resume eligibility and only the first uncommitted input phase", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const waiting = testState("waiting-test", "IN_PROGRESS", [
    step("TEST_RUN", "COMPLETED"),
    step("TEST_CASE", "WAITING_FOR_DATA"),
    step("TEST_DESCRIPTION", "PENDING"),
  ])
  const failed = testState("failed-test", "FAILED", [
    step("TEST_RUN", "COMPLETED"),
    step("TEST_CASE", "COMPLETED"),
    step("TEST_DESCRIPTION", "COMPLETED"),
    step("VALIDATE_TEST_CASE", "FAILED"),
  ], 2)
  const value = state(DATED_ID, [waiting, failed], {
    status: "WAITING_FOR_DATA",
    resume: {
      allowed: true,
      reason: "Inputs are missing",
      resumeFromTestCaseId: "waiting-test",
      resumeFromStepId: "waiting-test-case",
      lastResumeAt: null,
      invalidatedSteps: [],
    },
  })
  await writeState(path.join(root, DATED_ID), value)

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.equal(view?.resumeAllowed, true)
  assert.equal(view?.tests[0].canResume, true)
  assert.equal(view?.tests[0].nextInputPhase, "TEST_CASE")
  assert.equal(view?.tests[1].canResume, true)
  assert.equal(view?.tests[1].nextInputPhase, undefined)
})

test("uses currentStepId instead of resume checkpoint and preserves insufficient-data status", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const analysisState = state(DATED_ID, [
    testState("active-test", "IN_PROGRESS", [
      step("TEST_RUN", "COMPLETED"),
      step("TEST_CASE", "COMPLETED"),
      step("TEST_DESCRIPTION", "COMPLETED"),
      step("VALIDATE_TEST_CASE", "COMPLETED", "step-0001-validate_test_case"),
      step("ANALYZE_EXECUTION", "PENDING", "step-0001-analyze_execution"),
      step("CLASSIFY_FAILURE", "IN_PROGRESS", "step-0001-classify_failure"),
    ]),
  ], {
    status: "IN_PROGRESS",
    queue: { order: ["active-test"], currentIndex: 0 },
    progress: {
      totalTests: 1,
      completedTests: 0,
      currentTestId: "active-test",
      currentStepId: "step-0001-classify_failure",
    },
    checkpoint: {
      checkpointId: "checkpoint-1",
      activeTestCaseId: "active-test",
      activeStepId: "step-0001-validate_test_case",
      lastCompletedStepId: "description-step",
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", "IN_PROGRESS", "step-process-tests"),
        step("PUBLISH", "PENDING", "step-publish"),
      ],
    },
  })
  analysisState.tests[0].executionOrder = 1
  analysisState.tests[0].checkpoint.resumeFromStepId = "step-0001-validate_test_case"
  analysisState.tests.push(testState("insufficient-test", "INSUFFICIENT_DATA", [
    step("TEST_RUN", "COMPLETED", "step-0002-test_run"),
  ]))
  analysisState.tests[1].executionOrder = 2
  analysisState.queue.order.push("insufficient-test")
  analysisState.progress.totalTests = 2
  await writeState(path.join(root, LEGACY_ID), {
    ...analysisState,
    identity: { ...analysisState.identity, analysisId: LEGACY_ID },
  })

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.ok(view)
  assert.equal(view.currentPhase, "CLASSIFY_FAILURE")
  assert.equal(view.currentTestPosition, 1)
  assert.equal(view.currentTestStatus, "IN_PROGRESS")
  assert.equal(view.tests[0].status, "IN_PROGRESS")
  assert.equal(view.tests[1].status, "INSUFFICIENT_DATA")
  assert.equal(view.completedTests, 0)
  assert.equal(view.phases.at(-1)?.status, "PENDING")
})

test("projects every concurrently active test with its own phase", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const tests = [
    testState("active-a", "IN_PROGRESS", [
      step("TEST_RUN", "COMPLETED"),
      step("TEST_CASE", "COMPLETED"),
      step("TEST_DESCRIPTION", "COMPLETED"),
      step("VALIDATE_TEST_CASE", "IN_PROGRESS", "step-a-validate"),
    ], 1),
    testState("active-b", "IN_PROGRESS", [
      step("TEST_RUN", "COMPLETED"),
      step("TEST_CASE", "COMPLETED"),
      step("TEST_DESCRIPTION", "COMPLETED"),
      step("VALIDATE_TEST_CASE", "COMPLETED"),
      step("ANALYZE_EXECUTION", "IN_PROGRESS", "step-b-analyze"),
    ], 2),
  ]
  await writeState(path.join(root, DATED_ID), state(DATED_ID, tests, {
    progress: {
      totalTests: 2,
      completedTests: 0,
      currentTestId: null,
      currentStepId: null,
    },
    checkpoint: { activeTestCaseId: null, activeStepId: null },
  }))

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)

  assert.deepEqual(
    view?.activeTests.map(({ testCaseId, currentPhase }) => [testCaseId, currentPhase]),
    [["active-a", "VALIDATE_TEST_CASE"], ["active-b", "ANALYZE_EXECUTION"]],
  )
})

test("renders completed test phases while PUBLISH is active", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const tests = [testState("completed-test", "COMPLETED", [
    step("TEST_RUN", "COMPLETED", "step-0001-test_run"),
    step("TEST_CASE", "COMPLETED", "step-0001-test_case"),
    step("TEST_DESCRIPTION", "COMPLETED", "step-0001-description"),
    step("VALIDATE_TEST_CASE", "COMPLETED", "step-0001-validate_test_case"),
    step("ANALYZE_EXECUTION", "COMPLETED", "step-0001-analyze_execution"),
    step("CLASSIFY_FAILURE", "COMPLETED", "step-0001-classify_failure"),
  ])]
  for (const [index, testStep] of tests[0].workflow.steps.entries()) {
    testStep.startedAt = `2026-12-04T10:00:0${index}Z`
    testStep.completedAt = `2026-12-04T10:00:0${index + 1}Z`
  }
  tests[0].progress.currentStepId = null
  tests[0].checkpoint.resumeFromStepId = null
  const value = state(LEGACY_ID, tests, {
    status: "IN_PROGRESS",
    queue: { order: ["completed-test"], currentIndex: 1 },
    progress: {
      totalTests: 1,
      completedTests: 1,
      currentTestId: null,
      currentStepId: "step-publish",
    },
    checkpoint: {
      checkpointId: "checkpoint-publish",
      activeTestCaseId: null,
      activeStepId: "step-publish",
      lastCompletedStepId: "step-0001-classify_failure",
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", "COMPLETED", "step-process-tests"),
        step("PUBLISH", "IN_PROGRESS", "step-publish"),
      ],
    },
  })
  await writeState(path.join(root, LEGACY_ID), value)

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.equal(view?.currentPhase, "PUBLISH")
  assert.equal(view?.currentPhaseStatus, "IN_PROGRESS")
  assert.deepEqual(
    view?.phases.map(({ phase, status }) => [phase, status]),
    [
      ["PREPARE", "COMPLETED"],
      ["VALIDATE_TEST_CASE", "COMPLETED"],
      ["ANALYZE_EXECUTION", "COMPLETED"],
      ["CLASSIFY_FAILURE", "COMPLETED"],
      ["PUBLISH", "IN_PROGRESS"],
    ],
  )
  assert.deepEqual(view?.phases[0].substeps?.map(({ status }) => status), [
    "COMPLETED",
    "COMPLETED",
    "COMPLETED",
  ])
  assert.equal(view?.phases[0].substeps?.[0].startedAt, "2026-12-04T10:00:00Z")
  assert.equal(view?.phases.find(({ phase }) => phase === "VALIDATE_TEST_CASE")?.completedAt, "2026-12-04T10:00:04Z")
  assert.equal(phaseDurationMs(view.phases[0]), 3_000)
  assert.equal(
    phaseDurationMs(view.phases.find(({ phase }) => phase === "VALIDATE_TEST_CASE")),
    1_000,
  )
})

test("keeps the last processed test phases visible while a later test waits for TestDescription", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const waiting = testState("waiting-test", "IN_PROGRESS", [
    step("TEST_RUN", "COMPLETED"),
    step("TEST_CASE", "COMPLETED"),
    {
      ...step("DESCRIPTION", "WAITING_FOR_DATA"),
      startedAt: "2026-12-16T11:36:36.567612Z",
      missingInformation: [{ item: "testDescription", reason: "No description was found." }],
    },
    step("VALIDATE_TEST_CASE", "PENDING"),
    step("ANALYZE_EXECUTION", "PENDING"),
    step("CLASSIFY_FAILURE", "PENDING"),
  ], 1)
  waiting.workflow.updatedAt = "2026-12-16T11:45:00.000000Z"
  const completed = testState("completed-test", "COMPLETED", [
    step("TEST_RUN", "COMPLETED"),
    step("TEST_CASE", "COMPLETED"),
    step("DESCRIPTION", "COMPLETED"),
    step("VALIDATE_TEST_CASE", "COMPLETED"),
    step("ANALYZE_EXECUTION", "COMPLETED"),
    step("CLASSIFY_FAILURE", "COMPLETED"),
  ], 2)
  for (const [index, testStep] of completed.workflow.steps.entries()) {
    testStep.startedAt = `2026-12-16T11:40:0${index}Z`
    testStep.completedAt = `2026-12-16T11:40:0${index + 1}Z`
  }
  completed.workflow.updatedAt = "2026-12-16T11:40:07.000000Z"
  const value = state(DATED_ID, [waiting, completed], {
    status: "WAITING_FOR_DATA",
    queue: { order: ["waiting-test", "completed-test"], currentIndex: 0 },
    progress: {
      totalTests: 2,
      completedTests: 1,
      currentTestId: null,
      currentStepId: "step-publish",
    },
    checkpoint: {
      checkpointId: "checkpoint-publish",
      activeTestCaseId: null,
      activeStepId: "step-publish",
      lastCompletedStepId: "step-0002-classify_failure",
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", "COMPLETED", "step-process-tests"),
        step("PUBLISH", "IN_PROGRESS", "step-publish"),
      ],
    },
  })
  await writeState(path.join(root, DATED_ID), value)

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)

  assert.ok(view)
  assert.equal(view.currentPhase, "PUBLISH")
  assert.equal(view.phases[0].substeps?.[2].status, "COMPLETED")
  assert.equal(view.tests.find(({ testCaseId }) => testCaseId === "waiting-test")?.status, "WAITING_FOR_DATA")
  assert.equal(view.tests.find(({ testCaseId }) => testCaseId === "waiting-test")?.detail, "Missing: TestDescription")
  assert.deepEqual(
    view.phases.slice(1, 4).map(({ phase, status, startedAt, completedAt }) => [
      phase,
      status,
      startedAt,
      completedAt,
    ]),
    [
      ["VALIDATE_TEST_CASE", "COMPLETED", "2026-12-16T11:40:03Z", "2026-12-16T11:40:04Z"],
      ["ANALYZE_EXECUTION", "COMPLETED", "2026-12-16T11:40:04Z", "2026-12-16T11:40:05Z"],
      ["CLASSIFY_FAILURE", "COMPLETED", "2026-12-16T11:40:05Z", "2026-12-16T11:40:06Z"],
    ],
  )
  assert.equal(phaseDurationMs(view.phases[1]), 1_000)
  assert.equal(phaseDurationMs(view.phases[2]), 1_000)
  assert.equal(phaseDurationMs(view.phases[3]), 1_000)
})

test("renders completed test phases and PUBLISH while REPORT is active", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const value = state(LEGACY_ID, [], {
    reportStep: step("REPORT", "IN_PROGRESS", "step-report"),
    progress: {
      totalTests: 0,
      completedTests: 0,
      currentTestId: null,
      currentStepId: "step-report",
    },
    checkpoint: {
      checkpointId: "checkpoint-report",
      activeTestCaseId: null,
      activeStepId: "step-report",
      lastCompletedStepId: "step-publish",
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", "COMPLETED", "step-process-tests"),
        step("PUBLISH", "COMPLETED", "step-publish"),
        step("REPORT", "IN_PROGRESS", "step-report"),
      ],
    },
  })
  await writeState(path.join(root, LEGACY_ID), value)

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.equal(view?.currentPhase, "REPORT")
  assert.equal(view?.currentPhaseStatus, "IN_PROGRESS")
  assert.equal(view?.phases.at(-1)?.phase, "REPORT")
  assert.deepEqual(
    view?.phases.map(({ phase, status }) => [phase, status]),
    [
      ["PREPARE", "COMPLETED"],
      ["VALIDATE_TEST_CASE", "COMPLETED"],
      ["ANALYZE_EXECUTION", "COMPLETED"],
      ["CLASSIFY_FAILURE", "COMPLETED"],
      ["PUBLISH", "COMPLETED"],
      ["REPORT", "IN_PROGRESS"],
    ],
  )
  assert.deepEqual(view?.phases[0].substeps?.map(({ status }) => status), [
    "COMPLETED",
    "COMPLETED",
    "COMPLETED",
  ])
})

test("keeps test phases completed after REPORT finishes", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const value = state(LEGACY_ID, [], {
    status: "COMPLETED",
    reportStep: step("REPORT", "COMPLETED", "step-report"),
    progress: {
      totalTests: 0,
      completedTests: 0,
      currentTestId: null,
      currentStepId: null,
    },
    checkpoint: {
      checkpointId: "checkpoint-report",
      activeTestCaseId: null,
      activeStepId: null,
      lastCompletedStepId: "step-report",
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", "COMPLETED", "step-process-tests"),
        step("PUBLISH", "COMPLETED", "step-publish"),
        step("REPORT", "COMPLETED", "step-report"),
      ],
    },
  })
  await writeState(path.join(root, LEGACY_ID), value)

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.ok(view)
  assert.equal(view.analysisStatus, "COMPLETED")
  assert.equal(view.currentPhase, undefined)
  assert.deepEqual(
    view.phases.map(({ phase, status }) => [phase, status]),
    [
      ["PREPARE", "COMPLETED"],
      ["VALIDATE_TEST_CASE", "COMPLETED"],
      ["ANALYZE_EXECUTION", "COMPLETED"],
      ["CLASSIFY_FAILURE", "COMPLETED"],
      ["PUBLISH", "COMPLETED"],
      ["REPORT", "COMPLETED"],
    ],
  )
  assert.deepEqual(view.phases[0].substeps?.map(({ status }) => status), [
    "COMPLETED",
    "COMPLETED",
    "COMPLETED",
  ])
})

test("projects Core DESCRIPTION as a skipped TEST_DESCRIPTION substep", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const skipped = testState("skipped-description-test", "COMPLETED", [
    step("TEST_RUN", "COMPLETED", "step-0001-test_run"),
    step("TEST_CASE", "COMPLETED", "step-0001-test_case"),
    step("DESCRIPTION", "SKIPPED", "step-0001-description"),
    step("VALIDATE_TEST_CASE", "SKIPPED", "step-0001-validate_test_case"),
    step("ANALYZE_EXECUTION", "COMPLETED", "step-0001-analyze_execution"),
    step("CLASSIFY_FAILURE", "COMPLETED", "step-0001-classify_failure"),
  ])
  const value = state(LEGACY_ID, [skipped], {
    status: "COMPLETED",
    queue: { order: ["skipped-description-test"], currentIndex: 1 },
    progress: {
      totalTests: 1,
      completedTests: 1,
      currentTestId: "skipped-description-test",
      currentStepId: null,
    },
    checkpoint: {
      checkpointId: "checkpoint-skipped",
      activeTestCaseId: "skipped-description-test",
      activeStepId: null,
      lastCompletedStepId: "step-publish",
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", "COMPLETED", "step-process-tests"),
        step("PUBLISH", "COMPLETED", "step-publish"),
      ],
    },
  })
  await writeState(path.join(root, LEGACY_ID), value)

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.ok(view)
  assert.equal(view.phases[0].status, "COMPLETED")
  assert.deepEqual(view.phases[0].substeps?.map(({ status }) => status), [
    "COMPLETED",
    "COMPLETED",
    "SKIPPED",
  ])
  assert.equal(view.phases[0].substeps?.[2].phase, "TEST_DESCRIPTION")
  assert.equal(view.phases.find(({ phase }) => phase === "VALIDATE_TEST_CASE")?.status, "SKIPPED")
})

test("uses the checkpoint phase when currentStepId is absent after a failed step", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const failed = testState("failed-test", "FAILED", [
    step("TEST_RUN", "COMPLETED", "step-0001-test_run"),
    step("TEST_CASE", "COMPLETED", "step-0001-test_case"),
    step("TEST_DESCRIPTION", "COMPLETED", "step-0001-description"),
    step("VALIDATE_TEST_CASE", "FAILED", "step-0001-validate_test_case"),
  ])
  failed.progress.currentStepId = null
  failed.error = { code: "WORKFLOW_FAILED", message: "Sensitive error text must not show" }
  const value = state(LEGACY_ID, [failed], {
    status: "FAILED",
    queue: { order: ["failed-test"], currentIndex: 0 },
    progress: {
      totalTests: 1,
      completedTests: 0,
      currentTestId: "failed-test",
      currentStepId: null,
    },
    checkpoint: {
      checkpointId: "checkpoint-1",
      activeTestCaseId: "failed-test",
      activeStepId: "step-0001-validate_test_case",
      lastCompletedStepId: "step-0001-description",
    },
    orchestration: {
      steps: [
        step("PREPARE_SUMMARY", "COMPLETED", "step-prepare-summary"),
        step("PROCESS_TESTS", "FAILED", "step-process-tests"),
        step("PUBLISH", "PENDING", "step-publish"),
      ],
    },
  })
  await writeState(path.join(root, LEGACY_ID), value)

  const [reference] = await listAnalyses(root)
  const view = await readAnalysisSnapshot(root, reference)
  assert.ok(view)
  assert.equal(view.currentPhase, "VALIDATE_TEST_CASE")
  assert.equal(view.currentPhaseStatus, "FAILED")
  assert.equal(view.tests[0].detail, "WORKFLOW_FAILED")
})

test("refuses a reference whose analysisId does not match its directory", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const directory = path.join(root, "2026-12-04", DATED_ID)
  await writeState(directory, state(DATED_ID, []))
  const result = await readAnalysisSnapshot(root, {
    analysisId: OTHER_ID,
    directory,
    status: "IN_PROGRESS",
    createdAt: "",
    updatedAt: "",
  })
  assert.equal(result, undefined)
})

test("refreshes snapshot revision when the authoritative state changes without a Bridge event", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const directory = path.join(root, LEGACY_ID)
  await writeState(directory, state(LEGACY_ID, []))
  const [reference] = await listAnalyses(root)
  const firstRevision = await readSnapshotRevision(root, reference)
  const updatedState = state(LEGACY_ID, [])
  updatedState.status = "COMPLETED"
  for (const orchestrationStep of updatedState.orchestration.steps) {
    orchestrationStep.stepStatus = "COMPLETED"
  }
  updatedState.progress.completedTests = 0
  updatedState.updatedAt = "2026-12-04T10:02:00Z"
  await writeState(directory, updatedState)

  assert.notEqual(await readSnapshotRevision(root, reference), firstRevision)
  assert.equal((await readAnalysisSnapshot(root, reference))?.analysisStatus, "COMPLETED")
})

test("reads only the last matching Bridge metadata from a large journal", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const directory = path.join(root, "2026-12-04", DATED_ID)
  await writeState(directory, state(DATED_ID, []))
  const unrelatedLines = Array.from({ length: 4000 }, (_, index) =>
    JSON.stringify({ analysisId: OTHER_ID, eventType: "PHASE_STARTED", occurredAt: `2026-12-04T10:${String(index % 60).padStart(2, "0")}:00Z` }),
  )
  await writeFile(
    path.join(directory, "workflow-events.jsonl"),
    [
      JSON.stringify({ analysisId: DATED_ID, eventType: "TEST_STARTED", occurredAt: "2026-12-04T10:00:00Z" }),
      ...unrelatedLines,
      JSON.stringify({ analysisId: DATED_ID, eventType: "ANALYSIS_COMPLETED", occurredAt: "2026-12-04T11:00:00Z" }),
    ].join("\n"),
    "utf8",
  )
  const [reference] = await listAnalyses(root)

  assert.equal(await readBridgeRevision(root, reference), "2026-12-04T11:00:00Z:ANALYSIS_COMPLETED")
})

test("snapshot revisions detect same-size atomic replacements", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const directory = path.join(root, LEGACY_ID)
  await writeState(directory, state(LEGACY_ID, []))
  const [reference] = await listAnalyses(root)
  const firstRevision = await readSnapshotRevision(root, reference)
  const replacement = path.join(directory, "replacement.json")
  await writeFile(replacement, JSON.stringify(state(LEGACY_ID, [])), "utf8")
  await rename(replacement, path.join(directory, "analysis-context.json"))

  assert.notEqual(await readSnapshotRevision(root, reference), firstRevision)
})

test("rejects snapshots with invalid queue ordering and test counts", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "tera-monitor-"))
  t.after(() => rm(root, { recursive: true, force: true }))
  const value = state(LEGACY_ID, [
    testState("test-a", "PENDING"),
    testState("test-b", "PENDING", [], 2),
  ])
  value.queue.order.reverse()
  await writeState(path.join(root, LEGACY_ID), value)

  assert.deepEqual(await listAnalyses(root), [])
})
