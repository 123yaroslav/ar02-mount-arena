"""Сводка замеров по интернету. Задержку сети считает по протоколу без памяти на обходе
папки, там каждое действие это ровно один запрос туда и обратно.

summary.py results/wan/wan.jsonl
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

rows = [json.loads(line) for line in open(sys.argv[1])]
last = {}
for r in rows:
    last[(r["site"], r["protocol"], r["phase"])] = r  # повторный прогон заменяет прежний
sites = sorted({k[0] for k in last})
protos = [p for p in ("baseline", "s24", "s24wb") if any(k[1] == p for k in last)]
phases = ["walk", "grep", "small_reads", "big_file", "writes"]
out = {"sites": {}}
for site in sites:
    base_walk = last.get((site, "baseline", "walk"))
    rtt = base_walk["seconds"] / base_walk["messages_out"] * 1000 if base_walk else None
    table = defaultdict(dict)
    for p in protos:
        for ph in phases:
            r = last.get((site, p, ph))
            if r:
                table[ph][p] = {"seconds": r["seconds"], "match": r["match"], "messages": r["messages_out"]}
    speed = {}
    for ph in phases:
        b = table[ph].get("baseline")
        for p in protos:
            if p != "baseline" and b and p in table[ph]:
                speed.setdefault(p, {})[ph] = round(b["seconds"] / max(table[ph][p]["seconds"], 1e-3), 1)
    geo = {p: round(math.exp(sum(math.log(v) for v in s.values()) / len(s)), 1) for p, s in speed.items() if s}
    out["sites"][site] = {"rtt_ms": round(rtt) if rtt else None, "phases": table, "speedup": speed, "geomean": geo,
                          "all_match": all(v["match"] for ph in table.values() for v in ph.values())}
print(json.dumps(out, ensure_ascii=False, indent=1))
for site, s in out["sites"].items():
    print(f"\n{site}, задержка около {s['rtt_ms']} мс, вывод совпал везде: {s['all_match']}")
    print("| фаза | " + " | ".join(protos) + " |")
    for ph in phases:
        cells = [f"{s['phases'][ph][p]['seconds']:.1f} с" if p in s['phases'][ph] else "" for p in protos]
        print(f"| {ph} | " + " | ".join(cells) + " |")
    print("ускорение над без памяти", s["speedup"], "среднее геометрическое", s["geomean"])
