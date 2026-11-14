#!/usr/bin/env python3
"""Разметить направление вакансий каталога по уже собранным постам."""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

from core.catalog import looks_like_job_post  # noqa: E402
from core.config import DB_PATH, Settings, load_app  # noqa: E402
from core.db import DB, cache_key, connect_readonly  # noqa: E402
from core.direction import (  # noqa: E402
    DIRECTIONS,
    DOMAINS,
    _distinct_posts,
    apply_job_share,
    classify_direction,
    classify_domain,
    direction_scores,
)
from core.text_gen import TextGen  # noqa: E402
from scripts.catalog_build import POOL_GLOB, collect_from_pools  # noqa: E402

log = logging.getLogger(__name__)
SPAM_CUTOFF = 0.5


def select_rows(rows, pools, *, all_tiers: bool, min_posts: int):
    selected = []
    skipped = Counter()
    for row in rows:
        if not all_tiers:
            if row["tier"] not in ("shortlist", "keep"):
                skipped["tier"] += 1
                continue
            if (row["posts_seen"] or 0) < min_posts:
                skipped["few_posts"] += 1
                continue
            if row["spam_share"] is not None and row["spam_share"] >= SPAM_CUTOFF:
                skipped["spam"] += 1
                continue
        posts = pools.get(row["username"].lstrip("@").lower(), {}).get("texts", [])
        if not posts:
            skipped["no_pool_posts"] += 1
        elif all_tiers and len(_distinct_posts(posts)) < min_posts:
            skipped["few_posts"] += 1
        else:
            selected.append((row, posts))
    return selected, skipped


def should_demote(tier) -> bool:
    return tier in ("shortlist", "keep")


def classify_with_llm(llm: TextGen, prompt: str) -> tuple[str | None, str | None]:
    """Кэшировать только корректные ответы классификатора."""
    # Old direction-only entries have a different kind/key and are intentionally ignored.
    key = cache_key("direction_domain", llm.relevance_model, prompt)
    cached = llm.db.cache_get(key) if llm.db is not None else None
    def parse(answer):
        match = re.search(r'\{[^{}]*\}', answer, re.DOTALL)
        try:
            data = json.loads(match.group()) if match else {}
        except (ValueError, TypeError):
            data = {}
        direction = data.get('direction')
        domain = data.get('domain')
        direction = direction.strip().lower() if isinstance(direction, str) else None
        domain = domain.strip().lower() if isinstance(domain, str) else None
        return (direction if direction in DIRECTIONS else None,
                domain if domain in DOMAINS else None)

    if cached is not None:
        direction, domain = parse(cached)
        if direction is not None and domain is not None:
            return direction, domain
    answer = llm._call(llm.relevance_model, prompt, max_tokens=60, temperature=0.0)
    direction, domain = parse(answer)
    if direction is not None and domain is not None and llm.db is not None:
        llm.db.cache_set(key, "direction_domain", json.dumps({'direction': direction, 'domain': domain}))
    return direction, domain


def build_prompt(posts: list[str]) -> str:
    """Ограничить выборку и попросить модель назвать семейство ролей."""
    sample = "\n\n---\n\n".join(post[:1200] for post in posts[:8])
    return (
        "Определи преобладающее семейство профессий в вакансиях канала, "
        "не отрасль компании. Если несколько семейств ролей без явного лидера, выбери mixed; "
        "если нет известного семейства ролей, выбери other. "
        "Определи также отрасль нанимающих компаний; если она неясна или смешана, выбери none. "
        "Ответь только JSON: {\"direction\": <метка>, \"domain\": <метка>}. "
        "Направления: " + ", ".join(DIRECTIONS) + ". Домены: " + ", ".join(DOMAINS)
        + "\n\nВакансии:\n" + sample
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="Разметить направления каналов")
    ap.add_argument("--pools", default=POOL_GLOB, help="маска jsonl-пулов TGStat")
    ap.add_argument("--min-posts", type=int, default=5, help="минимум просмотренных постов")
    ap.add_argument("--llm", action="store_true", help="уточнить shortlist через DeepSeek")
    ap.add_argument("--all-tiers", action="store_true", help="размечать все тиры")
    ap.add_argument("--llm-all", action="store_true", help="уточнить все каналы с вакансиями через LLM")
    ap.add_argument("--llm-cap", type=int, default=2500, help="лимит попыток LLM, включая попадания в кеш")
    ap.add_argument("--yes", action="store_true", help="подтвердить запись с --llm-all")
    ap.add_argument("--dry-run", action="store_true", help="ничего не записывать в БД")
    args = ap.parse_args()
    if args.llm_cap < 0:
        ap.error("--llm-cap должен быть неотрицательным")
    if args.llm_all and not args.dry_run and not args.yes:
        ap.error("--llm-all без --dry-run требует --yes")
    if args.llm_all:
        print(f"LLM: до {args.llm_cap} вызовов (кап)")
    logging.basicConfig(level=logging.WARNING)
    app = load_app()
    direction_min_job_share = app.cfg.onboard.direction_min_job_share

    pools = collect_from_pools(args.pools)
    db = None
    if args.dry_run:
        # DB.__init__ выполняет миграции, поэтому для dry-run открываем БД только на чтение.
        with closing(connect_readonly(DB_PATH)) as conn:
            rows = conn.execute("SELECT * FROM channel_catalog ORDER BY quality_score DESC LIMIT 100000").fetchall()
    else:
        db = DB(DB_PATH)
        rows = db.get_catalog(limit=100000)

    llm = None
    if args.llm or args.llm_all:
        try:
            settings = Settings()
            llm = TextGen(provider="deepseek", generation_model="deepseek-chat",
                          relevance_model="deepseek-chat", api_key=settings.deepseek_api_key,
                          db=db, request_attempts=1)
            from core.privacy import private_values
            llm.set_private_values(private_values([app.profile, *app.profiles.values()]))
        except Exception as exc:
            log.warning("DeepSeek недоступен, остаётся keyword-разметка: %s", exc)

    counts: Counter[str] = Counter()
    domains: Counter[str] = Counter()
    selected, skipped = select_rows(rows, pools, all_tiers=args.all_tiers, min_posts=args.min_posts)
    tiers = Counter()
    spam_labeled = llm_attempts = llm_failures = 0
    cap_hit = False
    demoted = 0
    no_jobs = 0
    try:
        for row, posts in selected:
            uname = row["username"]
            tiers[row["tier"] if row["tier"] is not None else "none"] += 1
            spam_labeled += row["spam_share"] is not None and row["spam_share"] >= SPAM_CUTOFF
            job_texts = [post for post in posts if looks_like_job_post(post)]
            no_jobs += not job_texts
            label, confidence = classify_direction(job_texts)
            domain = classify_domain(job_texts, row['category'] if 'category' in row.keys() else None)
            hits = json.dumps({key: value for key, value in direction_scores(job_texts).items() if value},
                              ensure_ascii=False, sort_keys=True)
            wants_llm = job_texts and llm is not None and (args.llm_all or (args.llm and row["tier"] == "shortlist"))
            if wants_llm and args.llm_all and llm_attempts >= args.llm_cap:
                if not cap_hit:
                    log.warning("LLM cap reached (%s)", args.llm_cap)
                    cap_hit = True
            elif wants_llm:
                try:
                    llm_attempts += 1
                    llm_direction, llm_domain = classify_with_llm(llm, build_prompt(job_texts))
                    if args.llm_all and (llm_direction not in DIRECTIONS or llm_domain not in DOMAINS):
                        raise ValueError("invalid direction/domain")
                    if llm_direction is not None:
                        label = llm_direction
                    else:
                        log.warning("@%s: некорректный direction LLM; оставлена keyword-метка", uname)
                    if llm_domain is not None:
                        domain = llm_domain
                    else:
                        log.warning("@%s: некорректный domain LLM; оставлена keyword-метка", uname)
                except Exception as exc:
                    llm_failures += 1
                    log.warning("@%s: ошибка LLM; оставлена keyword-метка: %s", uname, exc)
            total_posts = len(_distinct_posts(posts))
            job_posts = len(_distinct_posts(job_texts))
            original_label = label
            if should_demote(row["tier"]):
                label = apply_job_share(label, job_posts, total_posts, direction_min_job_share)
            demoted += label == "other" and original_label != "other"
            counts[label] += 1
            domains[domain] += 1
            print(f"@{uname}: {label}, domain={domain} (keyword confidence={confidence:.2f}, "
                  f"job share={job_posts}/{total_posts}={job_posts / total_posts if total_posts else 0:.2%})")
            if db is not None:
                db.upsert_catalog_channel(uname, direction=label, domain=domain, direction_hits=hits)
    finally:
        if db is not None:
            db.close()
    print(f"Размечено: {sum(counts.values())}; пропущено: {sum(skipped.values())}")
    print(f"нет постов в пулах: {skipped['no_pool_posts']}")
    print(f"мало постов в пулах: {skipped['few_posts'] if args.all_tiers else 0}")
    print(f"спам-каналов размечено: {spam_labeled}")
    print(f"LLM: попыток={llm_attempts}, ошибок={llm_failures}, кап достигнут={'да' if cap_hit else 'нет'}")
    tier_keys = ['shortlist', 'keep', 'drop', 'none'] + sorted(k for k in tiers if k not in ('shortlist', 'keep', 'drop', 'none'))
    print("По тирам: " + ", ".join(f"{key}={tiers[key]}" for key in tier_keys))
    print(f"без вакансий → other: {no_jobs}")
    print(f"Понижено по доле вакансий: {demoted}")
    print("По направлениям: " + ", ".join(f"{key}={counts[key]}" for key in DIRECTIONS))
    print("По доменам: " + ", ".join(f"{key}={domains[key]}" for key in DOMAINS))


if __name__ == "__main__":
    main()
