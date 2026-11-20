"""Пробник обрыва связи на стороне агента.

Каждые 0,5 с читает fresh.txt через монтирование и печатает строку JSONL со временем
начала, длительностью, итогом и началом содержимого. Чтение может ждать, пока мост
переподключается, длительность это и показывает.

python outage_probe.py <точка монтирования> <секунд>
"""
import json
import os
import sys
import time

root, seconds = sys.argv[1], float(sys.argv[2])
path = os.path.join(root, "fresh.txt")
end = time.time() + seconds
while time.time() < end:
    t0 = time.time()
    try:
        with open(path) as f:
            data = f.read()
        rec = {"t": t0, "dt": time.time() - t0, "ok": True, "data": data[:40]}
    except OSError as e:
        rec = {"t": t0, "dt": time.time() - t0, "ok": False, "errno": e.errno}
    print(json.dumps(rec), flush=True)
    time.sleep(max(0.0, 0.5 - (time.time() - t0)))
