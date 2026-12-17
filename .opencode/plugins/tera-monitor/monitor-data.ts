import { lstat, open, readFile, readdir, realpath } from "node:fs/promises"
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path"

const ANALYSIS_ID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const DATE_DIRECTORY_PATTERN = /^\d{4}-\d{2}-\d{2}$/
const PREPARE_STEP_TYPES = ["TEST_RUN", "TEST_CASE", "TEST_DESCRIPTION"] as const
const DISPLAYED_PHASES = [
  "VALIDATE_TEST_CASE",
  "ANALYZE_EXECUTION",
  "CLASSIFY_FAILURE",
] as const

type JsonObject = Record<string, unknown>

export interface AnalysisReference {
  analysisId: string
  directory: string
  status: string
  createdAt: string
  updatedAt: string
}

export interface PhaseView {
  phase: string
  status: string
  detail?: string
  startedAt?: string
  completedAt?: string
  substeps?: PhaseView[]
}

export interface TestView {
  testCaseId: string
  status: "COMPLETED" | "FAILED" | "WAITING_FOR_DATA" | "PENDING" | "IN_PROGRESS" | "INSUFFICIENT_DATA"
  detail?: string
  canResume: boolean
  nextInputPhase?: "TEST_RUN" | "TEST_CASE" | "TEST_DESCRIPTION"
  currentPhase?: string
  currentPhaseStatus?: string
  currentPhaseStartedAt?: string
}

export interface MonitorView {
  analysisId: string
  analysisStatus: string
  resumeAllowed: boolean
  testRunExecutionId: string
  createdAt: string
  updatedAt: string
  totalTests: number
  completedTests: number
  currentTestId?: string
  currentTestPosition?: number
  currentTestStatus?: TestView["status"]
  currentPhase?: string
  currentPhaseStatus?: string
  activeTests: TestView[]
  phases: PhaseView[]
  tests: TestView[]
  analysisError?: string
  bridgeRevision?: string
}

export interface AnalysisRevisions {
  bridge: string | undefined
  snapshot: string | undefined
}

function asObject(value: unknown): JsonObject | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as JsonObject)
    : undefined
}

function asString(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined
}

function stringField(value: JsonObject, name: string): string {
  return asString(value[name]) ?? ""
}

function hasValidMonitorShape(state: JsonObject): boolean {
  const identity = asObject(state.identity)
  const progress = asObject(state.progress)
  const queue = asObject(state.queue)
  const checkpoint = asObject(state.checkpoint)
  const resume = asObject(state.resume)
  const orchestration = asObject(state.orchestration)
  const tests = Array.isArray(state.tests) ? state.tests.map(asObject) : []
  const orchestrationSteps = Array.isArray(orchestration?.steps)
    ? orchestration.steps.map(asObject)
    : []

  return Boolean(
    state.schemaVersion === "1.0" &&
    identity &&
    asString(identity.testRunExecutionId) &&
    asString(state.createdAt) &&
    asString(state.updatedAt) &&
    [
      "PENDING",
      "IN_PROGRESS",
      "PARTIAL",
      "WAITING_FOR_DATA",
      "INSUFFICIENT_DATA",
      "PAUSED",
      "COMPLETED",
      "FAILED",
      "CANCELLED",
    ].includes(stringField(state, "status")) &&
    progress &&
    typeof progress.totalTests === "number" &&
    Number.isInteger(progress.totalTests) &&
    progress.totalTests >= 0 &&
    typeof progress.completedTests === "number" &&
    Number.isInteger(progress.completedTests) &&
    progress.completedTests >= 0 &&
    progress.completedTests <= progress.totalTests &&
    queue &&
    Array.isArray(queue.order) &&
    queue.order.every((item) => typeof item === "string" && item.length > 0) &&
    typeof queue.currentIndex === "number" &&
    Number.isInteger(queue.currentIndex) &&
    queue.currentIndex >= 0 &&
    queue.currentIndex <= queue.order.length &&
    queue.order.length === progress.totalTests &&
    tests.length === queue.order.length &&
    tests.every((test, index) =>
      Boolean(
        test &&
        test.testCaseId === queue.order[index] &&
        asString(test.testCaseId) &&
        ["PENDING", "IN_PROGRESS", "COMPLETED", "INSUFFICIENT_DATA", "FAILED"].includes(
          asString(test.analysisStatus) ?? "",
        ) &&
        asObject(test.workflow) &&
        Array.isArray(asObject(test.workflow)?.steps) &&
        asObject(test.checkpoint) &&
        asObject(test.progress),
      ),
    ) &&
    checkpoint &&
    resume &&
    typeof resume.allowed === "boolean" &&
    orchestration &&
    Array.isArray(orchestration.steps) &&
    (orchestrationSteps.length === 3 || orchestrationSteps.length === 4) &&
    orchestrationSteps.every((step) => step !== undefined) &&
    orchestrationSteps[0]?.stepType === "PREPARE_SUMMARY" &&
    orchestrationSteps[1]?.stepType === "PROCESS_TESTS" &&
    orchestrationSteps[2]?.stepType === "PUBLISH" &&
    (orchestrationSteps.length === 3 || orchestrationSteps[3]?.stepType === "REPORT"),
  )
}

function isAnalysisId(value: string): boolean {
  return ANALYSIS_ID_PATTERN.test(value)
}

function isDateDirectory(value: string): boolean {
  if (!DATE_DIRECTORY_PATTERN.test(value)) return false
  const parsed = new Date(`${value}T00:00:00.000Z`)
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === value
}

function isWithin(parent: string, child: string): boolean {
  const path = relative(parent, child)
  return path === "" || (!isAbsolute(path) && path !== ".." && !path.startsWith(`..${sep}`))
}

async function isPlainDirectory(path: string): Promise<boolean> {
  try {
    const info = await lstat(path)
    return info.isDirectory() && !info.isSymbolicLink()
  } catch {
    return false
  }
}

async function readState(directory: string, expectedAnalysisId: string): Promise<JsonObject | undefined> {
  const statePath = join(directory, "analysis-context.json")
  try {
    const info = await lstat(statePath)
    if (!info.isFile() || info.isSymbolicLink()) return undefined
    const parsed: unknown = JSON.parse(await readFile(statePath, "utf8"))
    const state = asObject(parsed)
    const identity = asObject(state?.identity)
    if (
      !state ||
      identity?.analysisId !== expectedAnalysisId ||
      !hasValidMonitorShape(state)
    ) {
      return undefined
    }
    return state
  } catch {
    return undefined
  }
}

async function analysisReference(
  analysisRoot: string,
  directory: string,
  analysisId: string,
): Promise<AnalysisReference | undefined> {
  if (!isAnalysisId(analysisId) || !(await isPlainDirectory(directory))) return undefined

  try {
    const realDirectory = await realpath(directory)
    if (!isWithin(analysisRoot, realDirectory)) return undefined
    const relativeDirectory = relative(analysisRoot, realDirectory).split(sep)
    const validLayout =
      (relativeDirectory.length === 1 && relativeDirectory[0] === analysisId) ||
      (relativeDirectory.length === 2 &&
        isDateDirectory(relativeDirectory[0]) &&
        relativeDirectory[1] === analysisId)
    if (!validLayout || basename(realDirectory) !== analysisId) return undefined

    const state = await readState(realDirectory, analysisId)
    if (!state) return undefined
    const identity = asObject(state.identity)
    if (!identity) return undefined
    return {
      analysisId,
      directory: realDirectory,
      status: stringField(state, "status"),
      createdAt: stringField(state, "createdAt"),
      updatedAt: stringField(state, "updatedAt"),
    }
  } catch {
    return undefined
  }
}

async function latestBridgeRevision(directory: string, analysisId: string): Promise<string | undefined> {
  const journalPath = join(directory, "workflow-events.jsonl")
  try {
    const info = await lstat(journalPath)
    if (!info.isFile() || info.isSymbolicLink()) return undefined
    const handle = await open(journalPath, "r")
    let contents: string
    try {
      const bytesToRead = Math.floor(Math.min(info.size, 64 * 1024))
      const buffer = new Uint8Array(bytesToRead)
      const { bytesRead } = await handle.read(buffer, 0, bytesToRead, Math.max(0, info.size - bytesToRead))
      const tail = buffer.subarray(0, bytesRead)
      contents = new TextDecoder().decode(tail)
    } finally {
      await handle.close()
    }
    const lines = contents.split(/\r?\n/)
    const firstCompleteLine = info.size > 64 * 1024 ? 1 : 0
    for (let index = lines.length - 1; index >= firstCompleteLine; index -= 1) {
      if (!lines[index]) continue
      try {
        const event = asObject(JSON.parse(lines[index]))
        if (event?.analysisId !== analysisId) continue
        const eventType = asString(event.eventType)
        const occurredAt = asString(event.occurredAt)
        if (eventType && occurredAt) return `${occurredAt}:${eventType}`
      } catch {
        // Ignore an incomplete or malformed journal line; state remains authoritative.
      }
    }
  } catch {
    // The journal may not exist until the first Progress Bridge event.
  }
  return undefined
}

export async function readBridgeRevision(
  analysisRoot: string,
  reference: AnalysisReference,
): Promise<string | undefined> {
  if (!isAnalysisId(reference.analysisId) || !(await isPlainDirectory(reference.directory))) return undefined

  try {
    const root = await realpath(resolve(analysisRoot))
    if (!(await isPlainDirectory(root))) return undefined
    const directory = await realpath(resolve(reference.directory))
    if (!isWithin(root, directory) || !(await isPlainDirectory(directory))) return undefined
    const relativeDirectory = relative(root, directory).split(sep)
    const validLayout =
      (relativeDirectory.length === 1 && relativeDirectory[0] === reference.analysisId) ||
      (relativeDirectory.length === 2 &&
        isDateDirectory(relativeDirectory[0]) &&
        relativeDirectory[1] === reference.analysisId)
    if (!validLayout || basename(directory) !== reference.analysisId) return undefined
    return latestBridgeRevision(directory, reference.analysisId)
  } catch {
    return undefined
  }
}

export async function readSnapshotRevision(
  analysisRoot: string,
  reference: AnalysisReference,
): Promise<string | undefined> {
  if (!isAnalysisId(reference.analysisId) || !(await isPlainDirectory(reference.directory))) return undefined

  try {
    const root = await realpath(resolve(analysisRoot))
    if (!(await isPlainDirectory(root))) return undefined
    const directory = await realpath(resolve(reference.directory))
    if (!isWithin(root, directory) || !(await isPlainDirectory(directory))) return undefined
    const relativeDirectory = relative(root, directory).split(sep)
    const validLayout =
      (relativeDirectory.length === 1 && relativeDirectory[0] === reference.analysisId) ||
      (relativeDirectory.length === 2 &&
        isDateDirectory(relativeDirectory[0]) &&
        relativeDirectory[1] === reference.analysisId)
    if (!validLayout || basename(directory) !== reference.analysisId) return undefined

    return readStateRevision(directory)
  } catch {
    return undefined
  }
}

export async function readAnalysisRevisions(
  analysisRoot: string,
  reference: AnalysisReference,
): Promise<AnalysisRevisions> {
  try {
    const root = await realpath(resolve(analysisRoot))
    if (!(await isPlainDirectory(root))) return { bridge: undefined, snapshot: undefined }
    const directory = await realpath(resolve(reference.directory))
    if (!isWithin(root, directory) || !(await isPlainDirectory(directory))) {
      return { bridge: undefined, snapshot: undefined }
    }
    const relativeDirectory = relative(root, directory).split(sep)
    const validLayout =
      (relativeDirectory.length === 1 && relativeDirectory[0] === reference.analysisId) ||
      (relativeDirectory.length === 2 &&
        isDateDirectory(relativeDirectory[0]) &&
        relativeDirectory[1] === reference.analysisId)
    if (!validLayout || basename(directory) !== reference.analysisId) {
      return { bridge: undefined, snapshot: undefined }
    }
    const [bridge, snapshot] = await Promise.all([
      latestBridgeRevision(directory, reference.analysisId),
      readStateRevision(directory),
    ])
    return { bridge, snapshot }
  } catch {
    return { bridge: undefined, snapshot: undefined }
  }
}

async function readStateRevision(directory: string): Promise<string | undefined> {
  const statePath = join(directory, "analysis-context.json")
  try {
    const info = await lstat(statePath)
    if (!info.isFile() || info.isSymbolicLink()) return undefined
    return `${info.mtimeMs}:${info.ctimeMs}:${info.size}:${info.ino}:${info.birthtimeMs}`
  } catch {
    return undefined
  }
}

function stepsFor(test: JsonObject | undefined): JsonObject[] {
  const workflow = asObject(test?.workflow)
  return Array.isArray(workflow?.steps)
    ? workflow.steps.map(asObject).filter((step): step is JsonObject => step !== undefined)
    : []
}

function stepStatus(step: JsonObject | undefined): string {
  return asString(step?.stepStatus) ?? "PENDING"
}

export function phaseDurationMs(phase: PhaseView, now = Date.now()): number | undefined {
  if (phase.substeps) {
    const durations = phase.substeps
      .map((substep) => phaseDurationMs(substep, now))
      .filter((duration): duration is number => duration !== undefined)
    if (phase.status === "COMPLETED" && durations.length !== phase.substeps.length) return undefined
    return durations.length > 0 ? durations.reduce((total, duration) => total + duration, 0) : undefined
  }

  if (!phase.startedAt) return undefined
  const startedAt = Date.parse(phase.startedAt)
  const completedAt = phase.completedAt ? Date.parse(phase.completedAt) : undefined
  const endedAt = completedAt ?? (phase.status === "IN_PROGRESS" ? now : undefined)
  if (!Number.isFinite(startedAt) || endedAt === undefined || !Number.isFinite(endedAt) || endedAt < startedAt) {
    return undefined
  }
  return endedAt - startedAt
}

export function formatDuration(durationMs: number): string {
  const totalSeconds = Math.floor(Math.max(0, durationMs) / 1000)
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  return minutes > 0 ? `${minutes}m ${String(seconds).padStart(2, "0")}s` : `${seconds}s`
}

function isCurrentStep(status: string): boolean {
  return status === "IN_PROGRESS" || status === "WAITING_FOR_DATA" || status === "FAILED"
}

function stepDetail(step: JsonObject | undefined): string | undefined {
  const error = asObject(step?.error)
  const errorCode = asString(error?.code)
  if (errorCode) return errorCode

  const stepType = asString(step?.stepType)
  if (
    !PREPARE_STEP_TYPES.includes(stepType as (typeof PREPARE_STEP_TYPES)[number]) &&
    stepType !== "DESCRIPTION"
  ) return undefined

  const missing = Array.isArray(step?.missingInformation) ? step.missingInformation : []
  const inputLabels: Record<string, string> = {
    testRunReport: "TestRun report",
    testCase: "TestCase",
    testDescription: "TestDescription",
  }
  const items = missing
    .map(asObject)
    .filter((item): item is JsonObject => item !== undefined)
    .map((item) => asString(item.item))
    .filter((item): item is string =>
      item === "testRunReport" || item === "testCase" || item === "testDescription",
    )
    .map((item) => inputLabels[item])
  return items.length > 0 ? `Missing: ${items.join(", ")}` : undefined
}

function phaseFromStep(step: JsonObject | undefined): string | undefined {
  const phase = asString(step?.stepType)
  if (!phase) return undefined
  return PREPARE_STEP_TYPES.includes(phase as (typeof PREPARE_STEP_TYPES)[number]) || phase === "DESCRIPTION"
    ? "PREPARE"
    : phase
}

function prepareStep(steps: JsonObject[], phase: (typeof PREPARE_STEP_TYPES)[number]): JsonObject | undefined {
  if (phase === "TEST_DESCRIPTION") {
    return steps.find((step) => step.stepType === "DESCRIPTION")
      ?? steps.find((step) => step.stepType === "TEST_DESCRIPTION")
  }
  return steps.find((step) => step.stepType === phase)
}

function aggregatePrepareStatus(steps: PhaseView[]): string {
  const statuses = steps.map((step) => step.status)
  if (statuses.includes("FAILED")) return "FAILED"
  if (statuses.includes("WAITING_FOR_DATA")) return "WAITING_FOR_DATA"
  if (statuses.includes("IN_PROGRESS")) return "IN_PROGRESS"
  if (statuses.length > 0 && statuses.every((status) => status === "COMPLETED" || status === "SKIPPED")) {
    return "COMPLETED"
  }
  return "PENDING"
}

function displayPhaseStatus(step: JsonObject | undefined, processPhaseReached: boolean): string {
  if (step) return stepStatus(step)
  return processPhaseReached ? "COMPLETED" : "PENDING"
}

function testStatus(test: JsonObject, steps: JsonObject[]): TestView["status"] {
  const analysisStatus = asString(test.analysisStatus)
  if (analysisStatus === "FAILED") return "FAILED"
  if (analysisStatus === "COMPLETED") return "COMPLETED"
  if (analysisStatus === "INSUFFICIENT_DATA") return "INSUFFICIENT_DATA"
  if (steps.some((step) => stepStatus(step) === "FAILED")) return "FAILED"
  if (steps.some((step) => stepStatus(step) === "WAITING_FOR_DATA")) return "WAITING_FOR_DATA"
  if (analysisStatus === "PENDING") return "PENDING"
  return "IN_PROGRESS"
}

function projectState(state: JsonObject, bridgeRevision?: string): MonitorView {
  const identity = asObject(state.identity) ?? {}
  const progress = asObject(state.progress) ?? {}
  const queue = asObject(state.queue) ?? {}
  const checkpoint = asObject(state.checkpoint) ?? {}
  const orchestration = asObject(state.orchestration) ?? {}
  const rootSteps = Array.isArray(orchestration.steps)
    ? orchestration.steps.map(asObject).filter((step): step is JsonObject => step !== undefined)
    : []
  const publishStep = rootSteps.find((step) => step.stepType === "PUBLISH")
  const reportStep = rootSteps.find((step) => step.stepType === "REPORT")
  const reportActive = isCurrentStep(stepStatus(reportStep))
  const publishActive = isCurrentStep(stepStatus(publishStep))
  const processReachedPublishOrReport =
    publishActive || reportActive ||
    stepStatus(publishStep) === "COMPLETED" ||
    stepStatus(reportStep) === "COMPLETED"
  const rawTests = Array.isArray(state.tests) ? state.tests : []
  const tests = rawTests
    .map(asObject)
    .filter((test): test is JsonObject => test !== undefined)
  const testSteps = new Map(tests.map((test) => [stringField(test, "testCaseId"), stepsFor(test)]))
  const resumeState = asObject(state.resume) ?? {}
  const resumeAllowed = resumeState.allowed === true
  const reportRetryTestCaseId = asString(resumeState.reportTestCaseId)
  const testViews = tests.map((test) => {
    const testCaseId = stringField(test, "testCaseId")
    const steps = testSteps.get(testCaseId) ?? []
    const error = asObject(test.error)
    const activeStep = steps.find((step) => isCurrentStep(stepStatus(step)))
    const nextUncommittedStep = steps.find((step) => step.stepCommitted === false)
    const nextStepType = asString(nextUncommittedStep?.stepType)
    const nextInputPhase = nextStepType === "DESCRIPTION"
      ? "TEST_DESCRIPTION"
      : ["TEST_RUN", "TEST_CASE", "TEST_DESCRIPTION"].includes(nextStepType ?? "")
        ? nextStepType as TestView["nextInputPhase"]
        : undefined
    return {
      testCaseId,
      status: testStatus(test, steps),
      detail: asString(error?.code) ?? stepDetail(activeStep),
      canResume: resumeAllowed && (
        nextUncommittedStep !== undefined || reportRetryTestCaseId === testCaseId
      ),
      nextInputPhase,
      currentPhase: asString(activeStep?.stepType),
      currentPhaseStatus: activeStep ? stepStatus(activeStep) : undefined,
      currentPhaseStartedAt: asString(activeStep?.startedAt),
    }
  })

  const activeTests = testViews.filter((test) =>
    test.status === "IN_PROGRESS" && test.currentPhase !== undefined && test.currentPhaseStatus === "IN_PROGRESS",
  )

  const currentTestId = asString(progress.currentTestId)
    ?? asString(checkpoint.activeTestCaseId)
  const currentTest = tests.find((test) => stringField(test, "testCaseId") === currentTestId)
  const waitingTest = tests.find(
    (test) => testStatus(test, testSteps.get(stringField(test, "testCaseId")) ?? []) === "WAITING_FOR_DATA",
  )
  const latestTest = (candidates: JsonObject[]): JsonObject | undefined => {
    let latest: JsonObject | undefined
    let latestTimestamp = Number.NEGATIVE_INFINITY
    for (const candidate of candidates) {
      const stepTimestamps = stepsFor(candidate)
        .map((step) => asString(step.completedAt))
        .filter((timestamp): timestamp is string => timestamp !== undefined)
        .map(Date.parse)
        .filter(Number.isFinite)
      const workflowUpdatedAt = asString(asObject(candidate.workflow)?.updatedAt)
      const workflowTimestamp = workflowUpdatedAt ? Date.parse(workflowUpdatedAt) : Number.NaN
      const candidateTimestamp = Math.max(
        ...stepTimestamps,
        Number.isFinite(workflowTimestamp) ? workflowTimestamp : Number.NEGATIVE_INFINITY,
      )
      if (candidateTimestamp >= latestTimestamp) {
        latest = candidate
        latestTimestamp = candidateTimestamp
      }
    }
    return latest
  }
  const mostRecentlyUpdatedTest = latestTest(tests)
  const mostRecentlyProcessedTest = latestTest(tests.filter((test) =>
    stepsFor(test).some((step) =>
      DISPLAYED_PHASES.includes(asString(step.stepType) as (typeof DISPLAYED_PHASES)[number]) &&
      stepStatus(step) !== "PENDING",
    ),
  ))
  const focusTest = processReachedPublishOrReport
    ? mostRecentlyProcessedTest ?? waitingTest ?? mostRecentlyUpdatedTest
    : currentTest ?? waitingTest ?? (
      currentTestId ? mostRecentlyProcessedTest ?? mostRecentlyUpdatedTest : undefined
    )
  const focusSteps = stepsFor(focusTest)
  const prepareSubsteps = PREPARE_STEP_TYPES.map((stepType) => {
    const step = prepareStep(focusSteps, stepType)
    return {
      phase: stepType,
      status: displayPhaseStatus(step, processReachedPublishOrReport && focusSteps.length === 0),
      detail: stepDetail(step),
      startedAt: asString(step?.startedAt),
      completedAt: asString(step?.completedAt),
    }
  })
  const prepare: PhaseView = {
    phase: "PREPARE",
    status: aggregatePrepareStatus(prepareSubsteps),
    detail: prepareSubsteps.find((step) => isCurrentStep(step.status))?.detail,
    substeps: prepareSubsteps,
  }

  const phases: PhaseView[] = [prepare]
  for (const phaseName of DISPLAYED_PHASES) {
    const step = focusSteps.find((candidate) => candidate.stepType === phaseName)
    phases.push({
      phase: phaseName,
      status: displayPhaseStatus(step, processReachedPublishOrReport && focusSteps.length === 0),
      detail: stepDetail(step),
      startedAt: asString(step?.startedAt),
      completedAt: asString(step?.completedAt),
    })
  }

  phases.push({
    phase: "PUBLISH",
    status: stepStatus(publishStep),
    detail: stepDetail(publishStep),
    startedAt: asString(publishStep?.startedAt),
    completedAt: asString(publishStep?.completedAt),
  })
  if (reportStep) {
    phases.push({
      phase: "REPORT",
      status: stepStatus(reportStep),
      detail: stepDetail(reportStep),
      startedAt: asString(reportStep.startedAt),
      completedAt: asString(reportStep.completedAt),
    })
  }

  const currentStepId = asString(progress.currentStepId)
  const checkpointStepId = currentTestId ? asString(checkpoint.activeStepId) : undefined
  const activeStep = (currentStepId
    ? focusSteps.find((step) => step.stepId === currentStepId)
      ?? rootSteps.find((step) => step.stepId === currentStepId)
    : undefined)
    ?? (checkpointStepId
      ? focusSteps.find((step) => step.stepId === checkpointStepId)
        ?? rootSteps.find((step) => step.stepId === checkpointStepId)
      : undefined)
    ?? focusSteps.find((step) => isCurrentStep(stepStatus(step)))
    ?? rootSteps.find((step) => isCurrentStep(stepStatus(step)))
  const currentPhase = phaseFromStep(activeStep)
  const currentPhaseStatus = activeStep ? stepStatus(activeStep) : undefined
  const queueIndex = typeof queue.currentIndex === "number" ? queue.currentIndex : undefined
  const currentTestPosition = currentTest && currentTestId
    ? (typeof currentTest.executionOrder === "number"
      ? currentTest.executionOrder
      : (queueIndex ?? 0) + 1)
    : undefined
  const rootError = asObject(state.error)
  const totalTests = typeof progress.totalTests === "number" ? Math.max(0, progress.totalTests) : tests.length
  const completedTests = Math.max(
    0,
    Math.min(
      totalTests,
      typeof progress.completedTests === "number" ? progress.completedTests : queueIndex ?? 0,
    ),
  )

  return {
    analysisId: stringField(identity, "analysisId"),
    analysisStatus: stringField(state, "status"),
    resumeAllowed,
    testRunExecutionId: stringField(identity, "testRunExecutionId"),
    createdAt: stringField(state, "createdAt"),
    updatedAt: stringField(state, "updatedAt"),
    totalTests,
    completedTests,
    currentTestId,
    currentTestPosition,
    currentTestStatus: currentTest ? testStatus(currentTest, testSteps.get(currentTestId ?? "") ?? []) : undefined,
    currentPhase,
    currentPhaseStatus,
    activeTests,
    phases,
    tests: testViews,
    analysisError: asString(rootError?.code),
    bridgeRevision,
  }
}

export async function listAnalyses(analysisRoot: string): Promise<AnalysisReference[]> {
  let root: string
  try {
    root = await realpath(resolve(analysisRoot))
    if (!(await isPlainDirectory(root))) return []
  } catch {
    return []
  }

  let entries
  try {
    entries = await readdir(root, { withFileTypes: true })
  } catch {
    return []
  }

  const candidates: Array<{ directory: string; analysisId: string }> = []
  for (const entry of entries) {
    if (!entry.isDirectory()) continue
    const child = join(root, entry.name)
    if (!(await isPlainDirectory(child))) continue
    if (isAnalysisId(entry.name)) {
      candidates.push({ directory: child, analysisId: entry.name })
      continue
    }
    if (!isDateDirectory(entry.name)) continue

    let datedEntries
    try {
      datedEntries = await readdir(child, { withFileTypes: true })
    } catch {
      continue
    }
    for (const datedEntry of datedEntries) {
      if (!datedEntry.isDirectory() || !isAnalysisId(datedEntry.name)) continue
      const directory = join(child, datedEntry.name)
      if (await isPlainDirectory(directory)) {
        candidates.push({ directory, analysisId: datedEntry.name })
      }
    }
  }

  const references = (await Promise.all(
    candidates.map((candidate) => analysisReference(root, candidate.directory, candidate.analysisId)),
  )).filter((reference): reference is AnalysisReference => reference !== undefined)

  const unique = new Map<string, AnalysisReference>()
  for (const reference of references) {
    const existing = unique.get(reference.analysisId)
    if (!existing || reference.updatedAt > existing.updatedAt) {
      unique.set(reference.analysisId, reference)
    }
  }
  return [...unique.values()].sort((left, right) =>
    right.createdAt.localeCompare(left.createdAt) || right.analysisId.localeCompare(left.analysisId),
  )
}

export async function readAnalysisSnapshot(
  analysisRoot: string,
  reference: AnalysisReference,
): Promise<MonitorView | undefined> {
  if (!isAnalysisId(reference.analysisId)) return undefined

  try {
    const root = await realpath(resolve(analysisRoot))
    const directory = await realpath(resolve(reference.directory))
    if (!isWithin(root, directory) || !(await isPlainDirectory(directory))) return undefined
    const relativeDirectory = relative(root, directory).split(sep)
    const validLayout =
      (relativeDirectory.length === 1 && relativeDirectory[0] === reference.analysisId) ||
      (relativeDirectory.length === 2 &&
        isDateDirectory(relativeDirectory[0]) &&
        relativeDirectory[1] === reference.analysisId)
    if (!validLayout || basename(directory) !== reference.analysisId) return undefined
    const parent = dirname(directory)
    if (relativeDirectory.length === 2 && !(await isPlainDirectory(parent))) return undefined

    const state = await readState(directory, reference.analysisId)
    if (!state) return undefined
    const bridgeRevision = await latestBridgeRevision(directory, reference.analysisId)
    return projectState(state, bridgeRevision)
  } catch {
    return undefined
  }
}
