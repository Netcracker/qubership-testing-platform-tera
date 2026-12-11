# Workflow design

## Scope

This diagram records the current sequential workflow implemented by Python
Core. It processes eligible tests from one summary report in their original
order and publishes one analysis result after the test queue is complete, then
generates the human-readable Markdown report from the published result.

```mermaid
flowchart TD
    A["MCP start(summary_source)"] --> B["Create one analysisId"]
    B --> C["Fetch and validate summary JSON"]
    C --> D["Snapshot summary + manifest under analysisId/inputs/"]
    D --> E["Build analysis-context.json; validate against schema"]
    E --> E1["Return analysisId + status"]
    E1 --> BG["Continue workflow in background"]
    BG --> F{"Any queued tests?"}

    F -- No --> P0["PUBLISH with empty committedResults"]
    F -- Yes --> G["Select queue[currentIndex] in source order"]

    G --> H["TEST_RUN: resolve and snapshot TestRun"]
    H --> I{"TestRun available?"}
    I -- No --> W["Persist missing input + checkpoint"]
    W --> WD["Set WAITING_FOR_DATA; return without LLM calls"]
    I -- Yes --> H1["Commit TEST_RUN step"]
    H1 --> J["TEST_CASE: resolve and snapshot TestCase + direct dependencies"]
    J --> J1{"TestCase available?"}
    J1 -- No --> W
    J1 -- Yes --> J2["Commit TEST_CASE step"]
    J2 --> J3["DESCRIPTION: resolve and snapshot TestDescription"]
    J3 --> J4{"TestDescription available?"}
    J4 -- No --> W
    J4 -- Yes --> K0["Commit DESCRIPTION step"]

    K0 --> K["VALIDATE_TEST_CASE prompt"]
    K --> K1["Validate response; save step + state"]
    K1 --> L["ANALYZE_EXECUTION prompt with validation output"]
    L --> L1["Validate response; save step + state"]
    L1 --> M["CLASSIFY_FAILURE prompt with prior outputs"]
    M --> M1["Validate response; save step + state"]
    M1 --> N["Commit per-test result; advance queue index"]
    N --> O{"More tests?"}
    O -- Yes --> G
    O -- No --> P["PUBLISH once with all committed test results"]
    P0 --> Q["Validate complete analysisResult"]
    P --> Q
    Q --> R["Save analysis_result.json + publish step/state"]
    R --> S["Analysis result remains in artifacts"]
    S --> RP["REPORT: revalidate published result; one text-only LLM call"]
    RP --> RPV{"Markdown report with heading + table?"}
    RPV -- Yes --> RPO["Save analysis_report.md; commit REPORT step; add FINAL_REPORT artifact"]
    RPV -- "No, after one retry" --> RPF["Mark step-report FAILED; keep analysis_result.json committed; allow resume"]
    RPO --> DONE["ANALYSIS_COMPLETED"]
    RPF --> DONE

    RR["MCP resume(analysisId)"] --> RG{"Status IN_PROGRESS?"}
    RG -- Да --> RI["Return current status and test list"]
    RG -- Нет --> RV["Validate checkpoint and committed artifacts"]
    RV --> RS["Persist IN_PROGRESS + resumeFromStepId"]
    RS --> RR0["Return analysisId, status, resumeFromStepId"]
    RS --> RB["Continue resumed workflow in background"]
    RB --> F

    E -. "Событие прогресса" .-> EV["Workflow Events"]
    EV -. "Вывод в stderr" .-> CE["Console Reporter"]
    EV -. "Background worker: stderr" .-> CE
    EV --> JR["workflow-events.jsonl"]
    EV --> BR["Progress Bridge"]
    BR --> PS["Progress Tool shared state"]
    PS --> PT["Progress Tool TUI Plugin"]
    JR -. "Только сигнал обновления" .-> TM["TERA Monitor TUI panel"]
    ST["analysis-context.json + checkpoint"] --> TM
    TM -. "Повторное чтение snapshot" .-> ST

    C -. "invalid/unreadable input" .-> X["Return workflow error"]
    K -. "LLM/schema error" .-> Y["Persist failure state; stop workflow"]
    L -. "LLM/schema error" .-> Y
    M -. "LLM/schema error" .-> Y
    P -. "LLM/schema error" .-> Y
```

## Per-test phase sequence

```mermaid
sequenceDiagram
    autonumber
    participant Core as Python Core
    participant Resolver as TestInputResolver
    participant Store as LocalAnalysisStore
    participant LLM as LLM client
    participant Events as События workflow
    participant Reporter as Отображение stderr и MCP progress

    loop Each eligible test, preserving summary order
        Core->>Core: Select queue[currentIndex]. Persist active checkpoint
        Core-->>Events: TEST_STARTED
        Events-->>Reporter: Показать событие
        Core->>Resolver: resolve_test_run(test, summary)
        Resolver-->>Core: TestRun (or missing)
        alt TestRun missing
            Core->>Store: Commit TEST_RUN as WAITING_FOR_DATA
            Note over Core,LLM: Stop this start request. Do not skip to another test or call LLM
        else TestRun available
            Core->>Store: Snapshot and commit TEST_RUN + checkpoint
            Core-->>Events: PHASE_COMPLETED(TEST_RUN)
            Events-->>Reporter: Показать событие
            Core->>Resolver: resolve_test_case(TestRun, test, summary)
            Resolver-->>Core: TestCase (or missing)
            alt TestCase missing
                Core->>Store: Commit TEST_CASE as WAITING_FOR_DATA
                Note over Core,LLM: Stop this start request. Do not call LLM
            else TestCase available
                Core->>Store: Snapshot TestCase + dependencies. Commit TEST_CASE
                Core-->>Events: PHASE_COMPLETED(TEST_CASE)
                Events-->>Reporter: Показать событие
                Core->>Resolver: resolve_test_description(TestCase, test, summary)
                Resolver-->>Core: TestDescription (or missing)
                alt TestDescription missing
                    Core->>Store: Commit DESCRIPTION as WAITING_FOR_DATA
                    Note over Core,LLM: Stop this start request. Do not call LLM
                else All required inputs available
                    Core->>Store: Snapshot and commit DESCRIPTION + checkpoint
                    Core-->>Events: PHASE_COMPLETED(DESCRIPTION)
                    Events-->>Reporter: Показать событие
                    Core->>LLM: VALIDATE_TEST_CASE(prepared input contents)
                    LLM-->>Core: matrix + evidence + missing information
                    Core->>Store: Save step result and checkpoint
                    Core-->>Events: PHASE_COMPLETED(VALIDATE_TEST_CASE)
                    Events-->>Reporter: Показать событие
                    Core->>LLM: ANALYZE_EXECUTION(prepared inputs + validation result)
                    LLM-->>Core: execution analysis + evidence + missing information
                    Core->>Store: Save step result and checkpoint
                    Core-->>Events: PHASE_COMPLETED(ANALYZE_EXECUTION)
                    Events-->>Reporter: Показать событие
                    Core->>LLM: CLASSIFY_FAILURE(prepared inputs + validation + execution)
                    LLM-->>Core: diagnosis + evidence + missing information
                    Core->>Store: Save step result and checkpoint
                    Core-->>Events: PHASE_COMPLETED(CLASSIFY_FAILURE)
                    Events-->>Reporter: Display progress
                    Core->>Core: Commit test result. Advance to next queue item
                end
            end
        end
    end

    Core->>LLM: PUBLISH once (all committed results + current state)
    LLM-->>Core: Complete analysisResult
    Core->>Core: Validate result schema and queue order
    Core->>Store: Save publish step, analysis_result.json, final state
    Core-->>Events: PHASE_COMPLETED(PUBLISH)
    Events-->>Reporter: Показать событие
    Core->>Store: Read and revalidate analysis_result.json (schema + analysisId)
    Core->>LLM: REPORT prompt (analysisId, analysisDate, analysisResult)
    LLM-->>Core: Markdown report, up to two attempts
    alt Report generated and saved
        Core->>Store: Save analysis_report.md, commit REPORT step, add FINAL_REPORT artifact
        Core-->>Events: PHASE_COMPLETED(REPORT)
    else Report unavailable
        Note over Core,LLM: step-report FAILED, analysis_result.json stays committed, resume can retry REPORT
        Core-->>Events: PHASE_FAILED(REPORT)
    end
    Events-->>Reporter: Показать событие
    Core->>Store: Final state: planStatus COMPLETED
    Core-->>Events: ANALYSIS_COMPLETED
    Events-->>Reporter: Показать событие
    Core-->>Core: Return machine-readable result and display text
```

## Queue and persistence invariants

- The queue includes only `FAILED`, `PARTIAL`, and `STOPPED` summary entries.
- Eligible entries retain their order from `test_details`; the workflow does
  not sort them.
- The same `analysisId` is used by the input snapshots, state, step files, and
  published result.
- The per-test LLM order is fixed:
  `VALIDATE_TEST_CASE` → `ANALYZE_EXECUTION` → `CLASSIFY_FAILURE`.
- Input preparation is explicit and sequential: `TEST_RUN` → `TEST_CASE` →
  `DESCRIPTION`. Each step is committed before the next starts, and a missing
  required input marks only its active step `WAITING_FOR_DATA`.
- Each committed phase result is saved under `steps/` and its ref/checkpoint is
  recorded in `analysis-context.json` before the next phase begins.
- `PUBLISH` runs once, after every queue entry has committed, and receives
  committed results in queue order.
- `REPORT` runs once after `PUBLISH`, revalidates the published
  `analysis_result.json` against the schema and `analysisId`, and requests a
  Markdown report from the LLM in at most two attempts. A REPORT failure
  (`REPORT_GENERATION_FAILED`, `REPORT_SAVE_FAILED`, `REPORT_STATE_SAVE_FAILED`)
  marks only `step-report` failed, keeps the published result committed, and
  allows `resume` to retry `REPORT`; the analysis lifecycle status stays
  `COMPLETED`. The report has no JSON schema: its structure is defined by
  `src/agents/prompts/report.md` and the minimal heading-plus-table check.
- If required input data is missing, the workflow persists `WAITING_FOR_DATA`,
  keeps the current test selected, and makes no LLM call.
- События прогресса отправляются после соответствующей записи на диск;
  отображение не управляет оркестрацией и сохранением.
- MCP progress передаётся через `Context.report_progress`; вывод в консоль
  направляется в `stderr`, а `stdout` остаётся для stdio-протокола.
- MCP-адаптер дублирует события в `analysis/{YYYY-MM-DD}/{analysisId}/workflow-events.jsonl`
  и преобразует их в дерево записей Progress Tool. Общий файл состояния
  обновляется атомарно и под блокировкой; session ID OpenCode, если передан в
  MCP metadata, изолирует записи анализа.
- Процент очереди вычисляется только из позиции теста и размера очереди; это не
  оценка прогресса внутри текущего теста. JSONL-журнал не используется для
  восстановления checkpoint или состояния Progress Tool.
- Resume продолжает workflow с первого незакоммиченного шага после последнего
  успешно завершённого, повторно используя только проверенные state, snapshots
  и результаты зафиксированных шагов. Lifecycle status не определяет
  возможность/позицию продолжения; история событий не используется для
  восстановления.
- Cancel допускается только для workflow со статусом `IN_PROGRESS`, активного в
  текущем MCP-процессе. Core дожидается текущего вызова LLM, не фиксирует ответ
  незавершённого шага и останавливается до следующего шага. Фиксация ответа и
  принятие cancel синхронизированы; уже committed результаты и checkpoint
  сохраняются, а resume использует первый незакоммиченный шаг.
- TERA Monitor является отдельной read-only TUI-панелью: состояние и checkpoint
  читаются из `analysis-context.json`; из `workflow-events.jsonl` читаются только
  метаданные последнего события (не более 64 KiB с конца) по совпадающему
  `analysisId` и исключительно для обнаружения новой revision. Ревизия state
  файла независимо обнаруживает обновление snapshot. Общий Progress Tool state,
  события OpenCode, MCP progress, сообщения сессии и содержимое событий LLM
  панелью не используются. Закрытие панели останавливает только её периодическое
  чтение.
- `analysis-context.json` is generated data validated by
  `docs/schemas/analysis-context.schema.json`; the schema file is not generated
  or changed by a workflow run.

## Текущая граница разрешения входов

`TestInputResolver` — интерфейс. Источник summary задаёт строгую маршрутизацию:
локальный summary связывает поиск только с локальной файловой системой;
HTTP(S)- и S3-summary — с соответствующим источником для TestRun и с GitLab
для TestCase/TestDescription. Локаторы не смешиваются при отсутствии файлов.
TestRun отбирается по точному совпадению `test_name` и поля отчёта `name`, затем
имя файла TestCase берётся из `labels` с именем `suite`. При неоднозначном
basename TestCase файл не выбирается. Явный `path` для TestRun/TestCase
исключает альтернативный поиск. Для TestDescription явный `path` имеет
приоритет; иначе по step имени найденного TestCase выполняется рекурсивный
регистронезависимый поиск в `test_design_path` (локально для локального summary,
в GitLab для HTTP(S)- и S3-summary). При нескольких совпадениях выбирается
лексикографически первый путь. Если описание не найдено, workflow
останавливается в `WAITING_FOR_DATA` без вызова LLM; ошибки доступа не считаются
отсутствием файла.

`allure-results` ищется рядом с каталогом запуска; если summary находится во
вложенном `email-notification-generated`, каталогом запуска считается его
родитель.

После скачивания TestCase резолвер сохраняет найденные прямые статические
импорты отдельными snapshots. Относительные пути считаются от каталога файла,
а проектные пути — от корня проекта/репозитория. `test_case_path` ограничивает
поиск самого TestCase, но не импортированных файлов. Внешние пакеты
и отсутствующие файлы пропускаются; рекурсивный обход импортов не выполняется. Зависимости
попадают в manifest как `TEST_CASE_DEPENDENCY` и доступны LLM вместе с кодом
TestCase, но не влияют на проверку обязательной полноты входов.

See [`../workflow.md`](../workflow.md) for the workflow contract and persisted
artifact layout.
