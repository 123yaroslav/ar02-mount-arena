"""Абляция победителя S24. Какая часть протокола сколько дает.

Каждый вариант это копия снимка S24 с одной выключенной частью. Правка задана заменой
точного куска кода, скрипт падает, если кусок не найден ровно один раз. Варианты
гоняются на train (384 примера), балл считается как в метрике кейса. Эталон baseline
берется из reference в train.jsonl.

uv run python scripts/ablation_s24.py --out results/checks/ablation-s24.json
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
S24 = ROOT / "case" / "campaigns" / "ar02-main-20261112" / "finalists" / "S24"
S23 = ROOT / "case" / "campaigns" / "ar02-main-20261112" / "finalists" / "S23"
CLIENT = "protocol/client.py"
SERVER = "protocol/server.py"

# имя варианта -> (что выключено, [(файл, было, стало)])
VARIANTS: dict[str, tuple[str, list[tuple[str, str, str]]]] = {
    "full": ("S24 без изменений", []),
    "no_snapshot": (
        "нет снимка метаданных при подключении, stat и listdir идут на сервер",
        [(CLIENT, 'self.hello_req = self._emit({"op": "hello"})', "self.hello_req = None")],
    ),
    "no_compression": (
        "нет сжатия ни в ответах, ни в записях, ни в снимке",
        [
            (CLIENT, "        if nbytes < MIN_SIZE:\n            return 0\n        slope = self.slope_est",
             "        return 0\n        slope = self.slope_est"),
            (CLIENT, '    """Сжатая форма data или None, если сжатие не окупается. hint кэширует вердикт."""\n    if len(data) < MIN_SIZE:',
             '    """Сжатая форма data или None, если сжатие не окупается. hint кэширует вердикт."""\n    return None\n    if len(data) < MIN_SIZE:'),
            (SERVER, "zlib.compress(body, SNAP_LEVEL), True)", "body, False)"),
        ],
    ),
    "no_prefetch": (
        "нет предвыборки, в пакете только запрошенный кусок",
        [(CLIENT, "        extra = []\n        if self.model is None:\n            return extra",
          "        extra = []\n        return extra")],
    ),
    "no_rest_of_file": (
        "нет догрузки остатка файла при последовательном чтении",
        [(CLIENT, "if size == CHUNK and fsize > off + size:", "if False:")],
    ),
    "no_walk_order": (
        "нет предвыборки следующих файлов по порядку обхода дерева",
        [(CLIENT, "if self.run >= CONFIRM:", "if False:")],
    ),
    "no_dir_neighbors": (
        "нет предвыборки соседних файлов каталога",
        [(CLIENT, "        bucket = self.kids.get(directory)\n        if bucket is not None:\n            seen_dir",
          "        bucket = self.kids.get(directory)\n        if False:\n            seen_dir")],
    ),
    "no_negative": (
        "нет локальных ответов ENOENT по известным спискам каталогов",
        [(CLIENT, "        if not path or not self.ready:\n            return False\n        cur = path",
          "        return False\n        cur = path")],
    ),
    "always_prefetch": (
        "модель цены выключена, пакет набирается до потолков без оценки выгоды",
        [
            (CLIENT, "        return p * f > SAFETY * (1.0 - p) * nbytes * slope", "        return True"),
            (CLIENT, "        return int(min(MAX_BATCH_BYTES, room / slope, by_gain))", "        return MAX_BATCH_BYTES"),
        ],
    ),
    "no_invalidation": (
        "сервер не шлет уведомления о правках пользователя",
        [(SERVER, '        self.env.send(pack({"req": 0, "ok": True, "op": "inval", "path": path}))', "        pass")],
    ),
}
WAYS = ROOT / "case" / "ways"
EXTRA = {
    "S23": ("S23, родитель S24, срез из буфера с копией всего префикса", S23),
    "classic": ("классический протокол, кэш с уведомлениями, READDIRPLUS, файл целиком", WAYS / "classic"),
    "writeback": ("S24 с отложенной записью, модификация после кампании", WAYS / "s24-writeback"),
}


def build(name: str, base: Path) -> Path:
    _desc, patches = VARIANTS[name]
    dst = base / name
    shutil.copytree(S24, dst, ignore=shutil.ignore_patterns("__pycache__"))
    for rel, old, new in patches:
        path = dst / rel
        text = path.read_text()
        if text.count(old) != 1:
            raise SystemExit(f"{name}: кусок для замены в {rel} найден {text.count(old)} раз")
        path.write_text(text.replace(old, new))
    return dst


def run(args: tuple[dict, str]) -> dict:
    from mountsim.runner import run_instance

    spec, cand = args
    r = run_instance(spec, cand)
    return {"ok": r["ok"], "total": r.get("total"), "wait": r.get("fs_wait"),
            "cpu": (r.get("cpu_client") or 0) + (r.get("cpu_server") or 0),
            "violation": (r["violations"] or [""])[0][:160]}


def score(rows: list[dict], examples: list[dict]) -> dict:
    """Балл как в метрике и он же без walk. wait_* это ожидание сети, оно детерминировано."""
    logs = defaultdict(list)
    bad = 0
    for r, ex in zip(rows, examples):
        kind = ex["id"].split("-")[2]
        rtt = ex["id"].split("-")[3]
        if not r["ok"] or not r["total"]:
            bad += 1
            continue
        s = math.log2(ex["baseline_total"] / r["total"])
        logs["all"].append(s)
        logs[kind].append(s)
        logs[rtt].append(s)
        if kind != "walk":
            logs["no_walk"].append(s)
            logs["wait_" + kind].append(math.log2(ex["baseline_total"] / max(r["wait"], 1e-6)))
        logs["cpu_" + kind].append(r["cpu"])
    out = {k: 2 ** (sum(v) / len(v)) for k, v in logs.items() if not k.startswith("cpu_")}
    out.update({k: sorted(v)[len(v) // 2] for k, v in logs.items() if k.startswith("cpu_")})
    out["violations"] = bad
    out["score"] = 0.0 if bad else out.get("all", 0.0)
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--jobs", type=int, default=9)
    p.add_argument("--only", default="", help="варианты через запятую")
    p.add_argument("--data", type=Path, default=ROOT / "case" / "dataset" / "train.jsonl",
                   help="набор примеров с reference, по умолчанию train")
    a = p.parse_args()
    rows = [json.loads(line) for line in a.data.read_text().splitlines()]
    examples = [{"id": r["id"], "spec": json.loads(r["input"]),
                 "baseline_total": json.loads(r["reference"])["baseline_total"]} for r in rows]
    names = [n for n in a.only.split(",") if n] or ["full", *[v for v in VARIANTS if v != "full"], *EXTRA, "full_repeat"]
    results = json.loads(a.out.read_text()) if a.out.exists() else {}
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for name in names:
            if name in EXTRA:
                desc, cand = EXTRA[name]
            else:
                key = "full" if name == "full_repeat" else name
                desc = VARIANTS[key][0]
                cand = base / key if (base / key).exists() else build(key, base)
            started = time.monotonic()
            with ProcessPoolExecutor(a.jobs) as pool:
                got = list(pool.map(run, [(ex["spec"], str(cand)) for ex in examples]))
            res = score(got, examples)
            res["description"] = desc
            res["wall_seconds"] = round(time.monotonic() - started, 1)
            first_bad = next((f"{ex['id']} {g['violation']}" for g, ex in zip(got, examples) if not g["ok"]), "")
            if first_bad:
                res["first_violation"] = first_bad
            results[name] = res
            with a.out.with_suffix(".examples.jsonl").open("a") as f:
                for g, ex in zip(got, examples):
                    f.write(json.dumps({"variant": name, "id": ex["id"], **g}, ensure_ascii=False) + "\n")
            a.out.write_text(json.dumps(results, ensure_ascii=False, indent=1) + "\n")
            print(name, round(res["score"], 3), "без walk", round(res.get("no_walk", 0), 3), "нарушений",
                  res["violations"], "время", res["wall_seconds"], flush=True)


if __name__ == "__main__":
    main()
