"""Сверка digest пакета с зарегистрированным снимком."""

from __future__ import annotations

import json
import sys

sys.path.insert(0, "/workspace")

from evaluator.contracts import Candidate  # noqa: E402

BASE = "/workspace/cases/ar02/campaigns/ar02-repeat-20261118"


def main() -> int:
    history = json.load(open("/tmp/hist6.json"))
    registered = {c["candidate_id"]: c["digest"] for c in history["candidates"]}
    bad = 0
    for cid in sys.argv[1:]:
        path = f"{BASE}/bundles/{cid}.json"
        bundle = json.load(open(path))
        got = Candidate.model_validate(bundle["candidates"][0]).digest()
        want = registered.get(cid)
        ok = got == want
        print(f"{cid}: bundle={got[:16]} journal={str(want)[:16]} {'OK' if ok else 'MISMATCH'}")
        if not ok:
            bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
