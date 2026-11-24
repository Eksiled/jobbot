import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.config import Config
from core.db import DB, SCHEMA
from core.letter_pairs import normalize_letter, was_edited
from core.metrics import _fmt_letter_variants
from core.notify import Decision
from core.text_gen import LetterDraft
from part_hh import runner
from part_hh.runner import _handle_apply_result


@pytest.mark.parametrize(('draft', 'final', 'expected'), [
    (' Hello\nWORLD ', 'hello world', False), ('Straße', 'STRASSE', False),
    ('hello', 'hello!', True), (' ', 'hello', None), ('hello', None, None),
])
def test_letter_comparison(draft, final, expected):
    assert was_edited(draft, final) is expected
    assert normalize_letter(' A\n B ') == 'a b'


def test_migration_and_stats(tmp_path):
    path = tmp_path / 'old.sqlite'
    with sqlite3.connect(path) as conn:
        for statement in SCHEMA:
            conn.execute(statement)
    db = DB(path)
    try:
        for table in ('hh_applications', 'tg_vacancies'):
            columns = {row['name'] for row in db.conn.execute(f'PRAGMA table_info({table})')}
            assert {'bot_draft', 'letter_variant'} <= columns
        db.add_hh('1', status='matched')
        assert db.hh_save_cover_draft('1', 'Draft', variant='base')
        assert (db.hh_get('1')['bot_draft'], db.hh_get('1')['letter_variant']) == ('Draft', 'base')
        ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger('test'))
        asyncio.run(_handle_apply_result(ctx, '1', 'title', 'url', {'status': 'sent'}, 'Final'))
        assert db.hh_get('1')['cover_letter'] == 'Final'
        assert db.hh_get('1')['bot_draft'] == 'Draft'
        db.update_hh('1', outcome='interview')
        vid = db.add_tg_vacancy('@channel', 1, 'vacancy')
        db.update_tg_vacancy(vid, outreach_status='sent', outreach_by='bot', bot_draft='same',
                             outreach_text=' SAME ', letter_variant='base', outcome='offer')
        db.add_hh('2', status='sent')
        db.update_hh('2', applied_by='bot', outcome='reply')
        db.add_hh('3', status='sent')
        db.update_hh('3', applied_by='manual', letter_variant='base', outcome='offer')
        stats = {row['variant']: row for row in db.letter_variant_stats()}
        assert stats['base'] == dict(variant='base', sent=2, edited=1, with_pair=2, replied=2,
                                     interviews=2, edited_sent=1, edited_interviews=1,
                                     unedited_sent=1, unedited_interviews=1)
        assert stats[None]['sent'] == 1 and stats[None]['with_pair'] == 0
        assert stats[None]['replied'] == 1
    finally:
        db.close()


@pytest.mark.parametrize('cycle', [False, True])
@pytest.mark.parametrize(('result', 'variant', 'count'), [
    ({'status': 'sent', 'letter_attached': False}, 'undelivered', 0),
    ({'status': 'sent', 'letter_attached': False, 'letter_delivery_uncertain': True}, 'builder', 1),
])
def test_hh_delivery_variant_stats(tmp_path, monkeypatch, cycle, result, variant, count):
    db = DB(tmp_path / 'db.sqlite')
    db.add_hh('1', 'Recruiter', 'Example', 'https://hh.ru/vacancy/1', status='matched')
    db.update_hh('1', recommendation_data='{"score": 90}', match_scores='{}')
    assert db.hh_save_cover_draft('1', 'Draft', variant='builder')
    nf = SimpleNamespace(send=AsyncMock(), triage=AsyncMock(side_effect=['send', 'defer']),
                         confirm=AsyncMock(return_value=Decision('send', 'Final')),
                         choose=AsyncMock(return_value='a'))
    ctx = SimpleNamespace(db=db, notifier=nf, log=logging.getLogger('test'),
                          app=SimpleNamespace(cfg=Config(), profile={}, profile_for=lambda key: key),
                          textgen=SimpleNamespace(cover_letter_draft=Mock(return_value=LetterDraft('Draft'))),
                          run_id='new-run', hh_resume_ids_resolved=True, resume_ids={},
                          hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False)
    ctx.app.cfg.hh.search.professional_role = [118]
    try:
        if cycle:
            @asynccontextmanager
            async def page_context(_ctx):
                yield object()

            monkeypatch.setattr(runner, '_guarded_page', page_context)
            monkeypatch.setattr(runner.parser, 'collect_vacancies', AsyncMock(return_value=[]))
            monkeypatch.setattr(runner.parser, 'fetch_vacancy_text', AsyncMock(return_value='description'))
            monkeypatch.setattr(runner, 'profile_choices_for_vacancy',
                                Mock(return_value=([('a', 'A'), ('b', 'B')], 'a')))
            monkeypatch.setattr(runner, 'resume_binding_for_key', Mock(return_value=('hash', 'title')))
            monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
            monkeypatch.setattr(runner, '_human_delay', AsyncMock())
            monkeypatch.setattr(runner, 'apply_to_vacancy', AsyncMock(return_value=result))
            asyncio.run(runner.run_hh_cycle(ctx))
        else:
            asyncio.run(_handle_apply_result(ctx, '1', 'title', 'url', result, 'Final'))
        row = db.hh_get('1')
        assert row['status'] == 'sent'
        assert row['cover_letter'] == 'Final'
        # Direct result handling preserves an old builder row; a new HH cycle records whole.
        expected_variant = 'whole' if cycle and count else variant
        assert row['letter_variant'] == expected_variant
        stats = {row['variant']: row for row in db.letter_variant_stats()}
        assert sum(row['sent'] for row in stats.values()) == count
        assert 'undelivered' not in stats
        if count:
            assert stats[expected_variant]['sent'] == 1
    finally:
        db.close()


def test_undelivered_tg_excluded_from_stats(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    try:
        vid = db.add_tg_vacancy('@channel', 1, 'vacancy')
        db.update_tg_vacancy(vid, outreach_status='sent', outreach_by='bot',
                             letter_variant='undelivered')
        assert db.letter_variant_stats() == []
    finally:
        db.close()


def test_format_variants():
    def row(variant, sent, paired, edited, replied, interviews):
        return dict(variant=variant, sent=sent, with_pair=paired, edited=edited, replied=replied,
                    interviews=interviews, edited_sent=edited, edited_interviews=0,
                    unedited_sent=paired-edited, unedited_interviews=interviews if paired else 0)
    assert _fmt_letter_variants([]) == ''
    text = _fmt_letter_variants([row(None, 1, 0, 0, 0, 0), row('z', 0, 0, 0, 0, 0),
                                 row('neutral', 1, 1, 1, 0, 0), row('tone', 2, 2, 1, 1, 1), row('manner', 1, 0, 0, 0, 0),
                                 row('base', 0, 0, 0, 0, 0), row('builder', 3, 0, 0, 0, 0),
                                 row('whole', 4, 0, 0, 0, 0)])
    assert (text.index('письмо целиком (#298):') < text.index('манера кандидата:') < text.index('нейтральный тон:')
            < text.index('base:') < text.index('письмо-конструктор (прежний):') < text.index('тон кандидата (прежний):')
            < text.index('z:') < text.index('до разметки:'))
    assert 'письмо целиком (#298): отправлено 4' in text
    assert 'письмо-конструктор (прежний): отправлено 3' in text
    assert 'тон кандидата (прежний): отправлено 2 · правил 1 (50% из 2 с парой) · ответили 1 (50%) · собес 1 (50%)' in text
    assert 'base: отправлено 0' in text
    assert 'z: отправлено 0 · правил — · ответили 0 (—) · собес 0 (—)' in text
    assert 'до разметки: отправлено 1 · правил —' in text
    assert 'правленые vs неправленые: собес 0/2 vs 1/1' in text


pytestmark = pytest.mark.usefixtures('no_style_gate')  # rule 4b: the gate is tested in test_style_gate.py
