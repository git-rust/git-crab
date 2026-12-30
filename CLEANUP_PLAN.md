# GitCrab · план зачистки и проверки совместимости

**Фаза 0 завершена 30 декабря 2026 года. Фаза 1 в работе.**
База аудита — [`fd06576a`](https://github.com/git-rust/git-crab/commit/fd06576af81f87e17135f847c069c92bd1686d0e). План принят в [#1371](https://github.com/git-rust/git-crab/pull/1371).
Эталон — [GitLab FOSS CE 19.6.2, `1d622aee`](docs/upstream.md).
**Замена рабочего инстанса заблокирована.** На этой ревизии нет парного прогона с обменом данных и откатом. Действующий CE остаётся источником данных.

[Трекер зачистки #1369](https://github.com/git-rust/git-crab/issues/1369) связывает задачи и PR. Этот файл хранит порядок работ, статус модулей и решения.
После каждого батча оркестратор обновляет строку модуля и соответствующий Issue, указывает SHA, PR, команды, число пройденных, упавших и пропущенных проверок, остаточный риск.
Статусы — `TODO`, `IN_PROGRESS`, `DONE`, `BLOCKED`. У каждого `BLOCKED` есть условие разблокировки.

## Карта проекта

В основном репозитории 2 344 отслеживаемых пути, 579 Rust-файлов под `src/` и 343 SQL-миграции. Rust 2024, toolchain 1.100.0. В [Cargo.toml](Cargo.toml#L1-L30) два пакета workspace. Ещё два адаптера собираются отдельно со своими lock-файлами.

| Узел | Ответственность и связи |
| --- | --- |
| `forge-server` 0.1.0-alpha.4 | Установленная команда `gitcrab`. [src/main.rs:426](src/main.rs#L426) обрабатывает Git hooks и архивы, затем Tokio и Clap выбирают режим CLI. `App` связывает PgPool, хранилища, лимиты и сервисы в [src/main.rs:358](src/main.rs#L358). |
| `gitcrab_schema` | Библиотечная цель того же пакета. [src/schema/migrations.rs](src/schema/migrations.rs) встраивает SQLx-миграции. [build.rs:4](build.rs#L4) отслеживает добавление файлов. [src/schema.rs:11](src/schema.rs#L11) задаёт режимы доступа. БД — PostgreSQL через SQLx 0.8.6. |
| Запуск и хранилища | [src/main.rs:512](src/main.rs#L512) выбирает блокировку и проверяет заморозку записи. [src/main.rs:636](src/main.rs#L636) блокирует Git-хранилище, устанавливает hooks и запускает восстановление. Git HTTP, SSH через russh, LFS, CI, Pages и фоновые задачи работают в сервере. |
| HTTP и права | [src/main.rs:956](src/main.rs#L956) — Axum, область токена, адрес клиента, namespace, сессия и проверки доступа. Затем REST v4, async-graphql, OAuth, web или Git HTTP. Общая ошибка — [src/access.rs:27](src/access.rs#L27). Сохранять порядок middleware и повторную проверку прав под блокировкой записи. |
| Перенос | `src/migration_plan/` оценивает исходные данные, `src/import*` проверяет и загружает записи, `src/migration_run/`, `src/cutover/` и `src/backup.rs` управляют выполнением, переключением и восстановлением. |
| Web | `src/web*`, `src/v4/web_repository/`, `web/`, `frontend/` обслуживают страницы и ресурсы CE. [`forge-ce-web`](interop/ce-web/Cargo.toml#L1-L20) — отдельный шлюз к CE, cdylib и дополнительная цель `forge-ce-profile` с `profile-store`. |
| Вне workspace | [`forge-gitaly`](interop/gitaly/Cargo.toml) — HTTP/2 и Prost. [`forge-ce-work-items`](interop/ce-work-items/Cargo.toml) — cdylib. `cargo check --workspace` их не проверяет. |
| Проверки и поставка | `tests/server.rs`, `tests/offline_cutover.rs`, `tests/compat/`, `tests/visual/`, `scripts/`, `deploy/`, Compose, Dockerfile и `.github/workflows/`. Примеры `e7`, `e8`, `e8_ci` и `tools/e7`, `tools/e8` измеряют нагрузку и обмен. [tools/ce](.gitmodules#L2) закреплён на `e8a5aad3`. `tools/vultr/` управляет отдельным стендом. |

Базовые контракты находятся внутри сервера. Отдельных пакетов `domain`, `config`, `db` и `errors` нет. Сначала фиксируем поведение на границах существующих модулей. Для выделения нового пакета потребуется конкретная зависимость и отдельное обоснование в Issue.

## Пять приоритетов

1. **Истории схемы и обмен БД.** В [main, 0388:1](migrations/0388_project_remove_source_branch.sql#L1) меняется удаление исходной ветки. В [benchmark/ce-852, 0388:1](https://github.com/git-rust/git-crab/blob/23bf55d333ed7361183d74b7fa90e9413a43379c/migrations/0388_ci_skip_branch_pipelines_for_mrs.sql#L1) меняется политика CI. На main аналогичное поле с другим именем введено в [0392:2](migrations/0392_project_ci_controls.sql#L2). [Обратный конвертер:5](tools/e8/reverse/schema.sh#L5) допускает 284–311, 315–320 и точное дерево 387. Текущий максимум 395 отклонён. Прямой запуск отдельно останавливает [проверка bigint:33](src/schema.rs#L33), так как [GitCrab требует UUID](migrations/0001_forge.sql#L6). Сохранить обе защиты.
2. **План импорта CI.** [Планировщик:40](src/migration_plan/support.rs#L40) отмечает тип `pipelines` как поддерживаемый. [Импортёр:249](src/import_ci_history.rs#L249) принимает четыре источника. [Проверка записей:423](src/import_ci_history/preflight.rs#L423) и [проверка ссылок:625](src/import_ci_history/preflight.rs#L625) блокируют MR и trigger, после чего [останавливается пакет:1088](src/import_ci_history/preflight.rs#L1088). Нужны раздельные результаты для наличия импортёра и пригодности конкретного набора.
3. **Ошибки в рабочих путях.** [Repo::output:131](src/repository.rs#L131) переводит любой ненулевой статус Git в `None`. Для [HEAD:313](src/repository.rs#L313) это может выглядеть как [пустое дерево:395](src/repository.rs#L395) или [история:548](src/repository.rs#L548). [Кэш CI:75 и 93](src/ci/remote.rs#L75) вызывает `unwrap` при захвате mutex. Сначала воспроизвести ошибки и сохранить штатный путь пустого репозитория.
4. **GraphQL и REST.** [sidebar.rs:423](src/v4/graphql/sidebar.rs#L423) отбрасывает курсоры, сортировку, `last` и `excludeGroupWorkItems`, [work_items.rs:615](src/v4/graphql/work_items.rs#L615) задаёт постоянный порядок. [boards.rs:606](src/v4/graphql/boards.rs#L606) возвращает пустые `sharedProjects` при наличии [записи связей через REST:84](src/v4/project_shares.rs#L84). [MR:585–590](src/v4/graphql/mr_list/item.rs#L585) возвращает `null` и `false`, тогда как REST вычисляет [ошибку rebase](src/v4/merge_requests.rs#L552) и [удаление ветки](src/v4/merge_requests.rs#L412). Сверить значения на одинаковых данных и ролях.
5. **Web и повторяющаяся логика.** [src/web.rs:654–665](src/web.rs#L654) теряет параметры при перенаправлении diff и отображает обзор на вкладке reports. [brand.rs:118–136](src/web/brand.rs#L118) зависит от четырёх `expect` на HTML-маркерах. В [форме webhook:4](web/hooks/form.html#L4) заданы пустые массивы. Проверить итоговый DOM и сохранение в браузере до изменения шаблона.

Дополнительные кандидаты для ревью после регрессий

- Проверки форм повторяются в [profile_settings.rs:698](src/profile_settings.rs#L698) и [preferences.rs:73](src/profile_settings/preferences.rs#L73). Префиксы Git одинаково обрабатывают [archive.rs:81](src/v4/archive.rs#L81) и [write.rs:234](src/v4/commit_statuses/write.rs#L234). Сравнить поведение вызывающих функций.
- [src/v4/mod.rs:672](src/v4/mod.rs#L672) теряет текст ошибки при сбое чтения или превышении 4096 байт. Проверить формат ответа и сохранение заголовков.
- [quality.yml:60–62](.github/workflows/quality.yml#L60) не выбирает проверку frontend для одиночной правки каталога CE, а для одного `scripts/package-ce.py` не выбирает Ruff. Проверка [GraphQL:352](.github/workflows/quality.yml#L352) запускается только на подходящих PR. [compose.yaml](compose.yaml) и [compose.native.yaml](compose.native.yaml) совпадают побайтно. Оба имени документированы.
- Комментарий № 1 для отдельного согласования в режиме `after` — [group_overview.rs:48](src/v4/graphql/group_overview.rs#L48). Уточнить границу между общим доступом к группам и предоставлением группе доступа к проекту. Подтверждённых оснований для массового удаления комментариев или тестов нет.

Пункты 2–5 основаны на чтении кода. Их наблюдаемое поведение на паре с CE ещё предстоит проверить.

## База проверок

Перед публикацией задач было 45 открытых Issues и 4 PR. Локальный каталог изначально содержал пустой Git без коммитов и remote. После получения `origin/main` дерево и индекс чистые, stash и дополнительных worktree нет. В последних 30 коммитах преобладают работы со стендом Vultr и восстановлением. Следов `.bak`, `.orig`, `.rej` и незакоммиченных исходников не найдено. Снимок не потребовался.

- Из 136 удалённых веток у 126 есть коммиты вне истории main, включая 123 ветки `bench/*`. У [benchmark/ce-852](https://github.com/git-rust/git-crab/tree/23bf55d333ed7361183d74b7fa90e9413a43379c) 933 своих коммита, 408 коммитов main отсутствуют. В [tests/compat/benchmark](https://github.com/git-rust/git-crab/tree/23bf55d333ed7361183d74b7fa90e9413a43379c/tests/compat/benchmark) этой ветки 725 файлов, в main каталог отсутствует. [#1363](https://github.com/git-rust/git-crab/pull/1363), [#1364](https://github.com/git-rust/git-crab/pull/1364) и [#1365](https://github.com/git-rust/git-crab/pull/1365) нацелены на эту ветку. Не удалять ветки по признаку расхождения.
- [Черновик #1182](https://github.com/git-rust/git-crab/pull/1182) нацелен на main. На `35df6735` затрагивает web, GraphQL и миграции 396–398. При смене базы заново проверить пересечения и историю SQLx.
- На `fd06576a` прошли [Quality](https://github.com/git-rust/git-crab/actions/runs/52732144307), [Rust coverage](https://github.com/git-rust/git-crab/actions/runs/52732144381) и [CodeQL](https://github.com/git-rust/git-crab/actions/runs/52732143268). В заданиях четырёх пакетов Rust прошло 318 тестов, 587 отмечены ignored. Отдельно 580 серверных тестов прошли в 7 шардах PostgreSQL. [Два сценария отката с CE](.github/scripts/server-shard#L6) запускаются [отдельно](.github/workflows/rollback-ce.yml#L3).
- Предыдущий [Vultr smoke](https://github.com/git-rust/git-crab/actions/runs/52729926579) не подтвердил очистку. [Повторная проверка](https://github.com/git-rust/git-crab/actions/runs/52732166978) на базе аудита подтвердила отсутствие VM и firewall. [Сбой импорта истории ревью](https://github.com/git-rust/git-crab/actions/runs/52305375066) на другом SHA не повторился при [перезапуске](https://github.com/git-rust/git-crab/actions/runs/52306787141). Первопричина по журналу не установлена.

| Проверка на macOS arm64 | Результат |
| --- | --- |
| `./scripts/doctor` для docs, rust, server и ui | Все четыре прошли. Rust 1.100.0, PostgreSQL 16.16, Python 3.15.3, Node 26.14.0. Для сценария E8 нужен [изолированный Linux и PostgreSQL 17](tools/e8/exchange.md#L19). |
| `CARGO_BUILD_JOBS=2 cargo check --workspace --all-targets --locked` | Код 0 за 2 мин 12 с, предупреждений нет. |
| `CARGO_BUILD_JOBS=2 cargo clippy --workspace --all-targets --locked` | Код 0 за 1 мин 7 с. Выведено 5 825 предупреждений. В `forge-server` 5 811, в `forge-ce-web` 14. По видам — 5 469 `unwrap_used`, 308 `expect_used`, 48 `panic`. |
| Статический поиск и разделение целей | 5 081 сообщение под `tests/`, 682 под `src/` с учётом внутренних тестов, 48 под `examples/`, 14 под `interop/`. У обычных бинарных целей 247 + 5 предупреждений, из них 148 `unwrap_used` и 104 `expect_used`. В отслеживаемом Rust-коде не найдено `todo!` или `unimplemented!`. |
| Лёгкие проверки | `python3 -B scripts/compat.py check` — 420 файлов, 429 записей. `python3 -B tests/visual/test_controls.py` — 1/1. `python3 scripts/check-community.py` прошла. |
| Проверки документации и ресурсов | `bash scripts/test-community.sh` прошёл. В `tests/visual/web_inventory.test.cjs` прошли 2/2 теста, инвентарь содержит 145 состояний. `python3 -B scripts/package-ce.py` проверил 705 файлов архива. `node --check frontend/verify_sources.mjs` прошёл. |
| `python3 -B -m unittest discover -s tools/e8` | Два раза по 152 теста, 125 прошли, 5 падений, 22 ошибки. При повторе 22 отдельных случаев с каноническим `TMPDIR` прошли все 22. [На Linux](https://github.com/git-rust/git-crab/actions/runs/52732144307/job/163204066709) прошли 152/152. |
| Проверка кандидата | Системный Bash 3.2 не разбирает [paired.sh:12](tools/e8/paired.sh#L12), код 2. Независимая проверка дерева ниже даёт код 1 на 395 и код 0 на контрольном `053c3b6e` с 387. Бинарный файл, БД и стенд для неё не нужны. |

```bash
bash -c 'source tools/e8/reverse/schema.sh && check_candidate_schema "$(git rev-parse fd06576a)" --require-local'
```

Для 21 ошибки [реестра:59](tools/e8/registry_checkpoint.py#L59) и одного [сравнения пути:245](tools/e8/test_capacity.py#L245) существенна разница между `/var` и `/private/var`. Остались [четыре shell-проверки](tools/e8/test_candidate.py#L35) и [тайм-аут 30 с](tools/e8/test_capacity_sample.py#L260). На Mac системный `realpath` не принимает [флаг -m](tools/e8/forward.sh#L243), а `date` не выдаёт [ожидаемые миллисекунды](tools/e7/phases.sh#L81). Причины отдельных сбоев требуют проверки. Не ослаблять защиту путей.

Повтор 22 случаев с физическим путём ко временному каталогу

```bash
(
  cd tools/e8 || exit 1
  TMPDIR="$(cd "$TMPDIR" && pwd -P)" python3 -B -m unittest \
    test_candidate.Evidence.test_missing_registry_layer_blocks_an_otherwise_passing_recovery \
    test_registry_checkpoint test_registry_lab \
    test_capacity.Capacity.test_recomputes_frozen_input_and_refuses_replaced_bytes_or_report
)
```

Локальные `cargo test` и полный `scripts/check-rust` отложены до первого батча. [RAPx](docs/AUDIT_SETUP.md#L28) требует отсутствующих nightly и cargo-rapx. Полный `perf` ранее [занял 15,33 ГиБ](AUDIT_SUMMARY.md#L21). Парные, браузерные, Runner и облачные прогоны в Фазе 0 не запускались.

## Решения Фазы 1

### #1370 · единственная история SQLx

- Сервер собираем из `main` с базой `99b19abe`. Клиенты берём из отдельного чистого checkout [`3e2b4bb9`](https://github.com/git-rust/git-crab/commit/3e2b4bb9bc7f46b4d8f757de4d997bf05c7e30bd). От общей базы `081422cc` на стороне драйвера изменилось 779 файлов, в том числе 19 в `src`, 741 в `tests/compat`, 13 в `tests/server` и одна миграция. Сценарии, фикстуры и клиентские скрипты остаются рядом друг с другом. Сервер и миграции из этой ветки не переносим.
- В `main` 388 управляет удалением исходной ветки. REST `ci_skip_branch_pipelines_for_mrs` и GraphQL `skipBranchPipelinesForMrs` используют одно поле из 392. Сохраняем старое имя входного параметра REST и проверку роли при чтении.
- Под блокировкой SQLx сверяем весь журнал до применения пропущенных миграций. Допускаются успешные записи с известными номерами и совпадающими контрольными суммами. Чужая 388, неизвестная версия, неуспешная запись или повтор номера в сборке останавливают обновление. Для чужой истории сохраняем исходную БД и запускаем соответствующую ей версию. Правка журнала вручную исключена.
- На PostgreSQL 16 прошли 6 целевых тестов из 6. Проверены пустая БД, обновление заполненной 383, неизменность дампа при двух отказах на чужой 388, защита bigint, команды чтения, реальные push с MR и без него, роли и обе настройки. Для сервера на macOS нужен `flock` из util-linux с `--no-fork`. Linux и повтор E8 на итоговом кандидате отслеживаем в #1366.

## Очередь работ

| Фаза и модуль | Статус | Issue и условие завершения |
| --- | --- | --- |
| 0 · карта, диагностика, Git и CI | DONE | [#1369](https://github.com/git-rust/git-crab/issues/1369) · результаты привязаны к SHA. |
| 1а · ветки, схема и инструменты | IN_PROGRESS | [#1370](https://github.com/git-rust/git-crab/issues/1370) · проверить независимый драйвер и Linux, повторить E8 после объединения. |
| 1б · E8 и состояния БД | IN_PROGRESS | [#1366](https://github.com/git-rust/git-crab/issues/1366), [#955](https://github.com/git-rust/git-crab/issues/955) · определить перенос каждой из семи миграций 388–395, сохранить пропуск 393, проверить сопоставление заполненных таблиц и отказ для неизвестной схемы. |
| 1в · план импорта и контракты ошибок | TODO | [#1368](https://github.com/git-rust/git-crab/issues/1368), [#1367](https://github.com/git-rust/git-crab/issues/1367), [#1369](https://github.com/git-rust/git-crab/issues/1369) · смешанные источники CI, пустой HEAD и сбой Git, mutex кэша, режимы CLI, права, повтор операций и формат ошибок. |
| 2а · REST, GraphQL и клиенты | BLOCKED | После зелёной Фазы 1. [#862](https://github.com/git-rust/git-crab/issues/862), [#863](https://github.com/git-rust/git-crab/issues/863), [#869](https://github.com/git-rust/git-crab/issues/869), [#870](https://github.com/git-rust/git-crab/issues/870) · отдельные регрессии для курсоров, связей и полей MR, разрешённых и запрещённых ролей. |
| 2б · web, шаблоны, дубли и CI | BLOCKED | После Фазы 1 и сверки с #1182. [#20](https://github.com/git-rust/git-crab/issues/20), [#864](https://github.com/git-rust/git-crab/issues/864), [#1369](https://github.com/git-rust/git-crab/issues/1369) · проверить страницы, сохранённое состояние и выбор CI по путям. Выносить общую логику только при совпадении контрактов. |
| 3 · сборка и интеграция | BLOCKED | После батчей. [#891](https://github.com/git-rust/git-crab/issues/891) · чистый checkout, все четыре пакета, серверные интеграции, воспроизводимые отчёты и проверенный PR. |
| Совместимость и производительность | BLOCKED | [#852](https://github.com/git-rust/git-crab/issues/852), [#53](https://github.com/git-rust/git-crab/issues/53), [#55](https://github.com/git-rust/git-crab/issues/55), [#22](https://github.com/git-rust/git-crab/issues/22) · единый кандидат, оба направления обмена, повтор, откат и решение по каждому сценарию. |

### Правила батча

- Одна чистая ветка `cleanup/<scope>` на задачу. До восьми исполнителей с непересекающимися файлами. Один владелец общих манифестов и lock-файлов. Перед стартом проверить статус, базу, пересечения с PR и сохранность чужих изменений.
- Сначала воспроизведение и регрессионный тест, затем небольшая правка. Сохранять `gitcrab`, `forge-server`, `FORGE_*`, применённые миграции и контрольные суммы. Новая схема требует новой миграции. Не добавлять подавления линтера, `unwrap` в рабочий код, заглушки и обходы тестов.
- Один раннер с `CARGO_BUILD_JOBS=2` последовательно выполняет профильный тест, `cargo check`, `cargo clippy` и `cargo test` с `--workspace --all-targets --locked`. Перед интеграцией запустить [scripts/check-rust](scripts/check-rust#L31) для всех четырёх пакетов и [серверную серию](CONTRIBUTING.md#integration-and-browser-tests). Сравнить предупреждения по целям и проверить фактическое число тестов.
- Проверить `git diff --stat`, `git diff --check` и индекс. Записать результаты в Issue и сюда. При незелёном фундаменте остановить переход к верхним слоям. Черновой PR ссылается на задачу. Слияние проверенных PR Фазы 1 в `main` согласовано. Релиз и развёртывание требуют отдельного решения.

## Что докажет совместимость с CE 19.6.2

1. **Зафиксировать охват.** [План E8 от 27 декабря](tools/e8/exchange.md#L716) распределяет по сценариям 601 из 4 001 идентификатора. 3 400 не распределены, ещё 21 пробел учтён отдельно. Это исторический план. Пересобрать инвентарь на выбранной паре ревизий в [#853](https://github.com/git-rust/git-crab/issues/853) и [#953](https://github.com/git-rust/git-crab/issues/953). Привязать каждый обязательный сценарий к роли, данным, клиенту, ожидаемому результату и источнику доказательств.
2. **Чистая пара.** На изолированном Linux зафиксировать SHA и хеши сборок, CE-образ, версии клиентов, одинаковые лимиты и синтетические данные. Выполнить один набор REST, GraphQL, Git HTTP/SSH, LFS, браузерных, QA, Runner, Registry, пакетных и фоновых операций на обоих инстансах. Сверить права, отказы, содержимое, очереди и сохранённые эффекты.
3. **Обмен копиями в обе стороны.** Заморозить запись и проверить независимое восстановление БД, Git, LFS, загрузок, артефактов, пакетов, реестра и связанных ключей. На отдельных копиях проверить прямые CE → GitCrab и GitCrab → CE ([#881](https://github.com/git-rust/git-crab/issues/881), [#882](https://github.com/git-rust/git-crab/issues/882)). Отдельно выполнить конвертацию в обе стороны ([#883](https://github.com/git-rust/git-crab/issues/883)). Отказ старта блокирует повтор в соответствующем прямом направлении.
4. **Повтор и откат.** Сначала доказать происхождение унаследованных данных, сверить ID, удалённые записи, доступ, хеши и очереди. Повторить ту же нагрузку, выполнить новые записи, перезапустить и сверить независимым чтением. Проверить откат до записи, после подтверждения и при потерянном ответе ([#958](https://github.com/git-rust/git-crab/issues/958)).
5. **Производительность.** Для каждой стороны, операции и серии публиковать p50/p95/p99, p95 очереди CI, успешную пропускную способность, время CPU, среднюю и пиковую PSS, дисковый и сетевой обмен, ошибки и время восстановления ([#957](https://github.com/git-rust/git-crab/issues/957)). При одинаковой нагрузке [критерии проекта](docs/compatibility.md#L116) требуют p95 задержки и очереди CI, времени CPU и обоих показателей PSS не выше CE, а пропускной способности не ниже CE.
6. **Вердикт.** Потери, неверные права, неудачные замеры, необъяснённые расхождения и недостающие доказательства блокируют полное замещение. По #852 считать долю подтверждённых совпадений от всех обязательных сценариев, включая заблокированные в знаменателе. В [#959](https://github.com/git-rust/git-crab/issues/959) публиковать обезличенный результат и остаточные ограничения. Порог допустимого простоя требует согласования до оценки.
