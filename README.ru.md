<div align="center">

<img src="web/shell/gitcrab.svg" alt="" width="128" height="128">

# GitCrab

**Git-сервер на Rust с интерфейсом GitLab CE для установки на своём оборудовании.**

<a href="https://github.com/git-rust/git-crab/releases"><img src="https://img.shields.io/github/v/release/git-rust/git-crab?include_prereleases&style=flat-square&color=bc420e" alt="Релиз"></a>
<a href="rust-toolchain.toml"><img src="https://img.shields.io/badge/Rust-2024%20edition-dea584?style=flat-square&logo=rust" alt="Rust"></a>
<img src="https://img.shields.io/badge/Linux-amd64%20%7C%20arm64-2f6f9f?style=flat-square&logo=linux&logoColor=white" alt="Linux amd64 | arm64">
<a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3da639?style=flat-square" alt="Лицензия MIT"></a>

[Запустить](#как-запустить) · [Что работает](#что-уже-работает) · [Помочь проекту](#как-помочь-проекту) · [План работ](https://github.com/git-rust/git-crab/issues/22) · [Проверки](https://github.com/git-rust/git-crab/actions/workflows/quality.yml) · [Вопросы](SUPPORT.md) · [Сообщить об уязвимости](SECURITY.md)

[English](README.md) · **Русский**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/project-dark.webp">
  <img src="docs/screenshots/project-light.webp" alt="Страница проекта: файлы, последний коммит и статус его пайплайна" width="860">
</picture>

</div>

GitCrab работает на одном узле вместе с PostgreSQL. Он поддерживает Git по HTTP и SSH, приватные проекты, группы, роли, задачи, мерж-реквесты и часть функций CI/CD. Браузер загружает страницы из [GitLab FOSS CE 19.6.2](docs/upstream.md), а на их запросы отвечает сервер на Rust.

> [!WARNING]
> **Оставьте рабочие данные на текущем сервере.** GitCrab пока в альфа-версии. Ещё предстоит проверить полный перенос данных, откат, сохранение прав доступа и производительность.
>
> В этой версии история миграций начинается с [401–403](docs/operations.md#database-requirements). Создайте новую изолированную базу данных с пустой схемой `public` и отдельное хранилище репозиториев. GitCrab откажется запускаться на базе прежних выпусков. Сохраните исходную версию, данные и [проверенные резервные копии](docs/operations.md#backup-and-restore).

## Как это выглядит

<table>
<tr>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/changes-dark.webp">
  <img src="docs/screenshots/changes-light.webp" alt="Вкладка изменений мерж-реквеста: дерево файлов и цветной дифф" width="100%">
</picture>
<br><b>Мерж-реквесты</b><br>Дифф, обсуждение строк, одобрение и слияние.
</td>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/board-dark.webp">
  <img src="docs/screenshots/board-light.webp" alt="Доска задач с колонками Open, doing и review" width="100%">
</picture>
<br><b>Доски задач</b><br>Метки, вехи и исполнители на одном экране.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/pipeline-dark.webp">
  <img src="docs/screenshots/pipeline-light.webp" alt="Граф пайплайна с этапами check, test, build и deploy" width="100%">
</picture>
<br><b>Пайплайны</b><br>Этапы из <code>.gitlab-ci.yml</code>, включая ручные задания.
</td>
<td width="50%" valign="top">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/job-dark.webp">
  <img src="docs/screenshots/job-light.webp" alt="Завершенное задание unit и его лог" width="100%">
</picture>
<br><b>Логи заданий</b><br>Лог, время работы и раннер каждого задания.
</td>
</tr>
</table>

<sub>Снимки сделаны на локальной сборке GitCrab. Люди и проекты вымышлены. Скрипт имитировал работу раннера и отправлял логи заданий. Интерфейс GitLab CE 19.6.2 распространяется под [собственной лицензией](docs/GitLab-LICENSE). GitCrab и GitLab — разные проекты.</sub>

## Что уже работает

GitCrab поддерживает часть функций GitLab CE. В средней колонке указаны возможности, которые проверяли на GitCrab для отдельных ролей и действий. В [чек-листе совместимости](docs/compatibility.md) есть ссылки на результаты тестов и перечень предстоящих сравнений с CE.

| Область | Проверено на GitCrab | Что ещё предстоит проверить |
| --- | --- | --- |
| **Git** | HTTP, SSH на отдельном порту, защищённые ветки, ключи развёртывания, права на LFS | Сравнение форков, защищённых ссылок Git и конфликтов с CE |
| **Доступ** | Группы, роли, видимость проектов, восстановление MFA, блокировка входа | Сравнение всех ролей с CE после переноса |
| **Задачи и ревью** | Задачи, внутренние заметки, доски, сниппеты, версии мерж-реквестов | Сравнение одобрений, вех, истории вики и поиска с CE |
| **CI/CD** | Подключаемые файлы, артефакты, отчеты JUnit, управление развертыванием, Pages | Полный прогон с официальным Runner на обеих системах |
| **Пакеты** | Отдельные операции NuGet, Composer и Terraform, метаданные реестра | Загрузка и скачивание через внешний реестр OCI |
| **Браузер и API** | Страницы из [списка маршрутов](tests/fixtures/ce-19.6.2/ce-web-routes.tsv), часть запросов GraphQL | Сравнение десктопа, мобильных экранов, REST и GraphQL с CE |
| **Переезд с CE** | Переносимый экспорт и [импорт части данных](docs/migration.md) | Замена работающего сервера CE **заблокирована** |

Отказоустойчивость на нескольких узлах и функции GitLab Enterprise Edition в этот релиз не входят.

## Как запустить

| Что есть под рукой | С чего начать |
| --- | --- |
| Копия репозитория, Docker Compose и OpenSSL | [Сборка с Docker Compose](#сборка-с-docker-compose) |
| Docker с Compose, amd64 или arm64 | [Запуск из Docker Hub](#запуск-из-docker-hub) |
| Debian 13 | [Архив для Linux](docs/linux.md) из [релизов на GitHub](https://github.com/git-rust/git-crab/releases) |
| Инструменты Rust | [Сборка из исходников](#сборка-из-исходников-в-linux) |

**[0.1.0-alpha.4](CHANGELOG.md)** добавляет Git по SSH, обсуждения макетов и проверки импортированной истории. Посмотрите [релиз и результаты сборки](https://github.com/git-rust/git-crab/releases/tag/v0.1.0-alpha.4) и [проверьте архивы и подписанные образы](docs/releasing.md#verify-a-download). Тег `latest` на Docker Hub может указывать на более старую сборку.

### Сборка с Docker Compose

Для новой установки задайте свободное имя проекта в `COMPOSE_PROJECT_NAME`, чтобы получить новые тома.
Один раз сгенерируйте пароль базы данных в корне репозитория.
При перезапуске совместимой версии [сохраните имя проекта и тома](docs/operations.md#keep-existing-compose-volumes),
а также значение `FORGE_DB_PASSWORD` в `.env`.

```sh
(umask 077; set -C; printf 'FORGE_DB_PASSWORD=%s\n' "$(openssl rand -hex 32)" > .env)
```

Запустите GitCrab, PostgreSQL и Caddy одной командой.

```sh
docker compose up --build -d --wait
```

[Проверьте готовность сервера и создайте первого пользователя](docs/operations.md#build-a-local-instance),
затем [войдите в GitCrab](https://localhost:3443/users/sign_in).
В [стандартной конфигурации](compose.yaml) HTTPS на порту 3443 и Git по SSH
на порту 2222 доступны только с локальной машины. Caddy выпускает сертификаты
через собственный локальный центр сертификации.

### Запуск из Docker Hub

По [инструкции для Docker Compose](deploy/dockerhub.md) запустите GitCrab и PostgreSQL с постоянными томами на Linux для amd64 или arm64. Среди [опубликованных тегов](https://hub.docker.com/r/ruthercode/gitcrab/tags) есть теги с полным идентификатором коммита.

### Сборка из исходников в Linux

Установите [нужную версию Rust](rust-toolchain.toml), Git с поддержкой `git show-ref --exists`, `flock` из util-linux с параметром `--no-fork` и PostgreSQL. Запустите PostgreSQL и выберите локальную роль с правом создавать базы данных. Выполните команды в Bash. Укажите каталог сокета PostgreSQL для вашей системы.

```sh
cargo build --locked --bin forge-server
ln -sf forge-server target/debug/gitcrab
createdb gitcrab
export DATABASE_URL='postgresql://localhost/gitcrab?host=/var/run/postgresql'
target/debug/gitcrab create-user alice
read -rs -p 'Browser password (at least 12 characters) ' password
printf '\n'
printf '%s\n' "$password" | target/debug/gitcrab set-password alice
unset password
target/debug/gitcrab serve --repos ./repositories
```

Сохраните токен, который напечатает `create-user`. Для [входа в браузере](http://127.0.0.1:3030/users/sign_in) нужен заданный пароль, а токен вводите, когда пароль спросят curl и Git. В другом терминале проверьте готовность сервера и создайте проект.

```sh
curl --fail http://127.0.0.1:3030/health/ready
curl --fail --user alice --json '{"name":"demo"}' http://127.0.0.1:3030/api/projects
git clone http://alice@127.0.0.1:3030/alice/demo.git
printf '# Demo\n' > demo/README.md
git -C demo add README.md
git -C demo -c user.name=Alice -c user.email=alice@example.test commit -m 'Initial commit'
git -C demo push -u origin HEAD:main
```

## Как помочь проекту

Посмотрите [свободные задачи для новичков](https://github.com/git-rust/git-crab/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22+no%3Aassignee) или [просьбы о помощи](https://github.com/git-rust/git-crab/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22). Если списки пусты, можно поправить инструкцию по установке или [описать воспроизводимое отличие от GitLab CE](https://github.com/git-rust/git-crab/issues/new?template=compatibility.yml).

В [руководстве для участников](CONTRIBUTING.md) описано, как подготовить первый PR. Для одной из проверок хватит Python. Соблюдайте [правила поведения](CODE_OF_CONDUCT.md).

## Документация

[Сервер на Rust](src/main.rs) включает [интерфейс GitLab CE 19.6.2](docs/ce-assets.md)
из каталога [web/](web/). В [руководстве по фронтенду](tools/frontend/README.md)
можно проследить путь запроса от компонентов Vue до обработчиков на Rust.
[Инструменты развёртывания](deploy/README.md) помогают установить GitCrab.
В [каталоге проверок](qa/) есть [оригинальные сквозные тесты GitLab](qa/gitlab_e2e/README.md)
и [отдельный стенд GitLab CE](docs/ce-web.md) для сравнения.

[GitLab CE Compatibility and Performance Benchmark](https://github.com/git-rust/git-crab-compat/tree/main/benchmark) сравнивает GitCrab и GitLab FOSS CE 19.6.2 на временных стендах. Для сравнения выполните `git submodule update --init tools/ce` из корня репозитория и следуйте инструкции в `tools/ce/benchmark/README.md`. Для сборки и запуска GitCrab подмодуль не нужен.

После установки используйте команду `gitcrab`. Цель сборки Cargo и исполняемый
файл по-прежнему называются `forge-server`. Старые параметры `FORGE_*`, имена
баз данных и записанные идентификаторы остаются в силе. GitCrab сохраняет
названия протоколов GitLab, форматы импорта, клиентские интерфейсы и сведения
об авторах исходного кода.

Подробные руководства доступны на английском языке.

- [Поддержка функций, известные пробелы и чек-лист миграции](docs/compatibility.md)
- [Эксплуатация, Compose и резервные копии](docs/operations.md)
- [Развертывание готового образа за прокси с HTTPS](deploy/README.md)
- [Репетиция миграции](docs/migration.md)
- [Сообщить о проблеме](https://github.com/git-rust/git-crab/issues/new/choose) или [о барьере доступности](ACCESSIBILITY.md)

## Лицензия

Код GitCrab распространяется по [лицензии MIT](LICENSE). У сторонних компонентов свои лицензии, они перечислены в [источниках и уведомлениях](docs/upstream.md).
