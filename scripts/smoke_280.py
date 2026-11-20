"""Смоук 25в: пересчёт сохранённых оценок и необязательная проба нейросети."""
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from core.scoring import best_key_from_scores
from core.scoring_v2 import has_role_or_company
from core.scoring_v2_shadow import v2_of
from core.scoring_v2_shadow_io import scores_from_json

# ожидание из docs/match-v1-v2-compare-20nov.md §10/«Решения третий круг»
REFERENCE_WITHOUT_LINKEDIN = 0.835
REFERENCE_TG = 0.804
POSTS = (
    "Ищем Talent Acquisition Partner. Пишите @contact",
    "Открыта позиция рекрутера. Для связи @contact",
    "Hiring: People Operations Specialist. Contact @contact",
    "Нужен HR Business Partner. Отклик: @contact",
    "Recruitment Coordinator wanted. Message @contact",
)


def _numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _identity(entry) -> bool:
    facts = entry.get("facts")
    if isinstance(facts, dict):
        return has_role_or_company(facts)
    return any(item.get("name") in ("role_grade", "company_tier", "company_model")
               and item.get("value") is not None for item in entry["breakdown"])


def recompute(entry):
    """Пересчитать сохранённую разбивку по формуле #144 и решению 25в."""
    if not isinstance(entry, dict):
        return None
    items = entry.get("breakdown")
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        return None
    criteria = [item for item in items if item.get("name") != "salary"]
    if any(not _numeric(item.get("weight")) or
           (item.get("value") is not None and not _numeric(item["value"])) for item in criteria):
        return None
    if any(item.get("value") is not None and not _numeric(item["value"])
           for item in items if item.get("name") == "salary"):
        return None
    bonuses = entry.get("bonuses", {})
    salary_bonus = entry.get("salary_bonus", {})
    if (not isinstance(bonuses, dict) or any(not _numeric(v) for v in bonuses.values())
            or not isinstance(salary_bonus, dict) or not _numeric(salary_bonus.get("points", 0))):
        return None
    weight = sum(item["weight"] for item in criteria)
    if weight <= 0:
        return None
    legacy = "salary_bonus" not in entry and any(item.get("name") == "salary" for item in items)
    values = {item.get("name"): item.get("value") for item in items}
    raw = sum(item["weight"] * (0 if item.get("value") is None or
              (legacy and item.get("name") == "format" and item["value"] == 0.5)
              else item["value"]) for item in criteria) / weight * 100
    salary = (10 if values.get("salary") == 1.0 else -10 if values.get("salary") == 0.0 else 0) if legacy else (
        salary_bonus.get("points", 0))
    final = max(0, min(100, raw + sum(bonuses.values()) + salary))
    cap = entry.get("cap")
    if cap == 70 or (cap == 30 and not _identity(entry)):
        final = min(final, cap)
    return math.floor(final + 0.5)


def auc(rows, score_key="v2"):
    """AUC Манна — Уитни, совпадающие оценки получают половину очка."""
    yes = [row[score_key] for row in rows if row["label"] is True and row.get(score_key) is not None]
    no = [row[score_key] for row in rows if row["label"] is False and row.get(score_key) is not None]
    if not yes or not no:
        return None
    return sum((a > b) + 0.5 * (a == b) for a in yes for b in no) / (len(yes) * len(no))


def collect_rows(conn):
    rows = []
    skipped = 0
    queries = (
        ("tg", "SELECT match_scores, outreach_status, user_feedback FROM tg_vacancies WHERE is_test=0"),
        ("hh", "SELECT match_scores, status, NULL FROM hh_applications"),
        ("linkedin", "SELECT match_scores, status, NULL FROM linkedin_vacancies"),
        ("habr", "SELECT match_scores, status, NULL FROM habr_vacancies"),
    )
    for source, query in queries:
        for raw, status, feedback in conn.execute(query):
            scores = scores_from_json(raw)
            entry = v2_of(scores)
            winner = best_key_from_scores(scores)
            if entry is None or winner is None:
                continue
            score = recompute(entry)
            if score is None:
                skipped += 1
                continue
            yes = status == ("sent" if source in ("tg", "hh") else "applied")
            no = status == "declined" or (source == "tg" and feedback == "disliked")
            label = True if yes else False if no else None
            had_cap = entry.get("cap") == 30
            v1 = scores[winner].get("score")
            rows.append({"source": source, "label": label, "v2": score, "v1": v1 if _numeric(v1) else None,
                         "had_cap": had_cap, "lost_cap": had_cap and _identity(entry),
                         "old": "facts" not in entry})
    return rows, skipped


def offline_result(rows, s, skipped=0):
    labeled = [row for row in rows if row["label"] is not None]
    slices = {"все": labeled, "без LinkedIn": [r for r in labeled if r["source"] != "linkedin"],
              "TG": [r for r in labeled if r["source"] == "tg"],
              "HH": [r for r in labeled if r["source"] == "hh"]}
    pairs = {name: (auc(part), auc(part, "v1")) for name, part in slices.items()}
    def fmt(value):
        return "нет данных" if value is None else f"{value:.3f}"
    detail = (f"размечено {len(labeled)}, да {sum(r['label'] is True for r in labeled)}; пропущено битых: {skipped}; "
              f"потолок 30: {sum(r['had_cap'] for r in rows)}, снят {sum(r['lost_cap'] for r in rows)}; "
              + "; ".join(f"{name} AUC v2/v1 {fmt(v2)}/{fmt(v1)}" for name, (v2, v1) in pairs.items())
              + "; " + "; ".join(
                  f"≥{threshold}: да {sum(r['label'] is True and r['v2'] >= threshold for r in labeled)}, "
                  f"нет {sum(r['label'] is False and r['v2'] >= threshold for r in labeled)}"
                  for threshold in (50, 60, 70)))
    if any(row.get("old") for row in rows):
        detail += "; (старые записи без фактов: роль — по пункту role_grade, компания — по пунктам компании; приближение как в отчёте §8)"
    def difference(value, reference):
        return "нет данных" if value is None else f"{value - reference:+.3f}"
    detail += ("; эталон отчёта §10 (наша установка): без LinkedIn 0.835, TG 0.804; расхождение "
               f"{difference(pairs['без LinkedIn'][0], REFERENCE_WITHOUT_LINKEDIN)} / "
               f"{difference(pairs['TG'][0], REFERENCE_TG)}")
    return (s.ok if labeled else s.skip)("#280", "офлайн пересчёт", detail)


def check_280(install, *, root=None):
    from scripts import smoke_live_checks as s
    root = Path(install.root) if install is not None else Path(root or s.REPO_ROOT)
    path = root / "data" / "db.sqlite"
    if path.is_file():
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as conn:
            rows, skipped = collect_rows(conn)
            results = [offline_result(rows, s, skipped)]
    else:
        results = [s.skip("#280", "офлайн пересчёт", "базы нет")]
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1" or install is None:
        results.append(s.skip("#280", "нейросеть", "нужен JOBBOT_SMOKE_LLM=1 (платные вызовы нейросети)"))
        return results
    from core.config import Settings
    from core.scoring_v2 import effective_scoring, missing_scoring_fields, resolve_preset, score_v2
    from core.text_gen import build_textgen

    profile = next((p for p in install.profiles.values() if not missing_scoring_fields(p)), None)
    if profile is None:
        results.append(s.skip("#280", "нейросеть", "нет полного профиля"))
        return results
    gen = build_textgen(install.cfg.models, Settings(_env_file=str(root / ".env")), db=None, profiles=None)
    if gen is None:
        results.append(s.fail("#280", "нейросеть", "нейросеть не настроена"))
        return results
    scoring = effective_scoring(profile)
    preset = resolve_preset(install.cfg, scoring)
    exercised = 0
    for index, post in enumerate(POSTS, 1):
        facts = gen.extract_match_facts(post, profile)
        result = score_v2(facts, scoring, preset) if isinstance(facts, dict) and preset else None
        empty = isinstance(facts, dict) and facts.get("detail_level") == "empty"
        hit = bool(facts) and empty and has_role_or_company(facts) and result is not None and result.cap != 30
        exercised += bool(hit)
        good = bool(facts) and result is not None and result.score is not None and result.cap != 30 and (not empty or hit)
        detail = (f"detail_level={facts.get('detail_level')}, role_title={facts.get('role_title')}, "
                  f"score={result.score}, cap={result.cap}" if result else "факты не извлечены или нет пресета")
        if result and not empty:
            detail += f"; правило 25в не задето (detail_level={facts.get('detail_level')})"
        results.append((s.ok if good else s.fail)("#280", f"нейросеть {index}", detail))
    results.append((s.ok if exercised else s.fail)("#280", "нейросеть: правило 25в",
                                                    f"проверено правило: {exercised} из {len(POSTS)}"))
    return results
