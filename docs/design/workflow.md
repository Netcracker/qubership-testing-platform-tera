# Проект workflow

## Область описания

Диаграмма описывает workflow, реализованный ядром Python. Он обрабатывает
подходящие тесты из одного summary в исходном порядке допуска, используя общий
ограниченный пул параллельных задач, публикует результат после завершения очереди
и формирует человекочитаемый Markdown-отчёт по опубликованному результату.

```mermaid
flowchart TD
    A["MCP start(summary_source)"] --> B["Создать один analysisId"]
    B --> C["Получить и проверить summary JSON"]
    C --> D["Сохранить snapshot summary и manifest в analysisId/inputs/"]
    D --> E["Создать analysis-context.json и проверить по схеме"]
    E --> E1["Вернуть analysisId и status"]
    E1 --> BG["Продолжить workflow в фоне"]
    BG --> F{"Есть тесты в очереди?"}

    F -- Нет --> P0["PUBLISH с пустым committedResults"]
    F -- Да --> G["Сформировать задачи незавершённых тестов в исходном порядке"]
    G --> G1["Общий планировщик: лимит workflow.thread_pool_size"]
    G1 --> G2["Приоритет активным анализам; очередь по одной задаче от анализа"]
    G2 --> H["Для каждого теста последовательно выполнить TEST_RUN → TEST_CASE → DESCRIPTION"]
    H --> H1["VALIDATE_TEST_CASE → ANALYZE_EXECUTION → CLASSIFY_FAILURE"]
    H1 --> H2["Сохранить независимые состояние и checkpoint теста"]
    H2 --> HB["Барьер: дождаться тестовых задач"]
    HB --> T["Определить lifecycle"]

    H --> HR["TEST_RUN: найти и сохранить snapshot TestRun"]
    HR --> I{"TestRun доступен?"}
    I -- Нет --> W["Зафиксировать WAITING_FOR_DATA для кейса"]
    W --> O
    I -- Да --> H1["Зафиксировать шаг TEST_RUN"]
    H1 --> J["TEST_CASE: найти и сохранить snapshot TestCase и прямых зависимостей"]
    J --> J1{"TestCase доступен?"}
    J1 -- Нет --> W
    J1 -- Да --> J2["Зафиксировать шаг TEST_CASE"]
    J2 --> J3["DESCRIPTION: найти и сохранить snapshot TestDescription"]
    J3 --> J4{"TestDescription доступен?"}
    J4 -- "Нет; настройка false" --> W
    J4 -- "Нет; настройка true" --> J5["Зафиксировать DESCRIPTION как SKIPPED"]
    J5 --> J6["Зафиксировать VALIDATE_TEST_CASE как SKIPPED; matrix = []"]
    J6 --> L0["ANALYZE_EXECUTION без TestDescription: TestRun + явные проверки TestCase"]
    L0 --> L1
    J4 -- Да --> K0["Зафиксировать шаг DESCRIPTION"]

    K0 --> K["Вызвать prompt VALIDATE_TEST_CASE"]
    K --> K1["Проверить ответ; сохранить шаг и состояние"]
    K1 --> L["Вызвать обычный ANALYZE_EXECUTION с результатом валидации"]
    L --> L1["Проверить ответ; сохранить шаг и состояние"]
    L1 --> M["Вызвать CLASSIFY_FAILURE; при отсутствии DESCRIPTION использовать специальный prompt"]
    M --> M1["Проверить ответ; сохранить шаг и состояние"]
    M1 --> N["Зафиксировать результат теста"]
    H -. "Ошибка входа" .-> TF["Зафиксировать FAILED только для кейса"]
    J -. "Ошибка входа" .-> TF
    J3 -. "Ошибка входа" .-> TF
    K -. "Ошибка LLM или схемы" .-> TF
    L -. "Ошибка LLM или схемы" .-> TF
    M -. "Ошибка LLM или схемы" .-> TF
    TF --> O{"Остались тесты?"}
    N --> O
    O -- Да --> G2
    O -- Нет --> HB
    T --> P["Вызвать PUBLISH с завершёнными и начатыми кейсами"]
    P0 --> Q["Проверить полный analysisResult"]
    P --> Q
    Q --> R["Сохранить analysis_result.json, шаг PUBLISH и состояние"]
    R --> S["Результат анализа сохранён среди артефактов"]
    S --> RP["REPORT: проверить результат и сформировать Markdown через Jinja2"]
    RP --> RPV{"Шаблон сформирован и содержит заголовок и таблицу?"}
    RPV -- Да --> RPO["Сохранить analysis_report.md, шаг REPORT и артефакт FINAL_REPORT"]
    RPV -- Нет --> RPF["Отметить step-report как FAILED; сохранить analysis_result.json и разрешить resume"]
    RPO --> DONE["АНАЛИЗ ЗАВЕРШЁН"]
    RPF --> DONE

    RR["MCP resume(analysisId, test_case_id?, input locators?)"] --> RG{"Status IN_PROGRESS?"}
    RG -- Да --> RI["Вернуть текущий статус и список тестов"]
    RG -- Нет --> RV["Проверить checkpoint и зафиксированные артефакты"]
    RV --> RS["Сохранить IN_PROGRESS и resumeFromStepId"]
    RS --> RR0["Вернуть analysisId, status и resumeFromStepId"]
    RS --> RB{"Адресный resume?"}
    RB -- "Нет" --> RA["Продолжить очередь с первого незакоммиченного шага"]
    RB -- "Да" --> RC["Обработать только выбранный кейс; принять недостающие locators"]
    RA --> F
    RC --> T
    T --> RSP["PUBLISH обновлён; REPORT выбранного кейса сохранён в analysis_report_resume_NNN.md"]

    E -. "Событие прогресса" .-> EV["События workflow"]
    EV -. "Вывод в stderr" .-> CE["Отчёт в консоль"]
    EV -. "Фоновый worker: stderr" .-> CE
    EV --> JR["workflow-events.jsonl"]
    EV --> BR["Мост прогресса"]
    BR --> PS["Общее состояние Progress Tool"]
    PS --> PT["TUI-плагин Progress Tool"]
    JR -. "Только сигнал обновления" .-> TM["Панель TERA Monitor в TUI"]
    ST["analysis-context.json + checkpoint"] --> TM
    TM -. "Повторное чтение snapshot" .-> ST

    C -. "Некорректный или недоступный summary" .-> X["Вернуть ошибку workflow"]
    P -. "Ошибка LLM или схемы" .-> Y
    Y["Ошибка публикации или хранения фатальна"]
```

## Последовательность этапов одного теста

```mermaid
sequenceDiagram
    autonumber
    participant Core as Ядро Python
    participant Resolver as TestInputResolver
    participant Store as Локальное хранилище анализа
    participant LLM as Клиент LLM
    participant Events as События workflow
    participant Reporter as Отображение stderr и прогресса MCP

    loop Каждый подходящий тест в исходном порядке summary
        Core->>Core: Выбрать queue[currentIndex]; сохранить активный checkpoint
        Core-->>Events: Начат тест
        Events-->>Reporter: Показать событие
        Core->>Resolver: Найти TestRun для test и summary
        Resolver-->>Core: TestRun или отсутствие
        alt TestRun отсутствует
            Core->>Store: Зафиксировать TEST_RUN со статусом WAITING_FOR_DATA
            Note over Core,LLM: Для этого кейса LLM не вызывается; сохранить ожидание и продолжить очередь
        else TestRun доступен
            Core->>Store: Сохранить snapshot и зафиксировать TEST_RUN + checkpoint
            Core-->>Events: Завершён этап TEST_RUN
            Events-->>Reporter: Показать событие
            Core->>Resolver: Найти TestCase по TestRun, test и summary
            Resolver-->>Core: TestCase или отсутствие
            alt TestCase отсутствует
                Core->>Store: Зафиксировать TEST_CASE со статусом WAITING_FOR_DATA
                Note over Core,LLM: Для этого кейса LLM не вызывается; сохранить ожидание и продолжить очередь
            else TestCase доступен
                Core->>Store: Сохранить snapshot TestCase и зависимостей; зафиксировать TEST_CASE
                Core-->>Events: Завершён этап TEST_CASE
                Events-->>Reporter: Показать событие
                Core->>Resolver: Найти TestDescription по TestCase, test и summary
                Resolver-->>Core: TestDescription или отсутствие
                alt TestDescription отсутствует
                    alt Настройка продолжения выключена
                        Core->>Store: Зафиксировать DESCRIPTION как WAITING_FOR_DATA
                        Note over Core,LLM: Для этого кейса LLM не вызывается; сохранить ожидание и продолжить очередь
                    else Настройка продолжения включена
                        Core->>Store: Зафиксировать DESCRIPTION как SKIPPED
                        Core->>Store: Зафиксировать VALIDATE_TEST_CASE как SKIPPED; matrix = []
                        Note over Core: validation = NOT_PERFORMED; продолжить с ANALYZE_EXECUTION
                    end
                else TestDescription доступен
                    Core->>Store: Сохранить snapshot и зафиксировать DESCRIPTION + checkpoint
                    Core-->>Events: Завершён этап DESCRIPTION
                    Events-->>Reporter: Показать событие
                    Core->>LLM: VALIDATE_TEST_CASE с подготовленными входами
                    LLM-->>Core: matrix, evidence и недостающая информация
                    Core->>Store: Сохранить результат шага и checkpoint
                    Core-->>Events: Завершён этап VALIDATE_TEST_CASE
                    Events-->>Reporter: Показать событие
                end
                Core->>LLM: ANALYZE_EXECUTION с подготовленными входами и результатом валидации
                LLM-->>Core: Анализ выполнения, evidence и недостающая информация
                Core->>Store: Сохранить результат шага и checkpoint
                Core-->>Events: Завершён этап ANALYZE_EXECUTION
                Events-->>Reporter: Показать событие
                Core->>LLM: CLASSIFY_FAILURE с входами, валидацией и анализом выполнения
                LLM-->>Core: Диагноз, evidence и недостающая информация
                Core->>Store: Сохранить результат шага и checkpoint
                Core-->>Events: Завершён этап CLASSIFY_FAILURE
                Events-->>Reporter: Показать прогресс
                Core->>Core: Зафиксировать результат теста; перейти к следующему элементу очереди
            end
        end
    end

    Note over Core: Ошибка обработки одного кейса фиксируется как per-test FAILED; очередь продолжается. Ошибки checkpoint и хранения фатальны.

    Core->>LLM: Вызвать PUBLISH с завершёнными и уже начатыми результатами и целевым lifecycle status
    LLM-->>Core: Полный analysisResult и task-backed рекомендации
    Core->>Core: Заменить tasks сохранённым списком; проверить контракт, идентификаторы и порядок очереди
    Core->>Store: Сохранить шаг PUBLISH, analysis_result.json и итоговое состояние
    Core-->>Events: Завершён этап PUBLISH
    Events-->>Reporter: Показать событие
    Core->>Store: Прочитать и повторно проверить analysis_result.json (схема + analysisId + analysisDate)
    Core->>Core: Сформировать Markdown через Jinja2 по полям JSON
    alt Отчёт сформирован и сохранён
        Core->>Store: Сохранить analysis_report.md, зафиксировать REPORT, добавить артефакт FINAL_REPORT
        Core-->>Events: Завершён этап REPORT
    else Отчёт недоступен
        Note over Core: step-report получает FAILED; analysis_result.json остаётся зафиксированным; resume может повторить REPORT
        Core-->>Events: Этап REPORT завершился ошибкой
    end
    Events-->>Reporter: Показать событие
    Core->>Store: Сохранить итоговое состояние и соответствующий lifecycle status
    Core-->>Events: Анализ завершён
    Events-->>Reporter: Показать событие
    Core-->>Core: Вернуть машинный результат и текстовое представление
```

## Инварианты очереди и сохранения состояния

- Очередь включает только записи summary со статусами `FAILED`, `PARTIAL` и
  `STOPPED`.
- Порядок подходящих записей из `test_details` сохраняется; workflow их не
  сортирует.
- Один и тот же `analysisId` используется в snapshots входов, состоянии,
  файлах шагов и опубликованном результате.
- Порядок этапов анализа каждого теста фиксирован:
  `VALIDATE_TEST_CASE` → `ANALYZE_EXECUTION` → `CLASSIFY_FAILURE`.
- Подготовка входов выполняется последовательно: `TEST_RUN` → `TEST_CASE` →
  `DESCRIPTION`. Каждый шаг фиксируется до запуска следующего; отсутствие
  обязательного входа переводит только активный шаг в `WAITING_FOR_DATA`. Если
  `workflow.continue_if_test_description_not_found = true`, отсутствие
  TestDescription приводит к фиксации `DESCRIPTION` и `VALIDATE_TEST_CASE` со
  статусом `SKIPPED`; последний шаг содержит пустую матрицу, а валидация получает
  `NOT_PERFORMED`. Анализ и классификация продолжаются. Эта ветка используется
  только при штатном результате резолвера «не найдено»; ошибки доступа к
  источнику остаются ошибками. Для анализа используются отдельные prompt-ы,
  которые опираются на TestRun и явные проверки TestCase, не предполагают
  отсутствующие требования и оставляют диагноз `UNKNOWN` при недостатке evidence;
  рекомендации остаются на этапе PUBLISH.
- Результат каждого зафиксированного этапа сохраняется в `steps/`, а его ref и
  checkpoint записываются в `analysis-context.json` до начала следующего этапа.
- После прохода очереди `PUBLISH` формирует результат в исходном порядке. Root
  status `WAITING_FOR_DATA` используется, если хотя бы один кейс ожидает входы;
  `PARTIAL` — если остались только изолированные ошибки кейсов. В промежуточную
  публикацию входят завершённые и уже начатые кейсы, но не будущие `PENDING`.
  Ошибка одного кейса не останавливает очередь; ошибки checkpoint, manifest,
  snapshots и записи состояния остаются фатальными.
- `REPORT` выполняется после `PUBLISH`, повторно проверяет опубликованный
  `analysis_result.json` по схеме, `analysisId` и `analysisDate`, затем формирует
  Markdown-отчёт через Jinja2 без вызова LLM. При ошибке REPORT (`REPORT_GENERATION_FAILED`,
  `REPORT_SAVE_FAILED`, `REPORT_STATE_SAVE_FAILED`) только `step-report` получает
  статус FAILED; опубликованный результат остаётся зафиксированным, а `resume`
  может повторить REPORT. Lifecycle-статус анализа остаётся `COMPLETED`. JSON-схемы
  отчёта нет: его структуру задаёт Jinja2-шаблон `src/agents/templates/analysis_report.md.j2`.
- Если обязательные входные данные отсутствуют, workflow сохраняет
  `WAITING_FOR_DATA` на шаге кейса и продолжает проверять остальные кейсы; для
  ожидающего кейса вызовы LLM не выполняются. После прохода очереди PUBLISH
  формирует промежуточный результат, а REPORT создаёт отчёт по опубликованному
  результату.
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
- Обычный Resume продолжает очередь с первого незакоммиченного шага. Адресный
  Resume с `testCaseId` обрабатывает только выбранный кейс с его первого
  незакоммиченного шага; другие незавершённые кейсы остаются для отдельных
  resume. При адресном resume повторно выполняются PUBLISH и REPORT; обычный
  REPORT-only resume не инвалидирует PUBLISH. Повторно
  используются только проверенные state, snapshots и результаты committed
  шагов; история событий не является источником восстановления.
- Cancel допускается только для workflow со статусом `IN_PROGRESS`, активного в
  текущем MCP-процессе. Core дожидается текущего вызова LLM, не фиксирует ответ
  незавершённого шага и останавливается до следующего шага. Фиксация ответа и
  принятие cancel синхронизированы; уже committed результаты и checkpoint
  сохраняются, а resume использует первый незакоммиченный шаг.
- TERA Monitor является отдельной TUI-панелью: состояние и checkpoint читаются из
  `analysis-context.json`; из `workflow-events.jsonl` читаются только
  метаданные последнего события (не более 64 KiB с конца) по совпадающему
  `analysisId` и исключительно для обнаружения новой revision. Ревизия state
  файла независимо обнаруживает обновление snapshot. Общий Progress Tool state,
  события OpenCode, MCP progress, сообщения сессии и содержимое событий LLM
  панелью не используются для статуса. По запросу пользователя панель отправляет
  существующие `/tera-resume` и `/tera-cancel` в текущую сессию OpenCode; MCP
  напрямую не вызывается. Отправка slash-команды не является подтверждением
  операции; результат определяют существующая процедура и Python Core. Resume
  доступен по `resume.allowed`, адресные кейсы и входные шаги выбираются из
  checkpoint, а перед cancel показывается подтверждение. Закрытие панели
  останавливает только её периодическое чтение.
- Monitor показывает длительность шага по `startedAt` и `completedAt`; для
  активного шага конечной отметкой служит текущее время, а PREPARE суммирует
  длительности подшагов. Во время PUBLISH/REPORT для этапов теста используются
  отметки последнего обработанного кейса. При повторном разрешении входа после
  ожидания Core записывает новое `startedAt`, исключая время ожидания из попытки.
- `analysis-context.json` — сгенерированные данные, проверяемые по
  `docs/schemas/analysis-context.schema.json`; файл схемы не генерируется и не
  изменяется при запуске workflow.

## Текущая граница разрешения входов

`TestInputResolver` — интерфейс. Источник summary задаёт строгую маршрутизацию:
локальный summary связывает поиск только с локальной файловой системой;
HTTP(S)- и S3-summary — с соответствующим источником для TestRun и с shallow
clone Git-репозитория для TestCase/TestDescription. Clone создаётся в каталоге
анализа до подготовки входов и удаляется после REPORT, когда входные шаги
завершены; при ожидании входных данных clone сохраняется для resume. Локаторы
не смешиваются при отсутствии файлов.
TestRun отбирается по точному совпадению `test_name` и поля отчёта `name`, затем
имя файла TestCase берётся из `labels` с именем `suite`. При неоднозначном
basename TestCase файл не выбирается. Явный `path` для TestRun/TestCase
исключает альтернативный поиск. Для TestDescription явный `path` имеет
приоритет; иначе по имени найденного TestCase выполняется рекурсивный
регистронезависимый поиск в `test_design_path` (локально для локального summary,
в clone для HTTP(S)- и S3-summary). При нескольких совпадениях выбирается
лексикографически первый путь. Если описание не найдено, по умолчанию workflow
останавливается в `WAITING_FOR_DATA` без вызова LLM; при включённой настройке
продолжения пропускаются DESCRIPTION и VALIDATE_TEST_CASE. Ошибки доступа не
считаются отсутствием файла.

`allure-results` ищется рядом с каталогом запуска; если summary находится во
вложенном `email-notification-generated`, каталогом запуска считается его
родитель.

После получения TestCase резолвер рекурсивно сохраняет найденные статические
импорты отдельными snapshots. Относительные пути считаются от каталога файла,
а проектные пути — от корня проекта/репозитория. `test_case_path` ограничивает
поиск самого TestCase, но не импортированных файлов. Внешние пакеты
и отсутствующие файлы пропускаются. Зависимости
попадают в manifest как `TEST_CASE_DEPENDENCY` и доступны LLM вместе с кодом
TestCase, но не влияют на проверку обязательной полноты входов.

См. [`../workflow.md`](../workflow.md) для контракта workflow и структуры
сохраняемых артефактов.
