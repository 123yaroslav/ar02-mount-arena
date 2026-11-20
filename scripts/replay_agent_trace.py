"""Проигрывает в симуляторе трассу операций настоящего агента через монтирование.

Трассу пишет мост навыка (AR02MOUNT_TRACE) во время задачи агента из skill/tests. Папка
агента это дерево симулятора с сидом 0 и метками TODO, поэтому то же дерево строится и
здесь. Метки TODO и четыре файла pkg/ в дереве симулятора отсутствуют, это меняет размер
трети .py-файлов на десятки байт и дает ENOENT на четырех путях. Число операций это не
меняет.

Операции идут строго по одной, как в сценариях кейса. Паузы между операциями длиннее
50 мс становятся временем размышления агента. Вариант kernel1 выбрасывает повтор stat или
listdir того же пути в пределах 1 с по времени трассы. Так выглядела бы нагрузка, если бы
ядро держало кэш атрибутов и имен 1 с, как по умолчанию у FUSE.

python scripts/replay_agent_trace.py results/skill/agent-logs/mount-trace.jsonl results/skill/replay.json
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROTOCOLS = {
    "baseline": ROOT / "case" / "ways" / "baseline",
    "classic": ROOT / "case" / "ways" / "classic",
    "s24": ROOT / "case" / "campaigns" / "ar02-main-20261112" / "finalists" / "S24",
}
TREE = {"seed": 0, "content_seed": 0}
THINK = 0.05
KEEP = ("path", "offset", "size")


def load_steps(trace: str, kernel_ttl: float | None) -> list[dict]:
    rows = [json.loads(line) for line in open(trace)]
    rows.sort(key=lambda r: r["t"])
    steps: list[dict] = []
    seen: dict[tuple[str, str], float] = {}
    end = None
    for r in rows:
        if r["op"] not in ("stat", "listdir", "read"):
            continue
        if kernel_ttl is not None and r["op"] in ("stat", "listdir"):
            key = (r["op"], r["path"])
            if key in seen and r["t"] - seen[key] < kernel_ttl:
                continue
            seen[key] = r["t"]
        if end is not None and r["t"] - end > THINK:
            steps.append({"think": round(r["t"] - end, 3)})
        steps.append({"op": {k: r[k] for k in ("op", *KEEP) if k in r}})
        end = max(end or 0.0, r["t"] + r["dt"])
    steps.append({"op": {"op": "flush"}})
    return steps


def run(job: tuple[str, float, str, list[dict]]) -> dict:
    import mountsim.runner as runner

    name, rtt, variant, steps = job
    runner.build_scenario = lambda tree, spec, ro: steps
    spec = {"tree": TREE, "scenario": {"kind": "session", "seed": 0}, "mode": "ro",
            "profile": {"rtt_ms": rtt, "loss": 0.0, "bandwidth_mbit": 50}, "staleness_seconds": 1.0}
    r = runner.run_instance(spec, str(PROTOCOLS[name]))
    return {"protocol": name, "rtt_ms": rtt, "variant": variant, "ok": r["ok"], "ops": r.get("ops"),
            "wait": r.get("fs_wait"), "cpu": (r.get("cpu_client") or 0) + (r.get("cpu_server") or 0),
            "by_op": r.get("by_op"), "traffic": r.get("traffic"),
            "violation": (r["violations"] or [""])[0][:200], "wall": round(r["wall_seconds"], 1)}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("trace")
    p.add_argument("out")
    p.add_argument("--rtts", default="1,20,80,200")
    p.add_argument("--jobs", type=int, default=3)
    a = p.parse_args()
    variants = {"raw": load_steps(a.trace, None), "kernel1": load_steps(a.trace, 1.0)}
    for v, steps in variants.items():
        ops = [s["op"]["op"] for s in steps if "op" in s]
        print(v, "операций", len(ops), {k: ops.count(k) for k in sorted(set(ops))},
              "размышление", round(sum(s.get("think", 0) for s in steps), 1), "с")
    jobs = [(name, float(rtt), v, steps) for v, steps in variants.items()
            for rtt in a.rtts.split(",") for name in PROTOCOLS]
    with ProcessPoolExecutor(a.jobs) as ex:
        rows = list(ex.map(run, jobs))
    for r in rows:
        print(r["variant"], r["protocol"], r["rtt_ms"], r["ok"], r["ops"],
              None if r["wait"] is None else round(r["wait"], 2), round(r["cpu"], 2), r["violation"][:80])
    Path(a.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
