"""Программная проверка задач агента из README.md.

check_tasks.py todo  --user-root <папка пользователя> --answer /tmp/todo.txt
check_tasks.py bench --answer /tmp/bench.json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def mounted(fsname: str = "ar02mount") -> bool:
    try:
        return any(line.split()[0] == fsname for line in Path("/proc/mounts").read_text().splitlines())
    except OSError:
        return False


def check_todo(a: argparse.Namespace) -> tuple[list[str], dict]:
    errors = []
    root = Path(a.user_root)
    want = sorted(str(p.relative_to(root)) for p in root.rglob("*.py")
                  if p.is_file() and not p.is_symlink() and b"TODO" in p.read_bytes())
    got = sorted(line.strip().removeprefix("/work/").removeprefix("./")
                 for line in Path(a.answer).read_text().splitlines() if line.strip())
    if got != want:
        errors.append(f"список не совпал. Лишние {sorted(set(got) - set(want))[:5]}, нет {sorted(set(want) - set(got))[:5]}")
    if a.require_mount and not mounted():
        errors.append("папка не смонтирована через ar02mount")
    return errors, {"expected": len(want), "found": len(got)}


def check_bench(a: argparse.Namespace) -> tuple[list[str], dict]:
    errors = []
    r = json.loads(Path(a.answer).read_text())
    s24 = r.get("vs_baseline", {}).get("s24", {})
    if r.get("scenario") != "session" or float(r.get("rtt_ms", 0)) != 80:
        errors.append("не тот сценарий или RTT")
    if not s24.get("speedup", 0) > 1 or s24.get("invalid") != 0:
        errors.append(f"ускорение не больше 1 или есть нарушения: {s24}")
    out = subprocess.run([sys.executable, str(SCRIPTS / "mount.py"), "bench", "--scenario", "session", "--rtt", "80",
                          "--trees", str(r.get("trees", 1))], capture_output=True, text=True, check=True)
    ref = json.loads(out.stdout.strip().splitlines()[-1])["vs_baseline"]["s24"]["speedup"]
    if abs(ref - s24.get("speedup", 0)) > 0.1 * ref:
        errors.append(f"ускорение {s24.get('speedup')} не совпало с повтором {ref}")
    return errors, {"speedup": s24.get("speedup"), "repeat": ref}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("task", choices=["todo", "bench"])
    p.add_argument("--answer", required=True)
    p.add_argument("--user-root")
    p.add_argument("--require-mount", action="store_true")
    a = p.parse_args()
    errors, details = check_todo(a) if a.task == "todo" else check_bench(a)
    print(json.dumps({"task": a.task, "ok": not errors, "errors": errors, **details}, ensure_ascii=False))
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
