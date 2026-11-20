"""Правит описание кейса в /workspace третьей кампании. Ссылка на условия и стартовый кандидат.

python3 patch_case_readme.py <workspace>/cases/ar02/README.md
"""
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text()
pairs = [
    ("Условия основной кампании в [campaigns/ar02-main-20261112/campaign.md](campaigns/ar02-main-20261112/campaign.md).",
     "Условия кампании в [campaigns/ar02-shift-20261119/campaign.md](campaigns/ar02-shift-20261119/campaign.md)."),
    ("[ways/baseline](ways/baseline). Один запрос на каждую операцию, без кэша и без предвыборки, запись сразу на сервер. Так работает sshfs с выключенным кэшем. Он корректен по построению, и каждая оптимизация видна на кривой отдельно.",
     "[ways/classic](ways/classic). Классический протокол, кэш с уведомлениями сервера, листинг каталога с атрибутами всех записей и чтение файла до 1 МБ целиком. Баллы считаются относительно [ways/baseline](ways/baseline). Это один запрос на каждую операцию, без кэша и без предвыборки, запись сразу на сервер, так работает sshfs с выключенным кэшем."),
]
for old, new in pairs:
    if old not in s:
        raise SystemExit(f"нет строки {old[:50]!r}")
    s = s.replace(old, new)
p.write_text(s)
