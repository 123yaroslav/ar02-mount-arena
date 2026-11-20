"""Проба: инвалидация не должна терять ожидающую операцию.

Дефект S03-S05: `_invalidate` выбрасывал буфер вместе с очередью ожидающих операций,
и операция агента оставалась без ответа. На train это не встретилось ни разу на 384
примерах, а на public дало 0.0 всему набору.

Проба работает на уровне клиента и не зависит от внутреннего устройства конкретной
версии: она подсовывает клиенту фальшивое окружение, разыгрывает последовательность
«два чтения, инвалидация, ответы» и строит корректные ответы по заголовкам, которые
клиент сам отправил. Затем проверяет, что каждая операция либо получила ответ, либо
все еще отслеживается клиентом (значит ее доведет `_retry` или следующий ответ).
Операция, которая ни ответа не получила, ни отслеживается, зависнет навсегда.

Второй режим: прогон через замороженный симулятор на вымышленных деревьях, где
правки пользователя и свои записи перемешаны с чтениями.

python probe-invalidate.py <каталог кандидата> [число деревьев]
"""

import importlib.util
import json
import struct
import sys
import traceback
from pathlib import Path

sys.path.insert(0, "/assets")
from mountsim.runner import run_instance  # noqa: E402

BASELINE = Path("/workspace/cases/ar02/ways/baseline")
PROFILES = [
    {"rtt_ms": 200, "loss": 0.0, "bandwidth_mbit": 50},
    {"rtt_ms": 200, "loss": 0.01, "bandwidth_mbit": 50},
    {"rtt_ms": 80, "loss": 0.01, "bandwidth_mbit": 50},
]
CHUNK = 128 * 1024


class FakeEnv:
    def __init__(self):
        self.t = 0.0
        self.sent = []
        self.replies = {}

    def now(self):
        return self.t

    def send(self, data):
        n = struct.unpack(">I", data[:4])[0]
        self.sent.append(json.loads(data[4 : 4 + n]))

    def set_timer(self, delay, key=None):
        pass

    def reply(self, op_id, result):
        self.replies[op_id] = result


def load_client(candidate: Path):
    spec = importlib.util.spec_from_file_location(
        "probe_client", candidate / "protocol" / "client.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def reply_for(module, header, chunk=CHUNK):
    """Корректный ответ на отправленный клиентом запрос, по его заголовку."""
    op = header.get("op")
    req = header["req"]
    if op == "hello":
        return module.pack({"req": req, "ok": True,
                            "entries": [["a", "d", 0], ["a/f.txt", "f", 4 * chunk]]})
    if op == "batch":
        items = header.get("items") or []
        specs = [[min(int(it[2]), chunk), None, 4 * chunk] for it in items]
        body = b"".join(b"x" * s[0] for s in specs)
        return module.pack({"req": req, "ok": True, "items": specs}, body)
    if op == "read":
        size = min(int(header.get("size", chunk)), chunk)
        return module.pack({"req": req, "ok": True, "has_data": True}, b"x" * size)
    # listdir, stat, мутации: короткий успешный ответ
    return module.pack({"req": req, "ok": True, "entries": [], "type": "file",
                        "size": chunk})


def tracked(client, op_id) -> bool:
    """Отслеживает ли клиент операцию (значит она не потеряна)."""
    for attr in ("waiting", "ops"):
        value = getattr(client, attr, None)
        if isinstance(value, dict):
            if op_id in value or op_id in value.values():
                return True
    for attr in ("pending", "wants"):
        value = getattr(client, attr, None)
        if isinstance(value, list) and any(
            (isinstance(e, (tuple, list)) and e and e[0] == op_id) for e in value
        ):
            return True
    body = getattr(client, "body", None)
    if isinstance(body, dict):
        for item in body.values():
            wants = getattr(item, "wants", None)
            if isinstance(wants, list) and any(e[0] == op_id for e in wants):
                return True
    return False


def unit_probe(candidate: Path, verbose: bool = True) -> int:
    module = load_client(candidate)
    env = FakeEnv()
    client = module.Client(env, {"read_only": False, "staleness_seconds": 1.0})
    # Снимок метаданных, чтобы клиент не ждал hello.
    try:
        client._load_snapshot([["a", "d", 0], ["a/f.txt", "f", 4 * CHUNK]])
    except Exception:  # noqa: BLE001
        client.on_message(reply_for(module, {"op": "hello", "req": 0}))
    # Модель цены, если версия ее использует: без нее план предвыборки пуст.
    for attr, value in (("model", (0.2, 1e-6)), ("f_est", 0.2), ("slope_est", 1e-6)):
        try:
            setattr(client, attr, value)
        except Exception:  # noqa: BLE001
            pass
    env.t = 0.0
    env.sent.clear()

    # 1. Первое чтение уходит запросом.
    client.on_op(1, {"op": "read", "path": "a/f.txt", "offset": 0, "size": CHUNK})
    # 2. Второе чтение: либо ждет уже запрошенные байты, либо уходит своим запросом.
    client.on_op(2, {"op": "read", "path": "a/f.txt", "offset": CHUNK, "size": CHUNK})
    # 3. Правка пользователя, пока обе операции в пути.
    client.on_message(module.pack({"req": 0, "ok": True, "op": "inval",
                                   "path": "a/f.txt"}))
    # 4. Отвечаем на все запросы, которые клиент отправил до инвалидации.
    sent = list(env.sent)
    env.sent.clear()
    for header in sent:
        if header.get("op") == "inval":
            continue
        client.on_message(reply_for(module, header))
    # 5. Отвечаем на все переотправленные запросы, сколько бы их ни было.
    for _ in range(6):
        sent = list(env.sent)
        env.sent.clear()
        if not sent:
            break
        for header in sent:
            client.on_message(reply_for(module, header))

    stuck = [op for op in (1, 2)
             if op not in env.replies and not tracked(client, op)]
    if verbose:
        answered = sorted(env.replies)
        print(f"юнит-проба: ответов={answered} зависших={stuck}", flush=True)
    return len(stuck)


def main() -> int:
    candidate = Path(sys.argv[1])
    trees = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    bad = unit_probe(candidate)
    for i in range(trees):
        tree = {"seed": 808080 + i * 5147, "content_seed": 606060 + i * 9137}
        for kind in ("writes", "session", "grep", "big_file"):
            for profile in PROFILES:
                mode = "ro" if kind == "grep" else "rw"
                s = {
                    "format": "ar02-v2",
                    "tree": tree,
                    "scenario": {"kind": kind, "seed": 777 + i * 31 + len(kind)},
                    "profile": profile,
                    "mode": mode,
                    "staleness_seconds": 1.0,
                }
                ref = run_instance(s, BASELINE)
                try:
                    got = run_instance(s, candidate)
                except Exception:
                    got = {"ok": False,
                           "violations": ["crash: " + traceback.format_exc(limit=3)]}
                same = (
                    got.get("ok") is True
                    and got.get("violations") == []
                    and got.get("ops") == ref.get("ops")
                    and got.get("final_digest") == ref.get("final_digest")
                )
                if not same:
                    bad += 1
                    print(f"FAIL tree{i} {kind:9s} rtt={profile['rtt_ms']} "
                          f"loss={profile['loss']} ops={got.get('ops')}/{ref.get('ops')} "
                          f"viol={str(got.get('violations'))[:250]}", flush=True)
                else:
                    print(f"OK   tree{i} {kind:9s} rtt={profile['rtt_ms']} "
                          f"loss={profile['loss']}", flush=True)
    print("нарушений:", bad, flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
