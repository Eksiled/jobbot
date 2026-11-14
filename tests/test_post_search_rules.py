from datetime import UTC, datetime
from types import SimpleNamespace

from core.config import NegationCfg
from part_tg_monitor.post_search import (
    aggregate_hits,
    build_notice,
    channels_word,
    generic_vacancy,
    phrase_matches,
    preview_eligible,
    preview_stats,
)

FILTER = SimpleNamespace(negation=NegationCfg(), stop_words=['курс'], require_remote=True)
# Ключи generic-гейта — объединение filter_keywords профилей (#148 п.2); role_exclude
# профиля в generic-гейт не входит.
PROFILES = {'hr': SimpleNamespace(filter_keywords=['рекрут'], role_exclude=['массовый']),
            'other': SimpleNamespace(filter_keywords=['recruit'], role_exclude=[])}


def test_phrase_requires_each_word_at_word_boundary_and_normalizes_yo():
    assert phrase_matches('Подбор персонала и рекрутёр', 'подбор персонал')
    assert phrase_matches('RECRUITER for talent acquisition', 'Talent acquisition')
    assert phrase_matches('Рекрутер в офис', 'рекрутёр')
    assert not phrase_matches('task manager', 'ask manager')
    assert not phrase_matches('talent recruiter', 'talent acquisition')


def test_generic_gate_ignores_personal_filters():
    assert generic_vacancy('Вакансия: рекрутер, массовый подбор, офис', FILTER, PROFILES)
    assert not generic_vacancy('Курс: вакансия рекрутер', FILTER, PROFILES)


def test_aggregation_deduplicates_posts_and_excludes_known():
    row = dict(username='JobsHR', channel_id=12, access_hash=34, is_broadcast=True,
               views=50, msg_id=1, date='2026-11-01', text='Вакансия рекрутер в офис',
               query='рекрут')
    hits = aggregate_hits([row, {**row, 'query': 'вакансия'}], FILTER, profiles=PROFILES)
    assert len(hits) == 1
    assert hits[0]['hits'] == 1 and hits[0]['distinct_queries'] == 2
    assert hits[0]['peer_id'] == 12 and hits[0]['access_hash'] == 34
    assert not aggregate_hits([row], FILTER, profiles=PROFILES, rejected=['@jobshr'])
    assert not aggregate_hits([row], FILTER, profiles=PROFILES, queued=[{'username': 'JobsHR'}])


def test_preview_remote_is_informational():
    now = datetime(2026, 11, 10, tzinfo=UTC)
    stats = preview_stats([{'text': 'Вакансия рекрутер, офис', 'date': now.timestamp()}], FILTER, profiles=PROFILES)
    cfg = SimpleNamespace(max_silence_days=30, min_hr_share=0.15, max_ad_share=0.5)
    assert stats['remote_share'] == 0
    assert preview_eligible(stats, cfg, now)
    assert not preview_eligible({**stats, 'ad_share': 0.6}, cfg, now)


def test_ad_markers_distinguish_vacancy_rates_from_betting():
    for text in ('Вакансия рекрутер: полная ставка', 'Вакансия: ставка 150к'):
        assert preview_stats([{'text': text}], FILTER, profiles=PROFILES)['ad_share'] == 0
    for text in ('ставки на спорт', 'фрибет', 'казино', 'букмекер', 'микрозайм', 'заём'):
        assert preview_stats([{'text': text}], FILTER, profiles=PROFILES)['ad_share'] == 1


def test_preview_rejects_stale_or_low_hr_share():
    now = datetime(2026, 11, 10, tzinfo=UTC)
    cfg = SimpleNamespace(max_silence_days=30, min_hr_share=0.15, max_ad_share=0.5)
    stats = preview_stats([{'text': 'Вакансия рекрутер, офис', 'date': now.timestamp()}], FILTER, profiles=PROFILES)
    assert not preview_eligible({**stats, 'hr_vacancy_share': 0.1}, cfg, now)
    assert not preview_eligible({**stats, 'last_post_date': '2026-01-01T00:00:00+00:00'}, cfg, now)
    assert not preview_eligible(preview_stats([], FILTER, profiles=PROFILES), cfg, now)


def notice_candidate(name, queries=1):
    return dict(username=name, title='<HR>', distinct_queries=queries, hits=3,
                hr_vacancy_share=0.5, remote_share=0, ad_share=0,
                last_post_date='2026-11-10', language='ru', examples=['<job>'])


def test_notice_escapes_and_offers_remove_or_retry_per_channel():
    """Regression: added channels get a remove button, failed ones a reason and a retry."""
    text, buttons = build_notice([notice_candidate('bad'), notice_candidate('good', 2)],
                                 {'bad': '<Locked> & busy'})
    assert text.splitlines()[0] == '➕ Добавил на чтение 1 канал из поиска по постам:'
    assert '&lt;HR&gt;' in text and '&lt;job&gt;' in text and '<HR>' not in text
    assert text.count('не добавлен') == 1
    assert '  ⚠️ не добавлен (&lt;Locked&gt; &amp; busy)' in text
    assert text.index('@good') < text.index('@bad') < text.index('не добавлен')
    assert buttons == [[('🗑 убрать @good', 'psd:rm:good')], [('➕ @bad', 'psd:add:bad')]]


def test_notice_without_failures_and_respects_card_max():
    """Regression: no failure lines when all succeed; the notice never exceeds card_max."""
    text, buttons = build_notice([notice_candidate(f'c{i}') for i in range(3)], card_max=2)
    assert text.startswith('➕ Добавил на чтение 2 канала из')
    assert 'не добавлен' not in text
    assert [row[0][1] for row in buttons] == ['psd:rm:c0', 'psd:rm:c1']


def test_channels_word_russian_plural():
    """Regression: the notice header uses the right plural form, including 11-14 and 21+."""
    forms = {0: 'каналов', 1: 'канал', 2: 'канала', 4: 'канала', 5: 'каналов', 11: 'каналов',
             12: 'каналов', 14: 'каналов', 20: 'каналов', 21: 'канал', 22: 'канала',
             111: 'каналов'}
    assert {count: channels_word(count) for count in forms} == forms


def test_notice_header_plural_and_all_failed():
    """Regression: header counts added channels with a plural; all failed gets a warning."""
    for count, word in ((1, 'канал'), (2, 'канала'), (5, 'каналов'), (11, 'каналов'),
                        (21, 'канал'), (22, 'канала')):
        text, _ = build_notice([notice_candidate(f'c{i}') for i in range(count)], card_max=30)
        assert text.splitlines()[0] == f'➕ Добавил на чтение {count} {word} из поиска по постам:'
    candidates = [notice_candidate('a'), notice_candidate('b')]
    text, buttons = build_notice(candidates, {'a': 'Error', 'b': 'Error'})
    assert text.splitlines()[0] == '⚠️ Не удалось добавить каналы из поиска по постам:'
    assert 'Добавил на чтение' not in text and text.count('не добавлен') == 2
    assert [row[0][1] for row in buttons] == ['psd:add:a', 'psd:add:b']


def test_notice_truncates_long_failure_reason():
    """Regression: a long failure reason cannot push the notice past the Telegram limit."""
    text, _ = build_notice([notice_candidate('bad')], {'bad': 'x' * 500})
    assert 'x' * 60 in text and 'x' * 61 not in text


def test_generic_gate_uses_union_of_profile_keywords_and_never_global():
    assert generic_vacancy('Vacancy: recruiter', FILTER, {'other': PROFILES['other']})
    assert not generic_vacancy('Vacancy: recruiter', FILTER, {'hr': PROFILES['hr']})
    # профили без ключей: generic-гейт ничего не пропускает (никакого глобального списка)
    legacy = SimpleNamespace(negation=NegationCfg(), keywords=['recruit'], stop_words=[], role_exclude=[])
    assert not generic_vacancy('Vacancy: recruiter', legacy, {'a': SimpleNamespace(filter_keywords=[])})
    assert not generic_vacancy('Vacancy: recruiter', legacy, {})
