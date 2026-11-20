"""Сводка проверки обрыва связи по выводу outage.sh.

python scripts/linux_check/outage_summary.py results/linux/outage.jsonl

По каждому протоколу печатает строку JSON.
stale_reads это чтения во время обрыва, которые вернули старую версию после правки пользователя.
stale_until это сколько секунд после правки клиент еще отдавал старую версию из своего буфера.
blocked_max это самое долгое ожидание одного чтения.
errors это чтения, закончившиеся ошибкой.
recovery это секунды от возврата связи до первого чтения, которое вернуло правку пользователя.
write это итог записи агента во время обрыва и дошла ли она до пользователя.
"""
import json
import sys

for line in open(sys.argv[1]):
    r = json.loads(line)
    probe, edit, restore = r["probe"], r["edit_at"], r["restore_at"]
    stale = [p for p in probe if p["ok"] and p["t"] >= edit and p["t"] < restore and p["data"] != "edited during outage"]
    fresh_after = [p for p in probe if p["ok"] and p["t"] + p["dt"] >= restore and p["data"] == "edited during outage"]
    w = r["write"]
    out = {
        "protocol": r["protocol"],
        "down_seconds": r["down_seconds"],
        "reads": len(probe),
        "stale_reads": len(stale),
        "stale_until": round(max((p["t"] + p["dt"] for p in stale), default=edit) - edit, 2),
        "blocked_max": round(max((p["dt"] for p in probe), default=0.0), 2),
        "errors": sum(1 for p in probe if not p["ok"]),
        "recovery": round(min(p["t"] + p["dt"] for p in fresh_after) - restore, 2) if fresh_after else None,
        "write_ok": w.get("ok"),
        "write_errno": w.get("errno"),
        "write_seconds": round(w["dt"], 2) if "dt" in w else None,
        "write_on_server": bool(r["write_on_server"].strip()),
        "mount_alive": r["mount_alive"],
        "log": r["log"],
    }
    print(json.dumps(out, ensure_ascii=False))
