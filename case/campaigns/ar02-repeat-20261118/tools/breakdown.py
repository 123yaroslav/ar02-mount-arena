"""Разбивка train-результата по сценариям и профилям сети.

    uv run python cases/ar02/campaigns/ar02-repeat-20261118/tools/breakdown.py results/train-S17-all384.json
"""

from __future__ import annotations

import collections
import json
import sys


def main() -> int:
    path = sys.argv[1]
    d = json.load(open(path))
    print("overall", round(d["metrics"]["score"], 4), "n", len(d["examples"]))

    invalid = [e["statistics"] for e in d["examples"] if not e["statistics"].get("valid")]
    print("invalid", len(invalid))
    for s in invalid[:4]:
        print("  ", s.get("kind"), s.get("rtt_ms"), s.get("loss"), s.get("reason"))

    agg = collections.defaultdict(lambda: {"n": 0, "tot": 0.0, "base": 0.0, "wait": 0.0, "cpu": 0.0})
    for e in d["examples"]:
        s = e["statistics"]
        a = json.loads(e["answer"])
        for key in ((s["kind"],), (s["kind"], s["rtt_ms"], s["loss"])):
            b = agg[key]
            b["n"] += 1
            b["tot"] += a.get("total", 0.0)
            b["base"] += s["baseline_total"]
            b["wait"] += a.get("fs_wait", 0.0)
            b["cpu"] += a.get("cpu_client", 0.0) + a.get("cpu_server", 0.0)

    print("\nпо сценариям")
    print(f"{'kind':12}{'base_s':>9}{'tot_s':>8}{'wait':>8}{'cpu':>7}{'speedup':>9}")
    for k in ("walk", "grep", "session", "small_reads", "big_file", "writes"):
        if (k,) not in agg:
            continue
        b = agg[(k,)]
        n = b["n"]
        print(f"{k:12}{b['base']/n:>9.1f}{b['tot']/n:>8.2f}{b['wait']/n:>8.2f}{b['cpu']/n:>7.3f}{b['base']/b['tot']:>9.2f}")

    print("\nпо сценариям и профилям сети")
    print(f"{'kind':12}{'rtt':>5}{'loss':>6}{'base_s':>9}{'tot_s':>8}{'speedup':>9}")
    for k in sorted(agg):
        if len(k) != 3:
            continue
        b = agg[k]
        n = b["n"]
        print(f"{k[0]:12}{k[1]:>5}{k[2]:>6}{b['base']/n:>9.1f}{b['tot']/n:>8.2f}{b['base']/b['tot']:>9.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
