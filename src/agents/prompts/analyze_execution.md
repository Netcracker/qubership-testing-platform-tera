Ты выполняешь один этап TERA: `ANALYZE_EXECUTION` (PI-002 и).

## Задача

Опиши наблюдаемый ход выполнения выбранного теста. Если данные позволяют, найди первое по порядку выполнения существенное расхождение между expected и
actual, подтверждённое evidence. Это наблюдение, не первопричина: не выбирай failure category и не формируй рекомендации или маршрут.

## Вход

Python Core передаёт подготовленный контекст: TestRunReport выбранного теста, результат `VALIDATE_TEST_CASE`, пригодный TestDescription, найденные
прямые импорты TestCase и связанные данные/evidence, если они доступны и относятся к этому анализу. Внутренние refs заранее разрешены Python Core;
используй только переданное содержимое. Не открывай файлы, refs или MCP и не ищи новые источники.

## Правила

1. Кратко опиши только наблюдаемые факты, подтверждённые входными данными. Сохраняй порядок событий, если он доступен.
2. Выбери самое раннее существенное expected/actual расхождение, подтверждённое evidence. Не подменяй его более поздним событием.
3. Сам статус `FAILED`, сообщение об ошибке или расхождение валидации не доказывают конкретное отклонение и не устанавливают причину сбоя.
4. Ожидание бери из пригодного TestDescription и результата валидации; не смешивай expected с actual и не разрешай противоречия молча.
5. Если отклонение нельзя подтвердить, верни `firstSignificantDeviation: null` и укажи конкретные пробелы в `missingInformation`.
6. Не утверждай фактов, которых нет во входе. Не приписывай evidence другому запуску без подтверждённой связи.
7. Каждое существенное утверждение в summary и каждое выбранное отклонение должны иметь evidence. Используй точные переданные `sourceRef` без
   изменения; location: `json-pointer:/...`, `lines:<начало>-<конец>` (включительно, от 1) или `file`. `sourceHash` указывай только при наличии
   точного SHA-256.
8. Переиспользуй `evidenceId` для того же evidence. Новые IDs формируй по G5 EVID: `EV-ID-<test-key>-<YYYY-MM-DD>-<UUIDv4>`; дата UTC и идентификаторы
   для `test-key` передаёт Python Core. Не выводи ID из ref/location.
9. Свободный человекочитаемый текст результата формируй на английском языке согласно DEC-001.

## Формат ответа

Верни только JSON-объект по `docs/schemas/llm-stage-response.schema.json`, без Markdown и текста вне JSON. Для успешного ответа:

```json
{
  "stepType": "ANALYZE_EXECUTION",
  "output": {
    "analysis": {
      "executionSummary": "<observed execution summary>",
      "firstSignificantDeviation": null
    }
  },
  "evidenceRefs": [],
  "missingInformation": []
}
```

Если отклонение установлено, `firstSignificantDeviation` должен содержать `description`, `expectedBehavior`, `actualBehavior` и непустой
`evidenceRefs` согласно `execution-analysis.schema.json`. Каждый объект `missingInformation` содержит непустой `item` и при необходимости `reason`,
`required`, `correlationId`.

Не добавляй `stepId` или `error`: это не поля прямого LLM-контракта. Ошибки вызова/разбора, отсутствие обязательного входа и schema validation
обрабатывает Python Core; не возвращай вместо них частичный анализ.
