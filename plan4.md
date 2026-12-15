# План 4: оставить в проекте только MCP-субагентов

> **Архивный план:** он описывает удаление старых патчей и прежнюю инструкцию миграции с patch-enabled пакета. Инструкцию миграции из активной документации убрали; текущий проект поддерживает только standalone MCP-сервер. Актуальные сведения — в [README](README.md) и [руководстве MCP](docs/mcp.md).

**Статус:** все шесть фаз и финальная проверка завершены; пользователь запросил commit и push этой реализации.
**Проверено:** 2026-12-14.
**Область:** этот репозиторий и его описание на GitHub. Не менять установленный FreeHand и не запускать команды восстановления патчей на пользовательских установках в рамках этого плана.

## Цель

Удалить из проекта поддержку и файлы патчей FreeHand. Оставить самостоятельный MCP-сервер субагентов с текущим tmux-супервизором, ясно объяснить устройство и настройку MCP, а затем обновить описание GitHub-репозитория через `gh`.

Сохранить текущие имя репозитория и имя Python-дистрибутива для совместимого обновления установок. Исполняемой командой пакета останется только `freehand-subagents-mcp`; метаданные пакета и GitHub-описание будут говорить о MCP-сервере, а не о патчах.

## Критерии готовности

1. В рабочем коде, пакете и поставляемых файлах больше нет патчера, patch manifest или патчей FreeHand. Удалена команда `freehand-subagent-patch`; `freehand-subagents-mcp` и его текущий API остаются.
2. MCP-инструменты, их схемы и поведение supervisor не меняются: `spawn_agent`, `send_message`, `wait_agent`, `stop_agent`, `list_agents`.
3. README даёт короткий путь установки и первого запуска, а отдельная документация подробно объясняет MCP, поток запросов, инструменты, параметры, жизненный цикл, ограничения и диагностику.
4. Архитектурный документ описывает только поддерживаемую MCP-систему. Инструкции предупреждают, что удаление patcher из новой версии пакета само по себе не откатывает изменения в уже пропатченной установке FreeHand.
5. Описание GitHub-репозитория изменено на `MCP server for orchestrating FreeHand subagents with isolated sessions and a tmux-backed supervisor` и подтверждено повторным чтением через `gh`.
6. Оставшиеся MCP-тесты и проверки пакета проходят. tmux E2E-сценарии запускаются только в изолированном тестовом namespace, как требуют инструкции репозитория.

## Проверенные факты и решения

- `pyproject.toml` уже публикует отдельный entry point `freehand-subagents-mcp`. Сейчас там также есть patcher-команда и описание `Standalone FreeHand subagent MCP server and optional TUI patcher`.
- Поддержка патчей находится в `patches/manifest.json`, двух файлах `patches/freehand/0.1.5/`, модулях `cli.py`, `detect.py`, `patcher.py` и тестах `test_detection.py`, `test_patcher.py`, `test_patch_payload.py`, `test_async_patch_payload.py`.
- MCP-сервер уже отделён от patcher: `server/protocol.py` реализует stdio MCP endpoint, а `ipc.py`, `tmux_service.py`, `supervisor_daemon.py` и `supervisor.py` обслуживают вызовы и процессы субагентов.
- FreeHand подключает сервер командой `freehand mcp add`; операции MCP вызываются из существующего Bash-пути FreeHand. MCP-сервер не добавляет нативные инструменты в цикл модели.
- В README и `ARCHITECTURE.md` сейчас перемешаны актуальное устройство MCP и инструкции о двух патчах. README написан на английском, поэтому новые пользовательские разделы сохранить на английском; этот внутренний план написан на русском.
- `gh repo view` вернул репозиторий `evgenyigumnov/freehand-subagents-patch` и текущее описание `Version-specific patches that add native subagent orchestration to Microsoft FreeHand`.
- Исторические `plan.md`, `plan2.md` и `plan3.md` оставить как записи о прошлой разработке. Они не входят в пакет и не являются действующей документацией настройки.

## Планируемые файлы

- **Удалить:** `patches/manifest.json` и `patches/freehand/0.1.5/freehand-subagents.patch`.
- **Удалить:** `patches/freehand/0.1.5/freehand-async-shell.patch`.
- **Удалить:** `src/freehand_subagent_patch/cli.py`, `src/freehand_subagent_patch/detect.py`, `src/freehand_subagent_patch/patcher.py`.
- **Удалить:** `tests/test_async_patch_payload.py`, `tests/test_detection.py`, `tests/test_patch_payload.py`, `tests/test_patcher.py`.
- **Изменить:** `pyproject.toml` — убрать patcher entry point и обновить описание дистрибутива; сохранить имя дистрибутива, Python-пакета и MCP entry point.
- **Изменить:** `README.md` — оставить обзор и быстрый старт, удалить инструкции по применению/восстановлению патчей; добавить ссылку на MCP-руководство и краткое предупреждение о миграции.
- **Изменить:** `ARCHITECTURE.md` — удалить patcher, patch payload, TUI и async-shell-steering секции; сохранить факты о MCP-адаптере, IPC, tmux daemon и владении процессами.
- **Создать:** `docs/mcp.md` — полное руководство по работе MCP-сервера и его настройке.
- **Создать:** `plan4.md` — этот план.

## Шаги реализации

1. **Зафиксировать безопасную миграцию с patch-enabled версии.**

   **Files:** `README.md`, `docs/mcp.md` (planned new).

   **Action:** До выпуска MCP-only версии объяснить, что патчи, уже применённые к установленному FreeHand, останутся там после обновления пакета. Пользователю, которому нужен чистый upstream FreeHand, до обновления новой версии запустить patcher из старой установки: проверить оба состояния командами `freehand-subagent-patch status subagents` и `freehand-subagent-patch status async-shell-steering`, затем восстановить активные patch ID, например `freehand-subagent-patch restore subagents async-shell-steering`. Указать, что команда восстановления доступна только в старой версии пакета и применима лишь к поддерживаемому исходному FreeHand.

   **Validation:** Сверить команды и ограничения с текущим `src/freehand_subagent_patch/cli.py` и `patcher.py`. Проверить, что документация не обещает автоматический откат при удалении patcher или обновлении пакета.

2. **Удалить patcher и оставить MCP entry point.**

   **Files:** `pyproject.toml`; удалить `patches/manifest.json`, `patches/freehand/0.1.5/freehand-subagents.patch`, `patches/freehand/0.1.5/freehand-async-shell.patch`, `src/freehand_subagent_patch/cli.py`, `src/freehand_subagent_patch/detect.py`, `src/freehand_subagent_patch/patcher.py`, `tests/test_async_patch_payload.py`, `tests/test_detection.py`, `tests/test_patch_payload.py`, `tests/test_patcher.py`.

   **Action:** Удалить два patch payload и их каталог/manifest, patcher-модули и тесты, которые проверяют патчи. Удалить `freehand-subagent-patch` из `[project.scripts]`; сохранить `freehand-subagents-mcp`. Обновить описание Python-дистрибутива. Не переименовывать дистрибутив и Python namespace в рамках этой задачи, чтобы сохранить путь обновления существующей установки.

   **Validation:** Собрать wheel и sdist командой `uv build`; проверить, что в метаданных остался только entry point `freehand-subagents-mcp`, а patch payload и patcher-модули в архивы не попали. Убедиться, что MCP-модули и `tests/test_server_*.py` остались на месте.

3. **Написать понятное MCP-руководство и упростить README.**

   **Files:** `README.md`; **planned new:** `docs/mcp.md`.

   **Action:** В README оставить назначение проекта, требования, установку и короткий Quick Start. В `docs/mcp.md` описать:

   - роли MCP host/client/server и что в этом проекте делает FreeHand, stdio-адаптер и отдельный supervisor;
   - схему потока: FreeHand → MCP по stdio → проверка `tools/call` → Unix socket → daemon в отдельном tmux server → дочерняя FreeHand-сессия;
   - отличие MCP-вызовов от нативных model tools FreeHand и от необязательного `--persistent` proxy;
   - требования (Python 3.9+, tmux 2.6+) и команды установки, регистрации, проверки tools, вызова и удаления регистрации;
   - назначение пяти tools с полями аргументов и короткими корректными JSON-примерами, включая безопасную передачу многострочного `task`;
   - конфигурацию `FREEHAND_SESSION`, `FREEHAND_HOME`, `FREEHAND_SUBAGENT_SUPERVISOR_IDLE_S`, `~/.freehand/config.json` и файлов agent definitions;
   - модель сессий, отдельные transcript/workdir, вложенные агенты, лимиты глубины/параллелизма, ожидание до 30 секунд и очереди follow-up;
   - запуск и остановку daemon, idle timeout, graceful cleanup, best-effort recovery, ограничения reboot/`SIGKILL` и использование выделенного tmux namespace;
   - миграцию с версии с патчами, troubleshooting (нет tmux, пустой `FREEHAND_SESSION`, неизвестный tool, неверный JSON, daemon/socket недоступен) и ограничения параллельной работы в общем workdir.

   В README поставить ссылки на установку, конфигурацию и архитектурное объяснение в `docs/mcp.md`. Не перегружать пользовательский поток внутренними деталями IPC, но дать ссылку на подробный разбор.

   **Validation:** Сверить все команды, переменные, аргументы и лимиты с `pyproject.toml`, `server/protocol.py`, `server/tmux_service.py`, `server/supervisor.py`, `server/agentfiles.py`, README до изменения и `ARCHITECTURE.md`. Убедиться, что примеры используют JSON object для `freehand mcp call`, а `--persistent` не указан как обязательный.

4. **Очистить архитектурный документ от удалённых компонентов.**

   **Files:** `ARCHITECTURE.md`.

   **Action:** Оставить описание MCP adapter/supervisor, IPC, dedicated tmux server, session/tree ownership, agent definitions и shutdown/recovery. Удалить разделы о patcher command, manifest, TUI patch, async shell-steering и patch application flow. Сохранить только те ограничения и исходные факты, которые относятся к поддерживаемому MCP-сервису.

   **Validation:** Сопоставить оставшееся описание с кодом `src/freehand_subagent_patch/server/`. Поискать активные ссылки на `patch-tui`, `async-shell-steering`, `patches/manifest.json` и patcher-команды в `README.md`, `ARCHITECTURE.md`, `docs/` и `pyproject.toml`; результат должен быть пустым, кроме явного legacy migration текста.

5. **Проверить MCP-пакет и существующее поведение.**

   **Files:** `pyproject.toml`, `README.md`, `ARCHITECTURE.md`, `docs/mcp.md`, оставшиеся файлы `src/freehand_subagent_patch/server/` и `tests/test_server_*.py`.

   **Action:** Запустить существующие MCP-тесты, затем полный оставшийся suite и статические проверки. Проверить собранный пакет и перечень файлов. tmux lifecycle E2E запускать только в изолированном namespace, который создаёт `tests/test_server_tmux_lifecycle.py`; не подключаться к обычному tmux server пользователя.

   **Validation:** Выполнить:

   ```bash
   PYTHONPATH=src python3 -m pytest -q tests/test_server_ipc.py tests/test_server_protocol.py tests/test_server_settings.py tests/test_server_tmux_lifecycle.py
   PYTHONPATH=src python3 -m pytest -q
   python3 -m compileall -q src/freehand_subagent_patch
   uv run --with pyflakes pyflakes src/freehand_subagent_patch
   uv build
   git diff --check
   ```

   Проверить содержимое wheel/sdist: в них есть MCP server, нет patcher-модулей и payload-файлов, а среди установленных команд — только `freehand-subagents-mcp`. Зафиксировать точные результаты и пропуски тестов.

   В этой среде прямой вызов `uv run pyflakes ...` не нашёл исполняемый файл; для проверки использован эквивалент `uv run --with pyflakes pyflakes ...`. tmux E2E уже выполнены до последующей просьбы пользователя больше не запускать tmux; повторно их не запускать.

6. **Обновить описание GitHub-репозитория через `gh`.**

   **Files:** настройки репозитория `evgenyigumnov/freehand-subagents-patch` на GitHub; локальные файлы не меняются этим шагом.

   **Action:** После готовности MCP-only кода и документации выполнить:

   ```bash
   gh repo edit evgenyigumnov/freehand-subagents-patch \
     --description "MCP server for orchestrating FreeHand subagents with isolated sessions and a tmux-backed supervisor"
   ```

   **Validation:** Прочитать описание обратно:

   ```bash
   gh repo view evgenyigumnov/freehand-subagents-patch --json nameWithOwner,url,description
   ```

   Сверить точное значение описания с критерием готовности. Не менять название/slug репозитория, topics, visibility или другие настройки.

## Итоговая проверка

Перед завершением просмотреть полный diff и проверить, что:

- изменения касаются только patcher-функциональности, MCP-документации, `pyproject.toml`, `plan4.md` и удалённого по просьбе пользователя правила из `AGENTS.md`;
- `freehand-subagents-mcp`, MCP схемы и серверные тесты сохранены;
- упоминания патчей в действующих пользовательских документах остались только в разделе миграции старых установок;
- package build, оставшиеся MCP-тесты, compileall, pyflakes и `git diff --check` завершились с нулевым кодом;
- описание GitHub прочитано обратно через `gh` и совпадает с запрошенным.

Коммит и push в рамках плана выполнять только по прямой просьбе пользователя; такая просьба дана вместе с поручением реализовать план.

## Журнал реализации

1. **Фаза 1 — завершена.** В README и `docs/mcp.md` добавлены инструкции миграции: пакетное обновление не откатывает изменения в установленном FreeHand; состояния двух patch ID нужно проверить в старой версии и восстановить только активные ID; поддерживается только FreeHand 0.1.5 из указанного Ubuntu `uv tool` снимка. `git diff --check` и `PYTHONPATH=src python3 -m freehand_subagent_patch.cli status --help` прошли.

2. **Фаза 2 — завершена.** Удалены patch manifest, оба payload, три patcher-модуля и четыре теста patcher. В `pyproject.toml` убран `freehand-subagent-patch`, описание переключено на MCP server; distribution `freehand-subagent-patch` и entry point `freehand-subagents-mcp` сохранены. `git diff --check` и проверка метаданных через `tomllib` прошли. Незакоммиченный локальный `src/freehand_subagent_patch.egg-info/` не входит в изменения.

3. **Фаза 3 — завершена.** README сокращён до требований, установки и Quick Start; в `docs/mcp.md` добавлено полное руководство по пяти tools, настройке, потоку вызовов, сессиям, lifecycle, миграции и диагностике. Проверены локальные ссылки/якоря, JSON и multiline-примеры, `git diff --check`.

4. **Фаза 4 — завершена.** `ARCHITECTURE.md` переписан для MCP-only системы: stdio adapter, IPC, выделенный tmux daemon, дерево сессий, agent definitions, ограничения и recovery. Patcher/TUI/async-shell разделы удалены. `git diff --check -- ARCHITECTURE.md` прошёл; активные patcher-ссылки остались только в migration-тексте README и `docs/mcp.md`.

5. **Фаза 5 — завершена.** MCP-набор и полный suite: по `64 passed`, exit 0 каждый; `compileall` и `git diff --check`: exit 0. `uv run pyflakes ...` завершился с кодом 2 из-за отсутствующей команды, затем `uv run --with pyflakes pyflakes ...` прошёл с кодом 0. `uv build` собрал wheel и sdist с кодом 0; в обоих MCP-модули присутствуют, forbidden entries отсутствуют, entry point только `freehand-subagents-mcp`. Артефакты `uv.lock`, `egg-info/` и `build/` восстановлены по исходному snapshot; сгенерированный `dist/` удалён.

**Дополнительная просьба пользователя:** удалено правило о запуске E2E через tmux из `AGENTS.md`; после этой просьбы tmux больше не запускать.

6. **Фаза 6 — завершена.** Выполнены `gh repo edit` и повторное чтение `gh repo view`, оба exit 0. GitHub вернул описание `MCP server for orchestrating FreeHand subagents with isolated sessions and a tmux-backed supervisor`.

**Дополнительная просьба пользователя после фаз:** установленный `freehand-ai` удалён и заново установлен как `freehand-ai 0.1.5` из upstream commit `50ffa8842478ff61982d1b2b543fe8486412566c` с `uv tool install --python 3.12 --no-cache`. `freehand --version` подтвердил `0.1.5`; метаданные установки указывают точный commit; `/subagents` и `async_shell_steering` отсутствуют в установленных файлах. Каталог `~/.freehand` с пользовательскими данными сохранён.
