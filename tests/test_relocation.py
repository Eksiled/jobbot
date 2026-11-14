import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_scoring_v2_profiles import profiles

import part_tg_monitor as monitor
import part_tg_outreach as outreach
from core.config import Config, GeneralCfg, NegationCfg, Profile
from core.db import DB
from core.letter_flags import detect_flags
from core.letter_guard import from_profile
from core.relocation import (
    OFFICE_CUT_REASON,
    RELOC_ABROAD,
    RELOC_OK,
    RELOC_UNKNOWN,
    RELOCATION_BADGE,
    apply_relocation_penalty,
    autopilot_relocation_block,
    candidate_city,
    candidate_country,
    has_relocation,
    office_cut,
    office_format,
    relocation_verdict,
    vacancy_countries,
    work_format,
)
from core.text_gen import TextGen, cover_gap_warning, cover_style_warning
from part_hh.runner import HHOfficeCut, _analyze_profiles, _deferred_card, _format_card
from part_tg_outreach import tg_deferred_card

LOCATION = 'Белград; готов к переезду: Кипр, ЕС'
POST = 'Recruiter / Talent Acquisition. Лимассол, Кипр. Работа в офисе, возможен гибрид. Контакт: @cyprusithr_hr'


@pytest.mark.parametrize(('text', 'llm_format', 'fmt', 'expected'), [
    ('работа в офисе', None, None, True), ('on-site', None, None, True),
    ('hybrid', None, None, True), ('on-site; visa sponsorship available', None, None, False),
    ('hybrid; relocation package', None, None, False), ('hybrid; no relocation', None, None, True),
    ('on-site; without visa sponsorship', None, None, True),
    ('hybrid; relocation is not provided', None, None, True),
    ('remote', None, None, False), ('remote or hybrid', None, None, False),
    ('Recruiter', None, None, False), ('Recruiter', 'office', None, True),
    ('Recruiter', 'hybrid', None, True), ('Recruiter', 'remote', None, False),
    ('Recruiter', None, 'hybrid', True),
    ('Remote or hybrid role', 'hybrid', 'unclear', False),
    ('Hybrid, Berlin. Valid work permit required', None, None, True),
    ('Hybrid cloud platform, fully remote team', None, None, False),
])
def test_office_cut(text, llm_format, fmt, expected):
    assert office_cut(text, llm_format=llm_format, fmt=fmt) is expected
    assert (office_format(text, llm_format=llm_format, fmt=fmt) is not None) is expected


@pytest.mark.parametrize(('text', 'llm', 'expected'), [
    ('hybrid', None, 'hybrid'), ('on-site', None, 'onsite'),
    ('role', 'office', 'onsite'), ('role', 'onsite', 'onsite'),
    ('role', 'hybrid', 'hybrid'), ('remote hybrid', 'office', None),
    ('hybrid with visa sponsorship', None, None),
])
def test_office_format(text, llm, expected):
    assert office_format(text, llm_format=llm) == expected


def test_format_acceptance_without_inheritance():
    from core.scoring_v2 import format_accepting_profiles
    a = Profile(scoring={'format_preference': 'remote_only'})
    b = Profile(scoring={'format_preference': 'hybrid'})
    c = Profile(scoring={'format_preference': 'any'})
    d = Profile(scoring={'format_preference': 'office'})
    unspecified = Profile()
    assert format_accepting_profiles({'a': a, 'unspecified': unspecified}, 'hybrid') == {}
    assert format_accepting_profiles({'a': a}, 'onsite') == {}
    assert format_accepting_profiles({'a': a, 'b': b}, 'hybrid') == {'b': b}
    assert format_accepting_profiles({'a': a, 'b': b}, 'onsite') == {}
    assert format_accepting_profiles({'c': c, 'd': d, 'unspecified': unspecified}, 'onsite') == {'c': c, 'd': d}
    assert format_accepting_profiles({'c': c, 'd': d}, 'hybrid') == {'c': c, 'd': d}
    assert format_accepting_profiles({'a': a, 'b': b}, None) == {'a': a, 'b': b}


@pytest.mark.parametrize(('text', 'expected'), [
    ('visa sponsorship available', True), ('relocation package provided', True),
    ('we help you relocate', True), ('релокационный пакет', True), ('оплата переезда', True),
    ('no relocation', False), ('relocation is not provided', False),
    ("we don't sponsor visas", False), ('visa sponsorship is not available', False),
    ('without relocation support', False), ('релокация не предусмотрена', False),
    ('без релокации', False), ('relocation required', False),
    ('relocation at your own expense', False), ('valid work permit required', False),
    ('must have a work permit', False),
])
def test_relocation_offers_not_requirements(text, expected):
    assert has_relocation(text) is expected


@pytest.mark.parametrize(('text', 'expected'), [
    ('Visa sponsorship, we cannot offer remote work', True),
    ('Visa sponsorship we will not provide flexible hours', True),
    ('Visa sponsorship we cannot offer.', False),
    ("Relocation support we can't provide it", False),
    ('Visa sponsorship cannot be offered', False),
    ('Visa sponsorship will not be provided', False),
    ("Visa sponsorship won't be sponsored", False),
    ('Visa sponsorship we cannot offer them', False),
])
def test_relocation_negation_refers_to_offer(text, expected):
    assert has_relocation(text) is expected


@pytest.mark.parametrize(('text', 'expected'), [
    ('Релокационный пакет обязателен к предоставлению', True),
    ('помощь с релокацией обязательна', True),
    ('релокационная поддержка обязательна', True),
    ('релокация пакет обязателен', True),
    ('релокация поддержка обязательна', True),
    ('релокация помощь обязательна', True),
    ('релокация компенсация обязательна', True),
    ('оплата релокации обязательна', True),
    ('компенсация релокации обязательна', True),
    ('предоставляем релокацию обязательно', True),
    ('Релокация обязательна', False),
    ('требуется релокация', False),
    ('переезд обязателен', False),
    ('релокация за свой счёт', False),
])
def test_russian_relocation_requirement_is_bare_noun(text, expected):
    assert has_relocation(text) is expected


@pytest.mark.parametrize('term', ['cloud', 'infrastructure', 'infra', 'model', 'app', 'apps', 'approach', 'environment'])
def test_hybrid_technical_terms_are_not_work_format(term):
    assert work_format(f'We build hybrid {term}') == 'unclear'


@pytest.mark.parametrize(('text', 'location', 'expected'), [
    (POST, LOCATION, RELOC_ABROAD),
    (POST + ' релокационный пакет', LOCATION, RELOC_OK),
    (POST + ' помогаем с переездом', LOCATION, RELOC_OK),
    (POST + ' релокация не предусмотрена', LOCATION, RELOC_ABROAD),
    ('Remote, офис в Лимассоле', LOCATION, RELOC_OK),
    ('Работа в офисе в Белграде', LOCATION, RELOC_OK),
    ('Работа в офисе', LOCATION, RELOC_UNKNOWN),
    (POST, 'неизвестно', RELOC_UNKNOWN),
])
def test_verdict(text, location, expected):
    assert relocation_verdict(text, location) == expected


def test_country_matching():
    assert candidate_country(LOCATION) == 'RS'
    assert candidate_city(LOCATION) == 'Белград'
    assert not vacancy_countries('@cyprusithr https://cyprus.com грузить trust us Римма')
    assert vacancy_countries('Лимассоле, UK, Dubai') == {'CY', 'GB', 'AE'}
    assert not vacancy_countries('trust us and uk')


def test_russian_federation_alias_obeys_word_boundaries():
    assert vacancy_countries('Работа в РФ') == {'RU'}
    assert candidate_country('РФ') == 'RU'
    assert not vacancy_countries('суперРФкомпания')


@pytest.mark.parametrize(('text', 'country'), [
    ('в Дубае', 'AE'), ('в Лимассоле', 'CY'), ('на Кипре', 'CY'),
    ('из Москвы', 'RU'), ('в Риге', 'LV'), ('в Таиланде', 'TH'), ('во Вьетнаме', 'VN'),
])
def test_declined_places(text, country):
    assert vacancy_countries(text) == {country}


def test_country_case_endings_do_not_match_demonyms():
    for text in ('Кипре', 'Кипра', 'Лимасоле'):
        assert vacancy_countries(text) == {'CY'}
    for text in ('Белграде', 'Белграда'):
        assert vacancy_countries(text) == {'RS'}
    assert 'CY' not in vacancy_countries('киприотами')


@pytest.mark.parametrize('text', ['work from office', 'working in the office', 'work in our office',
                                  'in-office', 'in office', 'офисная работа', 'офисный режим'])
def test_onsite_vocabulary_and_remote_precedence(text):
    assert work_format(text) == 'onsite'
    assert work_format('Remote; ' + text) == 'remote'
    assert work_format('office / офис') == 'unclear'


@pytest.mark.parametrize('letter', [
    'Сейчас я в Белграде, предусмотрена ли помощь с релокацией?',
    "I'm currently based in Belgrade. Is relocation support available?",
])
def test_relocation_question_has_no_letter_warnings(letter):
    assert not detect_flags(letter)
    assert not cover_style_warning(letter)
    assert not cover_gap_warning(letter)
    assert not from_profile(Profile(location='Белград')).check(letter)


@pytest.mark.parametrize(('text', 'raw_score', 'cut'), [
    (POST, 92, True), (POST, 50, True), ('Remote, Cyprus', 92, False),
])
def test_monitor_delivery_relocation(tmp_path, monkeypatch, text, raw_score, cut):
    text += '\nОбязанности: подбор'
    db = DB(tmp_path / 'delivery.sqlite')
    profile = Profile(location='Белград; готов к переезду: Кипр', filter_keywords=['подбор'])
    sent = AsyncMock()
    ctx = SimpleNamespace(db=db, log=Mock(), notifier=SimpleNamespace(send=sent),
        textgen=SimpleNamespace(match_score=Mock(return_value=(raw_score, 'match'))),
        app=SimpleNamespace(profile=profile, profiles={'default': profile}, cfg=SimpleNamespace(
            general=SimpleNamespace(timezone='UTC', relocation_penalty=15),
            tg_monitor=SimpleNamespace(min_match_score=40, low_info_cap=30, filter=SimpleNamespace(negation=NegationCfg(), stop_words=[], use_llm=False, llm_on_keyword_match_only=True)))))
    monkeypatch.setattr(monitor, '_sent_ids', set())
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, text, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
            sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None, retry=cut))
        row = db.get_tg_vacancy(vac_id)
        if cut:
            assert row['status'] == 'new' and row['relevance'] == 'rejected'
            assert row['matched_keywords'] == OFFICE_CUT_REASON
            sent.assert_not_awaited()
        else:
            assert row['status'] == 'digested' and row['match_score'] == raw_score
            assert 'штраф −15' not in row['match_reason']
            card = sent.await_args.args[0]
            assert f'🎯 Мэтч: {raw_score}%' in card
            assert RELOCATION_BADGE not in card
    finally:
        db.close()


@pytest.mark.parametrize('text', ['поможем с переездом', 'компенсация переезда', 'оформим визу',
                                  'visa sponsorship', 'help you to relocate', 'relocation support'])
def test_offers(text):
    assert has_relocation(text)


@pytest.mark.parametrize('text', ['без релокации', 'релокация не предусмотрена', 'no relocation',
                                  'relocation is not provided', 'no visa sponsorship', 'willing to relocate'])
def test_no_offers(text):
    assert not has_relocation(text)


@pytest.mark.parametrize('text', [
    'не помогаем с переездом', 'не оплачиваем переезд', 'не предоставляем релокацию',
    'we do not offer relocation', "we don't sponsor visas", 'no visa sponsorship',
    'relocation package is not provided', 'релокационный пакет не предоставляется',
    'релокация, к сожалению, не предусмотрена', 'without relocation', 'нет релокации',
])
def test_negated_offers_with_context(text):
    assert not has_relocation(text)


def test_negation_does_not_cross_clause():
    assert has_relocation('No benefits. Relocation package provided')


def test_mixed_offers_and_penalty():
    assert has_relocation('no relocation. visa support')
    scores = {'a': {'score': 10, 'reason': 'x'}, 'b': {'score': 50, 'reason': ''}}
    result = apply_relocation_penalty(scores, {'a': RELOC_ABROAD, 'b': RELOC_OK}, 15)
    assert result['a']['score'] == 0 and result['a']['reason'].startswith('x; штраф −15')
    assert scores['a']['score'] == 10 and result['b'] == scores['b']
    assert autopilot_relocation_block(RELOC_OK) is None
    assert autopilot_relocation_block(RELOC_ABROAD) and autopilot_relocation_block(RELOC_UNKNOWN)
    assert GeneralCfg().relocation_penalty == 15


def test_cards():
    row = {'id': 1, 'text': POST, 'match_score': 35}
    assert RELOCATION_BADGE in tg_deferred_card(row, LOCATION)
    assert RELOCATION_BADGE not in tg_deferred_card(row, 'Кипр')
    assert RELOCATION_BADGE in _format_card({'title': 'Recruiter', 'company': 'X', 'url': 'url'},
                                             {'score': 35, 'relocation_flag': True})
    assert RELOCATION_BADGE in _deferred_card({'title': 'X', 'recommendation_data': '{"relocation_flag": true}'})


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize(('text', 'expected'), [(POST, True), ('Remote, Limassol', False),
    (POST + ' релокационный пакет', False), ('Работа в офисе в Белграде', False)])
def test_letter_prompt(method, text, expected):
    gen = TextGen.__new__(TextGen)
    gen._draft = Mock(return_value='Draft')
    gen.fallback = None
    getattr(gen, method)(text, Profile(location=LOCATION), cfg=Config())
    prompt = gen._draft.call_args.args[0]
    assert ('предусмотрена ли помощь с релокацией?' in prompt) is expected


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize('location', [None, 'missing'])
def test_letter_prompt_tolerates_missing_location(method, location, monkeypatch):
    profile = SimpleNamespace(style={})
    if location != 'missing':
        profile.location = location
    monkeypatch.setattr('core.text_gen.render_profile', lambda profile: '')
    monkeypatch.setattr('core.text_gen._finalize_contacts', lambda text, *args, **kwargs: text)
    gen = TextGen.__new__(TextGen)
    gen._draft = Mock(return_value='Draft')
    gen.fallback = None
    getattr(gen, method)(POST, profile, cfg=Config())
    assert gen._draft.called


def test_hh_analysis_preserves_raw_best_and_reselects_winner():
    profiles = {'abroad': SimpleNamespace(location=LOCATION, scoring={'format_preference': 'office'}),
                'local': SimpleNamespace(location='Кипр', scoring={'format_preference': 'office'})}
    ctx = SimpleNamespace(app=SimpleNamespace(profiles=profiles, cfg=SimpleNamespace(
        general=GeneralCfg())), textgen=SimpleNamespace(analyze_vacancy=lambda text, profile:
        {'score': 50 if profile is profiles['abroad'] else 40, 'reason': 'match'}))
    result, info = asyncio.run(_analyze_profiles(ctx, POST))
    assert result.best_key == 'local' and info['score'] == 40
    assert info['raw_score'] == 40 and info['language_gate_score'] == 50
    assert not info['relocation_flag']
    assert result.scores['abroad']['score'] == 35


def test_hh_analysis_exposes_raw_score_for_threshold():
    profile = SimpleNamespace(location=LOCATION, scoring={'format_preference': 'office'})
    ctx = SimpleNamespace(app=SimpleNamespace(profiles={'one': profile}, cfg=SimpleNamespace(
        general=GeneralCfg())), textgen=SimpleNamespace(analyze_vacancy=lambda text, profile:
        {'score': 50, 'reason': 'match'}))
    result, info = asyncio.run(_analyze_profiles(ctx, POST))
    assert info['raw_score'] == 50 and info['score'] == result.best_score == 35
    assert info['relocation_flag'] is True


def test_hh_analysis_rejects_office_for_remote_only_profile():
    profile = Profile(scoring={'format_preference': 'remote_only'})
    ctx = SimpleNamespace(app=SimpleNamespace(profiles={'one': profile}, cfg=SimpleNamespace(
        general=GeneralCfg())))
    with pytest.raises(HHOfficeCut):
        asyncio.run(_analyze_profiles(ctx, POST))


@pytest.mark.parametrize('text,reason', [(POST, 'релокация не упомянута'),
                                         ('HR Manager', 'формат работы не указан')])
def test_autopilot_blocks_before_prepare(monkeypatch, text, reason):
    vacancy = {'id': 7, 'text': text, 'outreach_status': None, 'match_scores': '{}',
               'match_score': 90, 'recruiter_contact': '@recruiter', 'sender_username': None}
    db = Mock()
    db.get_meta.return_value = None
    db.tg_outreach_autopilot_candidates.return_value = [vacancy]
    db.get_tg_vacancy.return_value = vacancy
    profile, _ = profiles()
    profile.location = LOCATION
    profile.headline = 'Recruiter'
    cfg = Config()
    cfg.general.autopilot.tg_outreach = True
    cfg.tg_outreach.autopilot_quiet_start = cfg.tg_outreach.autopilot_quiet_end = 0
    ctx = SimpleNamespace(db=db, log=Mock(), notifier=SimpleNamespace(send=AsyncMock()),
        app=SimpleNamespace(profile=profile, profile_for=lambda key: profile, cfg=cfg))
    prepare = AsyncMock()
    monkeypatch.setattr(outreach, '_prepare', prepare)
    monkeypatch.setattr(outreach, '_can_send', lambda ctx: True)
    asyncio.run(outreach.autopilot_tick(ctx))
    prepare.assert_not_awaited()
    db.update_tg_vacancy.assert_called_once_with(7, outreach_status='needs_manual')
    ctx.notifier.send.assert_awaited_once()
    assert reason in ctx.notifier.send.await_args.args[0]


def test_autopilot_remote_reaches_prepare(monkeypatch):
    vacancy = {'id': 7, 'text': 'Remote, Cyprus', 'outreach_status': None, 'match_scores': '{}',
               'match_score': 90, 'recruiter_contact': '@recruiter', 'sender_username': None}
    db = Mock()
    db.get_meta.return_value = None
    db.tg_outreach_autopilot_candidates.return_value = [vacancy]
    cfg = Config()
    cfg.general.autopilot.tg_outreach = True
    cfg.tg_outreach.autopilot_quiet_start = cfg.tg_outreach.autopilot_quiet_end = 0
    profile, _ = profiles()
    profile.headline = 'Recruiter'
    profile.target_roles = ['Recruiter']
    profile.location = LOCATION
    ctx = SimpleNamespace(db=db, log=Mock(), app=SimpleNamespace(
        profile=profile, profile_for=lambda key: profile, cfg=cfg))
    prepare = AsyncMock(return_value=None)
    monkeypatch.setattr(outreach, '_prepare', prepare)
    monkeypatch.setattr(outreach, '_can_send', lambda ctx: True)
    asyncio.run(outreach.autopilot_tick(ctx))
    prepare.assert_awaited_once()


def test_autopilot_missing_profile_location_is_unknown(monkeypatch):
    vacancy = {'id': 7, 'text': POST, 'outreach_status': None, 'match_scores': '{}',
               'match_score': 90, 'recruiter_contact': '@recruiter', 'sender_username': None}
    db = Mock()
    db.get_meta.return_value = None
    db.tg_outreach_autopilot_candidates.return_value = [vacancy]
    db.get_tg_vacancy.return_value = vacancy
    cfg = Config()
    cfg.general.autopilot.tg_outreach = True
    cfg.tg_outreach.autopilot_quiet_start = cfg.tg_outreach.autopilot_quiet_end = 0
    profile, _ = profiles()
    profile.headline = 'Recruiter'
    profile.target_roles = ['Recruiter']
    ctx = SimpleNamespace(db=db, log=Mock(), notifier=SimpleNamespace(send=AsyncMock()),
        app=SimpleNamespace(profile=profile, profile_for=lambda key: profile, cfg=cfg))
    prepare = AsyncMock()
    monkeypatch.setattr(outreach, '_prepare', prepare)
    monkeypatch.setattr(outreach, '_can_send', lambda ctx: True)
    asyncio.run(outreach.autopilot_tick(ctx))
    prepare.assert_not_awaited()
    db.update_tg_vacancy.assert_called_once_with(7, outreach_status='needs_manual')
    ctx.notifier.send.assert_awaited_once()
    assert 'страна вакансии не определена' in ctx.notifier.send.await_args.args[0]


def test_russian_relocation_requirements_are_not_offers():
    from core.relocation import has_relocation
    for text in ('Гибрид, Лимассол. Релокация обязательна', 'требуется релокация',
                 'релокация за свой счёт', 'переезд обязателен', 'релокейт обязателен'):
        assert not has_relocation(text), text
    for text in ('релокационный пакет', 'помощь с релокацией', 'оплата переезда',
                 'предоставляем релокацию', 'relocation package', 'relocation support', 'relocation assistance'):
        assert has_relocation(text), text


def test_work_permit_whitespace_normalization():
    from core.relocation import has_relocation
    for text in ('Work  permit required', 'work\npermit required'):
        assert not has_relocation(text)


def test_hyphenated_technical_hybrid_is_not_office():
    from core.relocation import office_cut
    for text in ('Hybrid-cloud team, fully distributed', 'hybrid-app development'):
        assert not office_cut(text)


def test_trailing_relocation_negations():
    from core.relocation import has_relocation
    for text in ('Офис. Оформим визу не можем', 'Визовая поддержка не делаем',
                 'Визовая поддержка не оформляем', 'Визовая поддержка не помогаем',
                 'Визовая поддержка не спонсируем', 'Visa sponsorship we cannot offer',
                 "Visa sponsorship we can't provide", "Visa sponsorship we won't sponsor",
                 'Visa sponsorship will not be provided', 'Visa sponsorship not offered'):
        assert not has_relocation(text), text


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py
