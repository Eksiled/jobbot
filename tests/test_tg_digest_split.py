import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

from telethon.tl.types import MessageEntityTextUrl

import part_tg_monitor as monitor
from core.config import TgMonitorCfg
from core.db import DB, SCHEMA, content_hash
from part_tg_monitor.digest_split import split_digest

FIXTURE = Path(__file__).parent / 'fixtures' / 'tg_digest_recruiters.txt'
TITLES = ('Head of Recruitment / Talent Acquisition Lead | Плати по всему миру',
          'Senior Technical Recruiter | Selecty', 'IT-рекрутер | GRI',
          'IT-рекрутер | METRO', 'Рекрутер коммерческих позиций | Платёжный сервис А3')
IDS = ('139480306', '139536283', '100000003', '100000004', '100000005')


def fixture_links(text):
    def units(s):
        return len(s.encode('utf-16-le')) // 2
    return [(units(text[:text.index(title)]), units(title), f'https://hh.ru/vacancy/{ident}')
            for title, ident in zip(TITLES, IDS, strict=True)]


def test_fixture_and_utf16():
    text = FIXTURE.read_text(encoding='utf-8')
    parts = split_digest(text, fixture_links(text))
    assert len(parts) == 5
    for i, part in enumerate(parts):
        assert part.index == i + 1
        assert part.urls == (f'https://hh.ru/vacancy/{IDS[i]}',)
        assert TITLES[i] in part.text
        assert 'Вакансии для рекрутеров' not in part.text
        assert '#рекрутмент' not in part.text
    assert 'Кипр' in parts[1].text
    assert 'Сохраняйте подборку' not in parts[4].text


def test_detection():
    assert not split_digest('Обязанности:\n1. Поиск\n2. Интервью\n3. Найм\n\nhttps://hh.ru/vacancy/1')
    assert not split_digest('1. Первая\n2. Вторая')
    assert not split_digest('1. Первая https://example.com/a\n2. Вторая https://example.com/a')
    assert not split_digest('1. Первая https://hh.ru/vacancy/1\n2) Вторая https://hh.ru/vacancy/2')
    assert len(split_digest('1⃣ Первая @first_user\n2⃣ Вторая @other_user')) == 2
    assert not split_digest('1. Первая https://a.test\n3. Вторая https://b.test')


def test_internal_paragraphs_and_last_footer():
    text = ('1️⃣ Title\n\nRequirements and https://example.com/one\n'
            '2️⃣ Other\n\nDetails and https://example.com/two\n\nFooter\n#tags')
    parts = split_digest(text)
    assert parts[0].text == 'Title\n\nRequirements and https://example.com/one'
    assert parts[1].text == 'Other\n\nDetails and https://example.com/two'


def test_same_vacancy_at_different_positions():
    vacancy = 'Recruiter\n\nApply https://example.com/job'
    first = split_digest(f'1. {vacancy}\n2. Other https://example.com/jobs/other')
    second = split_digest(f'1. Other https://example.com/jobs/other\n2. {vacancy}')
    assert first[0].text == second[1].text == vacancy


def test_last_paragraph_with_hidden_link_is_retained():
    text = '1. First https://example.com/one\n2. Second\n\nApply here\n\nFooter'
    offset = len(text[:text.index('Apply here')].encode('utf-16-le')) // 2
    parts = split_digest(text, [(offset, len('Apply here'), 'https://example.com/two')])
    assert parts[1].text == 'Second\n\nApply here'
    assert parts[1].urls == ('https://example.com/two',)


def test_standalone_recruiter_is_not_a_tag_footer():
    text = '1. First @first_user\n2. Second\n\n@recruiter\n\n#jobs @source'
    parts = split_digest(text, source='SOURCE')
    assert parts[1].text == 'Second\n\n@recruiter'


def test_outer_dot_markers_precede_inner_keycaps():
    text = ('1. First @first_user\n1️⃣ Inner one\n2️⃣ Inner two\n'
            '2. Second @second_user')
    parts = split_digest(text)
    assert len(parts) == 2
    assert parts[0].text == 'First @first_user\n1️⃣ Inner one\n2️⃣ Inner two'
    assert parts[1].text == 'Second @second_user'


def test_section_heading_without_colon_and_long_sentence():
    items = '\n1. First @first_user\n2. Second @second_user'
    for heading in ('Requirements', 'Требования', 'Требования —', 'Requirements:',
                    '📌 Требования:', '**Requirements**', '— Обязанности',
                    'Задачи:', 'Требования к кандидату:'):
        assert split_digest(heading + items) == []
    assert len(split_digest('Задачи включают работу с командой и развитие процессов компании' + items)) == 2
    assert len(split_digest('RequirementsExtra' + items)) == 2
    assert len(split_digest('Задачи для рекрутеров недели\n'
                            '1. Recruiter https://hh.ru/vacancy/1\n'
                            '2. HR https://hh.ru/vacancy/2')) == 2
    assert len(split_digest('Задачи для рекрутеров на этой неделе:\n'
                            '1. Recruiter\nRemote https://hh.ru/vacancy/1\n'
                            '2. HR\nRemote https://hh.ru/vacancy/2')) == 2


def test_markdown_section_headings_before_linked_list():
    items = '\n1. First https://hh.ru/vacancy/1\n2. Second https://hh.ru/vacancy/2'
    for heading in ('**Requirements:**', '__Обязанности__:'):
        assert split_digest(heading + items) == []


def test_footer_source_and_invite_but_not_recruiter():
    text = FIXTURE.read_text(encoding='utf-8')
    footer = '\n\nБольше вакансий — @hrnya_vakansii\nt.me/+AbCdEf'
    parts = split_digest(text + footer, fixture_links(text), source='HRNYA_VAKANSII')
    assert len(parts) == 5 and 'Больше вакансий' not in parts[-1].text
    parts = split_digest(text + '\n\nСвязаться: @hr_anna', fixture_links(text), source='hrnya_vakansii')
    assert '@hr_anna' in parts[-1].text


def test_numbered_lists_and_single_line_vacancies():
    text = ('Recruiter vacancy\nТребования:\n1. Опыт с Greenhouse https://greenhouse.io\n'
            '2. LinkedIn Recruiter https://business.linkedin.com/talent')
    assert split_digest(text) == []
    assert split_digest('1. Tool https://greenhouse.io\n2. Tool https://example.com/tool') == []
    assert len(split_digest('1. Recruiter в X — https://hh.ru/vacancy/1\n'
                            '2. HRBP в Y — https://hh.ru/vacancy/2')) == 2


def test_nested_numbering_and_restarted_style():
    text = ('1️⃣ Recruiter @first_user\nТребования:\n1. Опыт\n2. Поиск\n'
            '2️⃣ HRBP @second_user\nТребования:\n1. Опыт\n2. Найм')
    parts = split_digest(text)
    assert len(parts) == 2
    assert '1. Опыт\n2. Поиск' in parts[0].text
    assert '1. Опыт\n2. Найм' in parts[1].text
    assert not split_digest('1. A @first_user\n2. B @second_user\n1. C @third_user\n2. D @fourth_user')


def test_header_is_evaluation_context_only(tmp_path, monkeypatch):
    db = DB(tmp_path / 'context.sqlite')
    sent, classified = [], []
    header = 'Офис Москва запретное'

    async def classify(ctx, text):
        classified.append(text)
        return 'relevant', '', ''

    async def send(text, **kwargs):
        sent.append(text)

    monkeypatch.setattr(monitor, '_classify', classify)
    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    profile = NS(filter_keywords=['recruiter'], accept_office=False)
    scorer = Mock(return_value=(90, 'ok'))
    cfg = NS(general=NS(timezone='UTC'), discovery=NS(enabled=False), tg_monitor=TgMonitorCfg())
    cfg.tg_monitor.filter.stop_words = ['запретное']
    ctx = NS(db=db, textgen=NS(match_score=scorer), notifier=NS(send=send),
             log=logging.getLogger(__name__), app=NS(cfg=cfg, profile=profile))
    msg = NS(id=1, message=header + '\n1. Recruiter remote A @first_user\n2. Recruiter remote B @second_user',
             entities=[], date=None)
    try:
        asyncio.run(monitor._process_message(ctx, None, None, set(), NS(username='channel'), msg))
        rows = db.conn.execute('SELECT text, content_hash FROM tg_vacancies ORDER BY part_no').fetchall()
        assert len(rows) == 2 and len(sent) == 2
        assert len(classified) == 2 and all(header not in value for value in classified)
        assert scorer.call_count == 2 and all(header in call.args[0] for call in scorer.call_args_list)
        assert all(header not in card for card in sent)
        assert all(header not in row['text'] and row['content_hash'] == content_hash(row['text']) for row in rows)
    finally:
        db.close()


def test_v2_format_uses_part_without_header(tmp_path, monkeypatch):
    db = DB(tmp_path / 'v2_context.sqlite')
    sent, v2_inputs = [], []
    header = 'офис Москва'
    scorer = Mock(return_value=(90, 'ok'))

    async def classify(ctx, text):
        return 'relevant', '', ''

    async def send(text, **kwargs):
        sent.append(text)

    async def v2(_ctx, text, scores, key, **kwargs):
        v2_inputs.append(text)
        work_format = 'office' if 'офис' in text.lower() else 'unclear'
        return {key: {**scores[key], 'v2': {'score': 80, 'work_format': work_format}}}

    monkeypatch.setattr(monitor, '_classify', classify)
    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    monkeypatch.setattr(monitor, 'with_v2', v2)
    monkeypatch.setattr(monitor, '_sent_ids', set())
    monkeypatch.setattr(monitor, '_inflight_ids', set())
    cfg = NS(general=NS(timezone='UTC'), discovery=NS(enabled=False), tg_monitor=TgMonitorCfg())
    ctx = NS(db=db, textgen=NS(match_score=scorer), notifier=NS(send=send),
             log=logging.getLogger(__name__),
             app=NS(cfg=cfg, profile=NS(filter_keywords=['recruiter'], accept_office=False)))
    msg = NS(id=2, message=header + '\n1. Recruiter A @first_user\n2. Recruiter B @second_user',
             entities=[], date=None)
    try:
        asyncio.run(monitor._process_message(ctx, None, None, set(), NS(username='channel'), msg))
        assert len(sent) == 2
        assert len(v2_inputs) == 2 and all(header not in text for text in v2_inputs)
        assert scorer.call_count == 2 and all(header in call.args[0] for call in scorer.call_args_list)
    finally:
        db.close()


def test_retry_trusts_previously_accepted_parts_only(tmp_path, monkeypatch):
    db = DB(tmp_path / 'retry_parts.sqlite')
    sent = []

    async def send(text, **kwargs):
        sent.append(text)

    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    monkeypatch.setattr(monitor, '_sent_ids', set())
    monkeypatch.setattr(monitor, '_inflight_ids', set())
    cfg = TgMonitorCfg()
    cfg.filter.use_llm = False
    cfg.filter.stop_words = ['запретное']
    ctx = NS(db=db, textgen=None, notifier=NS(send=send), log=logging.getLogger(__name__),
             app=NS(cfg=NS(tg_monitor=cfg, general=NS(timezone='UTC')),
                    profile=NS(filter_keywords=['recruiter'])))
    try:
        part = db.add_tg_vacancy('@jobs', 1, 'Remote position A', relevance='relevant',
                                 part_no=1, origin_kind='channel')
        normal = db.add_tg_vacancy('@jobs', 2, 'Remote position B', relevance='relevant',
                                   origin_kind='channel')
        stopped = db.add_tg_vacancy('@jobs', 3, 'Remote запретное position', relevance='relevant',
                                    part_no=1, origin_kind='channel')
        retry_at = datetime.now(UTC) + timedelta(minutes=cfg.retry_interval_minutes + 1)
        asyncio.run(monitor._retry_pending(ctx, retry_at))
        assert db.get_tg_vacancy(part)['status'] == 'digested'
        assert db.get_tg_vacancy(normal)['relevance'] == 'rejected'
        assert db.get_tg_vacancy(stopped)['relevance'] == 'rejected'
        assert db.get_tg_vacancy(stopped)['status'] == 'new'
        assert len(sent) == 1 and 'Remote position A' in sent[0]
    finally:
        db.close()


def test_retry_accepted_part_rejects_excluded_only_profile(tmp_path, monkeypatch):
    db = DB(tmp_path / 'retry_excluded.sqlite')
    sent = []

    async def send(text, **kwargs):
        sent.append(text)

    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    monkeypatch.setattr(monitor, '_sent_ids', set())
    monkeypatch.setattr(monitor, '_inflight_ids', set())
    cfg = TgMonitorCfg()
    cfg.filter.use_llm = False
    profile = NS(filter_keywords=['recruiter'], role_exclude=['mass hiring'])
    ctx = NS(db=db, textgen=None, notifier=NS(send=send), log=logging.getLogger(__name__),
             app=NS(cfg=NS(tg_monitor=cfg, general=NS(timezone='UTC')), profile=profile))
    try:
        part = db.add_tg_vacancy('@jobs', 1, 'Remote mass hiring position', relevance='relevant',
                                 part_no=1, origin_kind='channel')
        asyncio.run(monitor._retry_pending(ctx, datetime.now(UTC) + timedelta(minutes=cfg.retry_interval_minutes + 1)))
        assert db.get_tg_vacancy(part)['relevance'] == 'rejected'
        assert db.get_tg_vacancy(part)['status'] == 'new'
        assert not sent
    finally:
        db.close()


def test_retry_accepted_part_scores_only_non_excluded_profile(tmp_path, monkeypatch):
    db = DB(tmp_path / 'retry_profiles.sqlite')
    sent = []
    excluded = NS(filter_keywords=['recruiter'], role_exclude=['mass hiring'])
    allowed = NS(filter_keywords=['developer'], role_exclude=[])
    scorer = Mock(return_value=(90, 'ok'))

    async def send(text, **kwargs):
        sent.append(text)

    async def v2(_ctx, text, scores, key, **kwargs):
        return scores

    monkeypatch.setattr(monitor, 'ctx_profiles', lambda ctx: {'excluded': excluded, 'allowed': allowed})
    monkeypatch.setattr(monitor, 'with_v2', v2)
    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    monkeypatch.setattr(monitor, '_sent_ids', set())
    monkeypatch.setattr(monitor, '_inflight_ids', set())
    cfg = TgMonitorCfg()
    cfg.filter.use_llm = False
    ctx = NS(db=db, textgen=NS(match_score=scorer), notifier=NS(send=send), log=logging.getLogger(__name__),
             app=NS(cfg=NS(tg_monitor=cfg, general=NS(timezone='UTC')), profile=excluded))
    try:
        part = db.add_tg_vacancy('@jobs', 1, 'Remote mass hiring position', relevance='relevant',
                                 part_no=1, origin_kind='channel')
        asyncio.run(monitor._retry_pending(ctx, datetime.now(UTC) + timedelta(minutes=cfg.retry_interval_minutes + 1)))
        assert db.get_tg_vacancy(part)['status'] == 'digested'
        assert len(sent) == 1
        scorer.assert_called_once_with('Remote mass hiring position', allowed)
    finally:
        db.close()


def test_retry_accepted_part_requires_profile_keywords(tmp_path, monkeypatch):
    db = DB(tmp_path / 'retry_keywords.sqlite')
    sent = []
    keywordless = NS(filter_keywords=[])
    allowed = NS(filter_keywords=['recruiter'])
    profiles = {'keywordless': keywordless, 'allowed': allowed}
    scorer = Mock(return_value=(90, 'ok'))

    async def send(text, **kwargs):
        sent.append(text)

    async def v2(_ctx, text, scores, key, **kwargs):
        return scores

    monkeypatch.setattr(monitor, 'ctx_profiles', lambda ctx: profiles)
    monkeypatch.setattr(monitor, 'with_v2', v2)
    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    monkeypatch.setattr(monitor, '_sent_ids', set())
    monkeypatch.setattr(monitor, '_inflight_ids', set())
    cfg = TgMonitorCfg()
    cfg.filter.use_llm = False
    ctx = NS(db=db, textgen=NS(match_score=scorer), notifier=NS(send=send), log=logging.getLogger(__name__),
             app=NS(cfg=NS(tg_monitor=cfg, general=NS(timezone='UTC')), profile=keywordless))
    try:
        part = db.add_tg_vacancy('@jobs', 1, 'Remote position A', relevance='relevant',
                                 part_no=1, origin_kind='channel')
        retry_at = datetime.now(UTC) + timedelta(minutes=cfg.retry_interval_minutes + 1)
        asyncio.run(monitor._retry_pending(ctx, retry_at))
        assert db.get_tg_vacancy(part)['status'] == 'digested'
        scorer.assert_called_once_with('Remote position A', allowed)
        assert len(sent) == 1

        del profiles['allowed']
        scorer.reset_mock()
        part = db.add_tg_vacancy('@jobs', 2, 'Remote position B', relevance='relevant',
                                 part_no=1, origin_kind='channel')
        asyncio.run(monitor._retry_pending(ctx, retry_at))
        assert db.get_tg_vacancy(part)['relevance'] == 'rejected'
        assert db.get_tg_vacancy(part)['status'] == 'new'
        scorer.assert_not_called()
        assert len(sent) == 1
    finally:
        db.close()


def test_migration_and_duplicate_parts(tmp_path):
    path = tmp_path / 'old.sqlite'
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA[0])
    conn.execute('CREATE UNIQUE INDEX ux_tg_vac ON tg_vacancies(source_channel, message_id)')
    conn.execute("INSERT INTO tg_vacancies (source_channel, message_id, created_at) VALUES ('@old', 1, 'old')")
    conn.commit()
    conn.close()
    db = DB(path)
    try:
        statements = []
        db.conn.set_trace_callback(statements.append)
        db._migrate()
        db.conn.set_trace_callback(None)
        create = next(i for i, sql in enumerate(statements) if 'CREATE UNIQUE INDEX IF NOT EXISTS ux_tg_vac_part' in sql)
        drop = next(i for i, sql in enumerate(statements) if 'DROP INDEX IF EXISTS ux_tg_vac' in sql)
        assert create < drop
        assert db.conn.execute('SELECT part_no FROM tg_vacancies').fetchone()[0] == 0
        indexes = {row['name'] for row in db.conn.execute('PRAGMA index_list(tg_vacancies)')}
        assert 'ux_tg_vac_part' in indexes and 'ux_tg_vac' not in indexes
        ids = [db.add_tg_vacancy('@old', 1, str(i), part_no=i) for i in range(1, 4)]
        assert db.add_tg_vacancy('@old', 1, 'duplicate', part_no=2) == ids[1]
        assert db.conn.execute('SELECT count(*) FROM tg_vacancies').fetchone()[0] == 4
    finally:
        db.close()


def test_content_dedup_excludes_siblings_only(tmp_path):
    db = DB(tmp_path / 'dedup.sqlite')
    body = 'Recruiter vacancy with identical description and details. ' * 12
    try:
        db.add_tg_vacancy('@source', 1, body, recruiter_contact='@recruiter',
                          status='digested', part_no=1)
        post = ('@source', 1)
        assert not db.tg_content_digested(content_hash(body), None, post)
        assert not db.tg_similar_digested('@source', '@recruiter', body, None, post)
        assert not db.tg_contained_digested(body, None, post)
        assert db.tg_content_digested(content_hash(body))
        assert db.tg_similar_digested('@source', '@recruiter', body)
        assert db.tg_contained_digested(body)
    finally:
        db.close()


def test_pipeline(tmp_path, monkeypatch):
    db = DB(tmp_path / 'digest.sqlite')
    sent = []

    async def classify(*args):
        return 'relevant', 'recruiter', ''

    async def send(text, **kwargs):
        sent.append(text)

    monkeypatch.setattr(monitor, '_classify', classify)
    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    monkeypatch.setattr(monitor, 'format_accepting_profiles', lambda profiles, _: profiles)
    profile = NS(filter_keywords=['рекрутер', 'recruiter'], accept_office=True)
    scorer = Mock(side_effect=lambda text, profile: (95 if 'Selecty' in text else 10, 'reason'))
    cfg = NS(general=NS(timezone='UTC'), discovery=NS(enabled=False),
             tg_monitor=TgMonitorCfg(min_match_score=70))
    ctx = NS(db=db, textgen=NS(match_score=scorer), notifier=NS(send=send),
             log=logging.getLogger(__name__), app=NS(cfg=cfg, profile=profile))
    text = FIXTURE.read_text(encoding='utf-8')
    msg = NS(id=1, message=text, date=None,
             entities=[MessageEntityTextUrl(offset=o, length=n, url=u) for o, n, u in fixture_links(text)])
    try:
        asyncio.run(monitor._process_message(ctx, None, None, set(), NS(username='channel'), msg))
        rows = db.conn.execute('SELECT part_no FROM tg_vacancies ORDER BY part_no').fetchall()
        assert [row[0] for row in rows] == [1, 2, 3, 4, 5]
        assert len(sent) == 1 and 'Вакансия 2 из 5' in sent[0]
        assert [row[0] for row in db.conn.execute('SELECT vacancy_id FROM hh_delivered')] == [IDS[1]]
        assert not asyncio.run(monitor._process_message(ctx, None, None, set(), NS(username='channel'), msg))
        assert len(sent) == 1
    finally:
        db.close()


def test_normal_post(tmp_path, monkeypatch):
    db = DB(tmp_path / 'normal.sqlite')
    sent = []

    async def classify(*args):
        return 'relevant', 'recruiter', ''

    async def send(text, **kwargs):
        sent.append(text)

    monkeypatch.setattr(monitor, '_classify', classify)
    monkeypatch.setattr(monitor, '_delivery_lock', asyncio.Lock())
    cfg = NS(general=NS(timezone='UTC'), discovery=NS(enabled=False), tg_monitor=TgMonitorCfg())
    ctx = NS(db=db, textgen=NS(match_score=Mock(return_value=(90, 'ok'))), notifier=NS(send=send),
             log=logging.getLogger(__name__), app=NS(cfg=cfg, profile=NS(filter_keywords=['recruiter'])))
    msg = NS(id=1, message='Recruiter remote https://hh.ru/vacancy/139536283', entities=[], date=None)
    try:
        assert asyncio.run(monitor._process_message(ctx, None, None, set(), NS(username='channel'), msg))
        assert db.conn.execute('SELECT part_no FROM tg_vacancies').fetchone()[0] == 0
        assert db.hh_delivered('139536283') and len(sent) == 1
    finally:
        db.close()
