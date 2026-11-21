import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

import part_tg_monitor as monitor
from core.agency import (
    AGENCY,
    AGENCY_BADGE,
    AGENCY_CLIENT,
    AGENCY_UNKNOWN,
    agency_verdict,
    apply_agency_cap,
)
from core.config import GeneralCfg, NegationCfg, Profile, TgMonitorCfg
from core.db import DB
from core.relocation import RELOC_ABROAD, apply_relocation_penalty
from core.scoring import best_key_from_scores
from part_hh import runner
from part_hh.runner import _analyze_profiles, _deferred_card, _format_card
from part_tg_outreach import tg_deferred_card

POST = 'Кадровое агентство match ищет Senior-рекрутера для закрытия IT-вакансий клиентов (PM, Lead, Head, C-level)'
AGENCY_FIXTURE = ('Senior IT-рекрутер — удалённо\nМы — кадровое агентство полного цикла (executive search и IT-подбор), работаем с финтех- и крипто-компаниями.\nЗадачи: закрывать вакансии наших клиентов — от middle до C-level, сорсинг, интервью, презентация кандидатов заказчику.\nТребования: опыт IT-рекрутинга от 3 лет.\nФормат: полностью удалённо, оклад + бонус за закрытие.\nОтклик: @smoke_recruiter_6')


@pytest.mark.parametrize('text', [
    'Мы — кадровое агентство', 'мы рекрутинговое агентство', POST,
    'рекрутер в кадровое агентство', 'в наше кадровое агентство', 'в нашем кадровом агентстве',
    'нашего кадрового агентства', 'наше HR-агентство', 'мы — executive search компания',
    'мы — RPO-провайдер', 'RPO-компания ищет', 'аутстафф-компания ищет',
    'we are a recruitment agency', 'we are an executive search firm',
    "we're a staffing company", 'join our recruitment agency', 'our recruitment agency',
    'recruiting agency is hiring', 'staffing firm is looking', 'executive search firm seeks',
    'Мы — кадровое агентство. наши клиенты — IT-компании',
    'IT SCOUT — кадровое агентство. Ищем рекрутера',
    'Компания IT SCOUT — кадровое агентство полного цикла',
    '«Хантер» — рекрутинговое агентство', 'Our executive search firm is hiring',
    'Кадровое агентство IT SCOUT в поиске рекрутера',
    'We are an RPO provider', 'we are an RPO company',
    'Мы — международное кадровое агентство', 'мы — небольшое HR-агентство',
    'We are an international recruitment agency', 'we are a boutique executive search firm',
    'Our recruitment agency is hiring',
    'Мы — кадровое агентство. Задачи: готовить shortlist для клиента',
    'Мы — кадровое агентство, закрываем вакансии для наших клиентов',
])
def test_self_identification(text):
    assert agency_verdict(text) == AGENCY


@pytest.mark.parametrize('text', [
    'Our recruitment agency partners help us fill vacancies. We are hiring an in-house recruiter.',
    'Do not join our recruitment agency partners; this is an in-house recruiter role.',
    'An external recruitment agency is hiring for us. This HR manager will join our internal team.',
    'Мы — кадровое агентство. Ищем in-house рекрутера в штат компании',
    'We are a recruitment agency client looking for an internal HR manager.',
    'We are a recruitment agency client looking for an HR manager.',
])
def test_in_house_and_agency_client_are_unknown(text):
    assert agency_verdict(text, 'recruitment agency' if 'in-house' in text else '') == AGENCY_UNKNOWN


@pytest.mark.parametrize('marker', [
    'in-house', 'inhouse', 'инхаус', 'ин-хаус', 'internal recruiter', 'internal team',
    'internal hr', 'internal talent', 'internal role', 'internal position', 'our internal team',
    'внутренний рекрутер', 'внутреннего рекрутёра', 'внутренняя команда', 'внутренний hr',
    'внутреннего подбора', 'в штат компании', 'в штат продукта',
])
def test_in_house_markers_override_agency(marker):
    assert agency_verdict(f'We are a recruitment agency. {marker}') == AGENCY_UNKNOWN


@pytest.mark.parametrize('suffix', ['partner', 'partners', 'client', 'clients', 'vendor', 'vendors', 'services'])
def test_english_agency_noun_modifiers_are_not_self_identification(suffix):
    assert agency_verdict(f'We are a recruitment agency {suffix} looking for an HR manager.') == AGENCY_UNKNOWN


def test_in_house_boundaries_and_client_priority():
    assert agency_verdict('We are a recruitment agency. in-housekeeper') == AGENCY
    assert agency_verdict('Our client needs an in-house recruiter', 'recruitment agency') == AGENCY_CLIENT
    assert agency_verdict(POST) == AGENCY
    assert agency_verdict(POST, 'IT-рекрутмент, executive search (кадровое агентство)') == AGENCY
    assert agency_verdict(AGENCY_FIXTURE) == AGENCY


@pytest.mark.parametrize('text', [
    'опыт работы в кадровом агентстве — плюс', 'experience in a recruitment agency is a plus',
    'опыт executive search', 'experience with RPO vendors', 'работали с кадровыми агентствами',
    'superpower agencyx', 'shortlist для клиента',
    'Требования: опыт работы рекрутером в кадровом агентстве от 2 лет',
    'рекрутер в кадровом агентстве', 'работа с кадровым агентством',
    'Experience working with our recruitment agency is required',
    'Experience working through our recruitment agency is required',
    'Мы не кадровое агентство, а продуктовая финтех-компания. Ищем рекрутера',
    'Мы — не кадровое агентство', 'Мы — ни кадровое агентство',
    'We are not a recruitment agency', "We're not a recruitment agency",
    'We are a not recruitment agency', 'We are a no recruitment agency',
    'Опыт работы в HR — кадровое агентство или in-house',
    'Предыдущее место — кадровое агентство, плюс',
    'В нашем агентстве недвижимости ищем HR-менеджера',
    'Join our agency! Digital marketing agency is hiring a recruiter',
    'Our agency is hiring a recruiter', 'Join our staffing team',
])
def test_ambiguous_text_is_not_agency(text):
    assert agency_verdict(text) == AGENCY_UNKNOWN


@pytest.mark.parametrize('text', [
    'Наш клиент — финтех-компания, ищем рекрутера в штат',
    'Our client, a crypto exchange, is looking for a Talent Acquisition Lead',
    'Мы — кадровое агентство, ищем для нашего клиента',
    'нашего клиента', 'нашему клиенту', 'нашим клиентом', 'нашем клиенте',
    'наш заказчик', 'нашего заказчика', 'в компанию клиента', 'в команду нашего клиента',
    'компания-клиент', 'on behalf of the client', 'for a client',
    'Мы — кадровое агентство. Ищем рекрутера для клиента',
    'We are a recruitment agency hiring for the client',
])
def test_client_priority(text):
    assert agency_verdict(text, 'executive search', 'кадровое агентство') == AGENCY_CLIENT


@pytest.mark.parametrize('suffix', [
    'base', 'list', 'portfolio', 'roster', 'network', 'pool', 'companies', 'side', '-facing',
])
def test_client_modifier_is_not_client_verdict(suffix):
    separator = '' if suffix.startswith('-') else ' '
    assert agency_verdict(f'We are a recruitment agency. Our client{separator}{suffix} includes fintech') == AGENCY


@pytest.mark.parametrize('verb', ['ищем', 'ищет', 'подбираем', 'нанимаем', 'в поиске'])
def test_russian_client_hiring_phrases(verb):
    assert agency_verdict(f'Мы — кадровое агентство. {verb} специалиста для заказчика') == AGENCY_CLIENT


@pytest.mark.parametrize('verb', ['hiring', 'looking', 'recruiting', 'seeking'])
def test_english_client_hiring_phrases(verb):
    assert agency_verdict(f'We are a recruitment agency {verb} for the client') == AGENCY_CLIENT
    assert agency_verdict(f'We are a recruitment agency {verb} for the clients') == AGENCY


def test_client_hiring_is_confined_to_one_sentence_and_distance():
    assert agency_verdict('Мы — кадровое агентство. Ищем рекрутера. Для клиента') == AGENCY
    assert agency_verdict('Мы — кадровое агентство. Ищем ' + 'x' * 61 + ' для клиента') == AGENCY


def test_fields_and_real_case():
    domain = 'IT-рекрутмент, executive search (кадровое агентство)'
    company = 'Кадровое агентство match'
    assert agency_verdict(POST, domain, company) == AGENCY
    assert agency_verdict('', 'финтех', company) == AGENCY_UNKNOWN
    assert agency_verdict('', '', company) == AGENCY_UNKNOWN
    assert agency_verdict('', 'IT-рекрутмент', company) == AGENCY
    for domain in ('fintech, executive search', 'хедхантинг', 'staffing'):
        assert agency_verdict('', domain) == AGENCY_UNKNOWN
        assert agency_verdict('', domain, company) == AGENCY
    for domain in ('КАДРОВОЕ АГЕНТСТВО', 'рекрутинговое агентство', 'HR-агентство',
                   'агентство по подбору', 'recruitment agency', 'recruiting agency',
                   'staffing agency', 'staffing company', 'staffing firm', 'RPO',
                   'аутстаффинг', 'outstaffing', 'аутсорсинг подбора',
                   'аутсорсинг персонала', 'аутсорсинг рекрутинга'):
        assert agency_verdict('', domain) == AGENCY
    scores = {key: {'score': score, 'reason': 'match'} for key, score in
              [('senior_ta', 92), ('lead', 88), ('pm_hrtech', 55)]}
    capped = apply_agency_cap(scores, AGENCY, dict.fromkeys(scores, 75))
    assert [entry['score'] for entry in capped.values()] == [75, 75, 55]
    assert capped['senior_ta']['raw_score'] == 92 and capped['lead']['raw_score'] == 88
    assert 'потолок 75' in capped['senior_ta']['reason']
    assert 'потолок 75' in capped['lead']['reason']
    assert capped['pm_hrtech']['reason'] == 'match' and scores['senior_ta']['score'] == 92
    result = apply_relocation_penalty(capped, {'senior_ta': RELOC_ABROAD}, 15)
    assert result['senior_ta']['score'] == 60
    assert 'потолок 75' in result['senior_ta']['reason'] and 'штраф −15' in result['senior_ta']['reason']


def test_cap_edges():
    scores = {'none': {'score': 90}, 'bool': {'score': 90}, 'equal': {'score': 75},
              'text': {'score': '90'}, 'invalid': None}
    caps = {'none': None, 'bool': True, 'equal': 75, 'text': 75, 'invalid': 75}
    assert apply_agency_cap(scores, AGENCY, caps) == scores
    assert apply_agency_cap({'x': {'score': 90}}, AGENCY_CLIENT, {'x': 75})['x']['score'] == 90
    assert apply_agency_cap({'x': {'score': 90, 'raw_score': 95}}, AGENCY, {'x': 75})['x']['raw_score'] == 95


def test_best_key_breaks_capped_ties_with_integer_raw_score():
    scores = {'low': {'score': 75, 'raw_score': 80}, 'high': {'score': 75, 'raw_score': 95}}
    assert best_key_from_scores(json.loads(json.dumps(scores))) == 'high'
    assert best_key_from_scores({'first': {'score': 75}, 'second': {'score': 75, 'raw_score': True}}) == 'first'
    assert best_key_from_scores({'first': {'score': 75}, 'second': {'score': 75, 'raw_score': '95'}}) == 'first'
    assert best_key_from_scores({'first': {'score': 76}, 'second': {'score': 75, 'raw_score': 95}}) == 'first'


def test_analysis_conflict_and_capped_tie():
    profiles = {'low': Profile(agency_cap=75), 'high': Profile(agency_cap=75)}
    analyses = [{'score': 80, 'reason': 'low', 'domain': 'IT-рекрутмент (кадровое агентство)'},
                {'score': 95, 'reason': 'high', 'company': 'наш клиент — финтех'}]
    ctx = NS(app=NS(profiles=profiles, cfg=NS(general=GeneralCfg())),
             textgen=NS(analyze_vacancy=Mock(side_effect=analyses)))
    result, info = asyncio.run(_analyze_profiles(ctx, 'Recruiter'))
    assert result.best_score == 95 and not info['agency_flag']
    ctx.textgen.analyze_vacancy.side_effect = [dict(score=80, reason='low'), dict(score=95, reason='high')]
    result, info = asyncio.run(_analyze_profiles(ctx, POST))
    assert result.best_key == 'high' and result.best_score == 75 and info['raw_score'] == 95
    assert best_key_from_scores(json.loads(json.dumps(result.scores))) == 'high'


def test_hh_agency_cap_reselects_winner_and_preserves_winner_raw_score():
    profiles = {'a': Profile(agency_cap=75), 'b': Profile()}
    analyses = [{'score': 80, 'reason': 'a'}, {'score': 76, 'reason': 'b'}]
    ctx = NS(app=NS(profiles=profiles, cfg=NS(general=GeneralCfg())),
             textgen=NS(analyze_vacancy=Mock(side_effect=analyses)))
    result, info = asyncio.run(_analyze_profiles(ctx, POST))
    assert result.best_key == 'b' and result.best_score == 76
    assert result.scores['a']['score'] == 75
    assert info['raw_score'] == 76 and info['language_gate_score'] == 80


@pytest.mark.parametrize('value', ['75', 150, -1, True])
def test_invalid_profile_cap(value):
    assert Profile(agency_cap=value).agency_cap is None


def test_profile_caps():
    assert Profile(agency_cap=75).agency_cap == 75
    assert Profile().agency_cap is None
    root = Path(__file__).resolve().parents[1] / 'config'
    for name in ('profile.example.yaml',):
        assert Profile.model_validate(yaml.safe_load((root / name).read_text(encoding='utf-8'))).agency_cap == 75


def test_hh_analysis_and_cards():
    profile = Profile(agency_cap=75, scoring={'format_preference': 'office', 'location_country': 'Serbia'})
    ctx = NS(app=NS(profiles={'one': profile}, cfg=NS(general=GeneralCfg())),
             textgen=NS(analyze_vacancy=lambda text, profile: {'score': 92, 'reason': 'ok', 'domain': 'executive search'}))
    text = POST + '. Кипр, работа в офисе'
    scores, info = asyncio.run(_analyze_profiles(ctx, text))
    assert scores.best_score == 60 and info['raw_score'] == 92 and info['agency_flag']
    assert AGENCY_BADGE in _format_card({'title': 'Recruiter', 'company': 'X', 'url': 'url'}, info)
    assert AGENCY_BADGE in _deferred_card({'title': 'X', 'recommendation_data': json.dumps(info)})
    assert AGENCY_BADGE in tg_deferred_card({'id': 1, 'text': text}, 'Белград')
    scores, info = asyncio.run(_analyze_profiles(ctx, 'Наш клиент — финтех, удалённо'))
    assert scores.best_score == 92 and not info['agency_flag']


def test_hh_language_cap_sets_gate():
    profile = Profile(languages=['Russian native', 'English C1'], filter_keywords=['recruiting'])
    ctx = NS(app=NS(profiles={'one': profile}, cfg=NS(general=GeneralCfg())),
             textgen=NS(analyze_vacancy=lambda *_: {'score': 80, 'reason': 'ok'}))
    scores, info = asyncio.run(_analyze_profiles(ctx, 'German is required'))
    assert scores.best_score == 30
    assert info['language_gate_score'] == 30


def test_hh_scores_only_gate_eligible_profiles():
    from part_tg_monitor.filtering import gate_eligible_profiles

    a = Profile(filter_keywords=['designer'])
    b = Profile(filter_keywords=['developer'])
    profiles = {'a': a, 'b': b}
    analyze = Mock(side_effect=lambda text, profile: {'score': 50 if profile is a else 99, 'reason': 'ok'})
    ctx = NS(app=NS(profiles=profiles, cfg=NS(general=GeneralCfg())),
             textgen=NS(analyze_vacancy=analyze))
    eligible = gate_eligible_profiles('Designer\nRemote position', profiles, (), llm_without_keywords=False, negation=NegationCfg())
    result, _ = asyncio.run(_analyze_profiles(ctx, 'Remote position', eligible))
    assert result.best_key == 'a' and set(result.scores) == {'a'}
    analyze.assert_called_once_with('Remote position', a)


@pytest.mark.parametrize(('title', 'description', 'expected'), [
    ('Designer', 'Remote position with design responsibilities', 'scored'),
    ('Designer', 'Работа в офисе, обязанности: дизайн', 'office'),
    ('Analyst', 'Remote position with analytics responsibilities', 'empty'),
])
def test_hh_cycle_gates_profiles_before_scoring(tmp_path, monkeypatch, title, description, expected):
    from core.config import Config, ResumeBinding

    db = DB(tmp_path / 'hh_gate.sqlite')
    cfg = Config()
    cfg.resumes = [ResumeBinding(key=key, title=key, profile=f'{key}.yaml', professional_role=[118])
                   for key in ('a', 'b')]
    profiles = {'a': Profile(filter_keywords=['designer'], scoring={'format_preference': 'remote_only'}),
                'b': Profile(filter_keywords=['developer'], scoring={'format_preference': 'office'})}
    analyze = Mock(side_effect=lambda text, profile: {'score': 50 if profile is profiles['a'] else 99,
                                                       'reason': 'ok'})
    vacancy = {'id': '1', 'title': title, 'company': 'Example', 'url': 'https://hh.ru/vacancy/1'}

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[vacancy]))
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value=description))
    monkeypatch.setattr(runner.parser, 'parse_published_at', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, '_send_screen_results', AsyncMock(return_value=0))
    ctx = NS(db=db, log=logging.getLogger('test'), app=NS(cfg=cfg, profiles=profiles),
             textgen=NS(analyze_vacancy=analyze), notifier=NS(send=AsyncMock()), run_id='run',
             hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False)
    try:
        asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
        row = db.hh_get('1')
        if expected == 'scored':
            assert set(json.loads(row['match_scores'])) == {'a'}
            analyze.assert_called_once_with(description, profiles['a'])
        else:
            analyze.assert_not_called()
            assert row['status'] == 'skipped'
            if expected == 'office':
                assert row['skip_reason'] == runner.OFFICE_CUT_REASON
    finally:
        db.close()


@pytest.mark.parametrize('retry', [False, True])
@pytest.mark.parametrize('text, expected', [
    ('Designer remote. Responsibilities: design and product.', 'scored'),
    ('Designer работа в офисе. Responsibilities: design.', 'office'),
    ('Unrelated vacancy with no matching keywords.', 'empty'),
])
def test_tg_delivery_reconstructs_gate_profiles(tmp_path, monkeypatch, retry, text, expected):
    db = DB(tmp_path / 'gate.sqlite')
    a = Profile(filter_keywords=['designer'], scoring={'format_preference': 'remote_only'})
    b = Profile(filter_keywords=['developer'], scoring={'format_preference': 'office'})
    scorer = Mock(side_effect=lambda text, profile: (50 if profile is a else 99, 'match'))
    ctx = NS(db=db, log=Mock(), notifier=NS(send=AsyncMock()), textgen=NS(match_score=scorer),
             app=NS(profile=a, profiles={'a': a, 'b': b}, cfg=NS(
                 general=GeneralCfg(), tg_monitor=TgMonitorCfg(min_match_score=100))))
    monkeypatch.setattr(monitor, '_sent_ids', set())
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, text, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
            sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None, retry=retry))
        row = db.get_tg_vacancy(vac_id)
        if expected == 'scored':
            assert set(json.loads(row['match_scores'])) == {'a'}
            scorer.assert_called_once_with(text, a)
        else:
            scorer.assert_not_called()
            assert row['relevance'] == 'rejected'
            if expected == 'office':
                assert row['matched_keywords'] == monitor.OFFICE_CUT_REASON
    finally:
        db.close()


@pytest.mark.parametrize(
    ('second_score', 'agency_cap', 'expected_score'),
    [(40, None, 40), (80, 20, 30)],
)
def test_hh_language_cap_changed_winner_uses_winner_gate(
    tmp_path, monkeypatch, second_score, agency_cap, expected_score,
):
    from core.config import Config, ResumeBinding

    db = DB(tmp_path / 'language_gate.sqlite')
    cfg = Config()
    cfg.hh.search.professional_role = [118]
    cfg.resumes = [
        ResumeBinding(key='a', title='A', profile='a.yaml', min_match_score=50, professional_role=[118]),
        ResumeBinding(key='b', title='B', profile='b.yaml', min_match_score=50, professional_role=[118]),
    ]
    profiles = {
        'a': Profile(languages=['English C1'], filter_keywords=['recruit']),
        'b': Profile(languages=['German C1'], agency_cap=agency_cap, filter_keywords=['recruit']),
    }
    vacancy = {'id': '1', 'title': 'Recruiter', 'company': 'Example', 'url': 'https://hh.ru/vacancy/1'}

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[vacancy]))
    monkeypatch.setattr(
        runner.parser, 'fetch_vacancy_text',
        AsyncMock(return_value='We are a recruitment agency. German is required.'),
    )
    monkeypatch.setattr(runner.parser, 'parse_published_at', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, '_send_screen_results', AsyncMock(return_value=0))
    ctx = NS(
        db=db, log=logging.getLogger('test'), app=NS(cfg=cfg, profiles=profiles),
        textgen=NS(analyze_vacancy=Mock(side_effect=[
            {'score': 90, 'reason': 'a'},
            {'score': second_score, 'reason': 'b'},
        ])),
        notifier=NS(send=AsyncMock()), run_id='run', hh_running=False,
        hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False,
    )
    try:
        asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
        row = db.hh_get('1')
        assert row['status'] == 'skipped'
        assert row['skip_reason'] == f'match {expected_score}% < 50%'
    finally:
        db.close()


@pytest.mark.parametrize(
    ('second_score', 'agency_cap', 'expected_winner'),
    [(40, None, 'b'), (80, 20, 'a')],
)
def test_monitor_language_cap_changed_winner_uses_winner_gate(
    tmp_path, monkeypatch, second_score, agency_cap, expected_winner,
):
    db = DB(tmp_path / 'language_winner.sqlite')
    profiles = {
        'a': Profile(languages=['English C1'], filter_keywords=['recruiting']),
        'b': Profile(languages=['German C1'], agency_cap=agency_cap, filter_keywords=['recruiting']),
    }
    sent = AsyncMock()
    ctx = NS(
        db=db, log=Mock(), notifier=NS(send=sent),
        textgen=NS(match_score=Mock(side_effect=[(90, 'a'), (second_score, 'b')])),
        app=NS(
            profile=profiles['a'], profiles=profiles,
            cfg=NS(
                general=NS(timezone='UTC', relocation_penalty=15, language_cap=30),
                tg_monitor=TgMonitorCfg(min_match_score=50, low_info_cap=30),
            ),
        ),
    )
    monkeypatch.setattr(monitor, '_sent_ids', set())
    resolve = AsyncMock()
    monkeypatch.setattr(monitor, '_sender_username', resolve)
    text = (
        'We are a recruitment agency. German is required. '
        'Responsibilities: recruiting and interviewing candidates.'
    )
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, text, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(
            ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None,
            sender_id=None, sender_username=None, origin_kind='original',
            origin_label='jobs', published_dt=None, msg=object(),
        ))
        row = db.get_tg_vacancy(vac_id)
        assert row['status'] == 'low_match'
        assert best_key_from_scores(json.loads(row['match_scores'])) == expected_winner
        sent.assert_not_awaited()
        resolve.assert_not_awaited()
    finally:
        db.close()


def test_monitor_language_cap_stops_delivery(tmp_path, monkeypatch):
    db = DB(tmp_path / 'language.sqlite')
    profile = Profile(languages=['Russian native', 'English C1'], filter_keywords=['recruiting'])
    sent = AsyncMock()
    ctx = NS(db=db, log=Mock(), notifier=NS(send=sent),
             textgen=NS(match_score=Mock(return_value=(80, 'ok'))),
             app=NS(profile=profile, profiles={'default': profile}, cfg=NS(
                 general=NS(timezone='UTC', relocation_penalty=15, language_cap=30),
                 tg_monitor=TgMonitorCfg(min_match_score=50, low_info_cap=30))))
    monkeypatch.setattr(monitor, '_sent_ids', set())
    text = 'German is required. Responsibilities: recruiting and interviewing candidates.'
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, text, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
            sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None))
        assert db.get_tg_vacancy(vac_id)['status'] == 'low_match'
        sent.assert_not_awaited()
    finally:
        db.close()


@pytest.mark.parametrize(('text', 'expected', 'badge'), [(POST, 75, True),
    ('Наш клиент — финтех, удалённо', 92, False)])
def test_monitor_caps_after_raw_gate(tmp_path, monkeypatch, text, expected, badge):
    text += '\nОбязанности: подбор'
    db = DB(tmp_path / 'agency.sqlite')
    profile = Profile(agency_cap=75, filter_keywords=['подбор'])
    sent = AsyncMock()
    ctx = NS(db=db, log=Mock(), notifier=NS(send=sent), textgen=NS(match_score=Mock(return_value=(92, 'ok'))),
             app=NS(profile=profile, profiles={'default': profile}, cfg=NS(
                 general=NS(timezone='UTC', relocation_penalty=15), tg_monitor=TgMonitorCfg(min_match_score=90, low_info_cap=30))))
    monkeypatch.setattr(monitor, '_sent_ids', set())
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, text, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
            sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None))
        row = db.get_tg_vacancy(vac_id)
        assert row['status'] == 'digested' and row['match_score'] == expected
        assert json.loads(row['match_scores'])['default']['score'] == expected
        assert (AGENCY_BADGE in sent.await_args.args[0]) is badge
    finally:
        db.close()


def test_monitor_capped_tie_persists_best_profile(tmp_path, monkeypatch):
    db = DB(tmp_path / 'tie.sqlite')
    low, high = Profile(agency_cap=75, filter_keywords=['подбор']), Profile(agency_cap=75, filter_keywords=['подбор'])
    ctx = NS(db=db, log=Mock(), notifier=NS(send=AsyncMock()),
             textgen=NS(match_score=Mock(side_effect=[(80, 'low'), (95, 'high')])),
             app=NS(profile=low, profiles={'low': low, 'high': high}, cfg=NS(
                 general=NS(timezone='UTC', relocation_penalty=15), tg_monitor=TgMonitorCfg(min_match_score=90, low_info_cap=30))))
    monkeypatch.setattr(monitor, '_sent_ids', set())
    text = POST + '\nОбязанности: подбор'
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, text, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(ctx, vac_id, text=text, apply_text=text, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
            sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None))
        row = db.get_tg_vacancy(vac_id)
        assert row['status'] == 'digested' and row['match_reason'].startswith('high')
        assert best_key_from_scores(json.loads(row['match_scores'])) == 'high'
    finally:
        db.close()


def test_apply_from_tg_scoring_failure_shows_text_agency(tmp_path, monkeypatch):
    from core.config import Config

    db = DB(tmp_path / 'failure.sqlite')
    db.get_tg_vacancy = Mock(return_value={'text': 'Telegram post'})
    nf = NS(send=AsyncMock())
    ctx = NS(db=db, notifier=nf, log=logging.getLogger('test'), app=NS(cfg=Config(), profile=Profile(headline='Recruiter', filter_keywords=['recruiter'])),
             textgen=object(), hh_stop_requested=False, run_id='run')

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    monkeypatch.setattr(runner, 'paused', lambda ctx: False)
    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value=POST))
    monkeypatch.setattr(runner.parser, 'read_vacancy_header', AsyncMock(return_value=('Title', 'Company')))
    monkeypatch.setattr(runner, '_analyze_profiles', AsyncMock(side_effect=RuntimeError('unavailable')))
    monkeypatch.setattr(runner, '_link_check', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'run_apply_dialog', AsyncMock(return_value=NS(action='handled')))
    try:
        asyncio.run(runner.apply_from_tg(ctx, 7, '42'))
        card = next(call.args[0] for call in nf.send.await_args_list if call.args[0].startswith('🟦 Title'))
        assert AGENCY_BADGE in card
        assert db.hh_get('42')['recommendation_data'] is None
    finally:
        db.close()


@pytest.mark.parametrize(('caps', 'raw_scores', 'threshold', 'status', 'winner'), [
    ((75, 75), (80, 95), 90, 'matched', 'high'),
    ((75, None), (80, 76), 78, 'skipped', 'high'),
])
def test_hh_gate_uses_capped_winner_raw_score(tmp_path, monkeypatch, caps, raw_scores, threshold, status, winner):
    from core.config import Config, ResumeBinding

    db = DB(tmp_path / 'gate.sqlite')
    cfg = Config()
    cfg.hh.search.professional_role = [118]
    cfg.resumes = [ResumeBinding(key='low', title='Low', profile='low.yaml', min_match_score=threshold, professional_role=[118]),
                   ResumeBinding(key='high', title='High', profile='high.yaml', min_match_score=threshold, professional_role=[118])]
    profiles = {'low': Profile(agency_cap=caps[0], filter_keywords=['recruit']),
                'high': Profile(agency_cap=caps[1], filter_keywords=['recruit'])}
    vacancy = {'id': '1', 'title': 'Recruiter', 'company': 'Example', 'url': 'https://hh.ru/vacancy/1'}

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    monkeypatch.setattr(runner, '_guarded_page', page)
    monkeypatch.setattr(runner, 'ensure_resume_ids', AsyncMock())
    monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[vacancy]))
    monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value=POST))
    monkeypatch.setattr(runner.parser, 'parse_published_at', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, '_send_screen_results', AsyncMock(return_value=0))
    ctx = NS(db=db, log=logging.getLogger('test'), app=NS(cfg=cfg, profiles=profiles),
             textgen=NS(analyze_vacancy=Mock(side_effect=[{'score': raw_scores[0], 'reason': 'low'},
                                                           {'score': raw_scores[1], 'reason': 'high'}])),
             notifier=NS(send=AsyncMock()), run_id='run', hh_running=False,
             hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False)
    try:
        asyncio.run(runner.run_hh_cycle(ctx, screen_only=True))
        row = db.hh_get('1')
        assert row['status'] == status
        if status == 'matched':
            assert json.loads(row['recommendation_data'])['raw_score'] == raw_scores[1]
            assert best_key_from_scores(json.loads(row['match_scores'])) == winner
        else:
            assert row['skip_reason'] == f'match {raw_scores[1]}% < {threshold}%'
    finally:
        db.close()
