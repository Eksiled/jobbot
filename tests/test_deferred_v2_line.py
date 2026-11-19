import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.config import Config
from core.db import DB
from part_hh import runner
from part_tg_outreach import tg_deferred_card

SCORES = '{"a": {"score": 80, "v2": {"score": 67}}}'


@pytest.mark.parametrize('renderer', [runner._deferred_card, tg_deferred_card])
def test_card_shows_v2(renderer):
    assert '🧪 v2: 67%' in renderer({'match_scores': SCORES})


def test_hh_card_shows_v2_warnings():
    scores = '{"a": {"score": 80, "v2": {"score": 67, "warnings": ["⚠️ w"]}}}'
    card = runner._deferred_card({'match_scores': scores})
    assert '🧪 v2: 67%' in card
    assert '⚠️ w' in card


@pytest.mark.parametrize('renderer', [runner._deferred_card, tg_deferred_card])
@pytest.mark.parametrize('scores', [
    '{"a": {"score": 80}}',
    '{"a": {"score": 80, "v2": {"score": "67"}}}',
    '{"a": {"score": 80, "v2": null}}',
    '{"a": {"score": 80, "v2": {"score": true}}}',
    'invalid JSON',
])
def test_card_ignores_missing_or_broken_v2(renderer, scores):
    assert '🧪 v2' not in renderer({'match_scores': scores})


@pytest.mark.parametrize('screen', ['deferred', 'no_reaction'])
def test_triage_flows_show_v2_for_hh_and_tg(tmp_path, screen):
    db = DB(tmp_path / 'cards.sqlite')
    try:
        db.add_hh('hh-vacancy', 'Role', 'Company', 'https://example.com',
                  status='deferred' if screen == 'deferred' else 'matched')
        db.update_hh('hh-vacancy', match_score=80, match_scores=SCORES)
        tg_id = db.add_tg_vacancy('channel', 1, 'Recruiter vacancy', apply_method='telegram')
        db.update_tg_vacancy(tg_id, status='digested', match_score=80, match_scores=SCORES,
                             outreach_status='deferred' if screen == 'deferred' else None)
        ctx = SimpleNamespace(
            db=db,
            notifier=SimpleNamespace(send=AsyncMock(), triage=AsyncMock(return_value='defer')),
            app=SimpleNamespace(cfg=Config(), profile_for=lambda key: SimpleNamespace(location='')),
            hh_running=False, hh_deferred_active=False, hh_stop_requested=False,
            log=logging.getLogger('test'),
        )
        if screen == 'deferred':
            asyncio.run(runner.show_deferred(ctx))
        else:
            items = [{'source': 'hh', 'vacancy_id': 'hh-vacancy'}, {'source': 'tg', 'id': tg_id}]
            asyncio.run(runner.show_no_reaction(ctx, items, 2, 3))
        cards = [call.args[0] for call in ctx.notifier.triage.await_args_list]
        assert len(cards) == 2
        assert any('HH:' in card and '🧪 v2: 67%' in card for card in cards)
        assert any('TG:' in card and '🧪 v2: 67%' in card for card in cards)
    finally:
        db.close()
