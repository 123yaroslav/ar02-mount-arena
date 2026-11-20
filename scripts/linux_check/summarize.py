"""Сводка проверки на Linux. Таблица времен по фазам и RTT и картинка.

python scripts/linux_check/summarize.py results/linux/check-t03.jsonl results/linux/linux-check.png
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

INK, MUTED, GRID, SURFACE = "#0b0b0b", "#52514e", "#e4e3df", "#fcfcfb"
COLORS = {"baseline": "#6f6e69", "s24": "#2a78d6", "s24wb": "#eb6834"}
NAMES = {"baseline": "baseline", "s24": "S24", "s24wb": "S24 с отложенной записью"}
PHASES = ["walk", "grep", "small_reads", "big_file", "writes"]


def load(path: str) -> dict:
    """Последняя строка на (протокол, RTT, фаза) побеждает, повторы перекрывают старые."""
    rows = {}
    for line in open(path):
        r = json.loads(line)
        rows[(r["protocol"], r["rtt_ms"], r["phase"])] = r
    return rows


def table(rows: dict) -> str:
    protos = [p for p in COLORS if any(k[0] == p for k in rows)]
    rtts = sorted({k[1] for k in rows})
    out = ["| Фаза | RTT, мс | " + " | ".join(NAMES[p] + ", с" for p in protos) + " | Ускорение S24 |",
           "|---|---|" + "---|" * len(protos) + "---|"]
    for ph in PHASES:
        for rtt in rtts:
            cells = []
            for p in protos:
                r = rows.get((p, rtt, ph))
                cells.append(f"{r['seconds']:.2f}" if r else "")
            b, s = rows.get(("baseline", rtt, ph)), rows.get(("s24", rtt, ph))
            sp = f"{b['seconds'] / s['seconds']:.1f}" if b and s and s["seconds"] > 0 else ""
            out.append(f"| {ph} | {rtt:g} | " + " | ".join(cells) + f" | {sp} |")
    return "\n".join(out).replace(".", ",")


def fresh(rows: dict) -> str:
    protos = [p for p in COLORS if any(k[0] == p for k in rows)]
    rtts = sorted({k[1] for k in rows})
    out = ["| RTT, мс | " + " | ".join(NAMES[p] for p in protos) + " |", "|---|" + "---|" * len(protos)]
    for rtt in rtts:
        cells = []
        for p in protos:
            r = rows.get((p, rtt, "fresh"))
            if r and "max_stale" in r:
                cells.append(f"{r['max_delay']:.2f} с, устаревание {r['max_stale']:.2f} с")
            else:
                cells.append("")
        out.append(f"| {rtt:g} | " + " | ".join(cells) + " |")
    return "\n".join(out).replace(".", ",")


def plot(rows: dict, path: str) -> None:
    protos = [p for p in COLORS if any(k[0] == p for k in rows)]
    fig, axes = plt.subplots(1, len(PHASES), figsize=(16, 4.2), sharey=False)
    fig.patch.set_facecolor(SURFACE)
    for ax, ph in zip(axes, PHASES):
        ax.set_facecolor(SURFACE)
        # baseline рисуется последним и пунктиром, иначе на writes он прячется под S24
        for p in sorted(protos, key=lambda q: q == "baseline"):
            pts = sorted((k[1], r["seconds"]) for k, r in rows.items() if k[0] == p and k[2] == ph)
            if not pts:
                continue
            xs, ys = zip(*pts)
            ax.plot(xs, ys, color=COLORS[p], lw=2, marker="o", ms=6, label=NAMES[p],
                    markeredgecolor=SURFACE, markeredgewidth=2, ls="--" if p == "baseline" else "-")
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xticks([1, 20, 80, 200])
        ax.set_xticklabels(["1", "20", "80", "200"])
        ax.set_title(ph, color=INK, fontsize=12)
        ax.set_xlabel("RTT, мс", color=MUTED, fontsize=10)
        ax.grid(True, color=GRID, lw=0.8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(GRID)
        ax.tick_params(colors=MUTED, labelsize=9)
    axes[0].set_ylabel("время фазы, с", color=MUTED, fontsize=11)
    axes[0].legend(frameon=False, fontsize=9, labelcolor=MUTED, loc="upper left")
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor=SURFACE)


def main() -> None:
    rows = load(sys.argv[1])
    print(table(rows))
    print()
    print(fresh(rows))
    if len(sys.argv) > 2:
        plot(rows, sys.argv[2])
    bad = [k for k, r in rows.items() if r.get("same_as_local") is False]
    print("\nрасхождений с локальным диском:", len(bad), bad[:5])
    lines = defaultdict(set)
    for (p, rtt, ph), r in rows.items():
        if "connect_ms" in r:
            lines[p].add((rtt, r["connect_ms"]))
    print("замеренный RTT:", {p: sorted(v) for p, v in lines.items()})


if __name__ == "__main__":
    main()
