"""Тесты каталога каналов (core/catalog.py) — чистые правила, без сети/БД."""
from __future__ import annotations

import pytest

import core.catalog as catalog
from core.catalog import (
    broadcast_texts,
    catalog_tier,
    channel_quality,
    channel_spam_share,
    confidence,
    job_rate,
    job_signal,
    looks_like_job_post,
    normalize_post,
)
from part_tg_monitor.filtering import _kw_hit

VACANCY_RU = (
    "Вакансия: Product Manager в финтех-стартап. Обязанности: развитие продукта. "
    "Требования: опыт работы от 3 лет. Зарплата: 250 000 ₽. Удалённо."
)
VACANCY_EN = (
    "We are hiring a Talent Acquisition Partner. Responsibilities: full-cycle hiring. "
    "Requirements: 3+ years. Full-time, remote. Competitive salary."
)


def test_detects_russian_vacancy():
    assert looks_like_job_post(VACANCY_RU)


def test_detects_english_vacancy():
    assert looks_like_job_post(VACANCY_EN)


def test_single_marker_is_not_enough():
    """Одиночный маркер не делает пост вакансией — иначе аналитика/новости протекают."""
    aналитика = "Средняя зарплата в IT выросла на 12% за год — данные отчёта."
    assert job_signal(aналитика) == 1       # маркер ровно один: «зарплата»
    assert not looks_like_job_post(aналитика)


def test_overlapping_phrases_count_as_one_signal():
    for phrase in ("We are hiring!", "Now hiring!", "полная занятость"):
        assert job_signal(phrase) == 1
        assert not looks_like_job_post(phrase)
    assert job_signal("We are hiring! Salary available") == 2
    assert job_signal("We are hiring! We are hiring!") == 1


@pytest.mark.parametrize(("kw", "text"), [
    ("hiring", "We are HIRING!"),
    ("hiring", "prehiring"),
    ("ta manager", "task manager"),
    ("ta manager", "TA\nmanagers"),
    ("условия работы", "Условиями работы"),
    ("условия работы", "предусловиями работы"),
    ("c++", "C++ developer"),
])
def test_job_signal_matches_filter_keyword_rule(monkeypatch, kw, text):
    monkeypatch.setattr(catalog, "JOB_MARKERS_HEAD", (kw,))
    monkeypatch.setattr(catalog, "JOB_MARKERS_BODY", ())
    assert bool(job_signal(text)) == _kw_hit(text, kw)


def test_invalid_and_fractional_sizes_do_not_reduce_score():
    base = channel_quality(job_posts=10, posts_seen=10, avg_views=None, posts_per_day=None)
    for value in (0.5, "bad", float("inf"), float("nan")):
        assert channel_quality(job_posts=10, posts_seen=10, avg_views=value,
                               posts_per_day=None) == base
    assert channel_quality(job_posts=10, posts_seen=10, avg_views=1000,
                           posts_per_day=None, subscribers="bad") > base


def test_bare_job_word_is_not_a_marker():
    """Слово 'job' само по себе маркером НЕ считается: в Telegram это сплошь названия
    токенов и проектов. Жанр несут 'job opening' / 'hiring' и структура вакансии."""
    assert job_signal("Новый job-токен уже на бирже, листинг завтра!") == 0


def test_body_markers_catch_vacancy_without_the_word():
    """Вакансия без слова «вакансия» ловится структурными маркерами тела."""
    text = "Обязанности: вести подбор. Требования: английский B2. Полная занятость."
    assert looks_like_job_post(text)


def test_job_seeker_post_is_not_a_vacancy():
    """Анти-жанр: соискатель ищет работу — это не предложение работы."""
    text = ("Ищу работу: рекрутер, опыт работы 5 лет, резюме по ссылке. "
            "Требования к позиции: удалённо.")
    assert not looks_like_job_post(text)


def test_recommendation_post_is_not_a_vacancy():
    """Реальный кейс из выдачи TGStat: рекомендация специалиста, а не вакансия."""
    text = ("Коллеги, хочу порекомендовать специалиста на позицию HRBP / People Partner "
            "(удалённо). Обязанности и требования обсуждаемы, зарплата по договорённости.")
    assert not looks_like_job_post(text)


def test_word_boundary_no_substring_match():
    """Класс A: матч по границе слова, не подстрокой."""
    # 'работа' внутри 'наработал' не должна считаться маркером
    assert job_signal("Наработали базу за месяц") == 0


def test_job_rate_counts_only_job_posts():
    posts = [VACANCY_RU, VACANCY_EN, "Биткоин обновил максимум", "Доброе утро!"]
    assert job_rate(posts) == 0.5


def test_job_rate_empty_is_zero():
    assert job_rate([]) == 0.0


def test_confidence_grows_with_sample():
    assert confidence(0) == 0.0
    assert confidence(1) < confidence(5) < confidence(10)
    assert confidence(10) == 1.0
    assert confidence(50) == 1.0


def test_single_post_channel_is_discounted():
    """Канал с одним постом 1/1 не должен выглядеть лучше канала с 10/10."""
    one = channel_quality(job_posts=1, posts_seen=1, avg_views=5000, posts_per_day=1.0)
    many = channel_quality(job_posts=10, posts_seen=10, avg_views=5000, posts_per_day=1.0)
    assert one < many


def test_no_job_posts_scores_zero_regardless_of_size():
    """Гейт: крупный активный канал без вакансий не лезет в каталог как источник."""
    assert channel_quality(job_posts=0, posts_seen=30, avg_views=500000,
                           posts_per_day=20.0) == 0.0


def test_quality_rewards_clean_channel_over_noisy():
    """При равном объёме вакансий чистый канал лучше зашумлённого."""
    clean = channel_quality(job_posts=20, posts_seen=20, avg_views=10000, posts_per_day=2.0)
    noisy = channel_quality(job_posts=20, posts_seen=200, avg_views=10000, posts_per_day=2.0)
    assert clean > noisy


def test_volume_outweighs_purity():
    """Ценность-за-хит, а не плотность: 44 вакансии из 117 постов полезнее, чем
    15 из 15. Реальный случай: @ustaffing проигрывал чату подработки."""
    big_noisy = channel_quality(job_posts=44, posts_seen=117, avg_views=None,
                                posts_per_day=2.0)
    small_clean = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                                  posts_per_day=2.0)
    assert big_noisy > small_clean


def test_chat_is_penalised_against_channel():
    """Чат (постит кто угодно) как источник систематически хуже канала."""
    chan = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                           posts_per_day=2.0, is_chat=False)
    chat = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                           posts_per_day=2.0, is_chat=True)
    assert chat < chan


def test_subscribers_preferred_over_views():
    """Подписчики надёжнее просмотров: при их наличии размер считается по ним."""
    by_subs = channel_quality(job_posts=10, posts_seen=20, avg_views=10,
                              posts_per_day=1.0, subscribers=50000)
    by_views = channel_quality(job_posts=10, posts_seen=20, avg_views=10,
                               posts_per_day=1.0)
    assert by_subs > by_views


def test_rate_is_clamped_when_sources_disagree():
    """Баг ревью: job_posts > posts_seen (метрики из разных источников) уводил
    genre_pts за потолок 55 и ломал шкалу 0..100."""
    inconsistent = channel_quality(job_posts=5, posts_seen=2, avg_views=None,
                                   posts_per_day=None)
    consistent = channel_quality(job_posts=5, posts_seen=5, avg_views=None,
                                 posts_per_day=None)
    assert inconsistent <= consistent
    assert inconsistent <= 100.0


def test_missing_activity_does_not_inflate_score():
    """Баг ревью: темп постинга, посчитанный по узкому окну выдачи, давал полный
    балл активности почти всем. Теперь при неизвестном темпе (None) баллы за
    активность просто не начисляются."""
    unknown = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                              posts_per_day=None)
    known = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                            posts_per_day=2.0)
    assert unknown < known


def test_tier_thresholds():
    assert catalog_tier(80.0) == "shortlist"
    assert catalog_tier(20.0) == "keep"
    assert catalog_tier(1.0) == "drop"


def test_normalize_broadcast_template():
    first = "🔥 Вакансия: рекрутер, зарплата 100 000 ₽! https://example.com/a @first"
    second = "💼 ВАКАНСИЯ — рекрутер; зарплата 250000 $ www.example.org/b @second"
    assert normalize_post(first) == normalize_post(second) == "вакансия рекрутер зарплата"
    assert normalize_post(first) != normalize_post("Вакансия: разработчик, удалённо")


def test_normalize_bare_telegram_links():
    assert normalize_post("Вакансия рекрутер t.me/first") == normalize_post(
        "Вакансия рекрутер telegram.me/second"
    ) == "вакансия рекрутер"


def test_broadcast_requires_distinct_channels():
    posts = {"a": ["Общая вакансия", "Общая вакансия", "Редкая вакансия"],
             "b": ["Общая вакансия", "Редкая вакансия"],
             "c": ["Общая вакансия", "🔥 123"]}
    assert broadcast_texts(posts) == {normalize_post("Общая вакансия")}


def test_channel_spam_share():
    broadcasts = {normalize_post("Общая вакансия")}
    assert channel_spam_share(["Общая вакансия", "ОБЩАЯ вакансия!"], broadcasts) == 1.0
    assert channel_spam_share(["Другая вакансия"], broadcasts) == 0.0
    assert channel_spam_share([], broadcasts) == 0.0


def test_tier_caps_broadcast_channels_without_changing_drop():
    assert catalog_tier(80.0, spam_share=0.5) == "keep"
    assert catalog_tier(80.0, spam_share=0.49) == "shortlist"
    assert catalog_tier(1.0, spam_share=1.0) == "drop"


def test_tier_keep_preserves_other_direction_channels():
    """Канал другого направления держим в каталоге ('keep'), а не выбрасываем:
    ровно та ошибка, из-за которой discovery потерял 212 job-каналов."""
    score = channel_quality(job_posts=3, posts_seen=20, avg_views=3000, posts_per_day=1.0)
    assert catalog_tier(score) in ("keep", "shortlist")
