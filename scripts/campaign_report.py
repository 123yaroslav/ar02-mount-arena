"""Кривая, родословная и таблица решений кампании по экспорту журнала арены.

Вход это выгрузки штатных команд арены.
  evaluator.search export > export.json
  evaluator.search curve --split public ... > curve.json

uv run python scripts/campaign_report.py --export export.json --curve curve.json --out results/main
Пишет curve.png, lineage.png и solutions.md в каталог --out.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

INK, MUTED, GRID, SURFACE, SERIES, ZERO = "#0b0b0b", "#52514e", "#e4e3df", "#fcfcfb", "#2a78d6", "#a8a7a2"


def style(ax) -> None:
    ax.set_facecolor(SURFACE)
    ax.grid(color=GRID, linewidth=0.6)
    for side in ["top", "right"]:
        ax.spines[side].set_visible(False)
    for side in ["left", "bottom"]:
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=11, length=0)


def measurements(export: dict, split: str, subset: str | None = None) -> dict[str, dict]:
    """Последняя завершенная проверка каждого решения на разделе, при subset только этот состав."""
    out: dict[str, dict] = {}
    for m in sorted(export["measurements"], key=lambda m: m.get("finished_at") or ""):
        if m["comparison"]["split"] != split or m["state"] != "succeeded" or m.get("score") is None:
            continue
        if subset is not None and m["comparison"].get("subset_id") != subset:
            continue
        out[m["candidate_id"]] = m
    return out


def plot_curve(curve: dict, train: dict[str, dict], out: Path) -> None:
    points = curve["points"]
    xs = [p["proposal"] for p in points]
    quality = [p["quality"] if p.get("quality") is not None else float("nan") for p in points]
    fig, ax = plt.subplots(figsize=(10, 4.6), dpi=160)
    fig.patch.set_facecolor(SURFACE)
    style(ax)
    ax.step(xs, quality, where="post", color=SERIES, linewidth=2, label="лучший public до этого номера")
    for p in points:
        if p.get("score") is None:
            continue
        color = SERIES if p["score"] > 0 else ZERO
        ax.plot([p["proposal"]], [p["score"]], marker="o", markersize=8, color=color, markeredgecolor=SURFACE, markeredgewidth=2)
        t = train.get(p["candidate_id"])
        if t is not None:
            ax.plot([p["proposal"]], [t["score"]], marker="o", markersize=7, markerfacecolor="none", markeredgecolor=MUTED, markeredgewidth=1.2)
    ax.plot([], [], marker="o", linestyle="none", color=SERIES, label="public решения")
    ax.plot([], [], marker="o", linestyle="none", color=ZERO, label="public 0, нарушение")
    ax.plot([], [], marker="o", linestyle="none", markerfacecolor="none", markeredgecolor=MUTED, label="train решения")
    ax.set_xlabel("номер зарегистрированного решения", color=MUTED, fontsize=12)
    ax.set_ylabel("ускорение относительно baseline", color=MUTED, fontsize=12)
    ax.set_xticks(range(1, int(curve["horizon"]) + 1, 1 if curve["horizon"] <= 30 else 5))
    ax.set_xlim(0.5, curve["horizon"] + 0.5)
    ax.set_ylim(bottom=0)
    ax.legend(frameon=False, fontsize=10, labelcolor=MUTED, loc="upper left")
    fig.tight_layout(pad=1.2)
    fig.savefig(out, facecolor=SURFACE)
    plt.close(fig)


def plot_lineage(export: dict, public: dict[str, dict], out: Path) -> None:
    """Родословная на осях номер решения и public. Сплошная линия ведет от первого родителя,
    пунктир от второго и следующих. Решения без public стоят на нуле пустыми кружками."""
    cands = sorted(export["candidates"], key=lambda c: c["proposal"])
    pos: dict[str, tuple[int, float]] = {}
    for c in cands:
        m = public.get(c["candidate_id"])
        pos[c["candidate_id"]] = (c["proposal"], m["score"] if m is not None else 0.0)
    fig, ax = plt.subplots(figsize=(10, 5.2), dpi=160)
    fig.patch.set_facecolor(SURFACE)
    style(ax)
    for c in cands:
        xc, yc = pos[c["candidate_id"]]
        for i, p in enumerate(c["parents"]):
            if p not in pos:
                continue
            xp, yp = pos[p]
            ax.plot([xp, xc], [yp, yc], color=MUTED, linewidth=1.0, alpha=0.55 if i == 0 else 0.4,
                    linestyle="-" if i == 0 else (0, (3, 3)), zorder=1)
    for c in cands:
        cid = c["candidate_id"]
        x, y = pos[cid]
        m = public.get(cid)
        if m is None:
            ax.scatter([x], [y], s=70, facecolors=SURFACE, edgecolors=MUTED, linewidths=1.2, zorder=2)
        else:
            color = SERIES if m["score"] > 0 else ZERO
            ax.scatter([x], [y], s=70, color=color, edgecolors=SURFACE, linewidths=1.5, zorder=2)
        ax.annotate(cid, (x, y), textcoords="offset points", xytext=(0, 8), ha="center", fontsize=8, color=INK)
    ax.plot([], [], color=MUTED, linewidth=1.0, label="от первого родителя")
    ax.plot([], [], color=MUTED, linewidth=1.0, linestyle=(0, (3, 3)), label="от второго родителя, слияние")
    ax.scatter([], [], s=70, color=SERIES, label="public решения")
    if any(m["score"] <= 0 for m in public.values()):
        ax.scatter([], [], s=70, color=ZERO, label="public 0, нарушение")
    if any(c["candidate_id"] not in public for c in cands):
        ax.scatter([], [], s=70, facecolors=SURFACE, edgecolors=MUTED, label="public еще не измерен")
    horizon = max(int(export["campaign"].get("max_solutions") or 0), max(x for x, _ in pos.values()))
    ax.set_xticks(range(1, horizon + 1, 1 if horizon <= 30 else 5))
    ax.set_xlim(0.5, horizon + 0.5)
    ax.set_ylim(bottom=-0.4)
    ax.set_xlabel("номер зарегистрированного решения", color=MUTED, fontsize=12)
    ax.set_ylabel("public, ускорение относительно baseline", color=MUTED, fontsize=12)
    ax.legend(frameon=False, fontsize=10, labelcolor=MUTED, loc="upper left")
    fig.tight_layout(pad=1.2)
    fig.savefig(out, facecolor=SURFACE)
    plt.close(fig)


def table(export: dict, public: dict[str, dict], train: dict[str, dict]) -> str:
    lines = ["| № | ID | Родители | Train | Public | Гипотеза |", "|---|---|---|---|---|---|"]
    for c in sorted(export["candidates"], key=lambda c: c["proposal"]):
        cid = c["candidate_id"]
        tr = train.get(cid)
        pu = public.get(cid)
        hyp = " ".join((c.get("hypothesis") or "").split())
        hyp = hyp[:160] + ("…" if len(hyp) > 160 else "")
        tr_text = f"{tr['score']:.3f}" if tr else ""
        pu_text = f"{pu['score']:.3f}" if pu else ""
        parents = ", ".join(c["parents"]) or "нет"
        lines.append(f"| {c['proposal']} | {cid} | {parents} | {tr_text} | {pu_text} | {hyp.replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--export", type=Path, required=True)
    p.add_argument("--curve", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--train-dataset", default="ar02-v2-train")
    p.add_argument("--train-data", type=Path, help="train JSONL, чтобы отличить полный train от подвыборок")
    a = p.parse_args()
    export = json.loads(a.export.read_text())
    curve = json.loads(a.curve.read_text())
    a.out.mkdir(parents=True, exist_ok=True)
    public = measurements(export, "public")
    full_subset = None
    if a.train_data:
        ids = [json.loads(line)["id"] for line in a.train_data.read_text().splitlines() if line.strip()]
        full_subset = hashlib.sha256(json.dumps(ids, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    full_train = {k: v for k, v in measurements(export, "train", full_subset).items() if v["comparison"]["dataset_id"] == a.train_dataset}
    plot_curve(curve, full_train, a.out / "curve.png")
    plot_lineage(export, public, a.out / "lineage.png")
    (a.out / "solutions.md").write_text(table(export, public, full_train))
    print(json.dumps({"proposals": len(export["candidates"]), "public_scored": len(public), "auc": curve.get("auc"),
                      "observed_auc": curve.get("observed_auc"), "final_quality": curve.get("final_quality"),
                      "complete": curve.get("complete")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
