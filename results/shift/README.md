# Итоги третьей кампании ar02-shift-20261119

Кампания с измененными условиями для бонуса B-5.3. Старт от классического протокола, новый train с другим сидом. Public, private, метрика, модель и лимит те же, что в основной кампании. Условия в [campaign.md](../../case/campaigns/ar02-shift-20261119/campaign.md), разбор в [evolution.md](../../docs/evolution.md#третья-кампания).

| Файл | Что внутри |
|---|---|
| [curve-public.json](curve-public.json) | кривая лучшего public, выгрузка штатной командой арены `evaluator.search curve`. AUC 99,93, покрытие 30 из 30 |
| [curve.png](curve.png) | та же кривая, точки public и train каждого решения |
| [compare.png](compare.png) | три кампании на одном графике, `scripts/compare_campaigns.py` |
| [export.json](export.json) | журнал кампании целиком, выгрузка штатной командой `evaluator.search export`. Решения, родители, гипотезы, все 60 замеров |
| [solutions.md](solutions.md) | родитель, train, public и private всех 30 решений и ветка по записям исследователя. Родители и оценки сверены с журналом |
| [private.json](private.json) | private-серия четырех финалистов, разбивка по видам работы и задержке сети |
| [research-usage.json](research-usage.json) | токены и вызовы модели по двум запускам исследователя |
| [lineage.png](lineage.png) | родословная всех 30 решений по журналу, `scripts/campaign_report.py` |

Docker Desktop на машине оператора не стартует после обновления macOS. Поэтому файл журнала `search.sqlite3` я прочитал с диска Docker утилитой `debugfs` в режиме только чтения и выгрузил штатной командой арены. Целостность базы проверена, кривая из этого журнала совпала с [curve-public.json](curve-public.json) байт в байт.
