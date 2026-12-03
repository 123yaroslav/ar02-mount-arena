"""Полный public-замер одного зарегистрированного решения.

    source /workspace/.venv/bin/activate
    python board/public_run.py S20 cases/ar02/ways/alt-vbatch

Шаги: `evaluator.search begin` -> `evaluator.client pack` -> `submit` -> `wait` -> `finish`.
Public возвращает только общий score. Файлы кладутся в `results/`.
Скрипт идемпотентен по шагам: уже существующий bundle не пересоздаётся, `finish`
пропускается, если измерение уже завершено.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path("/workspace")
CAMPAIGN = ROOT / "cases/ar02/campaigns/ar02-shift-20261119"
JOURNAL = "/search/search.sqlite3"
URL = "http://public-evaluator:8080"
TOKEN = "/run/arena/public-token"
DATASET = "ar02-v2-public"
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


def main() -> int:
    candidate = sys.argv[1]
    measurement = f"public-{candidate}"
    result_path = CAMPAIGN / "results" / f"{measurement}.json"
    bundle = Path("/tmp") / f"{measurement}.bundle.json"

    status = run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL, "status"])
    state = json.loads(status.stdout[status.stdout.index("{"):])
    if state["stopped"]:
        raise SystemExit("кампания остановлена: новые проверки запрещены")
    if result_path.exists() and json.loads(result_path.read_text()).get("status") == "complete":
        print(f"{measurement}: уже complete, пропуск")
        return 0

    # Пакет собирается из точного зарегистрированного снимка, а не из рабочего
    # каталога: NOTES.md и README.md могли меняться после регистрации.
    restored = Path("/tmp") / f"snapshot-{candidate}"
    if restored.exists():
        shutil.rmtree(restored)
    run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL, "restore",
         "--candidate", candidate, "--directory", str(restored)])

    run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL, "begin",
         "--id", measurement, "--candidate", candidate, "--split", "public",
         "--dataset", DATASET, "--subset", "all", "--conditions", CONDITIONS], check=False)
    if not bundle.exists():
        run(["uv", "run", "python", "-m", "evaluator.client", "pack",
             "--candidate", f"{candidate}={restored}", "--output", str(bundle)])
    submitted = run(["uv", "run", "python", "-m", "evaluator.client", "submit",
                     "--url", URL, "--token-file", TOKEN, "--bundle", str(bundle)])
    evaluation_id = json.loads(submitted.stdout[submitted.stdout.index("{"):]).get("evaluation_id")
    if not evaluation_id:
        raise SystemExit("submit не вернул evaluation_id")
    run(["uv", "run", "python", "-m", "evaluator.client", "wait",
         "--url", URL, "--token-file", TOKEN, "--evaluation-id", evaluation_id,
         "--output", str(result_path), "--poll-seconds", "15"])
    payload = json.loads(result_path.read_text())
    if payload.get("status") != "complete":
        run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL, "finish",
             "--id", measurement, "--error", "evaluation_failed"], check=False)
        raise SystemExit(f"{measurement}: статус {payload.get('status')}")
    score = payload["scores"][0]["score"]
    run(["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL, "finish",
         "--id", measurement, "--score", repr(score)])
    print(f"{measurement}: score={score}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
