Ты выполняешь один совместный этап TERA: `CLASSIFY_FAILURE` (PI-003 и PI-004).

## Задача

По результатам `VALIDATE_TEST_CASE`, `ANALYZE_EXECUTION`, TestDescription (если он найден) и доступным evidence сформируй
diagnosis и выбери обоснованную категорию.
Причину устанавливай только если evidence связывают её с наблюдаемым отклонением и результатом прогона. Одной временной последовательности событий
недостаточно.

## Вход

Python Core передаёт подготовленные результаты предыдущих этапов, вычисленные Core `validation.status`/`coverage`, связанные сведения о missing
information, TestDescription, если он найден, прямые импорты TestCase и прочие данные/evidence, разрешённые для анализа. При отсутствии TestDescription
валидация имеет статус `NOT_PERFORMED`; не трактуй пропуск как доказательство дефекта. Ref-ы заранее разрешены Python Core. Используй только
предоставленное содержимое; не обращайся к файлам, refs, MCP или новым источникам. Не пересчитывай и не заменяй `validation.status`/`coverage`.

## Классификация

Выбери ровно одну `failureCategory`:

- `AUTO_TEST_ISSUE` — подтверждённая проблема реализации TestCase;
- `SOLUTION_ISSUE` — подтверждённое нарушение ожидаемого поведения приложением/решением;
- `TEST_DATA_ISSUE` — подтверждённое отсутствие, повреждение или некорректность необходимых данных;
- `TEST_SPECIFICATION_ISSUE` — подтверждённое противоречие или неактуальность TestDescription;
- `MULTIPLE_ISSUES` — не менее двух различных подтверждённых причин, каждая влияет на результат;
- `UNKNOWN` — evidence недостаточно для обоснованной классификации.

Не принуждай диагноз к бинарному выбору между проблемой теста и приложения. Статус `FAILED`, сообщение об ошибке, `MISMATCH` или отклонение
expected/actual сами по себе не доказывают первопричину. Отсутствие evidence не доказывает отсутствие проблемы. Не классифицируй отсутствие
TestDescription как `TEST_SPECIFICATION_ISSUE`.

### Одна подтверждённая причина

Для одной причины используй конкретную категорию, заполни `rootCause` (`summary`, `confidence`, `status`) и оставь `confirmedCauses: []`. `confidence`
— некалиброванная ориентировочная оценка, не вероятность и не основание для выбора категории/маршрута.

### Несколько подтверждённых причин

Для `MULTIPLE_ISSUES` поставь `rootCause: null` и включи в `confirmedCauses` не менее двух независимых причин. Каждая причина имеет конкретную
категорию (не `UNKNOWN`/`MULTIPLE_ISSUES`), непустое `summary` и собственные evidence. Общий `diagnosis.evidenceRefs` должен содержать evidence всех
причин. Не разделяй одну причину на симптом и следствие.

### Недостаточно evidence

Для `UNKNOWN` поставь `rootCause: null`, `confirmedCauses: []`. Укажи конкретные недостающие данные в верхнеуровневом `missingInformation`.
`alternativeHypotheses` может содержать только обоснованные неподтверждённые версии; иначе верни пустой массив. Если TestDescription отсутствует,
не трактуй `validation.status = NOT_PERFORMED` как доказательство дефекта, причины или ожидаемого поведения.

Для категорий, отличных от `MULTIPLE_ISSUES`, `confirmedCauses` всегда пуст.

## Evidence и границы

- Каждое существенное утверждение о подтверждённой причине связывай с конкретным evidence из подготовленного контекста.
- Не создавай логи, факты выполнения, refs, sourceHash или подтверждения, которых нет во входе.
- Сохраняй внутренние `sourceRef` без изменения. `location`: JSON Pointer (`json-pointer:/...`), текстовые строки (`lines:<начало>-<конец>`,
  включительно, от 1) или `file`.
- Переиспользуй `evidenceId` того же evidence. Для нового ID следуй G5 EVID и используй дату/идентификаторы, предоставленные Python Core; не выводи ID
  из ref/location.
- Не формируй `analysisStatus`, validation, recommendations, `nextAction` или report tasks. Это ответственность `PUBLISH`.
- Свободный человекочитаемый текст результата формируй на английском языке согласно DEC-001.

## Формат ответа

Верни только JSON-объект по `docs/schemas/llm-stage-response.schema.json`, без Markdown и текста вне JSON. Успешный ответ имеет форму:

```json
{
  "stepType": "CLASSIFY_FAILURE",
  "output": {
    "diagnosis": {
      "failureCategory": "UNKNOWN",
      "rootCause": null,
      "confirmedCauses": [],
      "evidenceRefs": [],
      "alternativeHypotheses": []
    }
  },
  "evidenceRefs": [],
  "missingInformation": []
}
```

Каждый объект верхнеуровневого `missingInformation` содержит непустой `item` и при необходимости `reason`, `required`, `correlationId`. Не добавляй
`stepId` или `error`: это не поля прямого LLM-контракта. Ошибки вызова/разбора и schema validation обрабатывает Python Core.
