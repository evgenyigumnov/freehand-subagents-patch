# Как устроен Microsoft FreeHand

**Проверено:** 2026-12-13. Это исследование исходников; реализация и тесты не запускались.

**Примечание о текущем проекте:** этот документ исследует upstream FreeHand. Репозиторий здесь поддерживает только standalone MCP-сервер и не содержит патчера или патчей для FreeHand.

## Область и версия

Проверены `main` на `67a968330f376e5b3791e2778caf27cd908c5781` (2026-12-11) и релизный тег `v0.1.5`, указывающий на commit `50ffa8842478ff61982d1b2b543fe8486412566c` (2026-12-09). В обоих снимках Python-версия заявлена как `0.1.5`, однако между тегом и `main` изменены 24 файла, включая `runtime/agent.py`, `runtime/providers.py`, `session.py` и `control.py` (946 добавлений, 84 удаления). Для патчинга целевой версии нужно проверять конкретный исходный снимок или хеши файлов, а не только `freehand --version`.

## Архитектура в двух словах

FreeHand устроен вокруг одного модельного цикла и минимальной поверхности инструментов. Описание продукта и системный промпт задают эту концепцию: модель получает `bash`, ведёт собственный контекст и сама выбирает стратегию. Официальный `AGENTS.md` проекта отдельно запрещает добавлять sub-agent tool. Это ограничение относится к разработке самого FreeHand; внешний патчер технически может менять установленную копию, но будет расширять намеренно урезанный runtime.

```mermaid
flowchart TD
    CLI[CLI: интерактивный / headless] --> S[session.py: создать или открыть сессию]
    WEB[freehand web] --> H[server.py: HTTP Hub и маршруты]
    H --> C[control.py: Controller и worker thread]
    C --> A[runtime/agent.py: Agent и run_turn]
    CLI --> A
    A --> P[runtime/providers.py: адаптер API провайдера]
    P --> M[модель]
    M -->|текст или tool call| P
    P --> A
    A -->|bash| SH[bash -lc в workdir сессии]
    SH --> A
    A --> D[transcript.json, log и .state]
```

### Запуск и сессия

- `src/freehand/cli.py` — точка входа для интерактивного CLI, headless-режима `-p` и подкоманд. При новом запуске создаёт сессию через `session.create`; сессию можно продолжить или ответвить.
- Сессии живут отдельно от каталога проекта в `$FREEHAND_HOME/sessions/<id>/`. В каталоге сессии хранятся `prompt.md`, `config.json`, `transcript.json`, `session.json`, журнал и файлы состояния. `config.json` задаёт `workdir`, в котором выполняются команды.
- `session.context_block` собирает начальный контекст: окружение, доверенные инструкции `AGENTS.md`/`CLAUDE.md`, описания доступных skills и сведения о MCP-серверах. Контекст проекта зависит от доверия к папке.
- `session.fork` копирует существующий транскрипт и данные сессии в новую сессию, но оставляет ту же рабочую папку. Это ветка разговора, а не готовый API для запуска агента с отдельной задачей.

### Runtime и вызов модели

- `src/freehand/runtime/agent.py` содержит класс `Agent`, модельный цикл `run_turn`, работу с транскриптом, отмену, журналирование и исполнение `bash`.
- `tool_specs()` сейчас описывает один tool — `bash`. В `run_turn` ответы провайдера разбираются на вызовы инструментов; `bash` выполняется, а неизвестное имя возвращает модели ошибку `unknown tool`.
- Bash запускается как `bash -lc` от имени пользователя FreeHand, в `workdir` конфигурации сессии. FreeHand явно предупреждает, что sandbox и запросов подтверждения нет.
- `runtime/providers.py` приводит различающиеся форматы OpenAI Responses, Anthropic Messages и OpenAI Chat Completions к общему интерфейсу. Провайдер получает список `agent.tools`, отправляет его API и нормализует ответ для общего цикла `Agent`.
- Runtime намеренно остаётся на стандартной библиотеке и совместим с Python 3.9: его также копируют в benchmark-контейнеры. Это архитектурное ограничение для изменений в runtime.

### CLI, web, desktop и интеграции

- Интерактивный терминал работает через `ui.py`; headless-запуск использует тот же `Agent` без интерактивного интерфейса.
- `freehand web` поднимает локальный HTTP-сервер в `server.py`. `Hub` получает контроллеры сессий, а `control.Controller` держит `Agent`, отправляет сообщения, запускает worker thread, транслирует события и прерывает выполнение. Сообщение может направляться в работающий цикл или ставиться в очередь, но это управление одной сессией, а не координация субагентов.
- `desktop/` — Electron-оболочка вокруг web-интерфейса; код самого агента находится в Python-пакете.
- ACP доступен через CLI-подкоманду `freehand acp` для редакторов и локальных клиентов.
- MCP не добавляет tools в список модели: MCP-серверы вызываются через `freehand mcp` из bash. Чтобы дать модели прямые `spawn/message/wait/stop`, понадобится отдельная модельная tool-схема и диспетчеризация в runtime.

## Что это означает для subagent-патча

**Подтверждено исходниками:** в штатном runtime нет дерева агентов или API управления дочерними задачами; модель получает только `bash`, а диспетчеризация находится в `Agent.run_turn`. Уже существуют отдельные директории сессий, запись/чтение транскрипта, отмена и fork, но fork наследует разговор целиком и не принимает отдельную задачу ребёнка как полноценный жизненный цикл.

**Вывод для проектирования:** минимальные точки интеграции — схема tools (`tool_specs`), диспетчеризация вызовов (`run_turn`), создание/запуск дочерней сессии и управление её результатом/отменой. Для режима `fork_context: false` начальное сообщение можно собирать из задачи и общих инструкций через имеющийся контекстный механизм; режим с полным контекстом родителя потребует явного копирования или формирования транскрипта и правил его преобразования между провайдерами. Провайдерный слой уже позволяет передавать расширенный набор tools через `agent.tools`, но протоколы и форматы ошибок нужно будет проверить для каждого адаптера.

Для общего рабочего каталога дочерним сессиям можно указать один `workdir` — это согласуется с текущей моделью сессий. Однако блокировка `session.lock` защищает отдельную сессию, а не общую папку проекта. Значит, несколько субагентов смогут одновременно менять одни файлы; orchestration-слою нужно учитывать гонки и пересечения изменений.

**Правило проекта:** `AGENTS.md` запрещает sub-agent tool и любые встроенные workflow, принимающие решения за модель. Оно важно для совместимости с upstream, но само по себе не препятствует внешнему патчу установленных файлов.

## Как устроены тесты

Тестовая стратегия офлайн: `tests/fakes.py` поднимает локальный fake Responses API, тесты сценарно задают ответы модели и проверяют реальные изменения в временной папке. `test_runtime.py` проверяет цикл, запись транскрипта и исполнение bash; `test_interactive.py` проверяет сессии, отмену и что незнакомый tool возвращает ошибку. В `AGENTS.md` также сказано не вызывать реальные API модели в тестах и покрывать тестом каждое изменение поведения. Для subagent-функций такой fake provider подходит для сценариев spawn → сообщение/ожидание → завершение/отмена без сетевых вызовов.

## Источники

Ссылки на `main` ниже зафиксированы на исследованном commit, а не на подвижную ветку.

- [README: идея и заявленная поверхность модели](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/README.md#L28-L43), [системный промпт](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/prompt.md#L1-L7).
- [AGENTS.md: структура проекта и запрет sub-agent tool](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/AGENTS.md#L30-L52).
- [CLI](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/cli.py), [runtime tools и Agent](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/runtime/agent.py#L273-L321), [цикл и диспетчеризация](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/runtime/agent.py#L1705-L1877).
- [Адаптеры провайдеров](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/runtime/providers.py), [сессии и конфигурация](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/session.py#L531-L620), [fork](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/session.py#L695-L740), [контекст проекта](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/session.py#L968-L1080).
- [Web Controller](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/control.py#L196-L250), [send/interrupt](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/control.py#L516-L565), [HTTP server](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/src/freehand/server.py#L234-L320).
- [Тесты runtime](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/tests/test_runtime.py#L1-L20), [интерактивного цикла](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/tests/test_interactive.py#L1-L110) и [fake API](https://github.com/microsoft/FreeHand/blob/67a968330f376e5b3791e2778caf27cd908c5781/tests/fakes.py).
- [Релизный тег v0.1.5 — точный исходный commit](https://github.com/microsoft/FreeHand/tree/50ffa8842478ff61982d1b2b543fe8486412566c).
