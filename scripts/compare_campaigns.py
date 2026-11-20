"""Сравнение кривых нескольких кампаний арены на одном графике, не больше трех.

Вход это выгрузки evaluator.search curve кампаний на одном и том же public.
uv run python scripts/compare_campaigns.py \
  --curve "кампания 1=results/main/curve-public.json" \
  --curve "кампания 2=results/repeat/curve-public.json" \
  --out results/repeat/compare.png
Печатает AUC, итоговое качество и номер решения, на котором кривая впервые
перешла заданные пороги.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from campaign_report import MUTED, SURFACE, style  # noqa: E402

COLORS = ["#2a78d6", "#d9622b", "#1baf7a"]  # категориальные слоты 1-3, порядок не меняется
THRESHOLDS = [2.0, 4.0, 8.0]


def series(curve: dict) -> tuple[list[int], list[float]]:
    xs, ys = [], []
    for p in curve["points"]:
        q = p.get("observed_quality")
        if q is None:
            q = p.get("quality")
        xs.append(p["proposal"])
        ys.append(float("nan") if q is None else q)
    return xs, ys


def first_reach(xs: list[int], ys: list[float], level: float) -> int | None:
    for x, y in zip(xs, ys):
        if not math.isnan(y) and y >= level:
            return x
    return None


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--curve", action="append", required=True, help="подпись=путь к curve.json")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    if len(a.curve) > len(COLORS):
        raise SystemExit(f"не больше {len(COLORS)} кампаний на одном графике")
    fig, ax = plt.subplots(figsize=(10, 4.6), dpi=160)
    fig.patch.set_facecolor(SURFACE)
    style(ax)
    horizon = 0
    report = []
    for (spec, color) in zip(a.curve, COLORS):
        label, path = spec.split("=", 1)
        curve = json.loads(Path(path).read_text())
        horizon = max(horizon, int(curve["horizon"]))
        xs, ys = series(curve)
        ax.step(xs, ys, where="post", color=color, linewidth=2, label=label)
        last = max((i for i, y in enumerate(ys) if not math.isnan(y)), default=None)
        if last is not None:
            ax.annotate(f"{ys[last]:.2f}".replace(".", ","), (xs[last], ys[last]), textcoords="offset points",
                        xytext=(6, 4), fontsize=10, color=MUTED)
        report.append({
            "label": label, "proposals": curve["actual_proposals"], "complete": curve["complete"],
            "auc": curve.get("auc"), "observed_auc": curve.get("observed_auc"),
            "final_quality": curve.get("final_quality"),
            "first_reach": {str(t): first_reach(xs, ys, t) for t in THRESHOLDS},
        })
    ax.set_xticks(range(1, horizon + 1))
    ax.set_xlim(0.5, horizon + 0.5)
    ax.set_ylim(bottom=0)
    ax.set_xlabel("номер зарегистрированного решения", color=MUTED, fontsize=12)
    ax.set_ylabel("лучший public до этого номера", color=MUTED, fontsize=12)
    ax.legend(frameon=False, fontsize=11, labelcolor=MUTED, loc="upper left")
    fig.tight_layout(pad=1.2)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(a.out, facecolor=SURFACE)
    plt.close(fig)
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
