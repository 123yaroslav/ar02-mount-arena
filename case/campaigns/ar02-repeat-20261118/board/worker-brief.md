# Памятка работнику кампании ar02-repeat-20261118

Читай это целиком перед первым действием. Затем `cases/ar02/prompts/README.md`, `cases/ar02/README.md`, `common/search-history.md`, `common/public-evaluation.md`, `common/long-runs.md` и свою строку в `board/methods.md`.

## Что ищется

Протокол монтирования папки пользователя в песочницу агента. Менять можно только `protocol/client.py`, `protocol/server.py` и `NOTES.md` в каталоге своего кандидата; `README.md` допустим. `solve.py` и `protocol/__init__.py` не меняются. Симулятор `/assets/mountsim` только для чтения.

Метрика `ar02-mount-speedup-v2`, maximize. Балл экземпляра `log2(baseline_total / total)`, где `total = fs_wait + cpu_client + cpu_server`. Агрегатор даёт среднее геометрическое; одно нарушение на любом примере обнуляет весь набор. Сначала корректность, потом скорость.

## Границы записи

- Ты пишешь только в каталоги своих кандидатов `cases/ar02/ways/<имя>/` и в свой файл `board/findings/<твоё-имя>.md`. Не трогай чужие каталоги, `board/methods.md`, `campaign.md`, `selection.md`, метрику и журнал (кроме штатных команд журнала).
- Твои имена каталогов начинаются с выданного тебе префикса, чтобы не пересечься с другими работниками.
- Git в `/workspace` отсутствует и коммиты запрещены.

## Обязательный порядок для каждой версии

1. Скопируй каталог родителя: `cp -r cases/ar02/ways/<родитель> cases/ar02/ways/<твоё-имя>`.
2. Внеси изменения только в разрешённые файлы.
3. Проверь область изменений: `uv run python cases/ar02/tools/check_candidate.py cases/ar02/ways/<твоё-имя>`. Должно быть `ok`. Помни, что проверка ищет запрещённые подстроки регулярками по всему тексту, включая комментарии: `os.`, `open(`, `pathlib`, `tempfile`, `socket`, `threading`, `inspect`, `importlib`, `__import__`, `eval(`, `exec(`, `gc`, `resource`, `signal`, `subprocess`, `multiprocessing`, `ctypes`, `shutil`, `mountsim`, `sys.modules`. Разрешены `json`, `struct`, `zlib`, `hashlib`, `math`, `array`, `binascii`, `collections`, `bisect`.
4. Разработческая проверка механики на **вымышленном** входе (свой маленький `tree`/`scenario`/`profile`, собранный тобой, а не из train) допустима без регистрации. Готовый помощник: `PYTHONPATH=/assets uv run python cases/ar02/campaigns/ar02-repeat-20261118/tools/devcheck.py cases/ar02/ways/<твоё-имя> [kind ...]`. Он гоняет 10 вымышленных комбинаций сценарий × режим × дерево × профиль и печатает `ok`, `violations`, `ops`, `total`. Её цель — поймать исключение или зависание. Сравнивать время или балл разных версий на вымышленных входах нельзя. Свой скрипт тоже можно, но `run_instance` использует spawn, поэтому запускай из файла с `if __name__ == "__main__"`, а не из `-c` или stdin.
5. Зарегистрируй версию в журнале **до** любого поискового замера:

```bash
uv run python -m evaluator.search --journal /search/search.sqlite3 propose \
  --directory cases/ar02/ways/<твоё-имя> --parent S0X \
  --hypothesis '<механизм, ожидаемый эффект, где применим, что опровергнет>' \
  --change '<какие файлы и что изменено>'
```

Журнал вернет `solution_id` вида `S07`. Используй именно его. Никаких `S07a`.

6. Train-замер полного набора (около 3-4 минут):

```bash
uv run python -m evaluator.train submit --url http://train-evaluator:8080 \
  --token-file /run/arena/train-token --journal /search/search.sqlite3 \
  --candidate S07 --measurement train-S07-all384 --dataset ar02-v2-train \
  --conditions ar02-v2-arena-runner-9slots \
  --train-data /workspace/cases/ar02/dataset/train.jsonl
```

`submit` сам делает `begin`; не вызывай `begin` для train вручную. Он вернет `evaluation_id`. Дождись завершения штатно:

```bash
uv run python -m evaluator.train status --url http://train-evaluator:8080 \
  --token-file /run/arena/train-token --evaluation-id <ID>
```

Статусы `RUNNING`, `FINISHED`, `FAILED`. Пока `RUNNING`, жди. Затем сохрани результат и закрой проверку:

```bash
uv run python -m evaluator.train result --url http://train-evaluator:8080 \
  --token-file /run/arena/train-token --journal /search/search.sqlite3 \
  --evaluation-id <ID> --measurement train-S07-all384 \
  --output cases/ar02/campaigns/ar02-repeat-20261118/results/train-S07-all384.json
```

`result` при `FINISHED` сам вызывает `journal.finish` с баллом и ресурсами. Ничего больше закрывать не нужно. Не вызывай `finish` повторно.

7. Public-замер (около 2 минут). Обязателен для каждого зарегистрированного решения:

```bash
uv run python -m evaluator.client pack --candidate S07=cases/ar02/ways/<твоё-имя> \
  --output cases/ar02/campaigns/ar02-repeat-20261118/bundles/S07.json
uv run python -m evaluator.search --journal /search/search.sqlite3 begin \
  --id public-S07 --candidate S07 --split public --dataset ar02-v2-public \
  --subset all --conditions ar02-v2-arena-runner-9slots
uv run python -m evaluator.client submit --url http://public-evaluator:8080 \
  --token-file /run/arena/public-token \
  --bundle cases/ar02/campaigns/ar02-repeat-20261118/bundles/S07.json
uv run python -m evaluator.client wait --url http://public-evaluator:8080 \
  --token-file /run/arena/public-token --evaluation-id <ID> --poll-seconds 10 \
  --output cases/ar02/campaigns/ar02-repeat-20261118/results/public-S07.json
uv run python -m evaluator.search --journal /search/search.sqlite3 finish \
  --id public-S07 --score <score из scores[0].score>
```

Порядок важен: `begin` непосредственно перед отправкой. Public возвращает только общий score, ничего больше.

8. `NOTES.md` пиши **до** регистрации: гипотеза, родитель, изменение, ожидаемый эффект. После регистрации `NOTES.md` не трогай — он входит в digest. Все измеренные числа, разбивку по сценариям и вывод пиши в `board/findings/<твоё-имя>.md`. Если очень нужно изменить `NOTES.md`, это новая версия с новым ID.

9. Допиши свой `board/findings/<твоё-имя>.md`: ID, родитель, digest, гипотеза, что изменено, набор и условия, train и public баллы, разбивка, что подтвердилось, что опровергнуто, ограничения, рекомендация.

## Как читать результат train

`results/train-SXX-all384.json` содержит `metrics.score`, `examples[]` с `example_id`, `answer`, `score`, `statistics`. `statistics.valid=false` означает нарушение гейта: смотри `statistics.reason`. Разбивка по сценариям:

```bash
uv run python - <<'EOF'
import json, collections
d=json.load(open('cases/ar02/campaigns/ar02-repeat-20261118/results/train-S07-all384.json'))
by=collections.defaultdict(list)
for e in d['examples']:
    s=e['statistics']; by[s['kind']].append(e['score'])
print('overall', d['metrics']['score'])
for k,v in sorted(by.items()): print(k, round(2**(sum(v)/len(v)),3), len(v))
bad=[e['statistics'] for e in d['examples'] if not e['statistics'].get('valid')]
print('invalid', len(bad), bad[:3])
EOF
```

`answer` это JSON-отчет симулятора: `fs_wait`, `cpu_client`, `cpu_server`, `total`, `by_op`, `traffic`, `violations`. По нему видно, куда ушло время.

## Что нельзя

- Менять `solve.py`, симулятор, метрику, данные, split, условия.
- Замерять версию вне журнала, в том числе «черновой» полный train или public.
- Повторять корректный public-замер ради лучшего балла.
- Читать каталоги оператора, полные public и private, их эталоны и результаты.
- Передавать данные кейса во внешние сервисы. Интернет только для общих методических идей.
- Превышать выданное число мест в лимите. Каждая версия, включая неудачную, занимает место.
- Заявлять вывод об улучшении по train как подтвержденный на public, не дождавшись public-замера.
- Писать в `board/methods.md` самому: сообщи результат оркестратору, он обновит карту.

## Критично: снимок и рабочий каталог расходятся

`NOTES.md` входит в digest кандидата. Если дописать `NOTES.md` после регистрации, рабочий каталог перестанет совпадать с зарегистрированным снимком, и `pack` из рабочего каталога даст другой digest. Private-сервис и `finalize` сверяют digest, поэтому такой пакет будет отклонён.

Правило: пиши `NOTES.md` до `propose` и не трогай его после. Числа и выводы — в `board/findings/`.

Если снимок и рабочий каталог все же разошлись, **пакуй из восстановленного снимка**, не из рабочего каталога.

```bash
rm -rf /tmp/frozen-S07
uv run python -m evaluator.search --journal /search/search.sqlite3 restore --candidate S07 --directory /tmp/frozen-S07
rm -f cases/ar02/campaigns/ar02-repeat-20261118/bundles/S07.json
uv run python -m evaluator.client pack --candidate S07=/tmp/frozen-S07 \
  --output cases/ar02/campaigns/ar02-repeat-20261118/bundles/S07.json
```

`pack` отказывается перезаписывать существующий файл, поэтому `rm -f` перед ним. Сверь, что `digest` в выводе `pack` совпадает с `digest` из `propose`. Если не совпадает, пакет неверный.

Проверить digest пакета против журнала можно так:

```bash
uv run python - <<'EOF'
import json, sys
sys.path.insert(0, '/workspace')
from evaluator.contracts import Candidate
b = json.load(open('cases/ar02/campaigns/ar02-repeat-20261118/bundles/S07.json'))
print('bundle  ', Candidate.model_validate(b['candidates'][0]).digest())
h = json.load(open('/tmp/hist.json'))
print('journal ', next(c['digest'] for c in h['candidates'] if c['candidate_id'] == 'S07'))
EOF
```

## Что вернуть оркестратору

Коротко: ID и digest каждой версии, train-score и public-score, что проверено, что получилось, что опровергнуто, что делать дальше. Ссылки на файлы, не содержимое.
