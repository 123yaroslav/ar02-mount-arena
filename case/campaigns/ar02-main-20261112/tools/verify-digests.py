#!/usr/bin/env python3
"""Сверка рабочих каталогов кандидатов с зарегистрированными снимками.

Печатает по каждому решению: совпадает ли digest рабочего каталога с журналом.
Расхождение значит, что каталог правили после регистрации: для проверок надо брать
снимок через `evaluator.search restore`.

python tools/verify-digests.py [S01 S02 ...]
"""

import json
import subprocess
import sys
from pathlib import Path

from evaluator.client import pack_candidate

JOURNAL = "/search/search.sqlite3"
WAYS = Path("/workspace/cases/ar02/ways")


def main() -> int:
    export = json.loads(
        subprocess.run(
            ["uv", "run", "python", "-m", "evaluator.search", "--journal", JOURNAL, "export"],
            cwd="/workspace", capture_output=True, text=True, check=True,
        ).stdout
    )
    wanted = set(sys.argv[1:])
    dirs = {p.name: p for p in WAYS.iterdir() if p.is_dir()}
    bad = 0
    for cand in export["candidates"]:
        sid = cand["solution_id"]
        if wanted and sid not in wanted:
            continue
        matches = [d for d in dirs.values()
                   if pack_candidate(sid, d).digest() == cand["digest"]]
        if matches:
            print(f"{sid}: ok  {matches[0].name}")
        else:
            bad += 1
            print(f"{sid}: РАСХОЖДЕНИЕ  digest={cand['digest'][:16]} "
                  f"нет каталога с этим снимком")
    print("расхождений:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
