# Как измеряется потребление ресурсов в E7

[run.sh](run.sh) собирает [измеритель](resources.rs) через `rustc` и запускает его для обеих систем. [phases.sh](phases.sh) дожидается готовности обоих измерителей и задаёт общее время старта. В простое окно длится 60 секунд. Под нагрузкой сценарий посылает обоим процессам `SIGUSR1`, когда последний клиент закончит работу. В отчёте каждой стороны есть фактическая длительность `elapsed_ms` и число снимков `samples`. Более быстрая сторона остаётся в том же окне до конца.

Нужны Linux x86-64 с доступом к `/proc`, Docker и локальный образ `ruby:3.4.10-slim-trixie`. Два временных контейнера запускают Rust-бинарник в пространствах PID и сети тестовых контейнеров CE и SSH. Измеритель подключает бинарник только для чтения. После `--cap-drop=ALL` он запрашивает `SYS_PTRACE` и `DAC_READ_SEARCH` для чтения защищённых счётчиков процессов разных пользователей и `NET_RAW` для подсчёта TCP. Используйте изолированный стенд с синтетическими данными. Наблюдатели завершаются при закрытии stdin и удаляются через `--rm`.

## Поля JSON

| Поля | Что они показывают |
|---|---|
| `cpu_ms`, `cpu_cores` | Разность `utime + stime + cutime + cstime` в `/proc/PID/stat` с переводом тиков через `getconf CLK_TCK`. Среднее число занятых ядер равно `cpu_ms / elapsed_ms`. |
| `mean_pss_bytes`, `peak_pss_bytes` | Среднее и максимум суммы PSS из `smaps_rollup` по снимкам примерно раз в секунду и на границах окна. Общий пик берётся по одновременной сумме. Короткий всплеск между снимками может не попасть в пик. |
| `disk_read_bytes`, `disk_write_bytes` | Дельты `read_bytes` и `write_bytes` из `/proc/PID/io`. Кэшированные чтения могут дать ноль. Это учёт Linux для блочного ввода-вывода. |
| `tcp_rx_bytes`, `tcp_tx_bytes` | Входящие и исходящие байты данных TCP на каждом измеряемом сервисе. Протокольные заголовки IP и TCP, UDP и обмен через Unix-сокеты исключены. |

В `services` входят деревья процессов по PID и службы Omnibus под `runsv`. Linux включает в счётчики родителя работу завершившихся дочерних процессов после `wait`. Поэтому Git, который успел запуститься и завершиться между снимками, оставляет затраты CPU и I/O в счётчиках родителя. Опрос процессов занимает время. Завершение процесса непосредственно на границе окна может сдвинуть учёт на один снимок.

## Сеть и границы измерения

- В CE и SSH-переадресаторе наблюдатель сопоставляет слушающие порты сервисам через `/proc/net/tcp{,6}` и дескрипторы процессов. Он читает длины из заголовков IPv4 и IPv6 через `AF_PACKET`, исключает повторную копию на loopback и не сохраняет содержимое пакетов. Повторно переданные сегменты входят в объём трафика. Портам, появившимся после старта, соответствие не назначается. При потере кадров измерение завершается ошибкой.
- [edge.cjs](edge.cjs) учитывает внешний TLS и SSH на входе и трафик к HTTP, SSH и Registry на выходе. Для CE внутренние счётчики приложения снимает сам наблюдатель. Сетевой обмен служб CE через Unix-сокеты может сопровождаться нулевым TCP.
- Локальные ретрансляторы `tcp` считают данные Runner через порты 18458 и 18459, а также подключения Forge к PostgreSQL через 18456 и Registry через 18457. Для Runner направление показано со стороны клиента. Ретрансляторы передают данные без расшифровки TLS. Вклад ретрансляторов в CPU и память виден в отдельной строке.
- `total` суммирует показатели сервисов. Один запрос может пройти через несколько служб и попасть в сумму на каждом переходе. Для оценки трафика на внешней границе используйте строку `proxy`. Генераторы клиентской нагрузки и два контейнера наблюдения в сумму не входят.

Для проверки подсчёта байтов на коротких TCP-соединениях, разбора заголовков и обработки сброса счётчика запустите из корня репозитория

```sh
rustc --edition 2024 --test tools/e7/resources.rs -o "$E7_RUN/resources-test"
"$E7_RUN/resources-test"
```

## Measurement boundaries

Both samplers wait for the same start time. After the idle interval or
the final client request, each finishes any sample in progress and signals
readiness for the last sample. The driver schedules that sample for both
processes at the same time. Each sampler reports its actual elapsed time.
E8 rejects the resource comparison if the windows differ by 100 ms or more.

The monotonic clock records each periodic snapshot's start in
`periodic_offsets_ms` and the start of the final barrier wait in
`periodic_ms`. The final snapshot at `elapsed_ms` contributes to `samples`
and PSS aggregates. The [capacity evaluator](../e8/capacity.md) uses the
offsets to detect duplicated or missing seconds before the barrier.

## Interrupted measurements

When either client fails during a load phase, the driver stops both resource
samplers at the same barrier. Inspect `ce-load.partial.json` and
`forge-load.partial.json` in the private results directory. A sampler that
exited unexpectedly may leave an empty file. Only a completed window gets the
ordinary filename used by the evaluator. A client failure still fails the run.

For a missing issue button, the UI sample reports `issue_button_timeout`.
`graphql_status` records the HTTP status of the latest observed
`namespaceWorkItem` response or `null` if none arrived. A successful response
alone cannot confirm that the page rendered. The sample omits the response
body. Run `bash tools/e7/test-windows.sh` and
`node --test tools/e7/ui-sample.test.cjs` to check the failure paths.
