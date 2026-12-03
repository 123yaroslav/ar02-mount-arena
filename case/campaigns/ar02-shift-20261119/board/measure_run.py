"""Полный замер зарегистрированного решения: train 384, затем public all.

    source /workspace/.venv/bin/activate
    python cases/ar02/campaigns/ar02-shift-20261119/board/measure_run.py S22

Решение должно быть уже зарегистрировано в журнале (`evaluator.search propose`).
Оба раздела меряются из точного зарегистрированного снимка: train-сервис делает
`restore` сам, public-пакет собирается из `restore` в /tmp, поэтому поздняя правка
рабочего каталога не может подменить измеряемый код.

Файлы: `results/train-<ID>-full.json`, `results/public-<ID>.json`.
Скрипт идемпотентен: завершённые шаги пропускаются, поэтому его можно перезапускать.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/workspace")
CAMPAIGN = ROOT / "cases/ar02/campaigns/ar02-shift-20261119"
JOURNAL = "/search/search.sqlite3"
TRAIN_URL = "http://train-evaluator:8080"
PUBLIC_URL = "http://public-evaluator:8080"
TRAIN_TOKEN = "/run/arena/train-token"
PUBLIC_TOKEN = "/run/arena/public-token"
TRAIN_DATA = "/workspace/cases/ar02/dataset/train.jsonl"
DATASET_TRAIN = "ar02-v2-train-b"
DATASET_PUBLIC = "ar02-v2-public"
CONDITIONS = "ar02-v2-arena-runner-9slots"


def run(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    print("$", " ".join(args), flush=True)
    done = subprocess.run(args, cwd=ROOT, text=True, capture_output=True)
    if done.stdout.strip():
        print(done.stdout.strip(), flush=True)
    if done.stderr.strip():
        print(done.stderr.strip(), file=sys.stderr, flush=True)
    if check and done.returncode != 0:
        raise SystemExit(f"команда вернула {done.returncode}: {' '.join(args)}")
    return done


def payload(done: subprocess.CompletedProcess) -> dict:
    text = done.stdout
    return json.loads(text[text.index("{"):])


def journal_status() -> dict:
    return payload(run(["uv", "run", "python", "-m", "evaluator.search",
                        "--journal", JOURNAL, "status"]))


def train(candidate: str) -> float:
    measurement = f"train-{candidate}-full"
    out = CAMPAIGN / "results" / f"{measurement}.json"
    if out.exists():
        data = json.loads(out.read_text())
        if data.get("status") == "FINISHED":
            score = data["metrics"].get("score")
            print(f"{measurement}: уже FINISHED, score={score}")
            return score
    submitted = run(["uv", "run", "python", "-m", "evaluator.train", "submit",
                     "--url", TRAIN_URL, "--token-file", TRAIN_TOKEN,
                     "--journal", JOURNAL, "--candidate", candidate,
                     "--measurement", measurement, "--dataset", DATASET_TRAIN,
                     "--conditions", CONDITIONS, "--train-data", TRAIN_DATA], check=False)
    if submitted.returncode != 0:
        # Повторный submit того же измерения возвращает прежнюю запись, а не ошибку
        # допуска; отличаем настоящий отказ по коду.
        raise SystemExit(f"train submit для {candidate} не принят")
    evaluation_id = payload(submitted).get("evaluation_id")
    if not evaluation_id:
        raise SystemExit("train submit не вернул evaluation_id")
    # Ожидание завершения: сервис отдаёт RUNNING/FINISHED/FAILED. Опрос идёт в
    # дешёвом helper-процессе, а не пробуждениями модели; интервал 20 с.
    deadline = time.monotonic() + float(os.environ.get("ARENA_TRAIN_WAIT", "3600"))
    while True:
        state = payload(run(["uv", "run", "python", "-m", "evaluator.train", "status",
                             "--url", TRAIN_URL, "--token-file", TRAIN_TOKEN,
                             "--evaluation-id", evaluation_id])).get("status")
        print(f"{measurement}: status={state}", flush=True)
        if state in {"FINISHED", "FAILED"}:
            break
        if time.monotonic() > deadline:
            raise SystemExit(f"{measurement}: не завершилось за отведённое время")
        time.sleep(20)
    run(["uv", "run", "python", "-m", "evaluator.train", "result",
         "--url", TRAIN_URL, "--token-file", TRAIN_TOKEN,
         "--evaluation-id", evaluation_id, "--measurement", measurement,
         "--output", str(out), "--journal", JOURNAL])
    data = json.loads(out.read_text())
    if data.get("status") != "FINISHED":
        raise SystemExit(f"{measurement}: статус {data.get('status')}, score отсутствует")
    score = data["metrics"].get("score")
    print(f"{measurement}: score={score}")
    return score


def public(candidate: str) -> float:
    measurement = f"public-{candidate}"
    out = CAMPAIGN / "results" / f"{measurement}.json"
    if out.exists():
        data = json.loads(out.read_text())
        if data.get("status") == "complete":
            score = data["scores"][0]["score"]
            print(f"{measurement}: уже complete, score={score}")
            return score
    state = journal_status()
    if state["stopped"]:
        raise SystemExit("кампания остановлена: новые проверки запрещены")

    restored = Path("/tmp") / f"snapshot-{candidate}"
    if restored.exists():
        shutil.rmtree(restored)
    run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL,
         "restore", "--candidate", candidate, "--directory", str(restored)])
    run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL,
         "begin", "--id", measurement, "--candidate", candidate, "--split", "public",
         "--dataset", DATASET_PUBLIC, "--subset", "all", "--conditions", CONDITIONS],
        check=False)
    bundle = Path("/tmp") / f"{measurement}.bundle.json"
    bundle.unlink(missing_ok=True)
    run(["uv", "run", "python", "-m", "evaluator.client", "pack",
         "--candidate", f"{candidate}={restored}", "--output", str(bundle)])
    evaluation_id = payload(run(["uv", "run", "python", "-m", "evaluator.client", "submit",
                                 "--url", PUBLIC_URL, "--token-file", PUBLIC_TOKEN,
                                 "--bundle", str(bundle)])).get("evaluation_id")
    if not evaluation_id:
        raise SystemExit("public submit не вернул evaluation_id")
    run(["uv", "run", "python", "-m", "evaluator.client", "wait",
         "--url", PUBLIC_URL, "--token-file", PUBLIC_TOKEN,
         "--evaluation-id", evaluation_id, "--output", str(out),
         "--poll-seconds", "15"])
    data = json.loads(out.read_text())
    if data.get("status") != "complete":
        run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL,
             "finish", "--id", measurement, "--error", "evaluation_failed"], check=False)
        raise SystemExit(f"{measurement}: статус {data.get('status')}")
    score = data["scores"][0]["score"]
    run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL,
         "finish", "--id", measurement, "--score", repr(score)])
    print(f"{measurement}: score={score}")
    return score


def main() -> int:
    candidate = sys.argv[1]
    train_score = train(candidate)
    public_score = public(candidate)
    print(json.dumps({"candidate": candidate, "train": train_score,
                      "public": public_score}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
