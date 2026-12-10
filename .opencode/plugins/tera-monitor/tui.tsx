import { For, Show, createSignal, onCleanup, onMount } from "solid-js"
import { Plugin, usePlugin } from "@opencode/plugin/tui"
import type { PanelInput } from "@opencode/plugin/tui/context"
import { join } from "node:path"
import {
  listAnalyses,
  readAnalysisSnapshot,
  readAnalysisRevisions,
  type AnalysisReference,
  type MonitorView,
  type PhaseView,
  type TestView,
} from "./monitor-data.ts"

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
  return phase === "PREPARE" ? "PREPARE (TEST_RUN / TEST_CASE / DESCRIPTION)" : phase
}

function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    PENDING: "Ожидает",
    IN_PROGRESS: "Выполняется",
    COMPLETED: "Завершено",
    WAITING_FOR_DATA: "Ожидаются данные",
    FAILED: "Ошибка",
    CANCELLED: "Отменён",
    PARTIAL: "Частично выполнен",
    INSUFFICIENT_DATA: "Недостаточно данных",
    NOT_STARTED: "Не начато",
  }
  return labels[status] ?? status
}

function visibleTests(tests: TestView[], status: TestView["status"]): TestView[] {
  return tests.filter((test) => test.status === status).slice(0, 5)
}

function MonitorPanel(props: { panel: PanelInput }) {
  const context = usePlugin()
  const [references, setReferences] = createSignal<AnalysisReference[]>([])
  const [selectedId, setSelectedId] = createSignal("")
  const [view, setView] = createSignal<MonitorView>()
  const [message, setMessage] = createSignal("Поиск анализов TERA…")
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
        setMessage("Не удалось прочитать актуальное состояние анализа.")
      }
    } catch {
      if (!disposed && token === refreshToken) {
        setMessage("Не удалось обновить состояние анализа.")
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
      setMessage("Не удалось определить каталог текущего проекта OpenCode.")
      return
    }
    setMessage("Поиск анализов TERA…")
    try {
      const found = await listAnalyses(analysisRoot)
      if (disposed) return
      setReferences(found)
      if (found.length === 0) {
        invalidateRefresh()
        setRevision(undefined)
        setSelectedId("")
        setView(undefined)
        setMessage("В каталоге analysis не найдено анализов с корректным analysis-context.json.")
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
        setMessage(`Найдено анализов: ${found.length}. Нажмите «s», чтобы выбрать analysisId.`)
      }
    } catch {
      if (!disposed) {
        invalidateRefresh()
        setRevision(undefined)
        setReferences([])
        setSelectedId("")
        setView(undefined)
        setMessage("Не удалось прочитать каталог analysis.")
      }
    }
  }

  async function chooseAnalysis(): Promise<void> {
    if (!analysisRoot) return
    try {
      const choices = await listAnalyses(analysisRoot)
      setReferences(choices)
      if (choices.length === 0) {
        setMessage("В каталоге analysis нет доступных анализов TERA.")
        return
      }
      const selected = await context.ui.dialog.select({
        title: "Выбрать analysisId для TERA Monitor",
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
      setMessage("Загрузка состояния анализа…")
      await refreshSelected()
    } catch {
      setMessage("Не удалось получить список анализов TERA.")
    }
  }

  context.keymap.layer(() => ({
    mode: "global",
    priority: 20,
    commands: [
      {
        id: "tera-monitor.select-analysis",
        title: "TERA Monitor: выбрать analysisId",
        group: "TERA Monitor",
        bind: "s",
        enabled: () => props.panel.focused,
        run: () => void chooseAnalysis(),
      },
      {
        id: "tera-monitor.refresh",
        title: "TERA Monitor: обновить состояние",
        group: "TERA Monitor",
        bind: "r",
        enabled: () => props.panel.focused,
        run: () => void refreshSelected(),
      },
      {
        id: "tera-monitor.close",
        title: "Закрыть TERA Monitor",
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

  const phaseColor = (status: string): ThemeColor => {
    if (status === "FAILED") return context.theme.text.feedback.error.base
    if (status === "WAITING_FOR_DATA") return context.theme.text.feedback.warning.base
    if (status === "COMPLETED") return context.theme.text.feedback.success.base
    return context.theme.text.base
  }

  return (
    <box flexDirection="column" padding={1} gap={1}>
      <text fg={context.theme.text.base}>TERA Monitor</text>
      <Show when={message()}>
        <text fg={context.theme.text.muted}>{message()}</text>
      </Show>
      <Show when={references().length > 1 || selectedId()}>
        <text fg={context.theme.text.muted}>s — выбрать анализ · r — обновить · Esc — закрыть</text>
      </Show>
      <Show when={references().length > 1}>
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
            <AnalysisDetails view={data} theme={context.theme} phaseColor={phaseColor} />
          </scrollbox>
        )}
      </Show>
    </box>
  )
}

function AnalysisDetails(props: {
  view: MonitorView
  theme: TuiTheme
  phaseColor: (status: string) => ThemeColor
}) {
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
      <text fg={props.phaseColor(props.view.analysisStatus)}>
        Состояние: {statusLabel(props.view.analysisStatus)}
      </text>
      <text fg={props.theme.text.muted}>Test-run execution: {props.view.testRunExecutionId || "—"}</text>
      <text fg={props.theme.text.muted}>
        Общий прогресс: {props.view.completedTests}/{props.view.totalTests} ({progressPercent()}%)
      </text>
      <text fg={props.phaseColor(props.view.currentTestStatus ?? "PENDING")}>
        Текущий тест: {props.view.currentTestId ?? "—"} · {currentPosition()}
        {props.view.currentTestStatus ? ` · ${statusLabel(props.view.currentTestStatus)}` : ""}
      </text>
      <text fg={props.theme.text.muted}>
        Текущая фаза: {props.view.currentPhase ? phaseLabel(props.view.currentPhase) : "—"}
        {props.view.currentPhaseStatus ? ` · ${statusLabel(props.view.currentPhaseStatus)}` : ""}
      </text>
      <text fg={props.theme.text.muted}>Обновлено: {shortTimestamp(props.view.updatedAt)}</text>

      <text fg={props.theme.text.base}>Фазы</text>
      <For each={props.view.phases}>
        {(phase) => <PhaseRow phase={phase} theme={props.theme} phaseColor={props.phaseColor} />}
      </For>

      <text fg={props.theme.text.base}>Тесты</text>
      <text fg={props.theme.text.muted}>
        Завершены с результатом: {completedTestCount() > 0
          ? `${completedTestCount()} · ${completedTests().map((test) => test.testCaseId).join(", ")}${completedTestCount() > completedTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <text fg={props.theme.text.muted}>Обработано очередью: {props.view.completedTests}/{props.view.totalTests}</text>
      <text fg={props.phaseColor("FAILED")}>
        Ошибки: {failedCount() > 0
          ? `${failedCount()} · ${failedTests().map((test) => test.testCaseId).join(", ")}${failedCount() > failedTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <For each={failedTests()}>
        {(test) => <text fg={props.phaseColor("FAILED")}>{test.testCaseId}{test.detail ? `: ${test.detail}` : ""}</text>}
      </For>
      <text fg={props.phaseColor("WAITING_FOR_DATA")}>
        Ожидают данные: {waitingCount() > 0
          ? `${waitingCount()} · ${waitingTests().map((test) => test.testCaseId).join(", ")}${waitingCount() > waitingTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <text fg={props.theme.text.muted}>Активны: {processingCount()} · ожидают очереди: {pendingCount()}</text>
      <text fg={props.theme.text.muted}>
        Недостаточно данных для анализа: {insufficientDataCount() > 0
          ? `${insufficientDataCount()} · ${insufficientTests().map((test) => test.testCaseId).join(", ")}${insufficientDataCount() > insufficientTests().length ? ", …" : ""}`
          : "0"}
      </text>
      <Show when={props.view.analysisError}>
        <text fg={props.phaseColor("FAILED")}>Ошибка анализа (код): {props.view.analysisError}</text>
      </Show>
    </box>
  )
}

function PhaseRow(props: {
  phase: PhaseView
  theme: TuiTheme
  phaseColor: (status: string) => ThemeColor
}) {
  return (
    <box flexDirection="column">
      <text fg={props.phaseColor(props.phase.status)}>
        {statusMark(props.phase.status)} {phaseLabel(props.phase.phase)} — {statusLabel(props.phase.status)}
        {props.phase.detail ? ` · ${props.phase.detail}` : ""}
      </text>
      <Show when={props.phase.substeps}>
        <For each={props.phase.substeps}>
          {(step) => (
            <text fg={props.phaseColor(step.status)}>
              {`  ${statusMark(step.status)} ${step.phase}: ${statusLabel(step.status)}`}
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
          title: "Открыть TERA Monitor",
          group: "TERA Monitor",
          palette: true,
          slash: { name: "tera-monitor" },
          run: () => {
            if (!context.ui.panel.open(PANEL_NAME)) {
              context.ui.toast.show({
                message: "TERA Monitor можно открыть только в сессии OpenCode.",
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
