"""Трасса сообщений протокола на одном примере train.

Запускает пример в симуляторе как оценщик и пишет каждое сообщение между клиентом и
сервером с виртуальным временем отправки и прихода, размером и заголовком, а еще
правки человека. По этой трассе построен слайд со сценарием по шагам.

uv run python scripts/trace_messages.py train-t00-grep-rtt80-loss1 \
    case/campaigns/ar02-main-20261112/finalists/S24 results/main/trace-s24-t00-grep.json

Заголовок разбирается в формате S24, длина и JSON. У других кандидатов в поле hdr
будут первые байты сообщения.
"""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mountsim.runner as R  # noqa: E402

FLAG_Z = 1 << 31


def head(data: bytes) -> tuple[dict, bool]:
    try:
        n = struct.unpack(">I", data[:4])[0]
        return json.loads(data[4 : 4 + (n & ~FLAG_Z)]), bool(n & FLAG_Z)
    except (ValueError, struct.error):
        return {"raw": data[:40].hex()}, False


def main() -> None:
    ex_id, cand, out = sys.argv[1], sys.argv[2], sys.argv[3]
    root = Path(__file__).resolve().parents[1]
    rows = (json.loads(line) for line in open(root / "case/dataset/train.jsonl"))
    spec = next(json.loads(r["input"]) for r in rows if r["id"] == ex_id)
    log: list[dict] = []
    step = R.Simulation.step

    def call(self, side, method, *args):
        # тот же код, что Simulation.call, плюс запись каждого сообщения
        for act in self.sides[side].request("call", method, args, self.now):
            if act[0] == "send":
                other = "server" if side == "client" else "client"
                arrival = self.links[side].transmit(self.now, len(act[1]))
                h, z = head(act[1])
                items = h.get("items")
                log.append({"t": round(self.now, 4), "arrive": round(arrival, 4), "from": side, "bytes": len(act[1]),
                            "compressed": z, "op": h.get("op"), "req": h.get("req"),
                            "items": len(items) if isinstance(items, list) else None,
                            "ops_done": self.ops, "hdr": json.dumps(h, ensure_ascii=False)[:200]})
                self.schedule(arrival, "deliver", other, act[1])
            elif act[0] == "timer":
                self.schedule(self.now + act[1], "timer", side, act[2])
            elif act[0] == "reply":
                self.on_reply(act[1], act[2])

    def traced_step(self):
        if self.i < len(self.steps) and "user" in self.steps[self.i]:
            u = self.steps[self.i]["user"]
            log.append({"t": round(self.now, 4), "user": {k: (f"{len(v)} байт" if isinstance(v, bytes) else v)
                                                          for k, v in u.items()}, "ops_done": self.ops})
        return step(self)

    R.Simulation.call = call
    R.Simulation.step = traced_step
    rep = R.run_instance(spec, cand)
    keep = ("ok", "ops", "fs_wait", "virtual_end", "traffic", "by_op", "violations")
    result = {"example": ex_id, "candidate": cand, "report": {k: rep.get(k) for k in keep}, "log": log}
    Path(out).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
    print(json.dumps({k: rep.get(k) for k in ("ok", "ops", "fs_wait", "traffic")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
