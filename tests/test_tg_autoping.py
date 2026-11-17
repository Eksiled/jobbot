"""#116: авто-пинг молчащему рекрутёру — чистые правила, классификатор «ссылка», задача планировщика."""
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import User

from core.config import Config, Profile
from core.db import DB
from part_tg_outreach.autoping import (
    PingRow,
    build_ping_prompt,
    clean_phrase,
    eligible_pings,
    fallback_phrases,
    has_incoming,
    phrase_problem,
    pick_fallback,
)
from part_tg_outreach.autoping_io import autoping_tick, make_phrase
from part_tg_outreach.replies import Msg, has_link_word, invites_to_interview, plan_dialog

NOW = datetime.now(UTC)
OUTREACH_RU = "Здравствуйте! Меня заинтересовала вакансия рекрутёра, у меня есть опыт подбора в финтехе. Резюме во вложении."
OUTREACH_EN = "Hello! I am interested in the recruiter role, I have fintech hiring experience. CV attached."


def iso(days_ago):
    return (NOW - timedelta(days=days_ago)).isoformat()


def pick(rs, replied=(), **kw):
    kw = {'silence_days': 3, 'max_pings': 1, 'not_before': iso(30), **kw}
    return eligible_pings(rs, set(replied), NOW, **kw)


# ---------- чистое правило отбора ----------

def test_silent_three_days_is_eligible():
    targets = pick([PingRow(1, 'bob', iso(3.5))])
    assert [(t.vac_id, t.contact) for t in targets] == [(1, 'bob')]
    assert 3.4 < targets[0].silent_days < 3.6


def test_too_fresh_not_eligible():
    assert pick([PingRow(1, 'bob', iso(2.9))]) == []


def test_outreach_before_first_start_is_never_pinged():
    assert pick([PingRow(1, 'bob', iso(5))], not_before=iso(4)) == []
    assert len(pick([PingRow(1, 'bob', iso(5))], not_before=iso(6))) == 1
    # старая отправка + новая: решает последняя
    assert len(pick([PingRow(1, 'bob', iso(9)), PingRow(2, 'bob', iso(5))], not_before=iso(6))) == 1


def test_replied_contact_not_eligible():
    assert pick([PingRow(1, 'bob', iso(5))], replied={'bob'}) == []


@pytest.mark.parametrize('outcome', ['reply', 'interview', 'offer', 'reject'])
def test_outcome_blocks_even_if_other_vacancy_clean(outcome):
    rs = [PingRow(1, 'bob', iso(5)), PingRow(2, 'bob', iso(6), outcome=outcome)]
    assert pick(rs) == []


def test_viewed_outcome_is_still_silence():
    assert len(pick([PingRow(1, 'bob', iso(5), outcome='viewed')])) == 1


def test_user_feedback_blocks():
    assert pick([PingRow(1, 'bob', iso(5), feedback='disliked')]) == []


def test_max_pings_one_blocks_second():
    assert pick([PingRow(1, 'bob', iso(9), ping_count=1, ping_last_at=iso(6))]) == []


def test_max_pings_two_waits_interval_from_last_ping():
    r = PingRow(1, 'bob', iso(9), ping_count=1, ping_last_at=iso(2))
    assert pick([r], max_pings=2) == []
    r = PingRow(1, 'bob', iso(9), ping_count=1, ping_last_at=iso(4))
    assert len(pick([r], max_pings=2)) == 1


def test_one_target_per_contact_latest_vacancy_and_total_pings():
    rs = [PingRow(1, 'bob', iso(8)), PingRow(2, 'bob', iso(5)), PingRow(3, 'amy', iso(7))]
    targets = pick(rs)
    assert {(t.vac_id, t.contact) for t in targets} == {(2, 'bob'), (3, 'amy')}
    assert targets[0].contact == 'amy'          # самые тихие первыми
    rs = [PingRow(1, 'bob', iso(8), ping_count=1, ping_last_at=iso(7)), PingRow(2, 'bob', iso(5))]
    assert pick(rs) == []                       # пинг по любой вакансии контакта считается на контакт


def test_has_incoming():
    assert not has_incoming([Msg(1, '', True, 'hi')])
    assert not has_incoming([Msg(1, '', False, '', service=True)])
    assert has_incoming([Msg(1, '', True, 'hi'), Msg(2, '', False, 'здравствуйте')])


# ---------- проверка фразы ----------

@pytest.mark.parametrize('phrase', ['Добрый день! Актуально?', 'Напоминаю о себе, вакансия ещё актуальна?'])
def test_good_ru_phrases(phrase):
    assert phrase_problem(phrase, True, OUTREACH_RU, 80) is None


def test_good_en_phrase():
    assert phrase_problem('Hi! Is this still relevant?', False, OUTREACH_EN, 80) is None


@pytest.mark.parametrize('phrase,part', [
    ('', 'пусто'),
    ('Добрый день! ' + 'очень ' * 20 + 'актуально?', 'длиннее'),
    ('Добрый день. Актуально? Жду. Отвечайте.', 'предложен'),
    ('Актуально? Мой сайт https://x.io', 'ссылка'),
    ('Актуально? Пишите @bob', 'ссылка'),
    ('Актуально? У меня 5 лет опыта', 'цифры'),
    ('Is this still relevant?', 'языке'),
    ('Привет, Андрей! Актуально?', 'выдуманное'),
    ('Актуально? — жду ответа', 'тире'),
    ('Актуально? – жду ответа', 'тире'),
])
def test_bad_phrases(phrase, part):
    assert part in (phrase_problem(phrase, True, OUTREACH_RU, 80) or '')


def test_bad_phrase_wrong_language_en():
    assert 'языке' in phrase_problem('Добрый день, актуально?', False, OUTREACH_EN, 80)


def test_known_capitalised_word_from_outreach_is_ok():
    assert phrase_problem('Это про Финтех ещё актуально?', True, OUTREACH_RU + ' Финтех', 80) is None


def test_clean_phrase_strips_quotes_and_takes_first_line():
    assert clean_phrase('«Актуально?»\nВторая строка') == 'Актуально?'
    assert clean_phrase(None) == ''


def test_prompt_contains_language_rules_samples_and_delimiters():
    p = build_ping_prompt(OUTREACH_RU, True, '- Тон: на «ты».', ['пример 1', 'пример 2', 'пример 3'], 80)
    assert 'in Russian' in p and '80 characters' in p and 'Тон: на «ты»' in p
    assert '<<<OUTREACH' in p and 'пример 2' in p and 'пример 3' not in p
    assert 'in English' in build_ping_prompt(OUTREACH_EN, False, '', [], 80)


def test_fallback_phrases_profile_over_config_and_rotation():
    cfg = {'ru': ['конфиг'], 'en': ['cfg']}
    assert fallback_phrases({'ru': ['мои', '  ', 5]}, cfg, True) == ['мои']
    assert fallback_phrases({'ru': ['мои']}, cfg, False) == ['cfg']
    assert fallback_phrases(None, {}, True) == []
    assert [pick_fallback(['a', 'b'], i) for i in range(3)] == ['a', 'b', 'a']
    assert pick_fallback([], 0) is None


# ---------- классификатор «ссылка» ----------

@pytest.mark.parametrize('text', [
    'Пришлю ссылку на звонок', 'ссылка: abc', 'Вот ссылка на zoom, жду', 'Отправил ссылку.',
    'Дам ссылку на тестовое и просьба прислать резюме',
    'Пришлите ссылку на резюме, а я пришлю ссылку на встречу',
])
def test_link_word_is_interview(text):
    assert has_link_word(text) and invites_to_interview(text)


@pytest.mark.parametrize('text', [
    'Пришлите ссылку на резюме', 'скиньте ссылку на ваше CV', 'ссылку на LinkedIn, пожалуйста',
    'нужна ссылка на портфолио', 'Ссылку на свое актуальное резюме', 'ссылку на линкедин',
    'ссылками не пользуюсь', 'пересылка данных', 'Пришлите резюме',
])
def test_link_request_and_other_words_are_not_interview(text):
    assert not has_link_word(text)


def test_link_word_comma_breaks_the_exception():
    assert has_link_word('ссылку на звонок, резюме жду')


def test_plan_dialog_marks_link_word_as_interview():
    msgs = [Msg(1, '2026-11-01T10:00:00+00:00', True, 'Здравствуйте'),
            Msg(2, '2026-11-01T11:00:00+00:00', False, 'Вот ссылка, подключайтесь')]
    plan = plan_dialog(msgs, [(10, '2026-11-01T09:00:00+00:00')], {10})
    assert plan.incoming[10].interview_link is True
    msgs[1] = Msg(2, '2026-11-01T11:00:00+00:00', False, 'Пришлите ссылку на резюме')
    plan = plan_dialog(msgs, [(10, '2026-11-01T09:00:00+00:00')], {10})
    assert plan.incoming[10].interview_link is False


# ---------- задача планировщика ----------

def add_vac(db, *, vid, contact='@bob_hr', days=4, status='sent', by='bot', outcome=None, outreach=OUTREACH_RU,
            method='telegram'):
    db.conn.execute(
        "INSERT INTO tg_vacancies (id, source_channel, message_id, text, created_at, apply_method, recruiter_contact, "
        "outreach_status, outreach_by, outreach_text, outreach_sent_at, outcome, status) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'digested')",
        (vid, 'ch', vid, 'Recruiter wanted', iso(days + 1), method, contact, status, by, outreach, iso(days), outcome))
    db.conn.commit()


def make_ctx(mode='on', *, llm='Актуально ещё?', outreach=OUTREACH_RU):
    db = DB(":memory:")
    cfg = Config()
    cfg.tg_outreach.autoping.enabled = mode != 'off'
    cfg.tg_outreach.autoping.quiet_start = cfg.tg_outreach.autoping.quiet_end = 0
    app = SimpleNamespace(cfg=cfg, profile=Profile(), profiles={})
    app.profile_for = lambda key: app.profile
    textgen = SimpleNamespace(classify_short=Mock(return_value=llm))
    dialog = []

    async def iter_messages(ent, limit=30):
        for m in dialog:
            yield m

    client = SimpleNamespace(get_entity=AsyncMock(return_value=User(id=7)), send_message=AsyncMock(),
                             is_connected=lambda: True, iter_messages=iter_messages)
    ctx = SimpleNamespace(db=db, app=app, log=logging.getLogger('test'), textgen=textgen, tg_client=client,
                          notifier=SimpleNamespace(send=AsyncMock()), tg_flood_until=0,
                          scheduler=SimpleNamespace(add_job=Mock()), dialog=dialog)
    db.set_meta('tg_autoping_started', iso(30))
    ctx.vac = lambda **kw: add_vac(db, outreach=kw.pop('outreach', outreach), **kw)
    return ctx


def run(ctx):
    asyncio.run(autoping_tick(ctx))


def test_migration_adds_ping_columns_default_zero():
    db = DB(":memory:")
    add_vac(db, vid=1)
    row = db.get_tg_vacancy(1)
    assert row['ping_count'] == 0 and row['ping_last_at'] is None and row['ping_text'] is None


def test_off_mode_does_nothing():
    ctx = make_ctx('off')
    ctx.vac(vid=1)
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()
    ctx.notifier.send.assert_not_awaited()






def test_on_sends_one_ping_and_marks_db():
    ctx = make_ctx('on')
    ctx.vac(vid=1)
    run(ctx)
    ctx.tg_client.send_message.assert_awaited_once()
    assert ctx.tg_client.send_message.await_args.args[1] == 'Актуально ещё?'
    row = ctx.db.get_tg_vacancy(1)
    assert row['ping_count'] == 1 and row['ping_text'] == 'Актуально ещё?' and row['ping_last_at']
    run(ctx)
    run(ctx)
    ctx.tg_client.send_message.assert_awaited_once()  # максимум один пинг (идемпотентность)


def test_not_sent_to_author_only_contact_or_manual_or_email_or_unsent():
    ctx = make_ctx('on')
    ctx.vac(vid=1, contact='')
    ctx.vac(vid=2, contact='@mary_hr', by='manual')
    ctx.vac(vid=3, contact='@pete_hr', method='email')
    ctx.vac(vid=4, contact='@john_hr', status='pending')
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()


def test_reply_in_scanner_data_blocks():
    ctx = make_ctx('on')
    ctx.vac(vid=1)
    ctx.db.tg_thread_upsert(7, '@Bob_HR', 1, last_in_msg_id=5, last_in_at=iso(1), last_class='reply')
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()


def test_live_dialog_reply_blocks_and_is_remembered():
    ctx = make_ctx('on')
    ctx.vac(vid=1)
    ctx.dialog.append(SimpleNamespace(id=9, out=False, message='привет', action=None))
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.get_meta('tg_autoping_skip:bob_hr')
    ctx.tg_client.get_entity.reset_mock()
    run(ctx)
    ctx.tg_client.get_entity.assert_not_awaited()      # не резолвим того, кто уже отвечал


def test_dialog_read_failure_is_not_a_verdict():
    ctx = make_ctx('on')
    ctx.vac(vid=1)

    async def broken(ent, limit=30):
        raise ConnectionError('net')
        yield  # pragma: no cover
    ctx.tg_client.iter_messages = broken
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 0 and not ctx.db.get_meta('tg_autoping_skip:bob_hr')


def test_flood_on_send_rolls_back_mark():
    ctx = make_ctx('on')
    ctx.vac(vid=1)

    class FloodWaitError(Exception):
        seconds = 30
    ctx.tg_client.send_message = AsyncMock(side_effect=FloodWaitError())
    run(ctx)
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 0
    assert ctx.tg_flood_until > 0


def test_peer_flood_keeps_mark_and_disables_outreach():
    ctx = make_ctx('on')
    ctx.vac(vid=1)

    class PeerFloodError(Exception):
        pass
    ctx.tg_client.send_message = AsyncMock(side_effect=PeerFloodError())
    run(ctx)
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 1
    assert ctx.db.get_meta('tg_outreach_disabled')


def test_daily_limit_caps_pings():
    ctx = make_ctx('on')
    ctx.app.cfg.tg_outreach.autoping.daily_limit = 1
    ctx.vac(vid=1, contact='@amy_hr')
    ctx.vac(vid=2, contact='@bob_hr')
    run(ctx)
    run(ctx)
    ctx.tg_client.send_message.assert_awaited_once()


def test_quiet_hours_block():
    ctx = make_ctx('on')
    ctx.vac(vid=1)
    hour = datetime.now(UTC).hour
    ctx.app.cfg.tg_outreach.autoping.quiet_start = hour
    ctx.app.cfg.tg_outreach.autoping.quiet_end = (hour + 1) % 24
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()


# ---------- фраза: нейросеть и запасной вариант ----------

def test_make_phrase_llm_ok():
    ctx = make_ctx(llm='"Добрый день! Вакансия ещё актуальна?"')
    assert asyncio.run(make_phrase(ctx, Profile(), OUTREACH_RU)) == ('Добрый день! Вакансия ещё актуальна?', 'llm')


def test_make_phrase_bad_llm_falls_back_with_rotation():
    ctx = make_ctx(llm='Привет, Андрей! Пишу уже 5 раз')
    first = asyncio.run(make_phrase(ctx, Profile(), OUTREACH_RU))
    second = asyncio.run(make_phrase(ctx, Profile(), OUTREACH_RU))
    assert first[1] == second[1] == 'fallback' and first[0] != second[0]
    for _ in range(2):
        asyncio.run(make_phrase(ctx, Profile(), OUTREACH_RU))
    assert asyncio.run(make_phrase(ctx, Profile(), OUTREACH_RU))[0] == first[0]   # 4 фразы, круг замкнулся


def test_make_phrase_llm_down_uses_profile_phrases_in_outreach_language():
    ctx = make_ctx()
    ctx.textgen.classify_short = Mock(side_effect=RuntimeError('down'))
    prof = Profile(ping_phrases={'en': ['Any news?'], 'ru': ['Есть новости?']})
    assert asyncio.run(make_phrase(ctx, prof, OUTREACH_EN)) == ('Any news?', 'fallback')
    assert asyncio.run(make_phrase(ctx, prof, OUTREACH_RU)) == ('Есть новости?', 'fallback')


def test_no_phrase_means_no_ping():
    ctx = make_ctx()
    ctx.textgen = None
    ctx.app.cfg.tg_outreach.autoping.fallback_phrases = {}
    assert asyncio.run(make_phrase(ctx, Profile(), OUTREACH_RU)) == ('', 'none')
    ctx.vac(vid=1)
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()


def test_ping_text_language_follows_outreach_en():
    ctx = make_ctx(llm='Hi! Is the role still open?', outreach=OUTREACH_EN)
    ctx.vac(vid=1)
    run(ctx)
    assert ctx.tg_client.send_message.await_args.args[1] == 'Hi! Is the role still open?'


# ---------- второй заход (ревью): откат отметки, прерывание тика, метка тени ----------

def _named_error(name, **attrs):
    return type(name, (Exception,), attrs)()


@pytest.mark.parametrize('exc', [ConnectionError('net'), TimeoutError('t'), RuntimeError('x')])
def test_transient_send_failure_rolls_back_mark_and_retries_next_tick(exc):
    ctx = make_ctx('on')
    ctx.vac(vid=1)
    ctx.tg_client.send_message = AsyncMock(side_effect=exc)
    run(ctx)
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 0
    ctx.tg_client.send_message = AsyncMock()
    run(ctx)
    ctx.tg_client.send_message.assert_awaited_once()
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 1


@pytest.mark.parametrize('name', ['UserPrivacyRestrictedError', 'UserIsBlockedError'])
def test_permanent_send_failure_keeps_mark_and_goes_next(name):
    ctx = make_ctx('on')
    ctx.vac(vid=1, contact='@amy_hr', days=6)
    ctx.vac(vid=2, contact='@bob_hr', days=4)
    ctx.tg_client.send_message = AsyncMock(side_effect=[_named_error(name), None])
    run(ctx)
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 1       # не повторяем
    assert ctx.db.get_tg_vacancy(2)['ping_count'] == 1       # ушёл следующему в том же тике
    assert ctx.tg_client.send_message.await_count == 2


def test_flood_on_send_stops_tick_and_rolls_back():
    ctx = make_ctx('on')
    ctx.vac(vid=1, contact='@amy_hr', days=6)
    ctx.vac(vid=2, contact='@bob_hr', days=4)
    ctx.tg_client.send_message = AsyncMock(side_effect=_named_error('FloodWaitError', seconds=30))
    run(ctx)
    assert ctx.tg_client.send_message.await_count == 1
    assert ctx.db.get_tg_vacancy(1)['ping_count'] == 0 and ctx.db.get_tg_vacancy(2)['ping_count'] == 0


def test_resolve_deferred_stops_tick():
    from core.resolve_gate import ResolveDeferred
    ctx = make_ctx('on')
    ctx.vac(vid=1, contact='@amy_hr', days=6)
    ctx.vac(vid=2, contact='@bob_hr', days=4)
    ctx.tg_client.get_entity = AsyncMock(side_effect=ResolveDeferred('budget'))
    run(ctx)
    assert ctx.tg_client.get_entity.await_count <= 1
    ctx.tg_client.send_message.assert_not_awaited()


def test_resolve_flood_stops_tick_but_plain_resolve_error_goes_next():
    ctx = make_ctx('on')
    ctx.vac(vid=1, contact='@amy_hr', days=6)
    ctx.vac(vid=2, contact='@bob_hr', days=4)
    ctx.tg_client.get_entity = AsyncMock(side_effect=_named_error('FloodWaitError', seconds=30))
    run(ctx)
    assert ctx.tg_client.get_entity.await_count == 1
    ctx2 = make_ctx('on')
    ctx2.vac(vid=1, contact='@amy_hr', days=6)
    ctx2.vac(vid=2, contact='@bob_hr', days=4)
    ctx2.tg_client.get_entity = AsyncMock(side_effect=[ConnectionError('net'), User(id=7)])
    run(ctx2)
    ctx2.tg_client.send_message.assert_awaited_once()



# ---------- третий заход: независимость от автопилота, граница запуска, тире, дефолтные фразы ----------

def test_independent_from_autopilot_stop_switch_and_mode():
    ctx = make_ctx('on')
    ctx.vac(vid=1)
    ctx.db.set_meta('tg_autopilot_stopped', 'x')                  # /autopilot_off его не гасит
    ctx.app.cfg.general.autopilot.tg_outreach_mode = 'off'
    run(ctx)
    ctx.tg_client.send_message.assert_awaited_once()


def test_enabled_by_default_and_own_quiet_hours_defaults():
    cfg = Config().tg_outreach
    assert cfg.autoping.enabled is True
    assert (cfg.autoping.quiet_start, cfg.autoping.quiet_end) == (cfg.autopilot_quiet_start, cfg.autopilot_quiet_end)
    assert not hasattr(cfg.autoping, 'max_age_days')


def test_first_tick_records_start_and_old_outreach_is_not_pinged():
    ctx = make_ctx('on')
    ctx.db.set_meta('tg_autoping_started', '')                    # первого тика ещё не было
    ctx.vac(vid=1)                                                # отправлен 4 дня назад, до запуска
    run(ctx)
    ctx.tg_client.send_message.assert_not_awaited()
    started = ctx.db.get_meta('tg_autoping_started')
    assert started and datetime.fromisoformat(started) > datetime.now(UTC) - timedelta(minutes=1)
    run(ctx)
    assert ctx.db.get_meta('tg_autoping_started') == started      # пишется один раз
    ctx.tg_client.send_message.assert_not_awaited()


def test_default_fallback_phrases_have_no_dashes_and_include_owner_phrases():
    phrases = Config().tg_outreach.autoping.fallback_phrases
    for lang, items in phrases.items():
        assert all('—' not in p and '–' not in p for p in items)
        assert all(phrase_problem(p, lang == 'ru', '', 80) is None for p in items)
    assert 'Актуально?' in phrases['ru'] and 'Пинг' in phrases['ru']


def test_llm_phrase_with_dash_goes_to_fallback():
    ctx = make_ctx(llm='Добрый день — вакансия актуальна?')
    phrase, source = asyncio.run(make_phrase(ctx, Profile(), OUTREACH_RU))
    assert source == 'fallback' and '—' not in phrase


def test_ping_is_silent_and_counted_in_metrics_query():
    ctx = make_ctx('on')
    ctx.vac(vid=1)
    run(ctx)
    ctx.tg_client.send_message.assert_awaited_once()
    ctx.notifier.send.assert_not_awaited()                        # решение «8б»: без уведомления
    now = datetime.now(UTC)
    assert ctx.db.tg_ping_counts((now - timedelta(hours=1)).isoformat(), (now + timedelta(hours=1)).isoformat()) == (1, 1)
    assert ctx.db.tg_ping_counts('2000-01-01', '2000-01-02') == (0, 1)
