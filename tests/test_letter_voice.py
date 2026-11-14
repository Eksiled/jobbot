import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from core.config import Config, LettersCfg, Profile
from core.notify import Decision
from core.text_gen import VOICE_BLOCK, TextGen, pick_variant
from part_hh import runner


def test_variant_selection_and_unknown_warning(caplog):
    assert pick_variant('split', 0.5, lambda: 0.49) == 'voice'
    assert pick_variant('split', 0.5, lambda: 0.5) == 'base'
    assert pick_variant('base') == 'base'
    assert pick_variant('voice') == 'voice'
    assert pick_variant('unknown') == 'base'
    assert 'unknown' in caplog.text


def test_letter_config_defaults_and_yaml():
    assert Config().letters == LettersCfg(variant_mode='split', voice_share=0.5)
    config = yaml.safe_load(Path('config/config.yaml').read_text(encoding='utf-8'))
    assert Config.model_validate(config).letters == LettersCfg()
    with pytest.raises(ValueError):
        LettersCfg(voice_share=1.1)


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
@pytest.mark.parametrize('variant', ['base', 'voice'])
def test_voice_prompt_and_fallback(method, variant):
    gen = TextGen.__new__(TextGen)
    gen._draft = Mock(return_value='Draft')
    gen.fallback = Mock()
    profile = Profile()
    assert getattr(gen, method)('vacancy', profile, variant=variant, cfg=Config()) == 'Draft'
    prompt = gen._draft.call_args.args[0]
    assert (VOICE_BLOCK in prompt) == (variant == 'voice')
    if variant == 'voice':
        assert prompt.index(VOICE_BLOCK) < prompt.index('ПРОФИЛЬ')
        assert 'Цифры и детали из образцов к кандидату НЕ относятся.' in prompt
    gen._draft.side_effect = RuntimeError('offline')
    getattr(gen.fallback, method).return_value = 'Fallback'
    assert getattr(gen, method)('vacancy', profile, variant=variant, cfg=Config()) == 'Fallback'
    assert getattr(gen.fallback, method).call_args.kwargs['variant'] == variant


def test_hh_persists_variant_without_showing_it(monkeypatch):
    monkeypatch.setattr(runner, 'pick_variant', Mock(return_value='voice'))
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(return_value=Decision('send', 'Draft')))
    db = SimpleNamespace(hh_get=Mock(return_value={}), hh_save_cover_draft=Mock(return_value=True))
    ctx = SimpleNamespace(notifier=nf, db=db, app=SimpleNamespace(cfg=Config(), profile_for=lambda key: Profile()),
                          textgen=SimpleNamespace(cover_letter=Mock(return_value='Draft')))
    asyncio.run(runner.run_apply_dialog(ctx, vac_id='1', url='url', title='Role',
                                      decide_card='', triage_card=None, include_decide=False, text='vacancy'))
    db.hh_save_cover_draft.assert_called_once_with('1', 'Draft', variant='voice')
    assert ctx.textgen.cover_letter.call_args.kwargs['variant'] == 'voice'
    header = nf.confirm.await_args.kwargs['header'].lower()
    assert 'voice' not in header and 'base' not in header
