import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import core.background
import part_hh
from part_hh import runner


def test_manual_needed_keyboard():
    rows = runner.manual_needed_keyboard('123456789').inline_keyboard
    assert len(rows) == 1
    assert [(button.text, button.callback_data) for button in rows[0]] == [
        ('✅ Откликнулся вручную', 'hhmanual:123456789'),
        ('❌ Не интересно', 'hhmdecline:123456789'),
    ]
    assert all(len(button.callback_data.encode('utf-8')) <= 64 for button in rows[0])


@pytest.mark.parametrize(('handler_name', 'prefix', 'method', 'event', 'answer'), [
    ('on_manual_cb', 'hhmanual', 'hh_mark_manual_if_needs_manual',
     'manual_applied', '✅ Отметил как отклик вручную'),
    ('on_manual_decline_cb', 'hhmdecline', 'hh_decline_if_needs_manual',
     'declined', '❌ Убрал'),
])
@pytest.mark.parametrize('updated', [True, False])
def test_manual_callbacks(monkeypatch, handler_name, prefix, method, event, answer, updated):
    callbacks = Mock()
    db = Mock()
    getattr(db, method).return_value = updated
    ctx = NS(db=db, log=Mock(),
             notifier=NS(owner_id=42, dp=NS(message=Mock(), callback_query=callbacks)))
    monkeypatch.setattr(core.background, 'start_background_loop', Mock())
    asyncio.run(part_hh.setup(ctx))
    handler = next(call.args[0] for call in callbacks.register.call_args_list
                   if call.args[0].__name__ == handler_name)
    cb = NS(data=f'{prefix}:123', answer=AsyncMock(),
            message=NS(edit_reply_markup=AsyncMock()))
    asyncio.run(handler(cb))
    getattr(db, method).assert_called_once_with('123')
    if updated:
        db.log.assert_called_once_with('hh', event, target='123', result='ok')
        cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        cb.answer.assert_awaited_once_with(answer)
    else:
        db.log.assert_not_called()
        cb.message.edit_reply_markup.assert_not_awaited()
        cb.answer.assert_awaited_once_with('Статус уже изменился.', show_alert=True)


@pytest.mark.parametrize('status', ['questionnaire', 'unknown'])
def test_apply_result_sends_manual_keyboard(status):
    ctx = NS(db=Mock(), log=Mock(), notifier=NS(send=AsyncMock()))
    asyncio.run(runner._handle_apply_result(ctx, '123', 'Role', 'url',
                                            {'status': status}, 'cover'))
    ctx.db.update_hh.assert_called_once()
    assert ctx.db.update_hh.call_args.kwargs['status'] == 'needs_manual'
    ctx.notifier.send.assert_awaited_once()
    markup = ctx.notifier.send.await_args.kwargs['reply_markup']
    assert markup == runner.manual_needed_keyboard('123')
