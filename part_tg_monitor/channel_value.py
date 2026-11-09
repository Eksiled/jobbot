"""Generic channel value and tiers; domain mentions are informational only."""
from __future__ import annotations

import math

from part_tg_monitor.filtering import _kw_hit


def count_domain_posts(posts: list[str], domain_keywords: list[str]) -> int:
    """Сколько постов упоминают целевой домен (крипто/финтех/HFT/web3). По границе
    НАЧАЛА слова (reuse _kw_hit = \\bКЛЮЧ\\w*, класс A): 'крипт' ловит 'Крипто', но не
    'скрипт' (нет границы перед 'крипт' внутри слова). Суффикс \\w* допускает склонения."""
    if not domain_keywords:
        return 0
    n = 0
    for text in posts:
        if text and any(_kw_hit(text, kw) for kw in domain_keywords if kw):
            n += 1
    return n


def value_score(*, relevant_posts: int, screened_posts: int, relevance_rate: float,
                subscribers: int | None, domain_posts: int, cfg) -> float:
    """Score generic HR volume and channel size; domain counts are informational."""
    if (relevant_posts or 0) < cfg.value_relevant_min:
        return 0.0
    rel = min(1.0, (relevant_posts or 0) / max(1, cfg.value_relevant_full))
    relevance_pts = 60.0 * rel

    size_pts = 0.0
    if subscribers and subscribers > 0:
        size_pts = 10.0 * min(1.0, math.log10(subscribers) / math.log10(max(10, cfg.value_size_full)))

    # Personal domain preferences must not influence channel pool decisions.
    return round(relevance_pts + size_pts, 1)


def classify_tier(score: float, subscribers: int | None, cfg) -> str:
    """score + размер -> 'auto' / 'review' / 'skip'. Крошечные каналы (мусор/мёртвые)
    не авто-добавляем: при известных подписчиках ниже min_subscribers тир 'auto'
    понижается до 'review' (на глаз пользователя), а не уходит в пул без спроса."""
    if score >= cfg.auto_add_min_score:
        tier = "auto"
    elif score >= cfg.review_min_score:
        tier = "review"
    else:
        return "skip"
    if tier == "auto" and subscribers is not None and subscribers < cfg.min_subscribers:
        return "review"
    return tier
