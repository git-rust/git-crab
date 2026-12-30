<div align="center">

<img src="web/shell/gitcrab.svg" alt="" width="128" height="128">

# GitCrab

**Git-сервер на Rust для своего железа, с интерфейсом GitLab CE.**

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

GitCrab работает на одном узле вместе с PostgreSQL. В нем есть Git по HTTP и SSH, приватные проекты, группы, роли, задачи, мерж-реквесты и часть CI/CD. Страницы в браузере взяты из [GitLab FOSS CE 19.6.2](docs/upstream.md), а на их запросы отвечает сервер на Rust.

> [!WARNING]
> **Рабочие данные оставьте на текущем сервере.** GitCrab пока в альфе. Полный перенос, откат, совпадение прав доступа и производительность еще надо проверить. Для знакомства возьмите отдельную базу и репозитории, которые не жалко потерять.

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

<sub>Снимки сделаны на локальной сборке GitCrab, люди и проекты вымышлены. Роль раннера сыграл скрипт, он же прислал логи заданий. Интерфейс - фронтенд GitLab CE 19.6.2 под [собственной лицензией](docs/GitLab-LICENSE). GitCrab и GitLab - разные проекты.</sub>

## Что уже работает

GitCrab покрывает часть GitLab CE. Для второй колонки есть серверные тесты на отдельные роли и действия. Ссылки на тесты и список известных пробелов лежат в [чек-листе совместимости](docs/compatibility.md) (на английском).

| Область | Работает, есть тесты | Еще не закрыто |
| --- | --- | --- |
| **Git** | HTTP, SSH на отдельном порту, защищенные ветки, ключи развертывания, права на LFS | Сравнение форков, защищенных веток и конфликтов с CE |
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
| Docker с Compose, amd64 или arm64 | [Запуск из Docker Hub](#запуск-из-docker-hub) |
| Debian 13 | [Архив для Linux](docs/linux.md) из [релизов на GitHub](https://github.com/git-rust/git-crab/releases) |
| Инструменты Rust | [Сборка из исходников](#сборка-из-исходников-в-linux) |

**[0.1.0-alpha.4](CHANGELOG.md)** добавляет Git по SSH, обсуждения макетов и проверки импортированной истории. При обновлении с alpha.3 применяются 39 миграций БД. [Заранее сделайте резервную копию](docs/operations.md#backup-and-restore). Посмотрите [релиз и результаты сборки](https://github.com/git-rust/git-crab/releases/tag/v0.1.0-alpha.4) и [проверьте архивы и подписанные образы](docs/releasing.md#verify-a-download). Тег `latest` на Docker Hub может указывать на более старую сборку.

### Запуск из Docker Hub

[Инструкция для Docker Compose](deploy/dockerhub.md) поднимает GitCrab и PostgreSQL с постоянными томами на Linux amd64 или arm64. [Опубликованные теги](https://hub.docker.com/r/ruthercode/gitcrab/tags) содержат полный идентификатор коммита.

### Сборка из исходников в Linux

Установите [нужную версию Rust](rust-toolchain.toml), Git с поддержкой `git show-ref --exists`, `flock` из util-linux с параметром `--no-fork` и PostgreSQL. Запустите PostgreSQL и возьмите локальную роль, которой можно создавать базы. Каталог сокета поправьте под свою систему.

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

[Руководство для участников](CONTRIBUTING.md) проведет через первый PR. Для одной из проверок хватит Python. Соблюдайте [правила поведения](CODE_OF_CONDUCT.md).

## Документация

[GitLab CE Compatibility and Performance Benchmark](https://github.com/git-rust/git-crab-compat/tree/main/benchmark) сравнивает GitCrab и GitLab FOSS CE 19.6.2 на временных стендах. Для сравнения выполните `git submodule update --init tools/ce` из корня репозитория и следуйте инструкции в `tools/ce/benchmark/README.md`. Для сборки и запуска GitCrab подмодуль не нужен.

Вся документация на английском.

- [Поддержка функций, известные пробелы и чек-лист миграции](docs/compatibility.md)
- [Эксплуатация, Compose и резервные копии](docs/operations.md)
- [Развертывание готового образа за прокси с HTTPS](deploy/README.md)
- [Репетиция миграции](docs/migration.md)
- [Фронтенд GitLab CE внутри GitCrab](docs/ce-assets.md) и [гид по фронтенду](frontend/README.md)
- [Сообщить о проблеме](https://github.com/git-rust/git-crab/issues/new/choose) или [о барьере доступности](ACCESSIBILITY.md)

## Лицензия

Код GitCrab распространяется по [лицензии MIT](LICENSE). У сторонних компонентов свои лицензии, они перечислены в [источниках и уведомлениях](docs/upstream.md).
