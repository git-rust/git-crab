# Первый аудит GitCrab

**Код выхода 1.** Все девять шагов [scripts/audit.sh](scripts/audit.sh) запускались. Полная проверка зависимостей завершилась с ошибками, а анализ производительности сервера пришлось остановить из-за расхода памяти. Итогового числа находок `perf` нет.

База `af2c1355ad1e6240b4600281cc83356995228707` с настройками `96bd847a` в ветке `audit/anti-slop`. Rust 1.100.0, Clippy 0.1.100, RAPx 0.10.0 на отдельном nightly, cargo-deny 0.22.2 и Ruff 0.17.6. [Установка и повторный запуск](docs/AUDIT_SETUP.md).

## Результаты

| Отчёт в `audit_reports/` | Предупреждения | Ошибки | Что показал запуск |
| --- | ---: | ---: | --- |
| `check.txt` | 0 | 0 | Все цели workspace собраны для проверки |
| `clippy.txt` | 5436 | 0 | 5217 `unwrap_used`, 171 `expect_used`, 48 `panic` |
| `rapx_deslopify.txt` | 1 | 0 | 0 кандидатов. Тайм-аут перебора путей в `interop/ce-web/src/pipeline_inputs/job.rs:37`. Для этой функции проверены только константные ветви |
| `rapx_audit.txt` | 0 | 0 | В четырёх целях нет объявленных unsafe API. Пропущенных разделов `# Safety` нет |
| `rapx_perf.txt` | 0 до остановки | 1 сбой выполнения | Анализ сервера прерван. Cargo и RAPx сообщили об одном и том же сбое |
| `deny.txt` | 33 | 440 | 33 предупреждения о нескольких версиях зависимостей, 438 отклонений лицензий и две ошибки `unmaintained` |
| `ruff.txt` | 0 | 0 | Проверка из корня прошла |

**Штатные проверки.** `./scripts/check-rust` прошёл для всех четырёх пакетов. Выполнено 305 тестов, 0 падений, 473 помечены `ignored`. Серверные цели пересобраны последовательно после остановки параллельной сборки из-за расхода памяти. Прошли также 176 офлайн-тестов Python, два теста веб-инвентаря, проверка архива CE, ShellCheck и Gitleaks. В окружении нет инструментов PostgreSQL. Отдельная интеграционная серия и парное сравнение с GitLab FOSS CE 19.6.2 не проводились.

**RAPx perf.** Через 96 минут процесс анализа `forge_server` занимал 15,33 ГиБ из 16 ГиБ. Его остановили сигналом SIGTERM (`audit_reports/perf-memory.log:181`, `audit_reports/rapx_perf.txt:9`). Отдельные запуски с `-- --locked -p forge-ce-web` и `-- --locked -p forge-server --lib` завершились без предупреждений и ошибок (`audit_reports/rapx_perf_ce_web.txt:72`, `audit_reports/rapx_perf_schema.txt:20`). Они не охватывают исполняемый файл сервера.

**Clippy.** Подсчитаны диагностические сообщения без итогов Cargo. В `tests/` их 4743, в `src/` — 631, в `examples/` — 48, в `interop/` — 14. Уникальных комбинаций текста, файла, строки и столбца — 5362. В `src/` тоже есть тесты, например `src/import_ci_history/preflight.rs:1020`. Для разбора серверного кода отдельно полезны `src/ci/remote.rs:75` (блокировка кэша) и `src/access.rs:34` (разбор константного заголовка).

**Конфигурация.** `deny.toml:1` задаёт только источник RustSec. Явных правил для лицензий, дубликатов и источников пакетов нет. Без списка разрешённых лицензий полный запуск отклоняет, например, BSD-2-Clause у Inflector (`Cargo.lock:6`, `audit_reports/deny.txt:1`). Ещё две ошибки — прекращение поддержки `chrono` и `chrono-tz` (`Cargo.lock:615`, `Cargo.lock:629`). Штатный `scripts/check-dependencies:10` проверяет только advisories с `--warn unmaintained` и проходит. В `ruff.toml:4` выбраны базовые проверки синтаксиса, имён и неиспользуемых импортов и переменных. Сортировка импортов `I` и Bugbear `B` не включены. Оба конфига оставлены без изменений.

**Поиск заглушек.** В `stubs.txt` 73 совпавшие строки. Найдено 47 строк с `panic!` (43 в `tests/` и четыре в тестах под `src/`), 11 с `placeholder` и 15 с `mock`. Для `todo!`, `unimplemented!`, `FIXME` и `HACK` совпадений нет. Среди результатов есть тестовая проверка `src/ci/annotations.rs:128`, поле JSON `src/v4/members/web.rs:382` и импорт `tests/compat/ci_environment_browser.py:14`. Подтверждённых пустых реализаций среди этих строк не обнаружено.

**Unsafe.** В `unsafe.txt` 12 строк. Девять блоков Rust подтверждены синтаксически — `src/backup.rs:695`, `src/projects.rs:729`, `src/push_access.rs:86`, `src/push_access.rs:258`, `src/push_access.rs:263`, `src/push_events/publication.rs:34`, `src/push_events/publication.rs:38`, `src/review_sources.rs:637`, `src/reviews.rs:1670`. Ещё три строки содержат директиву CSP `unsafe-inline` (`src/web/stock_settings.rs:244`, `src/sessions/view.rs:63`, `src/v4/web_repository/stock_shell.rs:239`).

## Десять крупнейших файлов

Срез `af2c1355` до установки скиллов. Tree-sitter разобрал без ошибок 574 файла `src/**/*.rs` и все 480 отслеживаемых `*.py`. После удаления узлов комментариев считаются непустые строки, включая строки документации Python в кавычках. В скобках указана полная длина файла. Локальные расчёты сохранены в `audit_reports/size.txt`, `rs_lines.txt` и `py_lines.txt`.

| Rust в src/ | Код (всего) | Python | Код (всего) |
| --- | ---: | --- | ---: |
| `src/v4/graphql.rs:1` | 3671 (3995) | `deploy/test-ce-import.py:1` | 1148 (1258) |
| `src/reviews.rs:1` | 2148 (2251) | `tests/smoke.py:1` | 800 (834) |
| `src/v4/merge_requests.rs:1` | 2130 (2219) | `deploy/test-ce-runner.py:1` | 780 (841) |
| `src/import_ci_history/preflight.rs:1` | 1788 (1872) | `tools/e8/test_capacity.py:1` | 755 (843) |
| `src/ci/composition.rs:1` | 1718 (1792) | `tools/e8/test_candidate.py:1` | 736 (825) |
| `src/ci/inputs.rs:1` | 1498 (1584) | `deploy/test-ce-access.py:1` | 713 (779) |
| `src/v4/graphql/pipeline_needs.rs:1` | 1490 (1580) | `deploy/ce_access.py:1` | 676 (792) |
| `src/ci/config.rs:1` | 1389 (1459) | `deploy/test-ce-profiles.py:1` | 622 (679) |
| `src/v4/mod.rs:1` | 1338 (1400) | `tests/compat/ci_pipeline_webhooks.py:1` | 594 (652) |
| `src/v4/issues.rs:1` | 1265 (1341) | `deploy/ce_runner.py:1` | 570 (658) |

## Структура и читаемость для Rust-разработчика

**Workspace уже есть.** Сервер и `interop/ce-web` входят в общую сборку, у `interop/gitaly` и `interop/ce-work-items` отдельные манифесты и lock-файлы (`Cargo.toml:1`, `scripts/check-rust:35`). Сначала стоит сократить крупные функции внутри имеющихся модулей (`src/main.rs:1`). Для этого переносить зависимости между пакетами не требуется.

**Compose.** В корне восемь `compose.*.yaml` и базовый `compose.yaml`. Семь вариантов задействованы в CI через `.github/workflows/deploy.yml:49`. Ссылки проверены по `git grep`, включая `extends`.

| Файлы | Где используются |
| --- | --- |
| `compose.host.yaml`, `compose.host-assets.yaml` | `deploy/test-host.sh:9`, `deploy/test-host.sh:14`, `deploy/README.md:119`, `deploy/README.md:127` |
| `compose.host-trial.yaml`, `compose.host-ssh.yaml` | `deploy/test-host.sh:43`, `deploy/test-host.sh:55`, `deploy/README.md:123`, `deploy/README.md:121` |
| `compose.hub.yaml`, `compose.hub-ssh.yaml` | `deploy/test-host.sh:65`, `deploy/dockerhub.md:12`, `deploy/dockerhub.md:29` |
| `compose.ce-assets.yaml` | `compose.host-assets.yaml:4`, `.github/workflows/deploy.yml:9`, `docs/ce-assets.md:89` вместе с `compose.yaml` |
| `compose.native.yaml` | `docs/operations.md:11`, `docs/operations.md:143`, `docs/ce-assets.md:86`. В workflow и скриптах CI прямых ссылок нет. |

`compose.native.yaml:1` и `compose.yaml:1` побайтно совпадают по `cmp`. Только для первого стоит обсудить перенос в `deploy/` с сохранением старого пути и проверкой относительных путей. Перемещений нет.

**Python.** Из 78 654 строк кода 61 237 находятся в `tests/` (77,86%), 1716 в `scripts/` (2,18%), 0 в `interop/`, 4196 в `tools/` и 11 505 в `deploy/`. Итого `tests/` и `scripts/` занимают 80,04% строк или 79,63% байтов Python. Если считать `tests/` и все `test_*.py` и `test-*.py` вне него, доля составляет 88,06% строк. Примеры — стенд `tests/smoke.py:66`, инвентаризация `scripts/compat.py:31` и проверки импорта `deploy/test-ce-import.py:18`. По расположению файлов нельзя измерить смысловое дублирование. Доля 26,8% из запроса для этого коммита отдельно не подтверждалась.

## С каких пяти модулей начать ручной рефакторинг

Критерий очередности — длина самой большой функции в физических строках по дереву синтаксиса. Это оценка удобства чтения. Каждую правку стоит отдельно проверить на существующих тестах.

1. `src/v4/web_repository/stock_shell/dashboard.rs:188` — `application_with_profile`, 641 строка. Отделить выбор страницы и перенаправления от сборки навигации и HTML (`src/v4/web_repository/stock_shell/dashboard.rs:809`).
2. `src/ci/config.rs:552` — `compile`, 592 строки. Выделить проверку стадий и зависимостей задач (`src/ci/config.rs:563`, `src/ci/config.rs:1123`), сохранив порядок ошибок.
3. `src/main.rs:450` — `run`, 565 строк. Отделить запуск сервера и ожидание фоновых задач (`src/main.rs:981`) от разбора команд CLI.
4. `src/v4/mod.rs:164` — `routes`, 471 строка. Собрать маршруты файлов репозитория (`src/v4/mod.rs:587`) по образцу `templates::routes()` на `src/v4/mod.rs:171`. Сохранить порядок middleware.
5. `src/v4/web_repository/stock_shell.rs:463` — `project`, 466 строк. Разделить построение хлебных крошек и бокового меню (`src/v4/web_repository/stock_shell.rs:801`, `src/v4/web_repository/stock_shell.rs:838`), сохранив проверку видимости в `src/v4/web_repository/stock_shell.rs:498`.

## Anti-slop · after

Установлены `antislop`, `antislop-code`, `antislop-ui` и `antislop-human` версии 4.1.9. Кандидаты по R-31 имеют средний приоритет. Авторство комментариев не оценивалось. Правки возможны только после подтверждения выбранных номеров.

1. `tests/server/login_locks.rs:19` — комментарий о генерации пароля повторяет вызов UUID на следующей строке. Можно убрать.
2. `tests/server/fork_recovery.rs:391` и `tests/fork_recovery.py:120` — сократить вводное «Now the upstream advances». Оставить требование о сохранении исходной копии и пояснение смены адреса сервера.
3. `tests/server/import_file_discussions.rs:191` — вместо истории добавления поддержки описать условие теста. Предыдущий импорт содержит только ответ, повторный — также исходную заметку.
