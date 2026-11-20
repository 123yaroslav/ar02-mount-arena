"""Короткая сводка последних модельных вызовов исследователя по трейсам gateway.

python3 peek.py [число вызовов]
"""
import json
import sys
from pathlib import Path

OP = Path.home() / "ar02-arena" / "operator"
run = (OP / "researcher" / "runs.txt").read_text().split()[-1]
calls = []
for f in (OP / "research-traces" / run).glob("*.json"):
    try:
        d = json.loads(f.read_text())
    except Exception:
        continue
    calls.append((d.get("start_time_ns") or f.stat().st_mtime_ns, d))
calls.sort(key=lambda x: x[0])
n = int(sys.argv[1]) if len(sys.argv) > 1 else 8
print(f"вызовов {len(calls)}")
for _, d in calls[-n:]:
    resp = d.get("outputs") or {}
    msg = ((resp.get("choices") or [{}])[0].get("message") or {}) if isinstance(resp, dict) else {}
    tools = [c["function"]["name"] + " " + c["function"]["arguments"][:160].replace("\n", " ") for c in msg.get("tool_calls") or []]
    text = (msg.get("content") or "")[:200].replace("\n", " ")
    req = d.get("inputs") or {}
    nmsg = len(req.get("messages") or [])
    print(f"- msgs={nmsg} | {text} | {tools}")
