# Подготовка кампании ar02-shift-20261119

Подготовка выполнена 19.11.2026 по `prompts/prepare.md` и `common/preparation.md`. Установка, образы, пакет метрики, public и private те же, что проверены 12.11.2026 и приняты 18.11.2026. Новые здесь старт и train, их проверки записаны ниже. Существенных незакрытых пробелов нет. Поиск запускается отдельно по [start.md](start.md).

## Условия и данные

Условия кампании в [campaign.md](campaign.md). Арена ревизии `7cb90b8884a6c827698c27830d08b4b64594c1bc` от 10.11.2026. Лимит 30 предложенных решений, на private ровно 4 финалиста и ровно 2 итоговых решения, release `ar02-shift-20261119`.

| Часть | ID | Примеров | sha256 файла |
|---|---|---|---|
| train | `ar02-v2-train-b` | 384 | `749fb87bf811ef33e441b1c64441c0f6d81ce13c977c728ba70adb8e502d6b24` |
| public | `ar02-v2-public` | 192 | `b060c50ad8a9e2a72f0ea7c53004c5d5ff562375428889599783817f66994312` |
| private | `ar02-v2-private` | 288 | `40f3b9239692b16dcd227be074cd0769e68c176a95bf7a340e11d79066db1d50` |

Train сгенерирован 19.11.2026 тем же генератором с теми же параметрами, сид 20261119. Это 8 новых деревьев, ни одно не совпадает с деревьями public и private. Описание данных и `manifest.json` в `/workspace` обновлены под этот train. Входы public и private не менялись с 06.11.2026, их эталоны пересчитаны 12.11.2026.

Стартовое решение `S01` это классический протокол `cases/ar02/ways/classic`. Его `solve.py` байт в байт совпадает с baseline, проверка области изменений проходит. Эталоном метрики по-прежнему служит baseline.

## Пакет метрики

Пакет [metric/](metric), версия `ar02-mount-speedup-v2`, `kind=command`, `maximize`, агрегация `aggregation_input=report`. Файлы пакета байт в байт совпадают с пакетом, проверенным 12.11.2026, sha256 `metric.lock.json` равен `96f8f4fb4f70d643e0e413f30b17347b39b82c0ca6ab074301c7681289238a84`. Смысловые проверки это 47 тестов репозитория проекта, среди них 9 жульнических и сломанных кандидатов. Один пакет смонтирован во все три оценщика.

## Установка

| Компонент | Версия |
|---|---|
| Оценщик | `arena-evaluator:local`, `sha256:7ee3076f085e2e3b29297316a69b3279c7c7ac36a9d9a08a1200975178510b1e`, Python 3.12.16 |
| Runner | `arena-runner:local`, `sha256:05c70d4e753fd2a8efc972b7093493d7160b8e8ac271822b5797ae91f9ce3ec6` |
| Hermes | `arena-hermes:local`, `sha256:dc3cc1fba0ce01a008d3e1ed6015c3e27fa4e47213b481fee64910c3e9121f61`, upstream `86fa9e6`, Python 3.14.10 |
| Docker | Docker Desktop, сервер 28.3.2, VM 10 vCPU и 8 ГБ |
| Машина | Apple M4, macOS 26 |
| Модель | `deepseek/deepseek-v4.1-flash-1017`, `reasoning_effort=max`, провайдеры `deepinfra/fp8`, `novita/fp8`, `gmicloud/fp8` без запасных |

Сервисы поднимает скрипт оператора `deploy/services.sh`. Оценщики работают в контейнерах в сети `ar02-net`, каждый со своим состоянием, токеном и данными, с общим пулом из 9 слотов. Канонический журнал `/search/search.sqlite3` лежит на томе `ar02-search-r3` внутри Linux VM. Оценщики монтируют его только для чтения, исследователь на запись. Инициализация подтвердила `max_solutions=30`, `proposed=0`, `remaining_proposals=30`, `running=[]`.

Особенности установки описаны в ADR-0011 проекта. Файлы `slot-N.lock` созданы заранее, потому что на macOS девять потоков, создающих их одновременно, ловили ENOENT. Train-оценщик нельзя перезапускать во время проверок, потому что прерванная проверка становится `failed` навсегда для того же снимка и состава.

## Доступ исследователя

| Адрес | Назначение |
|---|---|
| `http://train-evaluator:8080` | train-измерения, отчеты симулятора по примерам |
| `http://public-evaluator:8080` | только общий public-score |
| `http://private-evaluator:8080` | readiness, прием финалистов и статус серии |
| `http://researcher-gateway:8081` | модель через scoped-доступ, ключ OpenRouter у gateway |

Submit-токены лежат в `/run/arena/{train,public,private}-token`, доступ к модели в `/run/arena/model-access.json`. Исследователь получает `/workspace` без Git, архива, других кейсов, операторских скриптов и закрытых данных, `/assets/mountsim` только для чтения и журнал. Сокета Docker, операторских каталогов, сидов public и private и ключа модели у него нет.

## Защита private

19.11.2026 в 08.16 UTC в исследовательской сети выполнена команда ниже.

```bash
python -m evaluator.client search-readiness --url http://private-evaluator:8080 --token-file /run/arena/private-token --require-campaign --max-solutions 30 --finalists 4 --output-count 2 --release-id ar02-shift-20261119
```

Ответ `mode=campaign`, `gate_enabled=true`, `journal_ready=true`, `evaluation_enabled=true`, `max_solutions=30`, `finalists=4`, `output_count=2`, `release_id=ar02-shift-20261119`. Проверка не открывает private-попытку. Оценщики смонтировали train `ar02-v2-train-b` и прежние файлы public и private, их хеши совпали с таблицей выше.

## Калибровка эталонов train

Эталоны нового train сняты тем же способом, что эталоны всех частей 12.11.2026. Скрипт оператора `deploy/calibrate.sh` в отдельном операторском контуре с журналом на томе `ar02-calibration-r3` дважды прогнал baseline на train через train-оценщик арены в условиях кампании. Новый `baseline_total` равен среднему геометрическому двух времен. Число операций и хеш итоговой папки совпали с эталонами генератора на всех 384 примерах.

| Что | Значение |
|---|---|
| Время одного прогона | около 210 с |
| Расхождение двух прогонов, общий балл | 0,65% |
| Разброс по примеру, log2 | 0,030, при RTT 1 мс 0,054 |
| Baseline относительно эталонов генератора | 0,988 |

Эталоны генератора сняты процессами хоста, в контейнерах runner baseline медленнее на 1,2%. Расхождение двух прогонов близко к public 12.11.2026, там было 0,54%. Различия кандидатов меньше 5% на public по-прежнему считаются неразличимыми, их дает разброс между деревьями. Файл с эталонами генератора оператор хранит рядом, его sha256 `e424c8c4289c281c519a8ff73b925fc778e37711c35a72645e7d70fab7514b12`.

## Запуск

```bash
deploy/workspace.sh
deploy/launch.sh
```

`launch.sh` создает отдельный учетный scope gateway и запускает контроллер `integrations.hermes.researcher` с промптом [start.md](start.md). Расход исследователя оператор переносит в журнал командой `evaluator.search research-usage` по `run_id` из `operator/researcher-r3/runs.txt`.
