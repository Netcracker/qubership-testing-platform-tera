import { For, Show, createSignal, onCleanup, onMount } from "solid-js"
import { Plugin, usePlugin } from "@opencode/plugin/tui"
import type { PanelInput } from "@opencode/plugin/tui/context"
import { join } from "node:path"
import { clearInterval, setInterval } from "node:timers"
import {
  listAnalyses,
  readAnalysisSnapshot,
  readAnalysisRevisions,
  type AnalysisReference,
  type MonitorView,
  type PhaseView,
  type TestView,
  formatDuration,
  phaseDurationMs,
} from "./monitor-data.ts"
import { buildCancelArguments, buildResumeArguments, type InputPhase } from "./actions.ts"

const PANEL_NAME = "tera-monitor.cli"
const REFRESH_INTERVAL_MS = 1_000

type TuiContext = Parameters<Parameters<typeof Plugin.define>[0]["setup"]>[0]
type TuiTheme = TuiContext["theme"]
type ThemeColor = TuiTheme["text"]["base"]

function projectDirectory(context: TuiContext): string | undefined {
  const location = context.location ?? context.data.location.default()
  return location?.directory
}

function statusMark(status: string): string {
  switch (status) {
    case "COMPLETED":
      return "✓"
    case "FAILED":
      return "!"
    case "IN_PROGRESS":
      return "●"
    case "WAITING_FOR_DATA":
      return "…"
    case "SKIPPED":
      return "—"
    default:
      return "·"
  }
}

function shortTimestamp(value: string): string {
  if (!value) return "—"
  const parsed = new Date(value)
  return Number.isNaN(parsed.valueOf()) ? value : parsed.toLocaleString()
}

function phaseLabel(phase: string): string {
  return phase === "PREPARE" ? "PREPARE (TEST_RUN / TEST_CASE / TEST_DESCRIPTION)" : phase
}

function durationLabel(phase: PhaseView, now: number): string {
  const durationMs = phaseDurationMs(phase, now)
  return durationMs === undefined ? "" : ` (${formatDuration(durationMs)})`
}

function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    PENDING: "Pending",
    IN_PROGRESS: "In progress",
    COMPLETED: "Completed",
    WAITING_FOR_DATA: "Waiting for data",
    SKIPPED: "Skipped",
    FAILED: "Failed",
    CANCELLED: "Cancelled",
    PARTIAL: "Partially completed",
    INSUFFICIENT_DATA: "Insufficient data",
    NOT_STARTED: "Not started",
  }
  return labels[status] ?? status
}

function phaseColor(theme: TuiTheme, status: string): ThemeColor {
  if (status === "FAILED") return theme.text.feedback.error.base
  if (status === "WAITING_FOR_DATA") return theme.text.feedback.warning.base
  if (status === "SKIPPED") return theme.text.muted
  if (status === "COMPLETED") return theme.text.feedback.success.base
  return theme.text.base
}

function visibleTests(tests: TestView[], status: TestView["status"]): TestView[] {
  return tests.filter((test) => test.status === status).slice(0, 5)
}

function MonitorPanel(props: { panel: PanelInput }) {
  const context = usePlugin()
  const [references, setReferences] = createSignal<AnalysisReference[]>([])
  const [selectedId, setSelectedId] = createSignal("")
  const [view, setView] = createSignal<MonitorView>()
  const [message, setMessage] = createSignal("Searching for TERA analyses…")
  const [revision, setRevision] = createSignal<{ bridge: string | undefined; snapshot: string | undefined }>()
  const project = projectDirectory(context)
  const analysisRoot = project ? join(project, "analysis") : undefined
  let interval: ReturnType<typeof setInterval> | undefined
  let disposed = false
  let refreshToken = 0
  let refreshing = false

  async function refreshSelected(): Promise<void> {
    if (!analysisRoot || !selectedId() || refreshing) return
    const reference = references().find((candidate) => candidate.analysisId === selectedId())
    if (!reference) return
    const token = ++refreshToken
    refreshing = true
    try {
      const nextRevision = await readAnalysisRevisions(analysisRoot, reference)
      if (disposed || token !== refreshToken) return
      if (
        view() &&
        !message() &&
        nextRevision.bridge === revision()?.bridge &&
        nextRevision.snapshot === revision()?.snapshot
      ) return
      const next = await readAnalysisSnapshot(analysisRoot, reference)
      if (disposed || token !== refreshToken) return
      if (next) {
        setView(next)
        setRevision(nextRevision)
        setMessage("")
      } else {
        setMessage("Could not read the latest analysis state.")
      }
    } catch {
      if (!disposed && token === refreshToken) {
        setMessage("Could not refresh the analysis state.")
      }
    } finally {
      if (token === refreshToken) refreshing = false
    }
  }

  function invalidateRefresh(): void {
    refreshToken += 1
    refreshing = false
  }

  async function loadAnalyses(): Promise<void> {
    if (!analysisRoot) {
      setMessage("Could not determine the current OpenCode project directory.")
      return
    }
    setMessage("Searching for TERA analyses…")
    try {
      const found = await listAnalyses(analysisRoot)
      if (disposed) return
      setReferences(found)
      if (found.length === 0) {
        invalidateRefresh()
        setRevision(undefined)
        setSelectedId("")
        setView(undefined)
        setMessage("No analyses with a valid analysis-context.json were found in the analysis directory.")
      } else if (found.length === 1) {
        invalidateRefresh()
        setRevision(undefined)
        setView(undefined)
        setSelectedId(found[0].analysisId)
        await refreshSelected()
      } else {
        invalidateRefresh()
        setRevision(undefined)
        setSelectedId("")
        setView(undefined)
        setMessage(`Found ${found.length} analyses. Press "s" to select an analysisId.`)
      }
    } catch {
      if (!disposed) {
        invalidateRefresh()
        setRevision(undefined)
        setReferences([])
        setSelectedId("")
        setView(undefined)
        setMessage("Could not read the analysis directory.")
      }
    }
  }

  async function chooseAnalysis(): Promise<void> {
    if (!analysisRoot) return
    try {
      const choices = await listAnalyses(analysisRoot)
      setReferences(choices)
      if (choices.length === 0) {
        setMessage("No TERA analyses are available in the analysis directory.")
        return
      }
      const selected = await context.ui.dialog.select({
        title: "Select an analysisId for TERA Monitor",
        current: selectedId() || undefined,
        options: choices.map((reference) => ({
          title: reference.analysisId,
          value: reference.analysisId,
          description: `${statusLabel(reference.status)} · ${shortTimestamp(reference.updatedAt)}`,
        })),
      })
      if (!selected) return
      invalidateRefresh()
      setRevision(undefined)
      setView(undefined)
      setSelectedId(selected)
      setMessage("Loading analysis state…")
      await refreshSelected()
    } catch {
      setMessage("Could not retrieve the list of TERA analyses.")
    }
  }

  function sendSessionCommand(name: "tera-resume" | "tera-cancel", text: string): void {
    const sessionID = props.panel.sessionID
    if (!sessionID) {
      context.ui.toast.show({ message: "This panel is not attached to an active OpenCode session.", variant: "error" })
      return
    }
    void context.client.session.command({ sessionID, name, text }).then(() => {
      context.ui.toast.show({
        message: `/${name} was sent to the current session. Sending does not confirm the operation's outcome.`,
        variant: "info",
      })
    }).catch(() => {
      context.ui.toast.show({ message: `Failed to send /${name}.`, variant: "error" })
    })
  }

  async function chooseTest(tests: TestView[], title: string): Promise<TestView | undefined> {
    const selected = await context.ui.dialog.select({
      title,
      options: tests.map((test) => ({
        title: test.testCaseId,
        value: test.testCaseId,
        description: test.nextInputPhase
          ? `Next uncommitted input: ${test.nextInputPhase}`
          : `Status: ${statusLabel(test.status)}`,
      })),
    })
    return tests.find((test) => test.testCaseId === selected)
  }

  async function provideTestInput(): Promise<void> {
    const current = view()
    if (!current) return
    const candidates = current.tests.filter((test) => test.canResume && test.nextInputPhase)
    if (candidates.length === 0) return
    try {
      const selected = await chooseTest(candidates, "Select a test to provide input")
      if (!selected?.nextInputPhase) return
      const inputTitles: Record<InputPhase, string> = {
        TEST_RUN: "TestRun",
        TEST_CASE: "TestCase",
        TEST_DESCRIPTION: "TestDescription",
      }
      const source = await context.ui.dialog.prompt({
        title: `Locator for ${inputTitles[selected.nextInputPhase]}`,
        placeholder: "Local path or HTTP(S) URL",
      })
      if (source === undefined || !source.trim()) return
      if (/[\r\n]/.test(source)) {
        context.ui.toast.show({ message: "The locator must not contain line breaks.", variant: "error" })
        return
      }
      sendSessionCommand(
        "tera-resume",
        buildResumeArguments(current.analysisId, selected.testCaseId, {
          phase: selected.nextInputPhase,
          source: source.trim(),
        }),
      )
    } catch {
      context.ui.toast.show({ message: "Failed to prepare the resume command.", variant: "error" })
    }
  }

  async function chooseAddressedResume(): Promise<void> {
    const current = view()
    if (!current) return
    const candidates = current.tests.filter((test) => test.canResume)
    if (candidates.length === 0) return
    try {
      const selected = await chooseTest(candidates, "Select a test for addressed resume")
      if (!selected) return
      sendSessionCommand("tera-resume", buildResumeArguments(current.analysisId, selected.testCaseId))
    } catch {
      context.ui.toast.show({ message: "Failed to prepare the resume command.", variant: "error" })
    }
  }

  async function cancelAnalysis(): Promise<void> {
    const current = view()
    if (!current || current.analysisStatus !== "IN_PROGRESS") return
    const confirmed = await context.ui.dialog.confirm({
      title: "Cancel this TERA analysis?",
      message: `A cancellation command will be sent for analysis ${current.analysisId}. OpenCode will show the actual command result.`,
      label: { confirm: "Send command", cancel: "Keep running" },
    })
    if (!confirmed) return
    sendSessionCommand("tera-cancel", buildCancelArguments(current.analysisId))
  }

  async function openActions(): Promise<void> {
    const current = view()
    if (!current) return
    const actions: Array<{ title: string; value: string; description?: string }> = []
    const canResume = current.resumeAllowed && current.analysisStatus !== "IN_PROGRESS"
    if (canResume) {
      actions.push({ title: "Resume entire analysis", value: "resume-all" })
      if (current.tests.some((test) => test.canResume)) {
        actions.push({ title: "Resume a single test", value: "resume-test" })
      }
      if (current.tests.some((test) => test.canResume && test.nextInputPhase)) {
        actions.push({ title: "Provide test input", value: "provide-input" })
      }
    }
    if (current.analysisStatus === "IN_PROGRESS") {
      actions.push({ title: "Cancel analysis…", value: "cancel" })
    }
    if (actions.length === 0) {
      context.ui.toast.show({ message: "No actions are available for the current analysis state.", variant: "info" })
      return
    }
    const selected = await context.ui.dialog.select({ title: "TERA Monitor actions", options: actions })
    if (!selected) return
    if (selected === "resume-all") {
      sendSessionCommand("tera-resume", buildResumeArguments(current.analysisId))
    } else if (selected === "resume-test") {
      await chooseAddressedResume()
    } else if (selected === "provide-input") {
      await provideTestInput()
    } else if (selected === "cancel") {
      await cancelAnalysis()
    }
  }

  context.keymap.layer(() => ({
    mode: "global",
    priority: 20,
    commands: [
      {
        id: "tera-monitor.select-analysis",
        title: "TERA Monitor: Select analysisId",
        group: "TERA Monitor",
        bind: "s",
        enabled: () => props.panel.focused,
        run: () => void chooseAnalysis(),
      },
      {
        id: "tera-monitor.actions",
        title: "TERA Monitor: Analysis actions",
        group: "TERA Monitor",
        bind: "a",
        palette: true,
        enabled: () => props.panel.focused && view() !== undefined,
        run: () => void openActions(),
      },
      {
        id: "tera-monitor.refresh",
        title: "TERA Monitor: Refresh status",
        group: "TERA Monitor",
        bind: "r",
        enabled: () => props.panel.focused,
        run: () => void refreshSelected(),
      },
      {
        id: "tera-monitor.close",
        title: "Close TERA Monitor",
        group: "TERA Monitor",
        bind: "escape",
        enabled: () => props.panel.focused,
        run: () => props.panel.close(),
      },
    ],
  }))

  onMount(() => {
    void loadAnalyses()
    interval = setInterval(() => void refreshSelected(), REFRESH_INTERVAL_MS)
  })
  onCleanup(() => {
    disposed = true
    invalidateRefresh()
    if (interval) clearInterval(interval)
  })

  return (
    <box flexDirection="column" padding={1} gap={1}>
      <text fg={context.theme.text.base}>TERA Monitor</text>
      <Show when={message()}>
        <text fg={context.theme.text.muted}>{message()}</text>
      </Show>
      <Show when={references().length > 1 || selectedId()}>
        <text fg={context.theme.text.muted}>s — select analysis · a — actions · r — refresh · Esc — close</text>
      </Show>
      <Show when={references().length > 1 && !selectedId()}>
        <For each={references()}>
          {(reference) => (
            <text fg={reference.analysisId === selectedId() ? context.theme.text.base : context.theme.text.muted}>
              {reference.analysisId} · {statusLabel(reference.status)} · {shortTimestamp(reference.updatedAt)}
            </text>
          )}
        </For>
      </Show>
      <Show when={view()} keyed>
        {(data) => (
          <scrollbox flexGrow={1} scrollY stickyStart="top" focusable={false}>
            <AnalysisDetails view={data} theme={context.theme} />
          </scrollbox>
        )}
      </Show>
    </box>
  )
}

function AnalysisDetails(props: {
  view: MonitorView
  theme: TuiTheme
}) {
  const [now, setNow] = createSignal(Date.now())
  const durationTimer = setInterval(() => setNow(Date.now()), 1_000)
  onCleanup(() => clearInterval(durationTimer))
  const tests = () => props.view.tests
  const failedTests = () => visibleTests(tests(), "FAILED")
  const waitingTests = () => visibleTests(tests(), "WAITING_FOR_DATA")
  const completedTests = () => visibleTests(tests(), "COMPLETED")
  const insufficientTests = () => visibleTests(tests(), "INSUFFICIENT_DATA")
  const completedTestCount = () => tests().filter((test) => test.status === "COMPLETED").length
  const processingCount = () => tests().filter((test) => test.status === "IN_PROGRESS").length
  const pendingCount = () => tests().filter((test) => test.status === "PENDING").length
  const failedCount = () => tests().filter((test) => test.status === "FAILED").length
  const waitingCount = () => tests().filter((test) => test.status === "WAITING_FOR_DATA").length
  const insufficientDataCount = () => tests().filter((test) => test.status === "INSUFFICIENT_DATA").length
  const progressPercent = () => props.view.totalTests > 0
    ? Math.min(100, Math.floor((props.view.completedTests / props.view.totalTests) * 100))
    : 100
  const currentPosition = () => props.view.currentTestPosition
    ? `${props.view.currentTestPosition}/${props.view.totalTests}`
    : "—"

  return (
    <box flexDirection="column" gap={1}>
      <text fg={props.theme.text.base}>analysisId: {props.view.analysisId}</text>
      <text fg={phaseColor(props.theme, props.view.analysisStatus)}>
        Status: {statusLabel(props.view.analysisStatus)}
      </text>
      <text fg={props.theme.text.muted}>Test-run execution: {props.view.testRunExecutionId || "—"}</text>
      <text fg={props.theme.text.muted}>
        Overall progress: {props.view.completedTests}/{props.view.totalTests} ({progressPercent()}%)
      </text>
      <text fg={phaseColor(props.theme, props.view.currentTestStatus ?? "PENDING")}>
        Current test: {props.view.currentTestId ?? "—"} · {currentPosition()}
        {props.view.currentTestStatus ? ` · ${statusLabel(props.view.currentTestStatus)}` : ""}
      </text>
      <text fg={props.theme.text.muted}>
        Current phase: {props.view.currentPhase ? phaseLabel(props.view.currentPhase) : "—"}
        {props.view.currentPhaseStatus ? ` · ${statusLabel(props.view.currentPhaseStatus)}` : ""}
      </text>
      <text fg={props.theme.text.muted}>Updated: {shortTimestamp(props.view.updatedAt)}</text>

      <text fg={props.theme.text.base}>Phases</text>
      <For each={props.view.phases}>
        {(phase) => <PhaseRow phase={phase} theme={props.theme} now={now()} />}
      </For>

      <text fg={props.theme.text.base}>Tests</text>
      <text fg={props.theme.text.muted}>Currently active tests: {props.view.activeTests.length}</text>
      <For each={props.view.activeTests}>
        {(test) => (
          <text fg={phaseColor(props.theme, test.currentPhaseStatus ?? "IN_PROGRESS")}>
            {test.testCaseId} · {test.currentPhase ? phaseLabel(test.currentPhase) : "—"}
            {test.currentPhaseStartedAt
              ? ` (${formatDuration(Math.max(0, now() - Date.parse(test.currentPhaseStartedAt)))})`
              : ""}
          </text>
        )}
      </For>
      <text fg={props.theme.text.muted}>
        Completed with results: {completedTestCount() > 0
          ? `${completedTestCount()} · ${completedTests().map((test) => test.testCaseId).join(", ")}${completedTestCount() > completedTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <text fg={props.theme.text.muted}>Processed in queue: {props.view.completedTests}/{props.view.totalTests}</text>
      <text fg={phaseColor(props.theme, "FAILED")}>
        Failed: {failedCount() > 0
          ? `${failedCount()} · ${failedTests().map((test) => test.testCaseId).join(", ")}${failedCount() > failedTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <For each={failedTests()}>
        {(test) => <text fg={phaseColor(props.theme, "FAILED")}>{test.testCaseId}{test.detail ? `: ${test.detail}` : ""}</text>}
      </For>
      <text fg={phaseColor(props.theme, "WAITING_FOR_DATA")}>
        Waiting for data: {waitingCount() > 0
          ? `${waitingCount()} · ${waitingTests().map((test) => test.testCaseId).join(", ")}${waitingCount() > waitingTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <For each={waitingTests()}>
        {(test) => (
          <text fg={phaseColor(props.theme, "WAITING_FOR_DATA")}>
            {test.testCaseId}{test.detail ? `: ${test.detail}` : ""}
          </text>
        )}
      </For>
      <text fg={props.theme.text.muted}>Active: {processingCount()} · Queued: {pendingCount()}</text>
      <text fg={props.theme.text.muted}>
        Insufficient data for analysis: {insufficientDataCount() > 0
          ? `${insufficientDataCount()} · ${insufficientTests().map((test) => test.testCaseId).join(", ")}${insufficientDataCount() > insufficientTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <Show when={props.view.analysisError}>
        <text fg={phaseColor(props.theme, "FAILED")}>Analysis error (code): {props.view.analysisError}</text>
      </Show>
    </box>
  )
}

function PhaseRow(props: {
  phase: PhaseView
  theme: TuiTheme
  now: number
}) {
  return (
    <box flexDirection="column">
      <text fg={phaseColor(props.theme, props.phase.status)}>
        {statusMark(props.phase.status)} {phaseLabel(props.phase.phase)} — {statusLabel(props.phase.status)}
        {durationLabel(props.phase, props.now)}
        {props.phase.detail ? ` · ${props.phase.detail}` : ""}
      </text>
      <Show when={props.phase.substeps}>
        <For each={props.phase.substeps}>
          {(step) => (
            <text fg={phaseColor(props.theme, step.status)}>
              {`  ${statusMark(step.status)} ${step.phase}: ${statusLabel(step.status)}`}
              {durationLabel(step, props.now)}
              {step.detail ? ` · ${step.detail}` : ""}
            </text>
          )}
        </For>
      </Show>
    </box>
  )
}

export default Plugin.define({
  id: "tera-monitor.cli",
  setup(context) {
    context.keymap.layer(() => ({
      mode: "global",
      commands: [
        {
          id: "tera-monitor.open",
          title: "Open TERA Monitor",
          group: "TERA Monitor",
          palette: true,
          slash: { name: "tera-monitor" },
          run: () => {
            if (!context.ui.panel.open(PANEL_NAME)) {
              context.ui.toast.show({
                message: "TERA Monitor can only be opened in an OpenCode session.",
                variant: "info",
              })
            }
          },
        },
      ],
    }))

    return context.ui.slot({
      append: "session.panel",
      render: (panel) => panel.name === PANEL_NAME ? <MonitorPanel panel={panel} /> : null,
    })
  },
})
