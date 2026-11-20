# -*- coding: utf-8 -*-
"""Статистика бота: вакансии по источникам + V1/V2 мэтчинг. Read-only к боевой БД."""
import sqlite3, json, io, sys
from collections import defaultdict
import pandas as pd

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

con = sqlite3.connect("file:G:/jobbot/Bild/data/db.sqlite?mode=ro", uri=True)

def load(t, dcol):
    df = pd.read_sql_query(
        f"SELECT * FROM {t}", con)
    df["source"] = t
    df["date"] = pd.to_datetime(df[dcol], utc=True, errors="coerce").dt.date
    return df

tg = load("tg_vacancies", "created_at")
hh = load("hh_applications", "created_at")
habr = load("habr_vacancies", "created_at")
li = load("linkedin_vacancies", "created_at")

# ---------- парсинг V1/V2 из match_scores ----------
def parse_scores(row):
    """Возвращает список (profile, v1, v1_reason, v2, v2_raw, v2_reason)."""
    raw = row.get("match_scores")
    out = []
    if not raw or not isinstance(raw, str):
        return out
    try:
        data = json.loads(raw)
    except Exception:
        return out
    for prof, v in data.items():
        if prof == "v2" or not isinstance(v, dict):
            continue
        v1 = v.get("score")
        v2 = (v.get("v2") or {})
        out.append((prof, v1, v.get("reason"), v2.get("score"), v2.get("raw"), v2.get("reason")))
    return out

pair_rows = []
for src, df, idcol in [("TG", tg, "id"), ("HH", hh, "id"), ("Habr", habr, "id"), ("LinkedIn", li, "id")]:
    for _, r in df.iterrows():
        title = r.get("title") if pd.notna(r.get("title")) else ""
        company = r.get("company") if pd.notna(r.get("company")) else ""
        url = r.get("url") or r.get("apply_url") or ""
        text = r.get("text") if "text" in df.columns and isinstance(r.get("text"), str) else ""
        for prof, v1, v1r, v2, raw, reason in parse_scores(r):
            pair_rows.append({
                "source": src, "vacancy_id": r[idcol], "profile": prof,
                "v1": v1, "v1_reason": v1r, "v2": v2, "v2_raw": raw, "v2_reason": reason,
                "delta": (v2 - v1) if (v2 is not None and v1 is not None) else None,
                "title": title, "company": company, "url": url, "text": text,
                "status": r.get("status"), "date": r.get("date"),
            })
pairs = pd.DataFrame(pair_rows)

# ---------- сводка по источникам ----------
print("=== Источники: объёмы и статусы ===")
for name, df in [("TG", tg), ("HH", hh), ("Habr", habr), ("LinkedIn", li)]:
    dmin, dmax = df["date"].dropna().min(), df["date"].dropna().max()
    print(f"\n--- {name}: {len(df)} строк, {dmin} .. {dmax}")
    print(df["status"].value_counts().to_string())

print("\n=== TG: каналы-топ ===")
print(tg["source_channel"].value_counts().head(15).to_string())

print("\n=== TG relevance ===")
print(tg["relevance"].value_counts(dropna=False).to_string())

print("\n=== Исходы (outcome) ===")
for name, df in [("TG", tg), ("HH", hh), ("Habr", habr), ("LinkedIn", li)]:
    print(f"--- {name}")
    print(df["outcome"].value_counts(dropna=False).head(10).to_string())

# ---------- V1/V2 статистика ----------
print("\n=== V1 vs V2: сколько вакансий имеют разбор ===")
have = pairs.dropna(subset=["v1"])
print("профиль-разборов всего:", len(pairs), "| с v1:", len(have), "| с v2:", pairs["v2"].notna().sum())

print("\n=== V1/V2 по источникам ===")
g = have.groupby("source").agg(
    разборов=("v1", "size"),
    с_v2=("v2", lambda s: s.notna().sum()),
    avg_v1=("v1", "mean"),
    avg_v2=("v2", "mean"),
).round(1)
print(g.to_string())

print("\n=== V1/V2 по профилям ===")
g2 = have.groupby("profile").agg(
    разборов=("v1", "size"),
    с_v2=("v2", lambda s: s.notna().sum()),
    avg_v1=("v1", "mean"),
    avg_v2=("v2", "mean"),
).round(1).sort_values("разборов", ascending=False)
print(g2.to_string())

print("\n=== V1 vs V2: средняя дельта по источникам (где есть оба) ===")
both = have.dropna(subset=["v2"])
print((both.groupby("source").apply(lambda d: (d["v2"] - d["v1"]).mean())).round(2).to_string())

print("\n=== V1/V2 по дням ===")
g3 = have.groupby(["date", "source"]).agg(avg_v1=("v1", "mean"), avg_v2=("v2", "mean"), n=("v1", "size")).round(1)
print(g3.to_string())

# ---------- daily counts ----------
daily = pd.concat([
    tg.groupby("date").size().rename("TG"),
    hh.groupby("date").size().rename("HH"),
    habr.groupby("date").size().rename("Habr"),
    li.groupby("date").size().rename("LinkedIn"),
], axis=1).fillna(0).astype(int)
print("\n=== Вакансий по дням ===")
print(daily.to_string())

# ---------- выгрузка в Excel ----------
path = r"G:\jobbot\Bild\reports\bot_stats_2026-11-20.xlsx"
import os
os.makedirs(os.path.dirname(path), exist_ok=True)

def slim(df, cols):
    return df[[c for c in cols if c in df.columns]].copy()

with pd.ExcelWriter(path, engine="openpyxl") as w:
    summary = pd.DataFrame([
        {"source": "Telegram", "rows": len(tg), "from": str(tg["date"].dropna().min()), "to": str(tg["date"].dropna().max()),
         "statuses": json.dumps(tg["status"].value_counts().to_dict(), ensure_ascii=False)},
        {"source": "HH", "rows": len(hh), "from": str(hh["date"].dropna().min()), "to": str(hh["date"].dropna().max()),
         "statuses": json.dumps(hh["status"].value_counts().to_dict(), ensure_ascii=False)},
        {"source": "Habr", "rows": len(habr), "from": str(habr["date"].dropna().min()), "to": str(habr["date"].dropna().max()),
         "statuses": json.dumps(habr["status"].value_counts().to_dict(), ensure_ascii=False)},
        {"source": "LinkedIn", "rows": len(li), "from": str(li["date"].dropna().min()), "to": str(li["date"].dropna().max()),
         "statuses": json.dumps(li["status"].value_counts().to_dict(), ensure_ascii=False)},
    ])
    summary.to_excel(w, sheet_name="Сводка", index=False)
    daily.to_excel(w, sheet_name="По дням")

    slim(tg, ["id", "date", "source_channel", "status", "relevance", "match_score", "match_reason",
              "outcome", "outcome_at", "outreach_status", "origin_kind", "origin_label",
              "published_at", "apply_url"]).to_excel(w, sheet_name="TG", index=False)
    slim(hh, ["id", "date", "vacancy_id", "title", "company", "status", "skip_reason", "match_score",
              "match_reason", "outcome", "outcome_at", "sent_at", "published_at", "url"]).to_excel(w, sheet_name="HH", index=False)
    slim(habr, ["id", "date", "habr_id", "title", "company", "status", "match_score", "best_score",
                "outcome", "outcome_at", "published_at", "url"]).to_excel(w, sheet_name="Habr", index=False)
    slim(li, ["id", "date", "linkedin_id", "title", "company", "location", "status", "match_score",
              "best_score", "outcome", "outcome_at", "posted_at", "url", "search_origin"]).to_excel(w, sheet_name="LinkedIn", index=False)

    pairs.to_excel(w, sheet_name="V1V2 разборы", index=False)
    both2 = pairs.dropna(subset=["v1", "v2"]).copy()
    disputed = both2[both2["delta"].abs() >= 20].sort_values("delta", key=abs, ascending=False)
    disputed.to_excel(w, sheet_name="Спорные пары |d|>=20", index=False)
    print("\nспорных пар (|d|>=20):", len(disputed), "из", len(both2), "с обеими оценками")
    have.groupby(["source", "profile"]).agg(
        разборов=("v1", "size"), с_v2=("v2", lambda s: s.notna().sum()),
        avg_v1=("v1", "mean"), avg_v2=("v2", "mean"),
        med_v1=("v1", "median"), med_v2=("v2", "median"),
    ).round(1).reset_index().to_excel(w, sheet_name="V1V2 статистика", index=False)
    have.groupby(["date", "source"]).agg(
        n=("v1", "size"), avg_v1=("v1", "mean"), avg_v2=("v2", "mean"),
    ).round(1).reset_index().to_excel(w, sheet_name="V1V2 по дням", index=False)

print("\nSaved:", path)
con.close()
