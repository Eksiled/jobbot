from datetime import UTC, datetime
from types import SimpleNamespace

from part_tg_monitor.post_search import (
    aggregate_hits,
    generic_vacancy,
    phrase_matches,
    preview_eligible,
    preview_stats,
)

FILTER = SimpleNamespace(keywords=['рекрут', 'recruit'], stop_words=['курс'],
                         role_exclude=['массовый'], require_remote=True)


def test_phrase_requires_each_word_at_word_boundary_and_normalizes_yo():
    assert phrase_matches('Подбор персонала и рекрутёр', 'подбор персонал')
    assert phrase_matches('RECRUITER for talent acquisition', 'Talent acquisition')
    assert phrase_matches('Рекрутер в офис', 'рекрутёр')
    assert not phrase_matches('task manager', 'ask manager')
    assert not phrase_matches('talent recruiter', 'talent acquisition')


def test_generic_gate_ignores_personal_filters():
    assert generic_vacancy('Вакансия: рекрутер, массовый подбор, офис', FILTER)
    assert not generic_vacancy('Курс: вакансия рекрутер', FILTER)


def test_aggregation_deduplicates_posts_and_excludes_known():
    row = dict(username='JobsHR', channel_id=12, access_hash=34, is_broadcast=True,
               views=50, msg_id=1, date='2026-11-01', text='Вакансия рекрутер в офис',
               query='рекрут')
    hits = aggregate_hits([row, {**row, 'query': 'вакансия'}], FILTER)
    assert len(hits) == 1
    assert hits[0]['hits'] == 1 and hits[0]['distinct_queries'] == 2
    assert hits[0]['peer_id'] == 12 and hits[0]['access_hash'] == 34
    assert not aggregate_hits([row], FILTER, rejected=['@jobshr'])
    assert not aggregate_hits([row], FILTER, queued=[{'username': 'JobsHR'}])


def test_preview_remote_is_informational():
    now = datetime(2026, 11, 10, tzinfo=UTC)
    stats = preview_stats([{'text': 'Вакансия рекрутер, офис', 'date': now.timestamp()}], FILTER)
    cfg = SimpleNamespace(max_silence_days=30, min_hr_share=0.15, max_ad_share=0.5)
    assert stats['remote_share'] == 0
    assert preview_eligible(stats, cfg, now)
    assert not preview_eligible({**stats, 'ad_share': 0.6}, cfg, now)


def test_ad_markers_distinguish_vacancy_rates_from_betting():
    for text in ('Вакансия рекрутер: полная ставка', 'Вакансия: ставка 150к'):
        assert preview_stats([{'text': text}], FILTER)['ad_share'] == 0
    for text in ('ставки на спорт', 'фрибет', 'казино', 'букмекер', 'микрозайм', 'заём'):
        assert preview_stats([{'text': text}], FILTER)['ad_share'] == 1


def test_preview_rejects_stale_or_low_hr_share():
    now = datetime(2026, 11, 10, tzinfo=UTC)
    cfg = SimpleNamespace(max_silence_days=30, min_hr_share=0.15, max_ad_share=0.5)
    stats = preview_stats([{'text': 'Вакансия рекрутер, офис', 'date': now.timestamp()}], FILTER)
    assert not preview_eligible({**stats, 'hr_vacancy_share': 0.1}, cfg, now)
    assert not preview_eligible({**stats, 'last_post_date': '2026-01-01T00:00:00+00:00'}, cfg, now)
    assert not preview_eligible(preview_stats([], FILTER), cfg, now)
