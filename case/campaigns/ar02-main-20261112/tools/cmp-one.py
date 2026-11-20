"""Парный замер на конкретном train-примере: total двух кандидатов.

Нужен, чтобы проверить гипотезу на тех деревьях, где число сообщений высокое.
Это разведочный замер по сохранённым входам train, не поисковый: он не меняет
решение и служит только для выбора направления.

python cmp-one.py <example_id> <кандидат A> <кандидат B>
"""

import json
import sys
import time

sys.path.insert(0, "/assets")
from mountsim.runner import run_instance  # noqa: E402

TRAIN = "/workspace/cases/ar02/dataset/train.jsonl"


def main() -> None:
    example_id = sys.argv[1]
    a, b = sys.argv[2], sys.argv[3]
    spec = None
    for line in open(TRAIN):
        row = json.loads(line)
        if row["id"] == example_id:
            spec = json.loads(row["input"])
            break
    if spec is None:
        raise SystemExit("нет такого примера")
    for name, cand in (("A", a), ("B", b)):
        t = time.perf_counter()
        rep = run_instance(spec, cand)
        dt = time.perf_counter() - t
        msgs = rep.get("traffic", {}).get("to_client", {}).get("messages")
        dl = rep.get("traffic", {}).get("to_client", {}).get("payload_bytes", 0)
        print(f"{name} {cand.split('/')[-1]:16s} total {rep.get('total', 0):8.2f} "
              f"wait {rep.get('fs_wait', 0):8.2f} cpu "
              f"{rep.get('cpu_client', 0) + rep.get('cpu_server', 0):6.3f} "
              f"msgs {msgs:4d} dl {dl/1e6:5.2f}MB viol {rep.get('violations')} wall {dt:.2f}s")


if __name__ == "__main__":
    main()
