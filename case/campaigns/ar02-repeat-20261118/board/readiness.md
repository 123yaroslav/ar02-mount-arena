# Проверки готовности private

## 2026-11-18T17:20:54Z (первый ход)

Команда:

```bash
python -m evaluator.client search-readiness --url http://private-evaluator:8080 \
  --token-file /run/arena/private-token --require-campaign --max-solutions 30 \
  --finalists 4 --output-count 2 --release-id ar02-repeat-20261118
```

Первый вызов голым `python` завершился `ModuleNotFoundError: No module named 'httpx'`: зависимости арены в окружении ставит `uv`. Тот же вызов через `uv run python` вернул 0.

Ответ без токена:

```json
{
  "mode": "campaign",
  "gate_enabled": true,
  "journal_ready": true,
  "max_solutions": 30,
  "finalists": 4,
  "output_count": 2,
  "evaluation_enabled": true,
  "release_id": "ar02-repeat-20261118"
}
```

Сверка с `campaign.md`: лимит 30, K=4, N=2, release `ar02-repeat-20261118` — совпадает. Проверка не открывает private-попытку.

Состояние журнала `/search/search.sqlite3` сразу после проверки: `max_solutions=30`, `proposed=0`, `remaining_proposals=30`, `running=[]`, `completed_measurements=0`, `stopped=false`, `finalization=null`. Это ожидаемое стартовое состояние.

## 2026-11-19T03:51:46Z (перед отправкой private)

Повторная проверка перед допуском, после `finalize`. Команда та же. Ответ совпал с первым полностью: `mode=campaign`, `gate_enabled=true`, `journal_ready=true`, `max_solutions=30`, `finalists=4`, `output_count=2`, `evaluation_enabled=true`, `release_id=ar02-repeat-20261118`.

Состояние журнала на этот момент: `max_solutions=30`, `proposed=30`, `remaining_proposals=0`, `running=[]`, `completed_measurements=61`, `stopped=false`, `finalization.batch_digest=8e7d48956c5842c6e0cc0d1178bc89608006be1e9047fb22fa649b053da94658`, `finalization.finalized_at=2026-11-19T03:51:38.875322+00:00`.

Пакет `finalists.json` собран из восстановленных снимков (`restore`), digest каждого сверен с журналом: S25 `62af911a…`, S24 `1d4a121c…`, S21 `656c62c9…`, S17 `847354d5…`. Отправка выполнена один раз, ответ `{"status": "running"}`.
