# -*- coding: utf-8 -*-
"""Диаграмма: конверсия откликов в собеседования (Huntr Q1 2026, из обзоров Glever/AIApply)."""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

plt.rcParams["font.family"] = ["DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

fig, axes = plt.subplots(1, 3, figsize=(13, 4.2))
fig.patch.set_facecolor("#fbfbf8")
C1, C2 = "#2f6f4f", "#c0504d"

groups = [
    ("Откликов в неделю", [("11–20 (целевые)", 9.25), ("100+ (массово)", 2.58)]),
    ("Резюме под вакансию", [("Адаптированное", 4.23), ("Базовое", 2.07)]),
    ("Откликов в одну компанию", [("Один", 6.07), ("8 и более", 1.91)]),
]
for ax, (title, pairs) in zip(axes, groups):
    labels = [p[0] for p in pairs]
    vals = [p[1] for p in pairs]
    colors = [C1, C2]
    bars = ax.bar(labels, vals, color=colors, width=0.55)
    ax.set_title(title, fontsize=12, fontweight="bold")
    ax.set_ylabel("Конверсия в собес, %", fontsize=10)
    ax.set_ylim(0, max(vals) * 1.35)
    ax.bar_label(bars, fmt="%.2f%%", fontsize=11, fontweight="bold")
    ax.tick_params(axis="x", labelsize=10)
    for s in ["top", "right"]:
        ax.spines[s].set_visible(False)
    ax.set_facecolor("#fbfbf8")

fig.suptitle("Качество бьёт количество: конверсия по данным Huntr (Q1 2026)", fontsize=14, fontweight="bold")
fig.tight_layout(rect=[0, 0, 1, 0.93])
out = r"G:\jobbot\Bild\reports\interview_rates_huntr_2026.png"
fig.savefig(out, dpi=150, bbox_inches="tight")
print(out)
