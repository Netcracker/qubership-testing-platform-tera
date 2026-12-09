# JSON Schema артефактов TERA

Нормативные машиночитаемые контракты артефактов TERA.

## Оглавление

| Схема | Назначение |
| --- | --- |
| [`analysis-result.schema.json`](analysis-result.schema.json) | Контракт полного объекта `analysis_result.json`, генерируемого LLM на PUBLISH |
| [`analysis-context.schema.json`](analysis-context.schema.json) | Схема содержимого `analysis-context.json` |
| [`step-result.schema.json`](step-result.schema.json) | Контракт `steps/step-XXX.json` и элемента `workflow.steps[]`, включая полный output `PUBLISH` |
| [`step-request.schema.json`](step-request.schema.json) | Legacy: исторический файловый вход LLM-этапа `steps/step-XXX.request.json` (Python Core → Agent Layer) |
| [`step-response.schema.json`](step-response.schema.json) | Legacy: исторический файловый результат LLM-этапа `steps/step-XXX.response.json` (Agent Layer → Python Core) |
| [`llm-stage-response.schema.json`](llm-stage-response.schema.json) | Черновой typed envelope непосредственного ответа LLM клиенту Python Core для PI-001–PI-005 |
| [`../agent-layer/contracts/publish.md`](../agent-layer/contracts/publish.md) | Черновой контракт PI-005: полный отчётный результат LLM на PUBLISH |
| [`input-manifest.schema.json`](input-manifest.schema.json) | Контракт `inputs/manifest.json`, связывающий внешние источники и snapshots анализа |
| [`evidence-ref.schema.json`](evidence-ref.schema.json) | Общая структура `evidenceRefs[]` с внутренним sourceRef и location |
| [`conformance-matrix.schema.json`](conformance-matrix.schema.json) | Матрица соответствия (внутри `output.matrix` шага `VALIDATE_TEST_CASE`), включая `REQ-NNN`, `requirement.sourceRefs` и nullable `mandatory` |
| [`execution-analysis.schema.json`](execution-analysis.schema.json) | Структура `output.analysis` шага `ANALYZE_EXECUTION` |
| [`failure-diagnosis.schema.json`](failure-diagnosis.schema.json) | Структура `output.diagnosis` шага `CLASSIFY_FAILURE` |
| [`request.schema.json`](request.schema.json) | Запрос к внешнему агенту (три ветки по `taskType`: `AUTOTEST_FIX`, `TEST_DESCRIPTION_GENERATION`, `TRIAGE_SOLUTION_ISSUE`) |
| [`response.schema.json`](response.schema.json) | Ответ внешнего агента (три ветки по `taskType`) |

## Примеры

Каталог [`examples/`](examples/) содержит иллюстративные документы для соответствующих схем. Примеры `step-request.*`, `step-response.*` и
`step-result.*` относятся к legacy файловому handoff и не задают целевой интерфейс LLM. В примерах внутренних refs показаны значения конкретных полей;
в целевой модели Python Core разрешает их через storage adapter:

| Файл | Схема | Что демонстрирует |
| --- | --- | --- |
| `input-manifest.example.json` | input-manifest | Источники и неизменённые snapshots с разделением locator-а активного MCP-хранилища и внутреннего ref; имя и расширение snapshot сводки сохранены |
| `analysis-result.completed.json` | analysis-result | Root `COMPLETED` после обработки очереди; подготовленная `REPAIR_TEST` с `AUTOTEST_FIX`, `approvalStatus = PENDING`, без созданного Issue; task-backed recommendations через `taskRef`, per-test `INSUFFICIENT_DATA` после полного успешного fallback-поиска TestDescription без пригодного результата и root action, агрегированный по ненулевым значениям. Root `COMPLETED` также допускает per-test `INSUFFICIENT_DATA` после неуспешного Self-check; причина такого исхода включается в строку теста. |
| `analysis-result.waiting-for-data.json` | analysis-result | interim `WAITING_FOR_DATA`: завершённый и ожидающий тесты очереди; ожидающая запись `IN_PROGRESS` использует полную согласованную неполную форму и указывает причину ожидания в `missingInformation[]` |
| `analysis-result.cancelled.json` | analysis-result | partial `CANCELLED`: завершённый и прерванный тесты очереди; незавершённый тест использует ту же неполную форму `IN_PROGRESS`, но `missingInformation[]` не содержит причину отмены |
| `analysis-result.failed.json` | analysis-result | `FAILED`, `nextAction = null` |
| `analysis-context.in-progress.json` | analysis-context | пример `WAITING_FOR_DATA`: root ожидает обязательный вход, шаги `TEST_RUN` и `TEST_CASE` завершены, `DESCRIPTION` ожидает пригодный `TestDescription`; checkpoint указывает на `DESCRIPTION`, а `VALIDATE_TEST_CASE` остаётся `PENDING`; очередь, `orchestration`, `inputs.hashes`, `runContext`, `resume`, пустой список фактически переданных задач |
| `step-result.validate-test-case.json` | step-result | `output.matrix` (строки по DEC-034) |
| `request.autotest-fix.json` | request | D3 `AUTOTEST_FIX` |
| `request.generate-description.json` | request | D4 `TEST_DESCRIPTION_GENERATION` |
| `request.triage-solution-issue.json` | request | D5 `TRIAGE_SOLUTION_ISSUE` |
| `response.autotest-fix.success.json` | response | `result.validation = {status: PASSED, …}` |
| `response.generate-description.success.json` | response | D4 `result.validation` |
| `response.triage-solution-issue.success.json` | response | D5 результат Triage |
| `step-request.validate-test-case.json` | step-request | Вход шага `VALIDATE_TEST_CASE` |
| `step-response.validate-test-case.json` | step-response | Выход шага `VALIDATE_TEST_CASE` (`output.matrix`) |
| `step-response.analyze-execution.json` | step-response | Выход шага `ANALYZE_EXECUTION` (`output.analysis`) |
| `step-response.classify-failure.json` | step-response | Выход шага `CLASSIFY_FAILURE` (`output.diagnosis`) |
| `step-response.multiple-issues.json` | step-response | Выход `CLASSIFY_FAILURE` с несколькими подтверждёнными причинами |
| `analysis-result.multiple-issues.json` | analysis-result | Пример полного объекта `PUBLISH`: `MULTIPLE_ISSUES`, две подтверждённые причины, общий evidence, `rootCause = null`, единый маршрут `HUMAN_TRIAGE` |
| `step-request.publish.json` | step-request | Сохранённые результаты и целевой lifecycle status на входе PUBLISH |
| `step-response.publish.json` | step-response | Полный объект `analysisResult`, сформированный LLM на PUBLISH |
| `step-result.publish.json` | step-result | Зафиксированный PUBLISH-ответ для resume и публикации |
| `llm-stage-response.schema.json` | llm-stage-response | Целевая черновая envelope-схема прямого ответа LLM; примеры этапов пока не утверждены |

В схемах `analysis-result` и `analysis-state` поле `testCasePath` остаётся обязательным, но имеет тип `string \| null`: хранит locator из сводки или
найденный поиском путь; `null` применяется, когда входной locator отсутствовал и поиск завершён без TestCase.

## Общие правила схем

1. **Стандарт:** JSON Schema **Draft 2020-12**.
2. **Версия контрактов:** `schemaVersion = "1.0"` (поле в каждом документе, где оно предусмотрено D1/D2).
3. **`additionalProperties: false`** — по умолчанию; исключения:
   - `step-result.output` (состав зависит от `stepType`; завершённые LLM-output ограничены условными типизированными схемами);
   - `step-result.error.details` / `analysis-state.error.details` — свободные данные ошибки;
   - `step-result.findings` — элементы `array` без ограничений.
4. **`$ref`** — относительные, без сетевых зависимостей.
5. **Форматы** — `date-time` (ISO 8601 UTC), `uri` для полей, где явно задана URI-семантика (например, URL внешнего Issue), и
   `pattern "^sha256:[0-9a-f]{64}$"` для хэшей. Формат `uri` не является общим ограничением внутренних refs.
6. **`stepCommitted`** — обязательное поле `step-result.schema.json` (DEC-040/OQ-15): маркер фиксации шага для resume.
7. **Legacy `step-request` / `step-response`.** Схемы и одноимённые примеры сохраняются для исторической файловой модели Agent Layer ↔ Python Core.
   Они не являются целевым каналом LLM и не должны использоваться как спецификация реализации.
8. **Целевой прямой вызов LLM (черновик).** Python Core готовит контекст, вызывает LLM внутри workflow и проверяет typed envelope по
   `llm-stage-response.schema.json`, затем проверяет stage output применимой схемой и сохраняет результат. `WAITING_FOR_LLM` и handoff не используются
   как целевой lifecycle. Схема envelope и PI-контракты остаются `DRAFT`.
8a. **PUBLISH.** Прямой ответ `PUBLISH` имеет `stepType = PUBLISH` и `output.analysisResult`, содержащий полный объект по
`analysis-result.schema.json`. Целевой `analysisStatus` передаётся в контексте Python Core; повтор PUBLISH использует сохранённые результаты и не
запускает диагностику.
9. **`tasks[].channel`** (analysis-state): `ISSUE` (подготовленная/передаваемая задача `REPAIR_TEST`) или `STORAGE` (запрос в активном хранилище); у
   `REPAIR_TEST` issue-поля становятся непустыми только после успешного `create_issue`, у `STORAGE` `requestRef` заполнен, `issueUrl = null`. Для
   `REPAIR_TEST` `REJECTED + NOT_REQUESTED` означает первый отказ, а `REJECTED + FAILED` — отказ от повтора при сохранённой ошибке.
   `GENERATE_DESCRIPTION` остаётся report task и не включается в `analysis-context.json.tasks[]`.
10. **`analysis_result.tasks[].request`**: ссылка на существующую `request.schema.json`; для `REPAIR_TEST` используется `$defs.autotestFix`, для
    `GENERATE_DESCRIPTION` — `$defs.testDescriptionGeneration`. Ветка `REPAIR_TEST` публикуется до Issue с `approvalStatus = PENDING`; решение после
    завершения анализа вызывает обновление report. Для отказа `REJECTED` сочетается с `NOT_REQUESTED` до первой попытки или с `FAILED` при явном
    отказе от повтора после ошибки/неопределённого результата. Ветка `GENERATE_DESCRIPTION` сохраняет свой отдельный контракт ручной передачи.
11. **Связь отчётной задачи и рекомендации** (DEC-043): `testResults[].recommendations[].taskRef` содержит `tasks[].taskId`; схема задаёт тип поля, а
    кардинальность «ровно одна рекомендация на задачу», совпадение `testCaseId` и `actionType` и смысловая согласованность проверяются Python Core
    после получения PUBLISH-ответа и до его публикации (D1 §9.1.2/§10).
12. **Внутренние refs** (`inputRefs`, `resultRef`, `sourceRef`, `snapshotRef`, `manifestRef`, `artifacts[].ref`, `analysis_state.tasks[].requestRef`,
    `requirement.sourceRefs[].file` и refs того же назначения) — непрозрачные строки. Схемы не ограничивают их формат: TERA передаёт ref
    соответствующему MCP без проверки, нормализации и самостоятельного разрешения; маршрутизация MCP определяется режимом и типом источника, а
    возможность разрешения/операции определяет выбранный MCP. `./analysis/{YYYY-MM-DD}/{analysisId}/` и `inputs/` задают логический layout, не
    грамматику refs. Поля опубликованного `analysis_result`, в том числе `nextAction.requestRef` и `recommendations[].ref`, сохраняют явно заданную
    URI-семантику и не становятся внутренними refs только из-за имени. Внешний locator не является внутренним ref, записывается отдельно в
    `inputs/manifest.json` и передаётся как есть соответствующему MCP. TERA не выполняет path canonicalization внешнего locator-а или физическую
    containment-проверку пути назначения; разрешение пути выполняет MCP.
13. **`evidenceRefs`** соответствуют [`evidence-ref.schema.json`](evidence-ref.schema.json): поля `evidenceId`, `sourceRef`, `location` и
    необязательный `sourceHash`. По G5 EVID LLM формирует ID как `EV-ID-<test-key>-<YYYY-MM-DD>-<UUIDv4>`: `test-key` — `testCaseId`, а при его
    отсутствии — UUIDv5 стандартного URL namespace от точного `test_name`; дата — UTC-дата первой генерации. Тот же evidence сохраняет ID при
    повторном использовании; новый evidence получает новый UUIDv4. Схема и Core проверяют только что `evidenceId` — непустая строка: формат, дату,
    UUID, уникальность и смысловое соответствие ref Core не проверяет. `sourceRef` — непрозрачный внутренний ref. `location`: `json-pointer:/...` по
    RFC 6901 для JSON, `lines:<start>-<end>` для текстовых файлов (строки с 1, конец включительный), `file` для целого файла/бинарного вложения. Если
    указан `sourceHash`, это `sha256:<64 lowercase hex>` по байтам snapshot.
14. **Ошибки workflow и публикации (WF-02, REP-01).** Существующие поля `status`, `error`, `resume.allowed` и `resume.resumeFromStepId` выражают
    lifecycle и возможность восстановления; новые поля схемы не требуются. Resume начинает с первого незакоммиченного шага после последнего успешно
    завершённого, если сохранённый checkpoint и необходимые snapshots/результаты проходят проверку целостности. Lifecycle status сам по себе не
    определяет точку продолжения.
15. **Несколько подтверждённых причин.** `MULTIPLE_ISSUES` использует `confirmedCauses[]`, `rootCause = null` и маршрут всего диагноза в
    `HUMAN_TRIAGE`; структура задана D1 §5.1/§9.1.2, семантические проверки уточнены в
    [`../design/multiple-issues-contract.md`](../design/multiple-issues-contract.md).

Статусы выполнения теста (`test_details[].status`, `tests[].executionStatus` и `runs[].status`) включают `PASSED`, `FAILED`, `SKIPPED`, `PARTIAL`,
`STOPPED`. По WF-01 в очередь анализа входят только `FAILED`, `PARTIAL` и `STOPPED`; `PASSED` и `SKIPPED` остаются допустимыми статусами, но не
анализируются. В промежуточной публикации и при cancel `testResults[]` содержит только завершённые и уже начатые тесты очереди; не начатые тесты не
включаются.

В примере `analysis-result.completed.json` `approvalStatus = PENDING` показывает подготовленную `REPAIR_TEST`: Issue ещё не создан, и ссылки Issue
равны `null`. После решения в сохранённом state LLM повторно формирует полный report на PUBLISH; поле `recommendations[].action` должно отражать
текущее решение/результат. Правила `GENERATE_DESCRIPTION` остаются отдельными.

## Что проверяется схемой, а что — логикой

| Правило | Где проверяется |
| --- | --- |
| Обязательность полей, типы, enum | JSON Schema |
| `validation.coverage = null` при `status = NOT_PERFORMED` | JSON Schema (`if/then`) |
| `analysisStatus = INSUFFICIENT_DATA` → `nextAction = COLLECT_EVIDENCE` | JSON Schema (`if/then`) |
| Root `COMPLETED` после обработки очереди при отдельных `testResults[].analysisStatus = INSUFFICIENT_DATA`, включая неуспешный Self-check | Допустимо по D1/D2; per-test причина отображается в соответствующем результате теста |
| `testResults[].analysisStatus = IN_PROGRESS` → `diagnosis = null`, `validation = NOT_PERFORMED/null`, `flakyAssessment = NOT_ASSESSED/[]`, пустые recommendations, `nextAction = null` | JSON Schema (`if/then`) |
| Root `WAITING_FOR_DATA` + элемент `testResults[].analysisStatus = IN_PROGRESS` → `missingInformation[]` содержит причину ожидания; при root `CANCELLED` причина отмены в массив не добавляется | JSON Schema (`if/then`) и контракт требований |
| `COMPLETED` + пустой `testResults[]` → `nextAction = null` | JSON Schema (`if/then`) |
| Root `COMPLETED` + все individual `nextAction = null` → root `nextAction = null`, включая непустой `testResults[]` | Логикой; individual null и приоритетная агрегация не выражаются текущими JSON Schema constraints (DEC-047/048/049) |
| `output.matrix` обязательна для `stepType = VALIDATE_TEST_CASE` в статусе `COMPLETED` | JSON Schema (`if/then` на `step-result`) |
| Output `ANALYZE_EXECUTION` содержит `analysis` со сводкой выполнения и первым значимым отклонением | JSON Schema (`execution-analysis` внутри `llm-stage-response`; `step-response` — legacy) |
| Output `CLASSIFY_FAILURE` содержит `diagnosis`; `MULTIPLE_ISSUES` требует `rootCause = null`, минимум два элемента `confirmedCauses[]` и общий `evidenceRefs`, содержащий ссылки причин | Структурные условия — JSON Schema (`failure-diagnosis.schema.json`); межмассивное включение evidence — семантическая проверка |
| При `NOT_APPLICABLE` и `NOT_VERIFIABLE` допустим пустой `evidenceRefs`; для `MATCH`, `MISMATCH`, `PARTIAL_MATCH` нужна минимум одна ссылка. Пустой `NOT_VERIFIABLE` требует непустые `reasoning` и `missingInformation` | JSON Schema (`if/then` на `conformance-matrix`) |
| `requirement.sourceRefs` непустой и структурно корректный; `requirementId` соответствует последовательному формату `REQ-NNN` и далее | JSON Schema (`conformance-matrix`); ограничений path-формата `file` нет |
| Формат и уникальность `requirementId`; последовательность ID по порядку появления требований. Core также проверяет `startLine <= endLine`. Разрешение `requirement.sourceRefs.file`, существование snapshot и фактические границы | Формат/уникальность и порядок границ проверяет Core, последовательность ID — правило PI-001; `file` передаётся MCP без проверки формата и разрешения со стороны TERA; существование snapshot и его реальные границы Core не проверяет |
| Пустая `output.matrix` агрегируется в `NOT_PERFORMED` и `coverage = null` | Python Core по D1 §2.3.2 и контракту PI-001; схема допускает пустой массив |
| `NOT_APPLICABLE` подтверждён условием из `TestDescription` и детерминированным контекстом; nullable `mandatory` агрегируется по D1 §2.4; severity не меняет `validation.status` | Семантическая проверка Python Core; описана в D1 §2.3.2–2.5 и контракте PI-001 |
| Уникальность `testResults[].testCaseId` | **логикой** (валидатор реализации) |
| `actionType ↔ taskType` (`REPAIR_TEST ↔ AUTOTEST_FIX`, `GENERATE_DESCRIPTION ↔ TEST_DESCRIPTION_GENERATION`, `TRIAGE_SOLUTION_ISSUE ↔ TRIAGE_SOLUTION_ISSUE`) | **логикой** (Self-check `CLASSIFICATION_CONSISTENCY`); `analysis_result.tasks[].REPAIR_TEST` и `GENERATE_DESCRIPTION` имеют условные схемные поля/request |
| `analysis_result.tasks[].actionType = GENERATE_DESCRIPTION` → `targetAgent`, `taskType`, обязательные `approvalStatus` и ветка request | JSON Schema (`if/then`, DEC-042); дополнительная согласованность `actionType` ↔ `request.taskType` проверяется логикой |
| Для `REPAIR_TEST` согласованность `approvalStatus`, `issueCreationStatus`, ошибки и Issue-полей; совпадение `request.taskId`, `request.context.testCaseId`, `request.context.testRunExecutionId` с task/analysis | JSON Schema для структурных комбинаций; межполевые связи и фактический результат `create_issue` проверяются Core |
| Уникальность `tasks[].taskId`; для каждой задачи существует ровно одна рекомендация с разрешимым `taskRef = taskId`; совпадают `testCaseId` и `actionType`; причина и действие рекомендации согласуются с задачей | **Логикой Python Core после PUBLISH-ответа и до публикации** (D1 §9.1.2/§10; DEC-043; межмассивная кратность JSON Schema не выражается) |
| Соответствие `failureCategory → nextAction` (матрица §9.2), включая специальный terminal outcome после полного успешного fallback-поиска TestDescription (`UNKNOWN` + per-test null) | LLM формирует поля полного результата на PUBLISH; **Python Core проверяет** соответствие и агрегацию маршрута (D1 §9.1.3/§9.2; DEC-007, DEC-047/048/049). Self-check per-test проверяет диагностические основания и допустимость маршрута, а не финальный объект PUBLISH |
| `MULTIPLE_ISSUES` → минимум две причины в `confirmedCauses[]`; `rootCause = null`; остальные категории имеют пустой список | JSON Schema; согласованность причин и их evidence с общим `diagnosis.evidenceRefs` проверяется семантически и документирована в проектном контракте |
| `analysisStatus` технически согласован с `tests[].analysisStatus` | **логикой** (`STATE_CONSISTENCY`, DEC-027/034/035) |
| Пересчёт SHA-256 входов | **логикой** (DEC-035 R1) |
| Resume переиспользует только committed результаты после проверки state и файлов шагов; продолжение начинается с первого незакоммиченного шага независимо от lifecycle status | **логикой Core**; поля состояния валидируются схемой |
| Resume может продолжить от валидного checkpoint независимо от lifecycle status; committed результаты переиспользуются после проверки state, snapshot и файла шага | **логикой Core**; поля состояния валидируются схемой |
| Cancel принимается только для `IN_PROGRESS`, выполняющегося в текущем MCP-процессе; после ответа LLM незакоммиченный результат отбрасывается, а первый незакоммиченный шаг становится точкой resume | **логикой Core/MCP**; в state сохраняются `CANCELLED`, checkpoint и `resume` |

`analysis-result.schema.json` и `failure-diagnosis.schema.json` задают `confirmedCauses[]` для отдельных подтверждённых причин. Для `MULTIPLE_ISSUES`
список содержит минимум две записи, `rootCause` равен `null`, а общий `evidenceRefs` должен включать ссылки каждой причины. Проверка включения refs
между массивами выполняется семантической проверкой перед публикацией. Для остальных категорий `confirmedCauses` пуст; одиночная причина остаётся в
`rootCause`. `alternativeHypotheses` остаётся только для неподтверждённых версий. `schemaVersion` сохраняется равным `1.0`.

Подробный проектный контракт и проверки для `MULTIPLE_ISSUES` приведены в
[`../design/multiple-issues-contract.md`](../design/multiple-issues-contract.md) и D1 §5.1/§9.1.2.

## Известные расхождения (сознательно сохранены в схемах)

| Расхождение | Схема | Основание |
| --- | --- | --- |
| `tasks[].testCaseId` **включён** в `analysis-result.schema.json` | analysis-result | DEC-040/OQ-08 (пересмотр DEC-037 п.5): потребитель результата может трассировать `taskId → testCaseId` |
| `hashes.testCase` — `string \| null`; исходный файл автотеста и прямо импортируемые зависимости сохраняются с исходными именами и расширениями | analysis-state | D1 §1.2; D2 §11; для каждой snapshot-записи SHA-256 фиксируется в `inputs/manifest.json` |
| `stepType` — открытый `string`, не enum | step-result | DEC-037; Q-B2=(c): допускается расширение без переработки схемы |
| Целевой `stepStatus` — 6 значений, включая `WAITING_FOR_DATA`; `WAITING_FOR_LLM` исключён из целевого enum как legacy handoff | step-result | Целевая модель Python Core; исторический handoff не является исполняемым контрактом |
| `tests[].analysisStatus` и `testResults[].analysisStatus` — 5 значений (`PENDING`, `IN_PROGRESS`, `COMPLETED`, `INSUFFICIENT_DATA`, `FAILED`); уровень набора — 10 значений | analysis-state, analysis-result | DEC-037; DEC-040/OQ-18: `PARTIAL`, `WAITING_FOR_*`, `PAUSED`, `CANCELLED` — только уровень набора |
| Статус выполнения `STOPPED` добавлен к enum `tests[].executionStatus` и `runs[].status`; `STOPPED` включён в очередь вместе с `FAILED`/`PARTIAL` (WF-01) | analysis-state, analysis-result | Актуализация WF-01 от 2026-11-26 |
| `resume.invalidatedSteps` и `resume.reason` — расширение §14.7 | analysis-state | DEC-035 п.7; DEC-037; Q-D=(a) |
| `inputs.hashes` — новый блок верхнего уровня, `tests[].inputs.*` остаётся `string \| null` | analysis-state | DEC-037; Z2=(a); Q-E=(a) |
| `REQ-017…REQ-019` — legacy-идентификаторы (в D1 отсутствуют) | — | DEC-034 п.12; не участвуют в схемах |

## Что не покрывается схемами

- **CLI-вывод `tera` (DEC-038).** Формат `text` (`tera run/resume/status/cancel`) — для человека, не является контрактом; JSON-схема
  `cli-status.schema.json` **не создаётся** (DEC-038 §3AJ.1 п.10). Машиночитаемый результат — только `analysis_result.json` (REQ-008).
- **Схемы входных файлов IPG/ATP** (`summary-test-run-report`, `test-run-report`, `test-description`, `TestTagsMapping.json`) — владелец IPG/ATP; вне
  TERA (DEC-037 §3AI.5).

## Точки использования схем

- **Проверка полного PUBLISH-ответа** — Python Core валидирует envelope, затем `output.analysisResult` по схеме и межполевым правилам до публикации;
  объект не исправляется и не дополняется.
- **Resume R3** (DEC-035) — валидация `steps/step-XXX.json` перед переиспользованием.
- **Формирование task request для `GENERATE_DESCRIPTION`** — сохранение полной draft task в `output` результата `DESCRIPTION.2`, валидация встроенного
  объекта `request` по `request.schema.json` и reuse валидного шага при resume; ручная передача остаётся отдельным контрактом.
- **Решение по опубликованному `REPAIR_TEST`** — операция `resolve-task` сохраняет decision/результат `create_issue` в объекте состояния
  `analysis-context.json` и повторно публикует `analysis_result.json`; `search_issues` и автоматические повторы создания не используются. После
  `FAILED` пользователь может отдельно подтвердить повтор либо отказаться, сохранив `FAILED` и ошибку с `approvalStatus = REJECTED`.
- **Связность задач и рекомендаций итогового результата** — Python Core проверяет после получения полного PUBLISH-ответа и до его публикации:
  `taskRef`, `testCaseId`, `actionType`, кратность и смысловую согласованность (D1 §9.1.2/§10; DEC-043).
- **Формирование Triage-запроса** (`tasks/{taskId}.request.json`) — валидация по `request.schema.json` (ветка `TRIAGE_SOLUTION_ISSUE`) перед записью в
  активное хранилище (DEC-040/OQ-21).
- **Обработка `response.json`** — валидация при накоплении/отладке (TERA ответ не читает, DEC-018, DEC-030).
- **Публикация** — валидация `analysis_result.json` перед публикацией в S3/Filesystem (DEC-033).
