# План 5: дать оркестратору просмотр активности субагента

**Статус:** реализация завершена; этапы 1–5 завершены.
**Проверено:** 2026-12-15.
**Область:** только MCP-сервер этого репозитория и его активная документация. В проекте не поддерживаются FreeHand-патчи. Не менять установленный FreeHand и не менять политику остановки процессов.

## Цель

Добавить MCP-инструмент `get_agent_activity`, чтобы оркестратор мог увидеть, чем занят ещё работающий ребёнок, и не останавливал его только из-за долгого ожидания. После тайм-аута `wait_agent` оркестратор должен запросить текущую активность, затем решить — ждать дальше, запросить checkpoint или остановить агента.

Инструмент наблюдает за работой и не управляет процессом. `stop_agent` остаётся отдельной явной операцией.

## Критерии готовности

1. `get_agent_activity` опубликован через MCP и доступен через текущий IPC daemon. Существующие пять tool-контрактов и их поведение не меняются.
2. Пока дочерняя сессия работает, оркестратор может получить её статус, время последнего события, текущий активный инструмент и ограниченный список недавних событий.
3. События имеют возрастающий курсор на агента. Первый запрос возвращает последний ограниченный хвост; последующие запросы могут передавать `after_seq`, чтобы получить только новые события. Ответ сообщает, если старые события уже вытеснены из ограниченного буфера.
4. Буфер и ответ ограничены по количеству и размеру. Данные событий сохраняются в существующем приватном ledger, чтобы root-daemon мог прочитать активность дочернего агента из общего дерева.
5. Сохраняются только события, нужные для наблюдения: текст, видимый пользователю, вызовы модели и начало/завершение инструментов. События `reasoning` и полные результаты инструментов не возвращаются; аргументы показываются только в ограниченном и очищенном preview.
6. Опрос активности не использует `transcript.json` как межпровайдерный API и не меняет сессию ребёнка. Неизвестные события JSON-протокола игнорируются.
7. Описание `wait_agent` и MCP-руководство подсказывают проверять `get_agent_activity` после тайм-аута и до решения об остановке.
8. E2E-сценарий с работающим fake child подтверждает, что родитель видит событие `tool_start` до завершения ребёнка, получает дальнейшие события по курсору и не получает приватный reasoning или полный вывод инструмента.

## Проверенные факты и решения

- `server/supervisor.py::_run_child()` уже читает stdout процесса дочернего `freehand -p --json` как JSON Lines. Сейчас он обрабатывает `session` и `result`, остальные события пропускает.
- Установленный в этой среде FreeHand `0.1.5` описывает `--json` как поток событий `text`, `tool_start`, `tool_end`, `context_edit` и других типов, заканчивающийся `result`. Реализация `JsonEvents` также посылает `model_call`; поток `reasoning` существует отдельно от видимого `text` и должен быть исключён.
- `transcript.json` содержит нативные для выбранного провайдера элементы и переписывается по ходу runtime. Архитектура FreeHand считает его сохраняемым разговором, а не нормализованным событийному API. Для live-просмотра предпочтителен уже имеющийся `--json` поток.
- `AgentSupervisor._snapshot()` уже возвращает статус, результат и метаданные агента. `_save_locked()` сериализует записи в общий `state.json` с существующей межпроцессной блокировкой; состояние хранится в приватном каталоге.
- MCP-схемы и вызовы описаны в `server/protocol.py`; строгий IPC allowlist находится в `server/ipc.py`. `server/supervisor_daemon.py` передаёт tool-вызовы в `_dispatch_tool()` и отдельного изменения, вероятно, не потребует.
- Тесты процесса используют локальный fake FreeHand в `tests/test_server_protocol.py`; `tests/test_server_ipc.py` проверяет независимый контракт IPC. Сетевые вызовы модели для этих сценариев не нужны.
- Выбор имени: `get_agent_activity` точнее `inspect_agent`, потому что API читает недавнюю активность с курсором, а не открывает интерактивный просмотр или полный transcript.
- Поток `text` может состоять из множества небольших delta-событий. Реализация должна объединять их и сохранять с ограниченной частотой, а также сбрасывать накопленный preview до чтения, при структурных событиях и при завершении процесса; не записывать весь state на диск на каждый токен.
- В прежнем плане зафиксирована просьба пользователя больше не запускать tmux E2E. Проверки реализации должны обходиться без `tests/test_server_tmux_lifecycle.py` и не подключаться к системному tmux.

## Предлагаемый контракт

Аргументы `get_agent_activity`:

| Аргумент | Тип | Обязательный | Значение |
| --- | --- | --- | --- |
| `agent_id` | string | Да | Идентификатор из `spawn_agent`. |
| `after_seq` | integer | Нет | Вернуть события с номером больше этого курсора; без него вернуть последний хвост. Значение должно быть неотрицательным. |
| `limit` | integer | Нет | Максимум возвращаемых событий; default 20, допустимый диапазон 1–50. |

Предлагаемая форма ответа:

```json
{
  "agent_id": "agent-0123456789ab",
  "status": "running",
  "last_activity_at": 1797350400.25,
  "current_activity": {
    "type": "tool",
    "name": "bash",
    "summary": "pytest -q tests/test_server_protocol.py",
    "started_at": 1797350390.0
  },
  "events": [
    {"seq": 8, "at": 1797350390.0, "type": "tool_start", "name": "bash",
     "summary": "pytest -q tests/test_server_protocol.py"}
  ],
  "next_seq": 8,
  "history_truncated": false
}
```

`current_activity` отражает последний незавершённый `tool_start` или начатый `model_call`, если более позднее событие не завершило/заменило его; это подсказка о работе, а не проверка здоровья процесса. `events` — нормализованные записи, не исходные JSON-строки. Каждый сохранённый text checkpoint получает новый `seq`, а `current_activity` хранит актуальный объединённый preview; так курсор не пропускает delta, объединённые между flush. Для bash допускается короткий command preview после очистки известных credential-паттернов; если безопасный preview не собрать, оставить только имя инструмента. Полный `tool_end.result`, reasoning, картинки, base64 и произвольные неизвестные поля не сохранять и не возвращать. Значения размера буфера, preview и частоты flush уточнить при реализации, удерживая общий ответ существенно меньше существующего IPC лимита в 1 MiB.

## Планируемые файлы

- `src/freehand_subagent_patch/server/supervisor.py` — нормализация событий, ограниченный журнал активности, текущая фаза/инструмент и метод чтения по курсору.
- `src/freehand_subagent_patch/server/protocol.py` — MCP-схема, допустимые аргументы, dispatch и рекомендации для `wait_agent`.
- `src/freehand_subagent_patch/server/ipc.py` — разрешить новый tool и его аргументы в строгом IPC allowlist.
- `tests/test_server_protocol.py` — fake JSON Lines события и end-to-end просмотр активности работающего ребёнка.
- `tests/test_server_ipc.py` — проверка нового IPC tool и отказа от лишних/неверных аргументов.
- `docs/mcp.md` — контракт нового tool, пример запроса и сценарий «тайм-аут → проверить активность → решить, ждать ли дальше».
- `ARCHITECTURE.md` — шестой MCP tool и поток событий от child stdout до ответа по IPC.
- `plan5.md` — этот план.

`server/supervisor_daemon.py`, `README.md` и `tests/test_server_tmux_lifecycle.py` не планируются к изменению. При реализации проверить, что dispatcher уже делегирует новый вызов через `protocol._dispatch_tool()`.

## Шаги реализации

1. **Добавить красный сценарий просмотра работающего ребёнка.**

   **Files:** `tests/test_server_protocol.py`, `tests/test_server_ipc.py`.

   **Action:** Расширить fake FreeHand-CLI сценарием, который после `session` выдаёт `model_call`, `text`, `reasoning`, `tool_start`, ждёт release-marker, затем выдаёт `tool_end` и `result`. Через настоящий MCP child запускает fake, вызывает `get_agent_activity` пока он ещё работает, проверяет статус, текущий bash-инструмент, свежие события и последующую выборку по `after_seq`. Проверить, что reasoning и полный tool result отсутствуют, неизвестный агент даёт полезную ошибку, а неверные IPC-аргументы отклоняются. API не вызывает настоящую модель. Сначала подтвердить ожидаемый RED: новый MCP tool неизвестен или отсутствует в схеме.

   **Validation:** После добавления сценариев выполнить `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py -k 'activity or inspect'`. Зафиксировать точный ожидаемый отказ до production-изменений.

   **Результат (2026-12-15):** добавлен fake child с `model_call`, `text`, приватным `reasoning`, `tool_start`, release-marker и последующими `tool_end`/`result`; добавлены MCP E2E и IPC проверки dispatch/неверных аргументов. RED подтверждён до изменения production-кода командой `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py -k 'activity or inspect'`: **3 failed, 37 deselected**. Все три отказа ожидаемые: IPC отвечает `unknown MCP tool`, неверный аргумент отклоняется как неизвестный tool, MCP-вызов возвращает `isError: true` с `unknown MCP tool.`.

2. **Захватывать и хранить нормализованную активность.**

   **Files:** `src/freehand_subagent_patch/server/supervisor.py`, `tests/test_server_protocol.py`.

   **Action:** Расширить разбор уже существующих JSON Lines. Белым списком принимать `text`, `model_call`, `tool_start` и `tool_end`; `session`/`result` оставить как сейчас. Исключить `reasoning` и неизвестные типы. Объединять text deltas в ограниченный preview; для tools хранить только name, время начала/завершения и небольшой очищенный args summary, не stdout/result. В каждой записи назначать `seq` и время приёма. Хранить ограниченное кольцо событий, `last_activity_at` и текущий незавершённый tool/model-call в поле записи агента. Сбрасывать текущее действие при terminal status. Опираться на существующий state lock/merge и ограниченную частоту сохранения, чтобы избежать записи всего ledger на каждый delta.

   **Validation:** Сначала довести unit/E2E проверки нормализации, очистки, cursor gap после вытеснения и terminal cleanup. Убедиться, что старые `spawn_agent`, `wait_agent`, `list_agents` и возвращаемый итог не меняют форму.

   **Результат (2026-12-15):** `_run_child()` передаёт в supervisor только allowlist событий; reasoning и неизвестные типы пропускаются. В ledger добавлены монотонный на агента `seq`, кольцо до 100 событий, `last_activity_at` и `current_activity`; text delta объединяются и сбрасываются не чаще одного раза в 0,5 с, при структурных событиях и при чтении. Preview текста ограничен 320 символами, команды — 240; очищаются распространённые API token/password/Bearer/key patterns. Результаты tools в activity не копируются. Terminal status очищает `current_activity` и pending text, существующий snapshot пяти tools не менялся. RED для direct supervisor-теста подтвердил отсутствие метода до реализации; после изменений `PYTHONPATH=src python3 -m pytest -q tests/test_server_protocol.py -k 'supervisor_records_normalized_activity_in_shared_ledger or supervisor_activity_cursor_reports_events_lost_from_bounded_ring'` завершился **2 passed, 26 deselected**. Проверка старых сценариев `PYTHONPATH=src python3 -m pytest -q tests/test_server_protocol.py -k 'not get_agent_activity_observes_live_child_events_without_private_payloads and not get_agent_activity_reports_cursor_gap_after_ring_eviction'` завершилась **26 passed, 2 deselected**. Полный MCP/IPC сценарий остаётся ожидаемо RED до этапа 3.

3. **Опубликовать `get_agent_activity` через MCP и IPC.**

   **Files:** `src/freehand_subagent_patch/server/protocol.py`, `src/freehand_subagent_patch/server/ipc.py`, `tests/test_server_protocol.py`, `tests/test_server_ipc.py`.

   **Action:** Добавить tool schema и валидацию `agent_id`, `after_seq`, `limit`; добавить явную ветку dispatch к новому методу `AgentSupervisor`. Добавить новый tool и allowlist полей в `IPCServer`, сохраняя текущие версии RPC/MCP протокола. Ответ должен включать status, current activity, timestamps, ограниченные events и cursor metadata. Обновить описание `wait_agent`: при истёкшем bounded wait запрашивать `get_agent_activity` перед решением об остановке. В описании нового tool явно сказать использовать его после timeout и до `stop_agent`.

   **Validation:** Повторить `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py tests/test_server_settings.py`. Все новые сценарии должны пройти; ответ должен оставаться в пределах IPC message limit и сохранять полезные ошибки неизвестного агента/аргументов.

   **Результат (2026-12-15):** добавлены MCP schema/dispatch и IPC allowlist для `agent_id`, `after_seq`, `limit`; версия MCP/IPC не менялась. `wait_agent` и новый tool рекомендуют читать активность после timeout перед явным `stop_agent`. Отрицательный TDD-прогон до production-изменений: `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py -k 'get_agent_activity_schema or get_agent_activity_rejects_invalid_arguments or wait_agent_tool or initialize_and_tools_list or ipc_dispatches_agent_activity or ipc_rejects_unexpected_agent_activity_argument'` — **11 failed, 39 deselected** из-за отсутствовавших schema/allowlist/валидации и подсказки wait. После реализации связанный прогон завершился **15 passed, 35 deselected**. Полная команда шага `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py tests/test_server_settings.py` завершилась **67 passed**; первый запуск нашёл устаревшее ожидание списка из пяти tool, оно обновлено, повторный запуск зелёный. E2E проверяет ответ до завершения fake child и размер ограниченной страницы меньше 128 KiB (IPC лимит — 1 MiB).

4. **Обновить MCP- и архитектурную документацию.**

   **Files:** `docs/mcp.md`, `ARCHITECTURE.md`.

   **Action:** В MCP-руководстве добавить таблицу аргументов и JSON-пример `get_agent_activity`, объяснить cursor/limit, bounded event tail, исключение reasoning и порядок действий после тайм-аута. В архитектуре обновить число инструментов с пяти до шести и описать поток `freehand --json` → нормализованный bounded activity ring в ledger → `get_agent_activity` через IPC. Не описывать чтение provider-native transcript как механизм live-наблюдения.

   **Validation:** Сверить инструмент, аргументы, значения лимитов, поля ответа и предупреждения об активности с реализацией и схемой. Выполнить `git diff --check`.

   **Результат (2026-12-15):** `docs/mcp.md` описывает шестой tool, параметры/cursor, bounded tail, форму ответа, ограничения private data, порядок действий после timeout и примеры вызова/ответа. `ARCHITECTURE.md` описывает путь `freehand --json` → нормализованный activity ring в shared ledger → MCP/IPC чтение, без `transcript.json`. Сверка schema/реализации/документации подтвердила лимиты 20/50/100 и preview 320/240; `git diff --check` завершился с кодом 0.

5. **Провести финальную проверку без tmux E2E.**

   **Files:** Все файлы шагов 1–4.

   **Action:** Запустить связанные MCP/IPC/settings-тесты и остальную тестовую suite без tmux lifecycle файла. Выполнить compileall и просмотреть итоговый diff. Не запускать тестовый файл tmux, не подключаться к пользовательскому tmux и не менять установленный FreeHand.

   **Validation:** Выполнить:

   ```bash
   PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py tests/test_server_settings.py
   PYTHONPATH=src python3 -m pytest -q --ignore=tests/test_server_tmux_lifecycle.py
   python3 -m compileall -q src/freehand_subagent_patch
   git diff --check
   ```

   Зафиксировать точные результаты и пропуски. tmux E2E остаётся исключённым по прежней просьбе пользователя.

   **Результат (2026-12-15):** при ревью добавлен сценарий для финального `text` delta перед `result`; до исправления он завершился RED (**1 failed, 35 deselected**), после принудительного flush на `result` и EOF — **1 passed, 35 deselected**. Финальные проверки после исправления: `PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py tests/test_server_settings.py` — **68 passed**; `PYTHONPATH=src python3 -m pytest -q --ignore=tests/test_server_tmux_lifecycle.py` — **77 passed**; `python3 -m compileall -q src/freehand_subagent_patch` — код 0; `git diff --check` — код 0. `tests/test_server_tmux_lifecycle.py` не запускался; установленный FreeHand и tmux не трогались.

## Риски и ограничения

- Связанные с активностью строки и команды могут содержать пользовательские данные или секреты. Сохранять минимальную allowlist-проекцию, ограничивать длину, редактировать распространённые credential-форматы и не хранить полные результаты инструментов. Credential redaction не является гарантией обнаружения произвольного секрета.
- Частые text delta могут вызвать лишние записи состояния. Нужны coalescing и bounded flush rate; структурные события и запрос просмотра должны сбрасывать ожидающий preview.
- Это снимок активности, а не доказательство прогресса. Модельный запрос может долго не выдавать delta; поле `last_activity_at` помогает отличить свежий поток от старого, но не определяет, завис ли процесс.
- Новый tool не должен автоматически менять или останавливать процесс. Решение остаётся за оркестратором; описание только подсказывает проверить факты до `stop_agent`.
- Формат JSON-событий берётся из CLI `--json` установленного FreeHand. При изменении его schema реализации нужно игнорировать неизвестные события и отдельно проверить совместимость поддерживаемой версии.

Коммитить изменения только по отдельной прямой просьбе пользователя.
