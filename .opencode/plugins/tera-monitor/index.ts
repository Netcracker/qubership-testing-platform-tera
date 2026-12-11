import { Plugin } from "@opencode/plugin"
import { lstat, readFile, realpath } from "node:fs/promises"
import { basename, dirname, isAbsolute, relative, resolve, sep } from "node:path"

const ANALYSIS_ID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const DATE_DIRECTORY_PATTERN = /^\d{4}-\d{2}-\d{2}$/

type JsonObject = Record<string, unknown>

function asObject(value: unknown): JsonObject | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as JsonObject
    : undefined
}

function isWithin(parent: string, child: string): boolean {
  const path = relative(parent, child)
  return path === "" || (!isAbsolute(path) && path !== ".." && !path.startsWith(`..${sep}`))
}

function isDateDirectory(value: string): boolean {
  if (!DATE_DIRECTORY_PATTERN.test(value)) return false
  const date = new Date(`${value}T00:00:00.000Z`)
  return !Number.isNaN(date.valueOf()) && date.toISOString().slice(0, 10) === value
}

async function readReport(
  projectDirectory: string,
  result: JsonObject,
): Promise<{ analysisId: string; markdown: string } | undefined> {
  const analysisId = result.analysisId
  const analysisDirectory = result.analysisDirectory
  if (
    result.status !== "COMPLETED" ||
    typeof analysisId !== "string" || !ANALYSIS_ID_PATTERN.test(analysisId) ||
    typeof analysisDirectory !== "string"
  ) return undefined

  const analysisRoot = await realpath(resolve(projectDirectory, "analysis"))
  const resolvedDirectory = await realpath(resolve(analysisDirectory))
  const layout = relative(analysisRoot, resolvedDirectory).split(sep)
  if (
    !isWithin(analysisRoot, resolvedDirectory) ||
    layout.length !== 2 || !isDateDirectory(layout[0]) || layout[1] !== analysisId ||
    basename(resolvedDirectory) !== analysisId || dirname(resolvedDirectory) !== resolve(analysisRoot, layout[0])
  ) return undefined

  const statePath = resolve(resolvedDirectory, "analysis-context.json")
  const stateInfo = await lstat(statePath)
  if (!stateInfo.isFile() || stateInfo.isSymbolicLink()) return undefined
  const state = asObject(JSON.parse(await readFile(statePath, "utf8")))
  const identity = asObject(state?.identity)
  const orchestration = asObject(state?.orchestration)
  const steps = Array.isArray(orchestration?.steps)
    ? orchestration.steps.map(asObject).filter((step): step is JsonObject => step !== undefined)
    : []
  const reportStep = steps.find((step) => step.stepType === "REPORT")
  const reportOutput = asObject(reportStep?.output)
  if (
    state?.status !== "COMPLETED" || identity?.analysisId !== analysisId ||
    reportStep?.stepStatus !== "COMPLETED" || reportOutput?.reportRef !== "analysis_report.md"
  ) return undefined

  const reportPath = resolve(resolvedDirectory, "analysis_report.md")
  const info = await lstat(reportPath)
  if (!info.isFile() || info.isSymbolicLink()) return undefined
  const markdown = await readFile(reportPath, "utf8")
  const lines = markdown.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
  const hasHeading = lines.some((line) => line.startsWith("#"))
  const hasMarkdownTable = lines.some((line) => line.includes("|")) && lines.some((line) =>
    line.includes("|") && /^\|?[\s:-]+\|?$/.test(line) && line.includes("-"),
  )
  return hasHeading && hasMarkdownTable ? { analysisId, markdown } : undefined
}

export default Plugin.define({
  id: "tera-monitor",
  async setup(ctx) {
    const delivering = new Set<string>()
    await ctx.tool.hook("execute.after", async (event) => {
      if (event.status !== "completed" || event.tool !== "tera_start") return
      const result = asObject(event.result.output)
      const projectDirectory = ctx.location.directory
      if (!result || !("analysisResult" in result)) return

      const analysisId = typeof result.analysisId === "string" ? result.analysisId : undefined
      let markdown: string | undefined
      if (projectDirectory && analysisId) {
        try {
          markdown = (await readReport(projectDirectory, result))?.markdown
        } catch (error) {
          console.warn(
            `TERA report could not be read (${error instanceof Error ? error.name : "unknown error"}).`,
          )
        }
      }

      let delivered = false
      let key: string | undefined
      if (markdown && projectDirectory && analysisId) {
        key = `report-delivery:${event.sessionID}:${analysisId}`
        if (delivering.has(key)) return
        delivering.add(key)
      }

      try {
        if (markdown && analysisId && key) {
          if (await ctx.storage.get(key)) {
            delivered = true
          } else {
            await ctx.session.synthetic({
              sessionID: event.sessionID,
              text: markdown,
              description: `TERA report ${analysisId}`,
              resume: false,
            })
            delivered = true
            try {
              await ctx.storage.set(key, true)
            } catch (error) {
              console.warn(
                `TERA report was added to the session but delivery state was not saved (${error instanceof Error ? error.name : "unknown error"}).`,
              )
            }
          }
        }
      } catch (error) {
        console.warn(
          `TERA report delivery was not confirmed (${error instanceof Error ? error.name : "unknown error"}).`,
        )
      } finally {
        if (key) delivering.delete(key)
      }

      // Keep the full structured tera_start output for API compatibility while
      // replacing its rendered content, which otherwise contains the full JSON.
      event.result = {
        ...event.result,
        content: delivered
          ? "TERA analysis completed. The Markdown report was added to the session."
          : result.status === "COMPLETED"
            ? "TERA analysis completed; the Markdown report is unavailable."
            : "TERA finished processing the input data.",
      }
    })
  },
})
