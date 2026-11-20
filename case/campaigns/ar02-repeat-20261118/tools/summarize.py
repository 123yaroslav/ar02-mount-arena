"""Разбор результата train: общий балл, валидность, разбивка по сценариям."""

from __future__ import annotations

import collections
import json
import sys

ROOT = "/workspace/cases/ar02/campaigns/ar02-repeat-20261118/results"


def main() -> int:
    for tag in sys.argv[1:]:
        path = f"{ROOT}/train-{tag}-all384.json"
        d = json.load(open(path))
        print("=" * 96)
        print(tag, "status", d["status"], "train", round(d["metrics"]["score"], 4))
        by = collections.defaultdict(lambda: {"n": 0, "tot": 0.0, "base": 0.0, "wait": 0.0, "cpu": 0.0, "ops": 0})
        bad = []
        for e in d["examples"]:
            s = e["statistics"]
            if not s.get("valid"):
                bad.append((e["example_id"], s.get("reason")))
                continue
            a = json.loads(e["answer"])
            b = by[s["kind"]]
            b["n"] += 1
            b["tot"] += a.get("total", 0)
            b["base"] += s["baseline_total"]
            b["wait"] += a.get("fs_wait", 0)
            b["cpu"] += a.get("cpu_client", 0) + a.get("cpu_server", 0)
            b["ops"] += a.get("ops", 0)
        print(f"{'kind':12}{'base_s':>9}{'tot_s':>9}{'wait':>9}{'cpu':>8}{'ops':>7}{'speedup':>10}")
        for k in ("walk", "grep", "session", "small_reads", "big_file", "writes"):
            if k not in by:
                continue
            b = by[k]
            n = b["n"]
            print(
                f"{k:12}{b['base'] / n:>9.1f}{b['tot'] / n:>9.2f}{b['wait'] / n:>9.2f}"
                f"{b['cpu'] / n:>8.3f}{b['ops'] // n:>7}{b['base'] / b['tot']:>10.2f}"
            )
        tn = sum(v["n"] for v in by.values())
        if tn:
            print(
                f"{'ALL':12}{sum(v['base'] for v in by.values()) / tn:>9.1f}"
                f"{sum(v['tot'] for v in by.values()) / tn:>9.2f}"
                f"{sum(v['wait'] for v in by.values()) / tn:>9.2f}"
                f"{sum(v['cpu'] for v in by.values()) / tn:>8.3f}"
            )
        print("invalid", len(bad), bad[:4])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
