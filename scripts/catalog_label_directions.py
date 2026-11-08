#!/usr/bin/env python3
"""Разметить направление вакансий каталога по уже собранным постам."""
from __future__ import annotations

import argparse
import json
import logging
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
from core.config import DB_PATH, Settings  # noqa: E402
from core.db import DB, cache_key, connect_readonly  # noqa: E402
from core.direction import (  # noqa: E402
    DIRECTIONS,
    DOMAINS,
    classify_direction,
    classify_domain,
    direction_scores,
)
from core.text_gen import TextGen  # noqa: E402
from scripts.catalog_build import POOL_GLOB, collect_from_pools  # noqa: E402

log = logging.getLogger(__name__)
SPAM_CUTOFF = 0.5


def classify_with_llm(llm: TextGen, prompt: str) -> str:
    """Кэшировать только корректные ответы классификатора."""
    key = cache_key("direction", llm.relevance_model, prompt)
    cached = llm.db.cache_get(key) if llm.db is not None else None
    if cached is not None:
        return cached
    answer = llm._call(llm.relevance_model, prompt, max_tokens=20, temperature=0.0).strip().lower()
    if answer in DIRECTIONS and llm.db is not None:
        llm.db.cache_set(key, "direction", answer)
    return answer


def build_prompt(posts: list[str]) -> str:
    """Ограничить выборку и попросить модель назвать семейство ролей."""
    sample = "\n\n---\n\n".join(post[:1200] for post in posts[:8])
    return (
        "Определи преобладающее семейство профессий в вакансиях канала, "
        "не отрасль компании. Если несколько семейств ролей без явного лидера, выбери mixed; "
        "если нет известного семейства ролей, выбери other. "
        "Ответь ровно одной меткой из списка: " + ", ".join(DIRECTIONS)
        + "\n\nВакансии:\n" + sample
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="Разметить направления каналов")
    ap.add_argument("--pools", default=POOL_GLOB, help="маска jsonl-пулов TGStat")
    ap.add_argument("--min-posts", type=int, default=5, help="минимум просмотренных постов")
    ap.add_argument("--llm", action="store_true", help="уточнить shortlist через DeepSeek")
    ap.add_argument("--dry-run", action="store_true", help="ничего не записывать в БД")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)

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
    if args.llm:
        try:
            llm = TextGen(provider="deepseek", generation_model="deepseek-chat",
                          relevance_model="deepseek-chat", api_key=Settings().deepseek_api_key,
                          db=db)
        except Exception as exc:
            log.warning("DeepSeek недоступен, остаётся keyword-разметка: %s", exc)

    counts: Counter[str] = Counter()
    domains: Counter[str] = Counter()
    skipped = 0
    try:
        for row in rows:
            if (
                row["tier"] not in ("shortlist", "keep")
                or (row["posts_seen"] or 0) < args.min_posts
                or (row["spam_share"] is not None and row["spam_share"] >= SPAM_CUTOFF)
            ):
                skipped += 1
                continue
            uname = row["username"]
            posts = pools.get(uname.lstrip("@").lower(), {}).get("texts", [])
            job_texts = [post for post in posts if looks_like_job_post(post)]
            if not job_texts:
                skipped += 1
                continue
            label, confidence = classify_direction(job_texts)
            domain = classify_domain(job_texts, row['category'] if 'category' in row.keys() else None)
            hits = json.dumps({key: value for key, value in direction_scores(job_texts).items() if value},
                              ensure_ascii=False, sort_keys=True)
            if args.llm and row["tier"] == "shortlist" and llm is not None:
                try:
                    answer = classify_with_llm(llm, build_prompt(job_texts))
                    if answer in DIRECTIONS:
                        label = answer
                    else:
                        log.warning("@%s: некорректный ответ LLM; оставлена keyword-метка", uname)
                except Exception as exc:
                    log.warning("@%s: ошибка LLM; оставлена keyword-метка: %s", uname, exc)
            counts[label] += 1
            domains[domain] += 1
            print(f"@{uname}: {label}, domain={domain} (keyword confidence={confidence:.2f})")
            if db is not None:
                db.upsert_catalog_channel(uname, direction=label, domain=domain, direction_hits=hits)
    finally:
        if db is not None:
            db.close()
    print(f"Размечено: {sum(counts.values())}; пропущено: {skipped}")
    print("По направлениям: " + ", ".join(f"{key}={counts[key]}" for key in DIRECTIONS))
    print("По доменам: " + ", ".join(f"{key}={domains[key]}" for key in DOMAINS))


if __name__ == "__main__":
    main()
