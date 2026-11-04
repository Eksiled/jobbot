"""Ценность-за-хит канала + тиринг (чистые функции, без сети/БД — тестируемо).

Идея (см. память «ценность каналов > плотности»): оценивать канал НЕ только по доле
релевантных постов (relevance_rate), а по ценности-за-хит — сколько реально полезных
HR-вакансий он даёт и насколько они в целевом домене (крипто/финтех/HFT/web3 —
для этого пользователя ПЛЮС, а не шум). На выходе — скор 0..100 и тир:
  auto   — точно годный → авто-добавление в пул;
  review — на грани → очередь ручного ревью (дайджест по запросу, не confirm-each);
  skip   — не берём.
"""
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
    """Ценность канала 0..100 = релевантность (0..60) + домен-фит (0..30) + размер (0..10).

    Релевантность — по АБСОЛЮТНОМУ числу HR-постов в выборке (ценность-за-хит), не по
    плотности: `value_relevant_full` релевантных постов → полный балл. Домен-фит —
    целевой домен добавляет ценности. Размер — лог-шкала подписчиков (мягкий бонус).

    ГЕЙТ: нет HR-хитов (relevant_posts < value_relevant_min) → ценность 0, сколько бы ни
    было домен-фита/размера. Иначе крипто-игра (Hamster/CATS/TapSwap) без единого HR-поста
    набирает домен(30)+размер(10)=40 и лезет в ревью — домен усиливает HR-каналы, не заменяет их."""
    if (relevant_posts or 0) < cfg.value_relevant_min:
        return 0.0
    rel = min(1.0, (relevant_posts or 0) / max(1, cfg.value_relevant_full))
    relevance_pts = 60.0 * rel

    dom = min(1.0, (domain_posts or 0) / max(1, cfg.value_domain_full))
    domain_pts = 30.0 * dom

    size_pts = 0.0
    if subscribers and subscribers > 0:
        size_pts = 10.0 * min(1.0, math.log10(subscribers) / math.log10(max(10, cfg.value_size_full)))

    return round(relevance_pts + domain_pts + size_pts, 1)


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
