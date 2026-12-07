# AR-02. Протокол монтирования workdir, выращенный на арене

Тема AR-02 из [реестра курса](https://github.com/deeppavlov/agentic-course-itmo/blob/main/projects/arena-registry.md), задание B. Взята в порядке исключения, согласовано с kudep 05.11.2026.

LLM-агент работает в удаленной песочнице, а папка пользователя смонтирована туда как рабочая директория. Каждая файловая операция агента идет по сети. При RTT 200 мс обход репозитория из 2000 файлов с наивным протоколом занимает минуты. Нужно, чтобы типовые операции агента шли быстро при любой сети и чтобы при этом не ломалась согласованность. Агент видит правки пользователя, пользователь видит правки агента, ничего не теряется.

На арене эволюционирует код протокола, то есть клиент в песочнице и сервер у пользователя. Оценка идет в симуляторе сети с виртуальным временем, поэтому у метрики нет сетевого шума, а кандидат оценивается за минуту на ноутбуке.

## Итог в одной таблице

Ускорение относительно baseline, среднее геометрическое по всем экземплярам. Baseline равен 1,0. Любое нарушение согласованности дает 0.

| | Train | Public | Private |
|---|---|---|---|
| Baseline, один запрос на операцию | 1,01 | 1,00 | около 1,00 |
| Классический протокол, кэш с уведомлениями, READDIRPLUS, файл целиком | 1,74 | 1,74 | 1,86 |
| Кандидаты r1 проверочной кампании на Opus | 0, одно нарушение | 2,2-2,4 | не допущены |
| S24, победитель основной кампании | 9,69 | 11,18 | 9,87 |
| S26, второй победитель | 9,72 | 11,24 | 9,34 |
| S25, победитель второй кампании | 6,23 | 7,04 | 6,87 |
| S30, победитель третьей кампании, старт от классического протокола | 5,04 на своем train | 5,15 | 5,94 |
| S29, второй победитель третьей кампании | 4,98 на своем train | 5,08 | 5,46 |

Baseline, классический протокол и решения трех кампаний мерил оценщик арены в условиях кампании, кандидатов r1 мерил я до арены. У третьей кампании другой train с сидом 20261119, поэтому ее train с остальными не сравнить, public и private общие для всех. Разница S24 и S26 на private почти вся в процессорном шуме на сценарии walk, разбор в [evolution.md](docs/evolution.md#переобучение-и-шум).

Цифры для симулятора v2 при 9 параллельных прогонах на одной машине. При тех же условиях повтор меняет итог на 0,1-0,8%. Смена параллельности сдвигает тяжелых по CPU кандидатов до 10%, поэтому условия замера зафиксированы, а для r1, чьи первые замеры шли при разной загрузке, дан диапазон ([ADR-0009](docs/adr/0009-cpu-time.md)). Версию v2 я сделал после проверочной кампании на Opus. Ее лучшие кандидаты опирались на детерминированную сеть и общие часы клиента и сервера, а генератор текста повторял строки чаще настоящего кода, подробности в [evolution.md](docs/evolution.md), [ADR-0007](docs/adr/0007-jitter-and-clocks.md) и [ADR-0008](docs/adr/0008-text-realism.md).

Основная кампания прошла на арене 12-13.11.2026, 30 решений за 15 часов, около 3,2 $ на модель. AUC по public 236,32, кривая и родословная в [results/main](results/main). Условия, подготовка, доска исследователя и снимки финалистов в [case/campaigns/ar02-main-20261112](case/campaigns/ar02-main-20261112), установка описана в [ADR-0011](docs/adr/0011-arena-deployment.md).

После кампании я разобрал S24 и проверил его вне симулятора ([solution.md](docs/solution.md)). Абляция показала, что балл держат снимок дерева, пачки с предвыборкой и сжатие. На Linux с настоящим FUSE и задержкой через `tc netem` чтение подтвердилось, find быстрее baseline в 49-2500 раз, grep в 7-37 раз, среднее геометрическое по всем 20 замерам 11,3. Запись через FUSE у S24 не ускоряется вовсе. Арена пропустила отложенную запись, исследователь счел ее невозможной. Мой вариант S24 с ней дает на train около 11,4 и пишет через FUSE в 17-26 раз быстрее S24. На private он не мерился. Решение упаковано в навык [skill/](skill) с командами serve, mount и bench. Агент Hermes на DeepSeek V4.1 Flash решил с навыком обе тестовые задачи за 0,005 $. 03.12 я повторил эту проверку на текущей версии с s24wb по умолчанию, обе задачи снова решены, [agent-0312](results/skill/agent-0312). Трасса его операций через монтирование показала, что настоящий агент почти только спрашивает о файлах, 97% из 68 899 операций. Проигранная в симуляторе при RTT 80 мс, она дает S24 в 883 раза быстрее baseline и в 3,8 раза быстрее классического протокола. В навык добавлено переподключение после обрыва связи, в симуляторе обрывов нет. Проверка полным обрывом на Linux показала, что клиент 18 с отдавал из буфера уже измененный файл, пока TCP не заметил обрыв. Аренда свежести через ping и pong убрала это. Проверка конфликта на Linux 03.12 нашла вторую дыру. При заминке связи короче 5 с запись агента приходила позже правки человека и затирала ее. Теперь сервер сверяет каждую запись, версия агента ложится рядом отдельным файлом ([scripts/linux_check](scripts/linux_check/README.md#конфликт-и-падение-mount)). Еще в навыке есть предел памяти на прочитанные файлы. 03.12 навык проверен по настоящему интернету. `serve` работал на арендованных серверах в Европе и в США, мост на ноутбуке. Вариант с отложенной записью быстрее протокола без памяти в 9,9 раза при задержке 176 мс и в 10,6 раза при 360 мс, S24 в 6,3 и 7,7 раза, вывод везде совпал с локальной копией ([solution.md](docs/solution.md#по-настоящему-интернету), [results/wan](results/wan/summary.json)).

07.12 навык проверен в той раскладке, для которой он сделан. Папка на ноутбуке, агент Hermes на сервере в Google Cloud, между ними 148 мс. Агент сам смонтировал папку и нашел 24 файла из 24. Обход папки быстрее протокола без памяти в 411 раз, поиск текста в 25 раз, правку с ноутбука сервер видит через 0,49 с ([демо](#демо)). Эта проверка нашла три слабых места, которых нет в симуляторе. После правки человека S24 спрашивал размер файла по сети при каждом обращении, чтение шло 1,5 с, в s24wb стало 0,5 с. Потерянное событие о правке теперь находит сверка папки. К папке из 100 тысяч файлов навык не подключался, теперь подключается за 6 с. Все три случая закрыты и покрыты тестами ([solution.md](docs/solution.md#на-настоящем-сервере)).

Вторая кампания `ar02-repeat-20261118` прошла 18-19.11.2026 в тех же условиях, это контроль разброса между запусками. 30 решений за 10,5 часа, 5,15 $. AUC по public 126,70, лучший public 7,04, private победителя S25 6,87. Арена снова нашла снимок дерева с уведомлениями и сжатие, но не крупные пачки чтений. Зато она сама нашла отложенную запись, которую первая кампания пропустила. Разбор в [evolution.md](docs/evolution.md#вторая-кампания), выгрузки в [results/repeat](results/repeat), кампания в [case/campaigns/ar02-repeat-20261118](case/campaigns/ar02-repeat-20261118).

Третья кампания `ar02-shift-20261119` это бонус B-5.3. Она стартует от классического протокола и ищет на новом train с другим сидом, public, private и метрика прежние. Прошла 19-20.11.2026, 30 решений за 8,5 часа в двух запусках. AUC по public 99,93, лучший public 5,15, private победителя S30 5,94. Описание всего дерева с уведомлениями она не нашла и развивала сверку версий, которую дал старт. Разбор в [evolution.md](docs/evolution.md#третья-кампания), выгрузки и сравнение трех кривых в [results/shift](results/shift), кампания в [case/campaigns/ar02-shift-20261119](case/campaigns/ar02-shift-20261119).

## Отчет, результаты и трейсы

| Что | Где |
|---|---|
| Отчет | разбор эволюции [evolution.md](docs/evolution.md), решение и проверки вне симулятора [solution.md](docs/solution.md), итог основной кампании [report.md](case/campaigns/ar02-main-20261112/report.md), слайды [slides-final.pdf](docs/slides-final.pdf) и текст выступления [talk-final.md](docs/talk-final.md) |
| Private | [основная кампания](results/main/private.json), [повтор](results/repeat/private.json), [третья](results/shift/private.json) |
| Журналы арены | выгрузки штатной командой арены, [основная](results/main/export.json), [повтор](results/repeat/export.json), [третья](results/shift/export.json). В каждой записи гипотеза исследователя, изменение, родители, баллы и ресурсы. Код финалистов в [finalists](case/campaigns/ar02-main-20261112/finalists) |
| Кривые и родословные | [results/main](results/main), [results/repeat](results/repeat), [results/shift](results/shift) |
| Трасса протокола | каждое сообщение S24 на примере с поиском при 80 мс, [trace-s24-t00-grep.json](results/main/trace-s24-t00-grep.json). По ней сделан слайд со сценарием по шагам |
| Трасса настоящего агента | 68 899 операций Hermes через монтирование, [mount-trace.jsonl](results/skill/agent-logs/mount-trace.jsonl), ее проигрыш в симуляторе [replay.json](results/skill/replay.json) |
| Ход агента в демо | каждый вызов инструмента и итог программной проверки, [demo-0412](results/skill/demo-0412) |
| Демо на настоящем сервере | папка на ноутбуке, агент на сервере в Google Cloud. [Видео](docs/demo-remote.mp4), [запись терминала](docs/demo-remote.cast), [замеры трех прогонов](results/skill/remote-0712/demo.jsonl), [ход агента](results/skill/remote-0712/demo-logs), [папка из 100 тысяч файлов](results/skill/remote-0712/big-folder.json) |
| Проверки вне симулятора | [Linux с FUSE](results/linux), [интернет](results/wan/summary.json), [агент Hermes](results/skill/agent-0312), шум, абляция и свежие деревья в [results/checks](results/checks) |

## Демо

### На настоящем сервере

Папка лежит на ноутбуке, агент работает на сервере в Google Cloud в Финляндии. Между ними обычный интернет, 148 мс туда и обратно. Агент Hermes на модели курса получает задачу обычным текстом, сам монтирует папку ноутбука навыком и решает ее. Ответ проверяет программа. Потом скрипт сравнивает протокол модели с протоколом без памяти по той же сети и меряет, за сколько правка доходит в обе стороны.

![Демо на настоящем сервере](docs/demo-remote.gif)

Видео целиком в [demo-remote.mp4](docs/demo-remote.mp4). Оно идет минуту, паузы ожидания сокращены, настоящее время написано в шапке кадра.

| Что мерил, прогон 07.12.2026 | Протокол без памяти | Навык |
|---|---|---|
| обход папки из 39 файлов | 18,5 с | 0,045 с |
| поиск текста по этой папке | 55,1 с | 2,19 с |
| правка на ноутбуке видна на сервере через | 1,50 с | 0,49 с |
| агент ждет свою запись | 1,01 с | 0,008 с |
| запись агента лежит на ноутбуке через | 0,93 с | 0,11 с |

Агент нашел 24 файла из 24. Часы ноутбука и сервера скрипт сверяет перед замерами, погрешность не больше 0,07 с. Три прогона подряд дали близкие числа, они в [demo.jsonl](results/skill/remote-0712/demo.jsonl).

```bash
skill/tests/remote/vm.sh up          # один раз, сервер в Google Cloud, около 0,07 $ в час, нужен gcloud
skill/tests/remote/demo.py           # все шаги, около 3 минут, задача агента стоит меньше цента
skill/tests/remote/demo.py --live    # потом править файлы самому и видеть задержку каждой правки
skill/tests/remote/demo.py --no-agent --dir ~/my/project   # своя папка, без агента и без ключа модели
skill/tests/remote/vm.sh stop        # выключить сервер
```

Сервер ходит к ноутбуку через обратный туннель SSH, наружу ноутбук ничего не открывает. Подходит и свой сервер с Linux, Docker и `/dev/fuse`, как его подключить, написано в начале [vm.sh](skill/tests/remote/vm.sh). На серверах без FUSE, например в контейнерах RunPod, папку смонтировать нельзя, там навык проверялся в обратной раскладке, см. [scripts/wan_check](scripts/wan_check/README.md).

### В Docker на одной машине

Агент Hermes на модели курса получает задачу обычным текстом, сам монтирует папку навыком и решает ее. Потом программа проверяет ответ, а человек и агент правят файлы с двух сторон. Сервер и агент работают в разных контейнерах и видят друг друга только по сети. Нужны Docker и ключ OpenRouter в `~/.ar02/openrouter.key`, прогон занимает около 2 минут и стоит меньше цента.

```bash
skill/tests/agent/demo.sh                                       # две задачи, проверка и правки в обе стороны
skill/tests/agent/demo.sh --one                                 # только первая задача и правки
OUT=results/skill/demo-0412/demo.jsonl skill/tests/agent/demo.sh   # сохранить итог проверок и ход агента
```

Образ харнеса `arena-hermes:local` собирается из интеграции арены, `docker build -f integrations/hermes/Dockerfile -t arena-hermes:local .` в ее репозитории. На macOS 26 Docker Desktop 4.44 у меня не стартует без пароля администратора, демо и проверки на Linux шли через colima.

## Материалы по требованиям курса

Где лежит ответ на каждый пункт задания B. Статус по чекпоинтам в [checkpoints.md](docs/checkpoints.md), ответы на вопросы ЧП2 простыми словами в [cp2-answers.md](docs/cp2-answers.md).

| Пункт | Что требуется | Где |
|---|---|---|
| B-0 | своя установка арены, методология арены | [ADR-0011](docs/adr/0011-arena-deployment.md), [отличия от арены](docs/arena.md#отличия-моей-установки-от-арены), скрипты оператора в [deploy/](case/campaigns/ar02-main-20261112/deploy). Вклада в арену нет, предложения в [cp2-answers.md](docs/cp2-answers.md#34-что-предлагаю-изменить) |
| B-1 | тема и согласование | AR-02 из реестра, исключение согласовано с kudep 05.11.2026 |
| B-2 | обзор домена и baseline | [domain.md](docs/domain.md), [baseline](case/ways/baseline), [классический протокол](case/ways/classic) |
| B-3 | понимание арены и smoke | [arena.md](docs/arena.md), [smoke](docs/arena.md#smoke-проверки-арены) |
| B-4 | кейс, данные, метрика, тесты, лимит, подготовка | [case/README.md](case/README.md), [данные](case/dataset/README.md), [ADR-0004](docs/adr/0004-split.md), [metric/](case/metric), [тесты с жуликами](case/metric/tests), [campaign.md](case/campaigns/ar02-main-20261112/campaign.md), [preparation.md](case/campaigns/ar02-main-20261112/preparation.md) |
| B-5.1, B-5.2 | полная кампания и журнал целиком | [ar02-main-20261112](case/campaigns/ar02-main-20261112), выгрузки журналов всех трех кампаний [основной](results/main/export.json), [повтора](results/repeat/export.json) и [третьей](results/shift/export.json) |
| B-5.3 | кампания с измененными условиями | [ar02-shift-20261119](case/campaigns/ar02-shift-20261119), [разбор](docs/evolution.md#третья-кампания), повтор как контроль разброса в [ar02-repeat-20261118](case/campaigns/ar02-repeat-20261118) |
| B-6.1 | кривая, AUC, родословная | [кривая](results/main/curve.png), [родословная](results/main/lineage.png), [разбор](docs/evolution.md#кривая-и-auc-1), сравнение трех кривых в [compare.png](results/shift/compare.png), родословные [повтора](results/repeat/lineage.png) и [третьей кампании](results/shift/lineage.png) |
| B-6.2 | главные мутации и тупики | [evolution.md](docs/evolution.md#родословная), [нули на public](docs/evolution.md#нули-на-public) |
| B-6.3 | сопоставление с доменом | [evolution.md](docs/evolution.md#сопоставление-с-доменом) |
| B-6.4 | вклад компонентов | [абляция S24](docs/solution.md#вклад-частей), [ablation-s24.json](results/checks/ablation-s24.json) |
| B-6.5 | переобучение, train, public и private | [evolution.md](docs/evolution.md#переобучение-и-шум), [свежие деревья](results/checks/fresh-trees.json) |
| B-6.6 | результат на private | [evolution.md](docs/evolution.md#private), [private.json](results/main/private.json), таблица выше |
| B-7 | экспертиза | [solution.md](docs/solution.md), проверка [на Linux](docs/solution.md#на-настоящем-linux), [по интернету](docs/solution.md#по-настоящему-интернету) и [нагрузкой агента](docs/solution.md#нагрузка-настоящего-агента) |
| B-8 | навык и проверка агентом | [SKILL.md](skill/SKILL.md), [requirements.txt](skill/requirements.txt), [тесты и задачи для агента](skill/tests/README.md), [результат агента](results/skill/agent-check.jsonl), [демо](#демо), [его прогон 04.12](results/skill/demo-0412) и [прогон на настоящем сервере 07.12](results/skill/remote-0712) |
| B-9 | рассказ | [слайды](docs/slides-final.pdf), [текст выступления](docs/talk-final.md), [план и вопросы](docs/talk.md) |

## Как это устроено

```
mountsim/           замороженный симулятор: сеть, папка пользователя, сценарии агента, проверка ответов
case/               кейс арены: задача, данные, метрика, кампания, стартовый кандидат
case/ways/baseline  стартовый кандидат: solve.py (фиксирован) и protocol/client.py, protocol/server.py
case/ways/classic   классический протокол для сравнения, в эволюции не участвует
case/ways/s24-writeback  S24 с отложенной записью, моя модификация после кампании
docs/domain.md      обзор домена и классических подходов
docs/arena.md       как устроена арена и чем моя установка от нее отличается
docs/adr/           решения по методологии, метрике, данным и изоляции
docs/evolution.md   разбор эволюции
docs/solution.md    устройство S24, абляция, проверка на Linux, что арена не нашла
docs/talk.md        план рассказа
docs/cp2-answers.md ответы на вопросы ЧП2 и что изменилось с ЧП1
docs/checkpoints.md статус по чекпоинтам и финальной защите
docs/slides-final.pdf слайды финальной защиты
docs/talk-final.md  текст выступления на финальной защите по слайдам
results/            результаты оценок, журнал проверочной кампании, проверки (шум, абляция, контейнер)
scripts/            сбор статистики репозиториев, оценка кандидата, проверка области изменений
skill/              навык workdir-mount: CLI serve, mount и bench, тесты, проверка агентом
scripts/linux_check проверка навыка на Linux с FUSE и tc netem в Docker
scripts/wan_check   проверка навыка между настоящими машинами по интернету
results/skill       проверка навыка агентом Hermes, трасса операций агента и ее проигрыш в симуляторе
results/repeat      вторая кампания, выгрузка журнала, кривые, private и сравнение с первой
results/shift       третья кампания, выгрузка журнала, кривая, родословная, private, учет токенов и сравнение трех кампаний
results/wan         замеры по интернету, сервер в Европе 176 мс и в США 360 мс
```

Один экземпляр это дерево файлов, сценарий агента и профиль сети. Деревья генерируются по распределениям, снятым с 64 открытых репозиториев GitHub на 8 языках. Сценариев шесть. Это обход дерева, grep, чтение групп соседних файлов, большой файл, серия записей и смешанная сессия с паузами LLM и правками пользователя. Профилей восемь, это RTT 1, 20, 80 и 200 мс при потерях 0 и 1%.

## Как воспроизвести

```bash
uv sync
uv run pytest                                   # 47 тестов: сеть, папка, генератор, данные, метрика, 9 жульнических и сломанных кандидатов
uv run python case/dataset/generate.py --split train --seed 1 --trees 8 --reference --out case/dataset/train.jsonl
uv run python scripts/evaluate.py --candidate case/ways/baseline --data case/dataset/train.jsonl --jobs 9 --out results/v2/baseline/train.jsonl
uv run python scripts/evaluate.py --candidate case/ways/classic --data case/dataset/train.jsonl --jobs 9 --out results/v2/classic/train.jsonl
uv run python scripts/evaluate.py --candidate results/validation-opus/candidates/r1-c2 --data case/dataset/train.jsonl --jobs 9 --out results/v2/r1-c2/train.jsonl
uv run python scripts/curve.py results/validation-opus/journal.jsonl --limit 4 --key public_v1 --valid-key valid_v1 --out results/figures/curve_validation_v1.png
uv run python scripts/ablation.py results/validation-opus/candidates/r1-c1 --trees t00,t03 --jobs 9     # абляция джиттера и часов
uv run python scripts/container_check.py case/ways/classic --ids train-t02-grep-rtt200-loss1           # запуск как в runner арены, нужен Docker
uv run python scripts/plot_results.py --out results/figures/speedup_by_kind.png "классический протокол=results/v2/classic/train.jsonl"
uv run python scripts/plot_validation.py results/validation-opus/journal.jsonl --out results/figures/validation_v1_v2.png
uv run python scripts/plot_ablation.py results/checks/ablation.jsonl --out results/figures/ablation_r1c1.png
uv run python scripts/check_candidate.py case/ways/<кандидат>
uv run python scripts/ablation_s24.py --out results/checks/ablation-s24.json                 # абляция S24 на train
uv run python case/dataset/generate.py --split train --seed 20261115 --trees 16 --reference --jobs 9 --out /tmp/fresh16.jsonl   # 16 свежих деревьев
uv run python scripts/ablation_s24.py --data /tmp/fresh16.jsonl --only full,writeback,classic --out results/checks/fresh-trees.json   # S24, s24wb и классический на них
scripts/linux_check/run.sh results/linux/check-t03.jsonl t03 "s24 s24wb baseline" "1 20 80 200"   # нужен Docker
RATE=5mbit LOSS=1 scripts/linux_check/run.sh results/linux/check-t03-slow-lease.jsonl t03 "s24 s24wb" "100"   # медленный канал
scripts/linux_check/outage.sh results/linux/outage.jsonl "s24 s24wb" 30 && python3 scripts/linux_check/outage_summary.py results/linux/outage.jsonl   # полный обрыв
uv run python scripts/wan_check/bench.py --server IP:PORT --protocol s24wb --token-file token --site eu --out results/wan/wan.jsonl   # по интернету, serve на сервере
uv run python scripts/wan_check/summary.py results/wan/wan.jsonl results/wan/summary.json > results/wan/summary.txt
uv run --with pytest pytest skill/tests -q                                                      # навык на S24 по TCP на диске, обрыв связи, аренда свежести, предел памяти и журнал записей, сверка папки, 32 теста и 2 пропуска
AR02_PROTOCOL=s24wb uv run --with pytest pytest skill/tests -q                                  # то же для s24wb, протокола по умолчанию, 34 теста
skill/tests/agent/run_agent.sh results/skill/agent-check.jsonl                                  # агент Hermes, нужны Docker и ключ OpenRouter
skill/tests/agent/demo.sh                                                                       # демо в Docker на одной машине, тот же агент с выводом каждого шага
skill/tests/remote/vm.sh up && skill/tests/remote/demo.py --out results/skill/remote-0712/demo.jsonl   # демо на настоящем сервере, нужен gcloud
skill/tests/remote/vm.sh ssh 'docker run --rm ar02-mount:local python /skill/tests/remote/big_folder.py 100000'   # папка из 100 тысяч файлов, на сервере
python3 scripts/record_cast.py docs/demo-remote.cast -- skill/tests/remote/demo.py              # запись терминала для видео
uv run python scripts/cast_to_video.py docs/demo-remote.cast docs/demo-remote.mp4 --title "Папка на ноутбуке, агент на сервере в Google Cloud" --gif docs/demo-remote.gif --max-gap 1.6 --section-pause 3   # видео из записи, нужен ffmpeg
uv run python scripts/evaluate.py --candidate case/ways/s24-writeback --data case/dataset/train.jsonl --jobs 6 --out results/checks/s24wb-train-0712.jsonl   # s24wb на train после правки 07.12
uv run python scripts/replay_agent_trace.py results/skill/agent-logs/mount-trace.jsonl results/skill/replay.json
uv run python scripts/trace_messages.py train-t00-grep-rtt80-loss1 case/campaigns/ar02-main-20261112/finalists/S24 results/main/trace-s24-t00-grep.json   # трасса сообщений S24 для слайда со сценарием
uv run python scripts/campaign_report.py --export results/main/export.json --curve results/main/curve-public.json --out results/main --train-data case/dataset/train.jsonl
uv run python scripts/campaign_report.py --export results/repeat/export.json --curve results/repeat/curve-public.json --out results/repeat --train-data case/dataset/train.jsonl
uv run python scripts/compare_campaigns.py --curve "первая кампания=results/main/curve-public.json" --curve "повтор=results/repeat/curve-public.json" --out results/repeat/compare.png
cd scripts && uv run python compare_campaigns.py --curve "основная=../results/main/curve-public.json" --curve "повтор=../results/repeat/curve-public.json" --curve "третья=../results/shift/curve-public.json" --out ../results/shift/compare.png
uv run python scripts/campaign_report.py --export results/shift/export.json --curve results/shift/curve-public.json --out /tmp/shift --train-dataset ar02-v2-train-b   # lineage.png третьей кампании
uv run python scripts/collect_repo_stats.py --per-language 8 --out mountsim/data/repo_stats.json   # нужен gh
```

Оценка пишет рядом с результатами `*.summary.json` с баллом, версией метрики, хешами данных и кандидата и расходами. Public и private генерирует оператор тем же скриптом с сидом из файла вне репозитория (`--seed-file`), public оценивается той же командой с флагом `--quiet`. В арену кейс подключается так. Каталог `mountsim/` кладется в `/assets`, `case/` копируется в `cases/ar02` репозитория арены, кандидатом служит каталог из `case/ways/`.

## Модели

Решатель и метрика работают без LLM. Модель нужна только исследователям арены. Проверочный прогон 06.11.2026 шел на Claude Opus 5.5 (`claude-opus-5-5`), потому что доступ к моделям курса выдают с пятницы. Основная кампания шла на модели курса DeepSeek V4.1 Flash, снимок `deepseek/deepseek-v4.1-flash-1017` через OpenRouter с `reasoning_effort=max`. Intelligence Index по Artificial Analysis на 12.11.2026 равен 33. Исследователи работают в харнесе Hermes из интеграции арены.
