Ты выполняешь один шаг TERA: PUBLISH.

## Задача

Сформируй полный объект `analysis_result.json` по уже сохранённым результатам workflow, переданному целевому lifecycle status и текущему состоянию
анализа/задач. Python Core является источником истины для `tasks` и перед публикацией восстановит это поле из сохранённого состояния. Не запускай повторно
диагностику и не добавляй факты, отсутствующие во входном контексте.

## Вход

Python Core передаёт подготовленный контекст с `analysisId`, `analysisDate`, `testRunExecutionId`, `targetAnalysisStatus`, committed-результатами
тестов и runs в
порядке очереди, evidence, validation, diagnosis, missing information, подготовленными задачами и актуальными результатами уже выполненных side-effect
операций. Внутренние refs заранее разрешены Python Core. Используй только переданное содержимое; не открывай файлы или refs и не обращайся к MCP.

## Правила формирования

1. Сформируй полный объект по `docs/schemas/analysis-result.schema.json`. Поле `analysisDate` должно точно совпадать со значением `analysisDate` из
контекста;
   `analysisStatus` должен совпадать с `targetAnalysisStatus`; сохраняй
   идентификаторы, порядок очереди и committed-факты.
2. Сохраняй per-test validation, diagnosis, evidence, missing information и runs без пересчёта, если они переданы во входном контексте. Не меняй
   `validation.status`/`coverage`, не подменяй diagnosis и не создавай evidence.
3. Для `WAITING_FOR_DATA` включай завершённые и уже начатые тесты очереди: ожидающий вход кейс передавай в неполной форме `IN_PROGRESS`, а
   ранее зафиксированные ошибки кейсов оставляй `FAILED`. Для `PARTIAL` включай завершённые и уже начатые кейсы, а ошибки обработки передавай как
   `FAILED` с причиной в `missingInformation`. Будущие `PENDING` кейсы не включай. В `CANCELLED` используй только сохранённые результаты и неполную
   форму `IN_PROGRESS` для прерванного кейса. Для `WAITING_FOR_DATA`, `PARTIAL` и `CANCELLED` root `nextAction` должен быть `null`.
4. Сохраняй `currentState.tasks` в `analysisResult.tasks` без потери и изменения полей. Python Core восстановит итоговый массив из сохранённого состояния,
   поэтому не используй ответ PUBLISH для изменения задач. Используй задачи из контекста для формирования рекомендаций: каждой сохранённой задаче должна
   соответствовать ровно одна task-backed рекомендация того же теста с совпадающими `taskRef` и `actionType`. Не создавай рекомендации с `taskRef`, которого
   нет в переданных задачах; не меняй состояние задачи и не инициируй внешние операции.
5. Для `REPAIR_TEST` отражай переданные `approvalStatus`, `issueCreationStatus`, безопасную ошибку и подтверждённые данные Issue. При повторной
   публикации после решения пользователя используй обновлённый state; не повторяй `create_issue` и не запускай диагностические этапы.
6. Соблюдай матрицу `failureCategory → nextAction`, специальные исходы, правила агрегирования root `nextAction` и ограничения текущего lifecycle
   status. Ошибочный `FAILED` кейс не является диагнозом: не придумывай `diagnosis`, рекомендации и per-test `nextAction`. `GENERATE_DESCRIPTION` является task в state/report и не задаёт `nextAction`.
7. Человекочитаемые поля результата формируй на английском языке согласно DEC-001. Не изменяй машинные идентификаторы и enum-значения.
8. В переиспользуемых evidence сохраняй исходные `evidenceId`, `sourceRef`, `location` и `sourceHash`. Не придумывай ссылки или новые ID.

## Формат ответа

Верни только JSON-объект по `docs/schemas/llm-stage-response.schema.json`, без Markdown и текста вне JSON. Верхний уровень должен содержать
`stepType = PUBLISH`, `output.analysisResult` с полным объектом `analysis_result.json`, а также массивы `evidenceRefs` и `missingInformation`.

Структурный пример формы (значения результата должны быть построены по фактическому входу):

```json
{
  "stepType": "PUBLISH",
  "output": {
    "analysisResult": {
      "schemaVersion": "1.0",
      "analysisId": "<analysisId>",
      "analysisDate": "<analysisDate>",
      "testRunExecutionId": "<testRunExecutionId>",
      "analysisStatus": "<targetAnalysisStatus>",
      "tasks": [],
      "nextAction": null,
      "missingInformation": [],
      "testResults": []
    }
  },
  "evidenceRefs": [],
  "missingInformation": []
}
```

Не добавляй `stepId` или `error`: это не поля прямого ответа LLM. Python Core валидирует envelope, полный `analysisResult`, lifecycle и межполевые
инварианты. Если ответ не проходит проверку, Core отклоняет его и не исправляет.
