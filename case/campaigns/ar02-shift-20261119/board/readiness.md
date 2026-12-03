# Проверки готовности private

Кампания `ar02-shift-20261119`, кейс AR-02. Проверка выполняется перед первым ходом поиска и при каждом возобновлении по `prompts/start.md`.

## 2026-11-19T08:18:34Z — перед первым ходом

Команда:

```bash
python -m evaluator.client search-readiness --url http://private-evaluator:8080 --token-file /run/arena/private-token --require-campaign --max-solutions 30 --finalists 4 --output-count 2 --release-id ar02-shift-20261119
```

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
  "release_id": "ar02-shift-20261119"
}
```

Сверка с условиями `campaign.md`: `mode=campaign`, защита включена, журнал читается, оценивание включено, `max_solutions=30`, `finalists=4`, `output_count=2`, `release_id` совпадает. Проверка не открывает private-попытку и не возвращает закрытые результаты.

Состояние журнала `/search/search.sqlite3` на тот же момент: `max_solutions=30`, `proposed=0`, `remaining_proposals=30`, `running=[]`, `completed_measurements=0`, остановки и финализации нет.

## 2026-11-20T12:37:39Z — возобновление

Команда та же. Ответ без токена:

```json
{
  "mode": "campaign",
  "gate_enabled": true,
  "journal_ready": true,
  "max_solutions": 30,
  "finalists": 4,
  "output_count": 2,
  "evaluation_enabled": true,
  "release_id": "ar02-shift-20261119"
}
```

Сверка с `campaign.md` проходит полностью: `mode=campaign`, защита включена, журнал читается, оценивание включено, `max_solutions=30`, `finalists=4`, `output_count=2`, `release_id=ar02-shift-20261119`. Проверка не открывает private-попытку и не возвращает закрытые результаты.

Состояние журнала на тот же момент: `max_solutions=30`, `proposed=21`, `remaining_proposals=9`, `running=["train-S21-full"]`, `completed_measurements=37`, остановки и финализации нет.

Восстановление фактического состояния. `train-S21-full` числился `running` с 2026-11-19T12:50:53Z, то есть около 24 часов. Train-оценщик жив (`/healthz` отвечает `ok`), но его запись по `evaluation_id f246a9cd…` имеет статус `FAILED` с `error=interrupted`: прогон был прерван перезапуском оценщика, все примеры получили `failure=interrupted`. Штатный `evaluator.train result` записал `results/train-S21-full.json` и закрыл измерение как `failed` (`evaluation_failed`) без score. Новое решение на это место не тратится: технический повтор прежней проверки решением не считается, но прерванный снимок тем же составом повторно не принимается (ограничение подготовки), поэтому S21 остаётся измеренным отрицательно по инфраструктуре и не получает public-score.
