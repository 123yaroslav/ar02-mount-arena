# Итоги третьей кампании ar02-shift-20261119

Кампания с измененными условиями для бонуса B-5.3. Старт от классического протокола, новый train с другим сидом. Public, private, метрика, модель и лимит те же, что в основной кампании. Условия в [campaign.md](../../case/campaigns/ar02-shift-20261119/campaign.md), разбор в [evolution.md](../../docs/evolution.md#третья-кампания).

| Файл | Что внутри |
|---|---|
| [curve-public.json](curve-public.json) | кривая лучшего public, выгрузка штатной командой арены `evaluator.search curve`. AUC 99,93, покрытие 30 из 30 |
| [curve.png](curve.png) | та же кривая, точки public и train каждого решения |
| [compare.png](compare.png) | три кампании на одном графике, `scripts/compare_campaigns.py` |
| [solutions.md](solutions.md) | train, public и private всех 30 решений по записям исследователя и private-серии |
| [private.json](private.json) | private-серия четырех финалистов, разбивка по видам работы и задержке сети |
| [research-usage.json](research-usage.json) | токены и вызовы модели по двум запускам исследователя |

Полная выгрузка журнала и картинка родословной будут добавлены после восстановления Docker на машине оператора, журнал лежит на томе `ar02-search-r3`. Родители решений есть в журнале, в таблице выше их нет.
