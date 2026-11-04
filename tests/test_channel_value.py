"""Discovery v2: ценность-за-хит канала + тиринг (чистые функции)."""
from core.config import DiscoveryCfg
from part_tg_monitor.channel_value import (
    classify_tier,
    count_domain_posts,
    value_score,
)

CFG = DiscoveryCfg()


def test_count_domain_posts_word_boundary():
    posts = [
        "Крипто-проект ищет HR-менеджера",   # 'крипт' в начале слова + суффикс -> домен
        "скрипт для рекрутера",               # 'крипт' ВНУТРИ 'скрипт' -> НЕ домен (граница \b, класс A)
        "web3 recruiter needed",              # web3 -> домен
        "обычная вакансия рекрутера",         # не домен
    ]
    assert count_domain_posts(posts, ["крипт", "web3"]) == 2


def test_default_domain_keywords_target_only():
    keywords = set(CFG.value_domain_keywords)
    assert {"crypto", "fintech", "hft"} <= keywords
    assert not {"igaming", "gambling", "betting", "casino", "affiliate", "forex",
                "гемблинг", "беттинг", "казино", "аффилиат", "ставки"} & keywords
    assert count_domain_posts(["iGaming gambling affiliate casino betting forex"],
                              CFG.value_domain_keywords) == 0


def test_count_domain_posts_empty():
    assert count_domain_posts([], CFG.value_domain_keywords) == 0
    assert count_domain_posts(["текст"], []) == 0


def test_value_score_strong_channel_caps_high():
    s = value_score(relevant_posts=5, screened_posts=30, relevance_rate=0.17,
                    subscribers=50000, domain_posts=3, cfg=CFG)
    assert s == 100.0   # 60 релевантность + 30 домен + 10 размер


def test_value_score_domain_bonus_moves_score():
    base = dict(relevant_posts=3, screened_posts=30, relevance_rate=0.1,
                subscribers=1000)
    no_domain = value_score(**base, domain_posts=0, cfg=CFG)
    with_domain = value_score(**base, domain_posts=3, cfg=CFG)
    assert round(with_domain - no_domain, 1) == 30.0   # домен-фит добавляет ровно 0..30


def test_value_score_counts_absolute_not_density():
    # маленький, но плотный канал (2 из 3 постов релевантны) НЕ должен бить
    # крупный с большим АБСОЛЮТНЫМ числом HR-постов (ценность-за-хит, не плотность)
    dense_small = value_score(relevant_posts=2, screened_posts=3, relevance_rate=0.67,
                              subscribers=600, domain_posts=0, cfg=CFG)
    volume_big = value_score(relevant_posts=5, screened_posts=30, relevance_rate=0.17,
                             subscribers=600, domain_posts=0, cfg=CFG)
    assert volume_big > dense_small


def test_value_score_zero_relevance_is_worthless():
    # Крипто-игра (Hamster/CATS/TapSwap): 0 HR-постов, но домен-слов полно + миллионы
    # подписчиков. Домен(30)+размер(10)=40 НЕ должны тащить её в ревью — нет хитов, нет ценности.
    s = value_score(relevant_posts=0, screened_posts=30, relevance_rate=0.0,
                    subscribers=5_000_000, domain_posts=10, cfg=CFG)
    assert s == 0.0
    assert classify_tier(s, 5_000_000, CFG) == "skip"


def test_value_score_one_hr_post_passes_gate():
    # Контроль: 1 HR-пост + целевой домен -> гейт пройден, канал оценивается (не 0, в ревью)
    s = value_score(relevant_posts=1, screened_posts=30, relevance_rate=0.03,
                    subscribers=5000, domain_posts=3, cfg=CFG)
    assert s > 0
    assert classify_tier(s, 5000, CFG) in ("review", "auto")


def test_classify_tier_thresholds():
    big = 10000   # достаточно подписчиков, чтобы флор не вмешивался
    assert classify_tier(CFG.auto_add_min_score, big, CFG) == "auto"
    assert classify_tier(CFG.auto_add_min_score - 0.1, big, CFG) == "review"
    assert classify_tier(CFG.review_min_score, big, CFG) == "review"
    assert classify_tier(CFG.review_min_score - 0.1, big, CFG) == "skip"


def test_classify_tier_tiny_channel_floored_to_review():
    # score тянет на 'auto', но подписчиков < min_subscribers -> 'review' (не авто-добавляем мусор)
    assert classify_tier(90.0, CFG.min_subscribers - 1, CFG) == "review"
    # подписчики неизвестны (None) -> по флору не режем
    assert classify_tier(90.0, None, CFG) == "auto"
    # ровно на флоре -> 'auto'
    assert classify_tier(90.0, CFG.min_subscribers, CFG) == "auto"
