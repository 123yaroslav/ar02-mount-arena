# Проверки готовности private

## 2026-11-12 18:22 UTC, первый ход

Команда (без токена):

```bash
python -m evaluator.client search-readiness --url http://private-evaluator:8080 --token-file /run/arena/private-token --require-campaign --max-solutions 30 --finalists 4 --output-count 2 --release-id ar02-main-20261112
```

Ответ:

```json
{
  "mode": "campaign",
  "gate_enabled": true,
  "journal_ready": true,
  "max_solutions": 30,
  "finalists": 4,
  "output_count": 2,
  "evaluation_enabled": true,
  "release_id": "ar02-main-20261112"
}
```

Все поля совпадают с условиями `campaign.md`: `mode=campaign`, `gate_enabled=true`, `journal_ready=true`, `evaluation_enabled=true`, `max_solutions=30`, `finalists=4`, `output_count=2`, `release_id=ar02-main-20261112`. Проверка не открывает private-попытку.

## Состояние журнала на тот же момент

`python -m evaluator.search --journal /search/search.sqlite3 status`:

```json
{"max_solutions": 30, "stopped_at": null, "stop_reason": null, "finalization": null, "stopped": false, "proposed": 0, "remaining_proposals": 30, "running": [], "completed_measurements": 0}
```

Журнал создан оператором заранее, `proposed=0`, `remaining_proposals=30`, активных проверок нет. Новый журнал не создавался.

MLflow в кампании не используется, `common/mlflow.md` не применяется.
