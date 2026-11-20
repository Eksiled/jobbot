import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import part_tg_monitor as monitor
from core.catalog import has_linkedin_link, low_info_post
from core.config import Profile, TgMonitorCfg
from core.db import DB
from core.scoring import LOW_INFO_BADGE, apply_low_info_cap
from part_tg_outreach import tg_deferred_card

POST = ('Всем привет. \nНужен рекрутер на удалëнный формат работы. \n'
        'Кому интересно, просьба написать в личку.')


@pytest.mark.parametrize('link', [
    'https://www.linkedin.com/jobs/view/123', 'https://linkedin.com/posts/abc',
    'linkedin.com/in/someone', 'https://lnkd.in/abc', 'HTTP://ru.linkedin.com/jobs',
    'linkedin.com', 'linkedin.com?job=1', 'linkedin.com#jobs', 'linkedin.com:443/jobs',
    'https://lnkd.in', 'lnkd.in', 'lnkd.in?x=1', 'см. linkedin.com.', '(https://linkedin.com)',
])
def test_linkedin_links_exempt_low_info(link):
    assert has_linkedin_link(link)
    assert not low_info_post(f'Нужен рекрутер, подробности: {link}')


@pytest.mark.parametrize('text', [
    None, '', 'LinkedIn', 'notlinkedin.com/x', 'user@linkedin.com',
    'linkedin.community', 'linkedin.com.evil.example',
    'x-linkedin.com/jobs', 'foo.linkedin.com.evil/jobs', 'https://evil.example/linkedin.com/jobs',
])
def test_linkedin_link_nonmatches(text):
    assert not has_linkedin_link(text)


@pytest.mark.parametrize('text', [
    'Нужен рекрутер, пишите в LinkedIn',
    'Нужен рекрутер https://notlinkedin.com/x',
    'Нужен рекрутер linkedin.community/jobs',
])
def test_non_linkedin_posts_remain_low_info(text):
    assert low_info_post(text)


@pytest.mark.parametrize(('row', 'expected'), [
    ({'id': 1, 'text': POST}, True),
    ({'id': 1, 'text': 'Рекрутер\nОбязанности: подбор\nТребования: опыт'}, False),
    ({'id': 1, 'text': POST, 'apply_url': 'https://www.linkedin.com/jobs/view/1'}, False),
    ({'id': 1, 'text': None, 'apply_url': None}, False),
    ({'id': 1}, False),
])
def test_deferred_card_low_info_badge(row, expected):
    assert (LOW_INFO_BADGE in tg_deferred_card(row)) is expected


@pytest.mark.parametrize('text', [
    POST,
    'Ищу рекрутера по направлению IT. Все вопросы в личку',
    'Нужен рекрутер, пишите на recruit.me@gmail.com',
    'Добрый день! Ищу в свою команду рекрутера на на подработку удаленно. '
    'Обработка входящего потока откликов, все подробности в ЛС)',
    'Добрый день! \nНужны рекрутеры на массовый подбор с опытом , пишите)',
    'В агентство по подбору персонала требуются рекрутеры фрилансеры',
    'Нужен рекрутер, компания приглашает, пишите в личку',
    'Hiring a recruiter, full-time. Apply now',
    'We are a team looking for a recruiter, DM me',
    'Ищем рекрутера, пишите «Интересно» в личку',
])
def test_low_info(text):
    assert low_info_post(text)


@pytest.mark.parametrize('text', [
    'Senior Talent Acquisition Partner\nOKX is a large international centralized cryptocurrency exchange '
    'and a platform for digital assets and the Web3 ecosystem.\nLanguages: English and Chinese language fluency.'
    "\nSingapore.\nJob description.\nMore details in Jing Wen (Jwen) Ho's post on LinkedIn.",
    'Middle / Senior Recruiter\nCryptopay is an international fintech company developing B2B payment solutions.'
    '\nRemote work.\nJob description on GeekJob.ru',
    'Ищем рекрутера в компанию Ozon, удалённо, пишите в личку',
    'Нужен рекрутер в «Ромашка», пишите',
    'Ozon is hiring a recruiter, remote',
    'Рекрутер\nОбязанности: подбор\nТребования: опыт\nУсловия: удалённо\nЗарплата: от 150 000 ₽',
    'Нужен рекрутер, удалённо, 1500$ в месяц, пишите в личку',
    '', None, 'а' * 401,
])
def test_not_low_info(text):
    assert not low_info_post(text)


@pytest.mark.parametrize('text', [
    'Добрый день!\nИщем классного рекрутера к нам в команду 🌅\n'
    'Оплата 10.000-15.000 за каждого кандидата',
    'Ищем рекрутера на проект, part-time: 4 junior-позиции в инфлюенс-агентство. '
    'Нужен опыт с IT-вакансиями и свои каналы поиска',
    'Добрый день! Ищу рекрутера в онлайн-школу китайского языка. '
    'Занятость 3-5 часов в день, удаленно. С предложениями напишите в личку.',
    'Все еще в поисках рекрутера в свою команду! \n'
    'Важен опыт в iGaming, системный подход и хороший английский\n'
    'Напоминаю, что свой отклик вы можете прислать мне в тг @omymarieee',
    'HRBP\n#удаленка\nОсновной фокус данной позиции - управление KPI.\ncareer@satnusa.com',
    'IT Recruiter\nв hirix — рекрутинговый партнёр по поиску IT-талантов.\n'
    'Ищет Ульяна, её пост на LinkedIn.',
])
def test_calibrated_posts_have_details(text):
    assert not low_info_post(text)


def test_cap_copies_and_preserves_raw_scores():
    scores = {'a': {'score': 72, 'reason': 'ok'}, 'b': {'score': 50, 'raw_score': 80},
              'c': {'score': 30}, 'd': 'unknown', 'e': {'score': '90'}}
    result = apply_low_info_cap(scores, True, 30)
    assert result['a'] == {'score': 30, 'raw_score': 72, 'reason': 'ok; потолок 30: мало данных о вакансии'}
    assert result['b'] == {'score': 30, 'raw_score': 80, 'reason': 'потолок 30: мало данных о вакансии'}
    assert result['c'] == scores['c'] and result['d'] == 'unknown' and result['e'] == scores['e']
    assert scores['a'] == {'score': 72, 'reason': 'ok'}
    unchanged = apply_low_info_cap(scores, False, 30)
    assert unchanged == scores and unchanged is not scores and unchanged['a'] is not scores['a']


def test_config_default():
    assert TgMonitorCfg().low_info_cap == 30


def test_delivery_caps_scores_and_keeps_raw_gate(tmp_path, monkeypatch):
    db = DB(tmp_path / 'low_info.sqlite')
    profile = Profile(filter_keywords=['рекрут'])
    sent = AsyncMock()
    ctx = NS(db=db, log=Mock(), notifier=NS(send=sent), textgen=NS(match_score=Mock(return_value=(72, 'ok'))),
             app=NS(profile=profile, profiles={'one': profile, 'two': profile}, cfg=NS(
                 general=NS(timezone='UTC', relocation_penalty=15),
                 tg_monitor=TgMonitorCfg(min_match_score=70))))
    monkeypatch.setattr(monitor, '_sent_ids', set())
    try:
        vac_id = db.add_tg_vacancy('@jobs', 1, POST, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(ctx, vac_id, text=POST, apply_text=POST, source='@jobs', mid=1,
            matched='', reason='', contact='', apply_method='none', apply_url=None, sender_id=None,
            sender_username=None, origin_kind='channel', origin_label='jobs', published_dt=None))
        row = db.get_tg_vacancy(vac_id)
        assert row['status'] == 'digested' and row['match_score'] == 30
        assert all(entry['score'] <= 30 for entry in json.loads(row['match_scores']).values())
        assert LOW_INFO_BADGE in sent.await_args.args[0]
    finally:
        db.close()


def test_delivery_linkedin_link_does_not_cap_or_badge(tmp_path, monkeypatch):
    db = DB(tmp_path / 'linkedin.sqlite')
    profile = Profile(filter_keywords=['рекрут'])
    sent = AsyncMock()
    ctx = NS(db=db, log=Mock(), notifier=NS(send=sent), textgen=NS(match_score=Mock(return_value=(72, 'ok'))),
             app=NS(profile=profile, profiles={'one': profile, 'two': profile}, cfg=NS(
                 general=NS(timezone='UTC', relocation_penalty=15),
                 tg_monitor=TgMonitorCfg(min_match_score=70))))
    monkeypatch.setattr(monitor, '_sent_ids', set())
    gate = Mock(wraps=monitor.profile_keyword_gate)
    monkeypatch.setattr(monitor, 'profile_keyword_gate', gate)
    try:
        url = 'https://www.linkedin.com/jobs/view/123'
        vac_id = db.add_tg_vacancy('@jobs', 1, POST, relevance='relevant', apply_method='none')
        asyncio.run(monitor._deliver_row(ctx, vac_id, text=POST, apply_text=f'{POST}\n{url}',
            source='@jobs', mid=1, matched='', reason='', contact='', apply_method='none',
            apply_url=None, sender_id=None, sender_username=None, origin_kind='channel',
            origin_label='jobs', published_dt=None))
        assert gate.call_args.args[0] == POST
        row = db.get_tg_vacancy(vac_id)
        assert row['status'] == 'digested' and row['match_score'] == 72
        assert all(entry['score'] == 72 for entry in json.loads(row['match_scores']).values())
        assert LOW_INFO_BADGE not in sent.await_args.args[0]
    finally:
        db.close()
