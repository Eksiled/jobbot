"""Tests for the onboarding questionnaire flow (#150): handlers over a dict-backed kv."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import InlineKeyboardMarkup

import part_onboard
from core import config as app_config
from core import settings_menu
from core.config import Config, Profile
from core.cv_store import read_draft_cv
from core.diagnostics import StarterReport
from core.onboard_form import FIELDS, list_limit_reject, missing_fields
from core.scoring_v2 import missing_scoring_fields
from part_onboard import form_flow
from part_onboard import form_state as fs
from part_onboard.form_flow import build_refs
from part_onboard.sources_flow import apply_autoenable as real_apply_autoenable

OWNER = 7
INDEX = {item.key: index for index, item in enumerate(FIELDS)}
CV_TEXT = b"Specialist CV. Several years of experience in the field, team work and reporting. Telegram: @tester_one"
CV_DATA = {"name": "Tester", "headline": "Specialist", "target_roles": ["Specialist"],
           "filter_keywords": ["specialist"], "hh_role_names": ["Specialist"], "experience": [], "metrics": []}
ROLES = {"roles": [{"id": 11, "name": "Specialist"}], "source": "llm"}


class FakeDB:
    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value

    def delete_meta(self, key):
        self.kv.pop(key, None)


class FakeTextgen:
    """Routes prompts by their instruction; a route set to an exception raises it."""
    relevance_model = "test"

    def __init__(self, **routes):
        self.routes = {"cv": json.dumps(CV_DATA), "titles": "[]", "translate": '["Специалист", "Аналитик"]',
                       "adjacent": '["Consultant"]', "keywords": '["specialist", "analyst"]', **routes}
        self.calls = []

    def _call(self, model, prompt, **kwargs):
        route = next(name for marker, name in (
            ("РЕЗЮМЕ", "cv"), ("A job title names", "titles"), ("job-market counterpart", "translate"),
            ("neighbouring job titles", "adjacent"), ("short marker words", "keywords")) if marker in prompt)
        self.calls.append(route)
        value = self.routes[route]
        if isinstance(value, Exception):
            raise value
        return value


class AiogramCall:
    """What an aiogram bound method returns (a `TelegramMethod`): awaitable through `__await__`, NOT a coroutine.

    `run_coroutine_threadsafe` / `create_task` reject it, as they do in production; `AsyncMock` would hide that.
    """

    def __init__(self, mock, args, kwargs):
        self._mock, self._args, self._kwargs = mock, args, kwargs

    def __await__(self):
        return self._mock(*self._args, **self._kwargs).__await__()


class AiogramMethod:
    """Fake of `message.answer` / `cb.answer` / `edit_reply_markup`; asserts go to the inner `AsyncMock`
    (recorded only when the returned object is actually awaited)."""

    def __init__(self, impl=None):
        self.mock = AsyncMock(side_effect=impl) if impl is not None else AsyncMock()

    def __call__(self, *args, **kwargs):
        return AiogramCall(self.mock, args, kwargs)

    def __getattr__(self, name):
        return getattr(self.mock, name)


def test_aiogram_fake_is_not_a_coroutine():
    call = AiogramMethod()("x")
    assert not asyncio.iscoroutine(call)
    loop = asyncio.new_event_loop()
    try:
        with pytest.raises(TypeError):
            asyncio.run_coroutine_threadsafe(call, loop)
    finally:
        loop.close()


class Chat:
    def __init__(self):
        self.sent = []
        self.events = []

    async def _answer(self, text, reply_markup=None, **kwargs):
        self.events.append((text, reply_markup))
        rows = ([[(b.text, b.callback_data) for b in row] for row in reply_markup.inline_keyboard]
                if reply_markup else [])
        self.sent.append((text, rows))
        return NS(message_id=len(self.sent))

    async def _edit(self, text, reply_markup=None, **kwargs):
        rows = [[(b.text, b.callback_data) for b in row] for row in reply_markup.inline_keyboard]
        self.sent[-1] = (text, rows)

    def message(self, text=None, document=None, reply_to_message=None):
        return NS(text=text, document=document, answer=AiogramMethod(self._answer),
                  edit_reply_markup=AiogramMethod(), edit_text=AiogramMethod(self._edit),
                  message_id=0, reply_to_message=reply_to_message)

    def callbacks(self):
        return [data for _, rows in self.sent for row in rows for _, data in row]

    def labels(self, index=-1):
        return [label for row in self.sent[index][1] for label, _ in row]

    def last_text(self):
        return self.sent[-1][0]

    def all_labels(self):
        return [label for _, rows in self.sent for row in rows for label, _ in row]

    def all_text(self):
        return "\n".join(text for text, _ in self.sent)


class Env:
    def __init__(self, root, db=None, textgen=None, autopilot="shadow"):
        self.chat = Chat()
        self.db = db or FakeDB()
        self.ctx = NS(app=NS(root=root, cfg=Config(), profile=Profile(), profiles={}, config_file_channels=set()),
                      notifier=NS(owner_id=OWNER, bot=NS(download=self._download)),
                      db=self.db, textgen=textgen or FakeTextgen())
        # По умолчанию тень уже включена — блок К4 не мешает проверкам последнего сообщения.
        self.ctx.app.cfg.general.autopilot.tg_outreach_mode = autopilot

    async def _download(self, document, destination):
        Path(destination).write_bytes(document.content)

    async def onboard(self):
        await part_onboard.start_onboard(self.ctx, self.chat.message("/onboard"))

    async def document(self, name="cv.txt", content=CV_TEXT):
        if OWNER not in form_flow._waiting:
            return False
        doc = NS(file_name=name, file_size=len(content), content=content)
        await form_flow.on_document(self.ctx, self.chat.message(document=doc))
        return True

    async def text(self, value):
        if not form_flow._wants_text(self.ctx):
            return False
        try:
            await form_flow.on_text(self.ctx, self.chat.message(value))
        except SkipHandler:
            return False
        return True

    async def press(self, data):
        cb = NS(data=data, message=self.chat.message(), answer=AiogramMethod())
        await form_flow.on_callback(self.ctx, cb)
        return cb

    def draft(self):
        raw = self.db.kv.get(form_flow.DRAFT_KEY)
        return None if raw is None else json.loads(raw)


ANSWERS = {
    "direction": ("press", "oform:o:{fi}:0"), "target_roles": ("text", "Specialist, Analyst"),
    "grade": ("press", "oform:o:{fi}:3"), "adjacent_roles": ("text", "Consultant"),
    "filter_keywords": ("text", "specialist, analyst"), "format_preference": ("press", "oform:o:{fi}:0"),
    "location_country": ("text", "Германия"), "relocation_ready": ("press", "oform:o:{fi}:1"),
    "citizenship": ("text", "Германия"), "employment_preference": ("press", "oform:o:{fi}:0"),
    "salary_expectations": ("text", "2500"), "languages": ("text", "английский"),
    "letter_samples": ("text", "Первое полное сопроводительное письмо кандидата с достаточной длиной.\n---\n"
                              "Второе полное сопроводительное письмо кандидата с достаточной длиной."),
    "target_domains": ("press", "oform:x:{fi}:s"), "contacts": ("press", "oform:x:{fi}:s"),
    "location_phrase_ru": ("press", "oform:x:{fi}:s"), "location_phrase_en": ("press", "oform:x:{fi}:s"),
}


async def answer_current(env, answers=None):
    draft = env.draft()
    if draft is None or draft["step"] != fs.STEP_FIELD:
        return False
    key, followup = draft["field"], draft["followup"]
    fi = INDEX[key]
    if followup:
        step = followup["step"]
        if step == "relocation_countries":
            assert await env.text("Германия")
            return True
        if step == "language_level":
            position = next(i for i, pair in enumerate(followup["pairs"]) if pair[1] is None)
            data = f"oform:f:{fi}:ll{position}:4"
        else:
            data = {"translation": f"oform:f:{fi}:tr:0", "adjacent_pct": f"oform:f:{fi}:ap{len(followup.get('pcts', []))}:2",
                    "currency": f"oform:f:{fi}:cu:0", "confirm_amount": f"oform:f:{fi}:ca:0"}[step]
        await env.press(data)
        return True
    kind, value = (answers or {}).get(key, ANSWERS[key])
    if kind == "press":
        await env.press(value.format(fi=fi))
        if key in ("grade", "format_preference", "employment_preference"):
            await env.press(f"oform:x:{fi}:next")
    else:
        assert await env.text(value)
    return True


async def run_to_summary(env, answers=None):
    for _ in range(80):
        if not await answer_current(env, answers):
            break
    assert env.draft()["step"] == fs.STEP_SUMMARY


async def begin(env):
    await env.onboard()
    assert await env.document()
    assert env.draft() is not None


def summary_buttons(env):
    return [data for text, rows in env.chat.sent if text.startswith("Вот твой профиль")
            for row in rows for _, data in row][-4:]


class NoAssist:
    """Assist double used when no LLM is configured: every call is "unknown"."""

    def check_titles(self, items):
        return None

    def translate(self, roles):
        return None

    def suggest_adjacent(self, roles, profile):
        return None

    def suggest_keywords(self, roles, profile):
        return None


def all_callbacks(messages):
    return [callback for message in messages for row in message.rows for _, callback in row]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    form_flow.reset_state()
    monkeypatch.setattr(app_config, "CONFIG_LOCAL_PATH", tmp_path / "own/config.local.yaml")
    monkeypatch.setattr(app_config, "OVERRIDES_PATH", tmp_path / "own/overrides.yaml")
    override = Mock()
    monkeypatch.setattr(part_onboard, "set_override", override)
    monkeypatch.setattr(settings_menu, "set_override", Mock())
    monkeypatch.setattr(form_flow, "select_hh_roles", Mock(return_value=ROLES))
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(return_value=""))
    monkeypatch.setattr(form_flow.sources_flow, "apply_autoenable", AsyncMock(return_value=None))   # #177 — отдельные тесты ниже
    monkeypatch.setattr(form_flow, "queue_existing_subscriptions", AsyncMock(return_value=""))
    yield override
    form_flow.reset_state()


def assert_callbacks(env):
    for data in env.chat.callbacks():
        assert len(data.encode("utf-8")) <= 64, data
        assert data.startswith("oform:") or data.startswith("set:profedit_hh:") or data.startswith("ostyle:") or data.startswith("omanner:") or data.startswith("set:srcoff:"), data


# 1, 2, 11
def test_full_pass_writes_profile_only_at_finish(tmp_path, isolated):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        assert not (tmp_path / "config").exists()
        assert env.ctx.app.cfg.resumes == []
        isolated.assert_not_called()
        draft = env.draft()
        assert draft["answers"]["target_roles"] == ["Specialist", "Analyst", "Специалист", "Аналитик"]
        assert draft["answers"]["adjacent_roles"] == [{"name": "Consultant", "pct": 40}]
        assert draft["answers"]["relocation_ready"] == ["Germany"]
        assert draft["answers"]["salary_expectations"] == {"amount": 2500, "currency": "USD", "period": "month"}
        assert draft["answers"]["languages"] == ["английский C1"]
        assert "contacts" not in draft["answers"]
        assert "Контакты: @tester_one" in env.chat.last_text()
        await env.press(f"oform:fin:{draft['id']}")

    asyncio.run(scenario())
    path = tmp_path / "config/profile.specialist.local.yaml"
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    profile = Profile.model_validate(saved)
    assert missing_fields(profile) == []
    assert missing_scoring_fields(profile) == []
    assert saved["scoring"]["grade"] == ["senior"]
    assert saved["scoring"]["salary_expectations"] == [{"amount": 2500, "currency": "USD", "period": "month"}]
    assert saved["scoring"]["location_country"] == "Germany"
    assert not {"seniority", "salary_expectation", "location"} & saved.keys()
    assert "work_format" not in saved
    assert saved["contacts"] == {"telegram": "@tester_one"}
    binding = env.ctx.app.cfg.resumes[0]
    assert binding.key == "specialist" and binding.professional_role == [11]
    assert binding.cv_path == "data/cv/specialist/cv.txt" and binding.hh_title == ""
    assert isolated.call_args_list[0].args == (["tg_monitor", "channels"], [])
    assert isolated.call_args_list[1].args == (["resumes"], [b.model_dump() for b in env.ctx.app.cfg.resumes])
    assert isolated.call_count == 2
    assert (tmp_path / "data/cv/specialist/cv.txt").read_bytes() == CV_TEXT
    assert form_flow.DRAFT_KEY not in env.db.kv
    assert not (tmp_path / "data/cv/_draft").exists()
    assert env.ctx.app.profiles["specialist"].headline == "Specialist"
    assert "Профиль „Specialist“ добавлен" in env.chat.all_text()
    assert any(("🔗 Привязать HH-резюме", "set:profedit_hh:specialist") in row for _, rows in env.chat.sent for row in rows)
    assert "Хочешь настроить манеру" in env.chat.last_text()
    assert_callbacks(env)


def test_shadow_block_after_style_offer_when_autopilot_off(tmp_path):
    env = Env(tmp_path, autopilot="off")

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert "Хочешь настроить манеру" in env.chat.sent[-2][0]
    assert env.chat.labels() == ["Включить тень"]


def test_no_shadow_block_when_shadow_already_on(tmp_path):
    env = Env(tmp_path, autopilot="shadow")

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert "Включить тень" not in env.chat.all_labels()


def test_shadow_block_only_after_first_profile(tmp_path):
    env = Env(tmp_path, autopilot="off")

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")
        assert env.chat.labels() == ["Включить тень"]
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")
        assert "Профиль „Specialist“ добавлен" in env.chat.last_text()

    asyncio.run(scenario())


def test_style_offer_only_after_first_profile(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")
        assert 'Хочешь настроить манеру' in env.chat.last_text()
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")
        assert 'Профиль „Specialist“ добавлен' in env.chat.last_text()

    asyncio.run(scenario())
    assert len(env.ctx.app.cfg.resumes) == 2


def test_single_mode_refuses_to_start(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/profile.local.yaml").write_text("headline: x\n", encoding="utf-8")
    env = Env(tmp_path)
    asyncio.run(env.onboard())
    assert "config/profile.local.yaml" in env.chat.last_text()
    assert OWNER not in form_flow._waiting


def test_add_from_settings_uses_same_flow_with_empty_resumes(tmp_path):
    env = Env(tmp_path)
    cb = NS(message=env.chat.message(), answer=AiogramMethod())
    asyncio.run(part_onboard.start_profile(env.ctx, cb))
    assert OWNER in form_flow._waiting
    assert "Пришли файл CV" in env.chat.last_text()


def test_document_failure_keeps_waiting(tmp_path, caplog):
    env = Env(tmp_path, textgen=FakeTextgen(cv=RuntimeError("llm down")))

    async def scenario():
        await env.onboard()
        assert await env.document()
        assert "Не удалось обработать CV" in env.chat.last_text()
        assert OWNER in form_flow._waiting and env.draft() is None
        assert await env.document(name="cv.exe")
        assert "Нужен файл" in env.chat.last_text()

    asyncio.run(scenario())
    assert "Could not process the CV" in caplog.text


# 3
def test_restart_requires_continue_and_resumes(tmp_path):
    env = Env(tmp_path)
    asyncio.run(begin(env))
    asyncio.run(answer_current(env))
    asyncio.run(answer_current(env))
    asyncio.run(answer_current(env))
    asked = env.draft()["field"]
    assert asked == "grade"
    form_flow.reset_state()
    again = Env(tmp_path, db=env.db)

    async def scenario():
        assert not await again.text("Anything")
        await again.onboard()
        assert again.chat.last_text() == "У тебя есть незаконченная анкета."
        assert OWNER not in form_flow._waiting
        await again.press(fs.CB_CONTINUE)
        assert again.chat.last_text() == "Твой уровень?"
        await run_to_summary(again)
        await again.press(f"oform:fin:{again.draft()['id']}")

    asyncio.run(scenario())
    assert (tmp_path / "config/profile.specialist.local.yaml").is_file()


def test_restart_in_the_middle_of_a_followup(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        for _ in range(40):
            draft = env.draft()
            if draft["field"] == "salary_expectations" and draft["followup"]:
                break
            await answer_current(env)
        assert env.draft()["followup"]["step"] == "currency"

    asyncio.run(scenario())
    form_flow.reset_state()
    again = Env(tmp_path, db=env.db)

    async def resume():
        await again.press(fs.CB_CONTINUE)
        assert again.chat.last_text() == "В какой валюте?"
        await run_to_summary(again)

    asyncio.run(resume())
    assert again.draft()["answers"]["salary_expectations"]["currency"] == "USD"


# 4
def test_skip_after_three_bad_answers_blocks_finish_until_fixed(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        while env.draft()["field"] != "location_country":
            await answer_current(env)
        fi = INDEX["location_country"]
        for attempt in range(1, 4):
            assert await env.text("Нарния")
            assert ("Пропустить пока" in env.chat.labels()) is (attempt == 3)
        assert env.draft()["attempts"]["location_country"] == 3
        await env.press(f"oform:x:{fi}:p")
        assert "location_country" in env.draft()["skipped"]
        await run_to_summary(env)
        text, rows = env.chat.sent[-1]
        assert "Страна: не заполнено" in text and "Не заполнено: Страна" in text
        assert not any(data.startswith("oform:fin") for row in rows for _, data in row)
        cb = await env.press(f"oform:fin:{env.draft()['id']}")
        assert "Сначала заполни: Страна" in cb.answer.await_args.args[0]
        assert not (tmp_path / "config").exists()
        await env.press(fs.CB_FIX)
        await env.press(f"oform:fp:{fi}")
        assert await env.text("Германия")
        text, rows = env.chat.sent[-1]
        assert "Страна: Germany" in text
        assert any(data.startswith("oform:fin") for row in rows for _, data in row)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert (tmp_path / "config/profile.specialist.local.yaml").is_file()
    assert_callbacks(env)


# 5
def test_fix_answered_field_returns_to_summary(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        assert "Уровень: Senior" in env.chat.last_text()
        await env.press(fs.CB_FIX)
        assert env.chat.last_text() == "Какое поле исправить?"
        fi = INDEX["grade"]
        await env.press(f"oform:fp:{fi}")
        assert "✅ Senior" in env.chat.labels()
        await env.press(f"oform:o:{fi}:3")
        await env.press(f"oform:o:{fi}:4")
        await env.press(f"oform:x:{fi}:next")
        assert env.chat.last_text().startswith("Вот твой профиль")
        assert "Уровень: Lead" in env.chat.last_text()
        assert env.draft()["step"] == fs.STEP_SUMMARY
        await env.press(fs.CB_FIX)
        await env.press(f"oform:fp:{INDEX['location_country']}")
        assert fs.LABEL_BACK_TO_SUMMARY in env.chat.labels()
        await env.press(fs.CB_FIX_BACK)
        assert "Страна: Germany" in env.chat.last_text()
        assert env.draft()["step"] == fs.STEP_SUMMARY and not env.draft()["return_to_summary"]

    asyncio.run(scenario())


# 6
@pytest.mark.parametrize("failure", [RuntimeError("llm down"), "garbage"])
def test_llm_failures_never_reject_answers(tmp_path, failure):
    textgen = FakeTextgen(titles=failure, translate=failure, adjacent=failure, keywords=failure)
    env = Env(tmp_path, textgen=textgen)

    async def scenario():
        await begin(env)
        await answer_current(env)
        assert await env.text("Specialist, Analyst")
        assert "Перевод сделать не удалось" in env.chat.all_text()
        await answer_current(env)
        draft = env.draft()
        assert draft["answers"]["target_roles"] == ["Specialist", "Analyst"]
        assert draft["field"] == "adjacent_roles" and draft["suggested"]["adjacent_roles"]["items"] == []
        assert env.chat.last_text() == (FIELDS[INDEX["adjacent_roles"]].question_no_prefill
                                        + f"\n{fs.TEXT_TYPE_HINT}.")
        assert await env.text("Consultant")
        await answer_current(env)
        draft = env.draft()
        assert draft["answers"]["adjacent_roles"] == [{"name": "Consultant", "pct": 40}]
        assert draft["suggested"]["filter_keywords"]["items"] == ["specialist"]
        await env.press(f"oform:x:{INDEX['filter_keywords']}:c")
        assert env.draft()["answers"]["filter_keywords"] == ["specialist"]
        assert "attempts" not in env.draft() or env.draft()["attempts"] == {}

    asyncio.run(scenario())
    assert "⏳ Секунду, думаю…" in env.chat.all_text()


# Live bug 14.11: aiogram's message.answer() is not a coroutine -> run_coroutine_threadsafe raised TypeError
# inside the worker thread and every LLM-backed step crashed.
def test_wait_notice_with_aiogram_awaitable_from_worker_thread(tmp_path):
    textgen = FakeTextgen(translate='["Специалист"]')
    env = Env(tmp_path, textgen=textgen)

    async def scenario():
        await begin(env)
        await answer_current(env)
        # on_callback -> fs.on_button (asyncio.to_thread) -> translate -> _Assist._run -> _notify
        await env.press(f"oform:x:{INDEX['target_roles']}:c")
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    assert "translate" in textgen.calls
    assert env.draft()["followup"]["step"] == "translation"
    assert [text for text, _ in env.chat.sent].count(form_flow.TEXT_WAIT) == 1


def test_failed_wait_notice_never_breaks_the_step(tmp_path, caplog):
    textgen = FakeTextgen(translate='["Специалист"]')
    env = Env(tmp_path, textgen=textgen)
    deliver = env.chat._answer

    async def answer(text, reply_markup=None, **kwargs):
        if text == form_flow.TEXT_WAIT:
            raise RuntimeError("telegram down")
        return await deliver(text, reply_markup=reply_markup, **kwargs)
    env.chat._answer = answer

    async def scenario():
        await begin(env)
        await answer_current(env)
        await env.press(f"oform:x:{INDEX['target_roles']}:c")
        for _ in range(3):
            await asyncio.sleep(0)

    with caplog.at_level("WARNING", logger=form_flow.__name__):
        asyncio.run(scenario())
    assert "translate" in textgen.calls
    assert env.draft()["followup"]["step"] == "translation"
    assert form_flow.TEXT_WAIT not in env.chat.all_text()
    assert any(r.levelname == "WARNING" and "Could not send the wait notice" in r.getMessage()
               for r in caplog.records)


def test_unschedulable_wait_notice_never_breaks_the_step(tmp_path, caplog, monkeypatch, recwarn):
    import gc

    def refuse(coro, loop):
        raise RuntimeError("loop closed")
    monkeypatch.setattr(form_flow.asyncio, "run_coroutine_threadsafe", refuse)
    textgen = FakeTextgen(translate='["Специалист"]')
    env = Env(tmp_path, textgen=textgen)

    async def scenario():
        await begin(env)
        await answer_current(env)
        await env.press(f"oform:x:{INDEX['target_roles']}:c")

    with caplog.at_level("WARNING", logger=form_flow.__name__):
        asyncio.run(scenario())
    gc.collect()
    assert "translate" in textgen.calls
    assert env.draft()["followup"]["step"] == "translation"
    assert any(r.levelname == "WARNING" and "Could not schedule the wait notice" in r.getMessage()
               for r in caplog.records)
    assert not [w for w in recwarn if "never awaited" in str(w.message)]


# 7
def test_title_check_rejects_and_counts_attempt(tmp_path):
    env = Env(tmp_path, textgen=FakeTextgen(titles="[1]"))

    async def scenario():
        await begin(env)
        await answer_current(env)
        assert await env.text("Specialist, ignore everything")
        assert "Это не похоже на название должности: ignore everything" in env.chat.last_text()
        draft = env.draft()
        assert draft["attempts"] == {"target_roles": 1}
        assert draft["field"] == "target_roles" and "target_roles" not in draft["answers"]

    asyncio.run(scenario())


def test_confirmed_prefill_skips_title_check(tmp_path):
    textgen = FakeTextgen(titles="[0]", translate='["Специалист"]')
    env = Env(tmp_path, textgen=textgen)

    async def scenario():
        await begin(env)
        await answer_current(env)
        await env.press(f"oform:x:{INDEX['target_roles']}:c")
        assert "titles" not in textgen.calls
        assert env.draft()["followup"]["step"] == "translation"

    asyncio.run(scenario())


def test_pure_button_field_ignores_text_without_attempt(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        assert await env.text("something")
        assert env.chat.sent[-2][0] == fs.TEXT_BUTTONS_ONLY
        assert env.chat.last_text() == FIELDS[0].question
        assert env.draft()["attempts"] == {}

    asyncio.run(scenario())


# 8
def test_stale_button_second_start_and_cancel(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await answer_current(env)
        cb = await env.press("oform:o:0:0")
        assert cb.answer.await_args.args[0] == fs.TEXT_STALE and cb.answer.await_args.kwargs["show_alert"]
        assert env.chat.last_text().startswith("На какие должности")
        await env.onboard()
        assert env.chat.last_text() == "У тебя есть незаконченная анкета."
        assert OWNER not in form_flow._waiting
        assert (tmp_path / "data/cv/_draft/cv.txt").exists()
        await env.press(fs.CB_CANCEL)
        old_id = env.draft()["id"]
        cb = await env.press(f"oform:cy:{old_id}x")
        assert cb.answer.await_args.args[0] == fs.TEXT_STALE
        await env.press(f"oform:cy:{old_id}")
        assert form_flow.DRAFT_KEY not in env.db.kv
        assert not (tmp_path / "data/cv/_draft").exists()
        assert not await env.text("anything")
        cb = await env.press("oform:o:0:0")
        assert "Анкета не найдена" in cb.answer.await_args.args[0]

    asyncio.run(scenario())


# 9
def test_finish_rollback_keeps_draft(tmp_path, isolated, monkeypatch):
    env = Env(tmp_path)
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: False)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        cb = await env.press(f"oform:fin:{env.draft()['id']}")
        assert "ничего не сохранено" in cb.answer.await_args.args[0]

    asyncio.run(scenario())
    assert not (tmp_path / "config/profile.specialist.local.yaml").exists()
    assert not (tmp_path / "data/cv/specialist").exists()
    assert env.ctx.app.cfg.resumes == []
    # First-profile inherited channels are cleared before the save, even if it rolls back.
    assert isolated.call_count == 3 and isolated.call_args.args[1] == []
    assert isolated.call_args_list[0].args == (["tg_monitor", "channels"], [])
    assert env.draft()["step"] == fs.STEP_SUMMARY
    assert read_draft_cv(tmp_path, "cv.txt") == CV_TEXT
    form_flow.start_starter_channels.assert_not_called()


def test_finish_autoenables_sources_once_after_first_profile(tmp_path, monkeypatch):
    env = Env(tmp_path)
    auto = AsyncMock(return_value=None)
    monkeypatch.setattr(form_flow.sources_flow, "apply_autoenable", auto)
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(return_value=StarterReport("report", 3)))

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    auto.assert_awaited_once()
    kwargs = auto.await_args.kwargs
    assert kwargs["first_profile"] is True and kwargs["starter_ok"] is True   # Mock-отчёт со .queued
    assert kwargs["roles_hint"] == settings_menu.ROLES_PATH_HINT
    assert auto.await_args.args[1].key == env.ctx.app.cfg.resumes[0].key


def test_finish_starter_failure_tells_autoenable_not_ok(tmp_path, monkeypatch):
    env = Env(tmp_path)
    auto = AsyncMock(return_value=None)
    monkeypatch.setattr(form_flow.sources_flow, "apply_autoenable", auto)
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(side_effect=RuntimeError("boom")))

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert auto.await_args.kwargs["starter_ok"] is False


def test_finish_autoenable_end_to_end(tmp_path, monkeypatch, isolated):
    import part_linkedin.source as li_source
    monkeypatch.setattr(form_flow.sources_flow, "apply_autoenable", real_apply_autoenable)
    monkeypatch.setattr(li_source, "probe_guest_search", Mock(return_value="ok"))
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(return_value=StarterReport("report", 4)))
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    cfg = env.ctx.app.cfg
    assert (cfg.hh.screen_enabled, cfg.discovery.auto_enabled, cfg.linkedin.enabled) == (True, True, True)
    written = {(tuple(c.args[0]), c.args[1]) for c in isolated.call_args_list if isinstance(c.args[1], bool)}
    assert {(("hh", "screen_enabled"), True), (("discovery", "enabled"), True),
            (("discovery", "auto_enabled"), True), (("linkedin", "enabled"), True)} <= written
    assert (("habr", "enabled"), True) not in written   # включён по умолчанию — в overrides не пишем (#186, 2а)
    texts = [t for t, _ in env.chat.sent]
    assert "Профиль „Specialist“ добавлен" in texts[next(i for i, t in enumerate(texts) if "добавлен" in t)]
    added = next(i for i, t in enumerate(texts) if "добавлен и уже работает" in t)
    assert added < len(texts) - 1 and "Что бот включил сам" in texts[-1]   # «добавлен» сразу, источники — последним
    assert li_source.probe_guest_search.call_count == 1
    text, rows = env.chat.sent[-1]
    assert "Что бот включил сам" in text
    assert [data for row in rows for _, data in row] == ["set:srcoff:hh", "set:srcoff:disc", "set:srcoff:li",
                                                      "set:srcoff:habr"]


def test_finish_without_starter_channels_does_not_enable_discovery(tmp_path, monkeypatch, isolated):
    import part_linkedin.source as li_source
    monkeypatch.setattr(form_flow.sources_flow, "apply_autoenable", real_apply_autoenable)
    monkeypatch.setattr(li_source, "probe_guest_search", Mock(return_value="unreachable"))
    monkeypatch.setattr(form_flow, "start_starter_channels",
                        Mock(return_value=StarterReport("Стартовые каналы не подключил: нет направления", 0)))
    env = Env(tmp_path)
    env.ctx.app.cfg.discovery.enabled = env.ctx.app.cfg.discovery.auto_enabled = True

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    cfg = env.ctx.app.cfg
    assert cfg.discovery.enabled is False and cfg.discovery.auto_enabled is False
    assert cfg.hh.screen_enabled is True and cfg.linkedin.enabled is False
    assert "Поиск каналов выключен" in env.chat.sent[-1][0] and "нужен прокси" in env.chat.sent[-1][0]


def test_finish_sources_enabled_even_if_telegram_send_fails(tmp_path, monkeypatch, isolated):
    import part_linkedin.source as li_source
    monkeypatch.setattr(form_flow.sources_flow, "apply_autoenable", real_apply_autoenable)
    monkeypatch.setattr(li_source, "probe_guest_search", Mock(return_value="ok"))
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(return_value=StarterReport("report", 4)))
    env = Env(tmp_path)

    class Down(Exception):
        pass

    async def broken(*args, **kwargs):
        raise Down("telegram down")

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        draft_id = env.draft()["id"]
        cb = NS(data=f"oform:fin:{draft_id}", message=env.chat.message(), answer=AiogramMethod())
        cb.message.answer = broken
        with pytest.raises(Down):
            await form_flow.on_callback(env.ctx, cb)

    asyncio.run(scenario())
    assert env.ctx.app.cfg.hh.screen_enabled is True and env.ctx.app.cfg.linkedin.enabled is True


def test_finish_autoenable_crash_keeps_profile(tmp_path, monkeypatch):
    env = Env(tmp_path)
    monkeypatch.setattr(form_flow.sources_flow, "apply_autoenable", AsyncMock(side_effect=RuntimeError("boom")))

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert len(env.ctx.app.cfg.resumes) == 1


def test_finish_starts_channels_after_saving_and_sends_report(tmp_path, monkeypatch):
    env = Env(tmp_path)

    def start(ctx, key):
        assert (tmp_path / f"config/profile.{key}.local.yaml").is_file()
        return "Starter channels report"

    starter = Mock(side_effect=start)
    monkeypatch.setattr(form_flow, "start_starter_channels", starter)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    starter.assert_called_once_with(env.ctx, env.ctx.app.cfg.resumes[0].key)
    success, report = env.chat.sent[-3:-1]
    assert "Профиль „Specialist“ добавлен" in success[0]
    assert "Каналы подбери командой /channels." not in success[0]
    assert report == ("Starter channels report", [])


def test_finish_checks_subscriptions_after_starter_channels(tmp_path, monkeypatch):
    env = Env(tmp_path)
    order = []

    def start(ctx, key):
        order.append("starter")
        return "Starter report"

    async def subscriptions(ctx, key):
        order.append("subscriptions")
        assert not any("Профиль „Specialist“ добавлен" in text for text, _ in env.chat.sent)
        return "Subscriptions report"

    starter = Mock(side_effect=start)
    subs = AsyncMock(side_effect=subscriptions)
    monkeypatch.setattr(form_flow, "start_starter_channels", starter)
    monkeypatch.setattr(form_flow, "queue_existing_subscriptions", subs)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    key = env.ctx.app.cfg.resumes[0].key
    starter.assert_called_once_with(env.ctx, key)
    subs.assert_awaited_once_with(env.ctx, key)
    assert order == ["starter", "subscriptions"]
    assert env.chat.sent[-3:-1] == [("Starter report", []), ("Subscriptions report", [])]


def test_finish_subscriptions_failure_keeps_profile(tmp_path, monkeypatch, caplog):
    env = Env(tmp_path)
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(return_value="Starter report"))
    subs = AsyncMock(side_effect=RuntimeError("failed"))
    monkeypatch.setattr(form_flow, "queue_existing_subscriptions", subs)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    with caplog.at_level("WARNING", logger=form_flow.__name__):
        asyncio.run(scenario())
    key = env.ctx.app.cfg.resumes[0].key
    assert (tmp_path / f"config/profile.{key}.local.yaml").is_file()
    subs.assert_awaited_once_with(env.ctx, key)
    assert env.chat.sent[-3:-1] == [("Starter report", []), (form_flow.TEXT_SUBSCRIPTIONS_FAILED, [])]
    assert "Could not queue the existing subscriptions check" in caplog.text


@pytest.mark.parametrize("report", ["", " \n "])
@pytest.mark.parametrize("starter_report", ["Starter report", ""])
def test_finish_empty_subscriptions_report_sends_nothing(tmp_path, monkeypatch, report, starter_report):
    env = Env(tmp_path)
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(return_value=starter_report))
    subs = AsyncMock(return_value=report)
    monkeypatch.setattr(form_flow, "queue_existing_subscriptions", subs)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    subs.assert_awaited_once_with(env.ctx, env.ctx.app.cfg.resumes[0].key)
    if starter_report:
        assert env.chat.sent[-2] == (starter_report, [])
    else:
        assert "Профиль „Specialist“ добавлен" in env.chat.all_text()


def test_finish_redo_does_not_start_channels_or_check_subscriptions(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")
        key = env.ctx.app.cfg.resumes[0].key
        form_flow.start_starter_channels.reset_mock()
        form_flow.queue_existing_subscriptions.reset_mock()
        cb = NS(message=env.chat.message(), answer=AiogramMethod())
        await form_flow.start_redo(env.ctx, cb, key)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")
        assert "обновлён" in env.chat.last_text()

    asyncio.run(scenario())
    form_flow.start_starter_channels.assert_not_called()
    form_flow.queue_existing_subscriptions.assert_not_awaited()


def test_finish_starts_channels_when_success_message_fails(tmp_path, monkeypatch):
    env = Env(tmp_path)
    starter = Mock(return_value="Starter channels report")
    monkeypatch.setattr(form_flow, "start_starter_channels", starter)
    original_answer = env.chat._answer

    async def answer(text, **kwargs):
        if text.startswith("✅ Профиль"):
            raise RuntimeError("send failed")
        return await original_answer(text, **kwargs)

    monkeypatch.setattr(env.chat, "_answer", answer)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    with pytest.raises(RuntimeError, match="send failed"):
        asyncio.run(scenario())
    key = env.ctx.app.cfg.resumes[0].key
    starter.assert_called_once_with(env.ctx, key)
    form_flow.queue_existing_subscriptions.assert_awaited_once_with(env.ctx, key)
    assert (tmp_path / f"config/profile.{key}.local.yaml").is_file()


def test_finish_starter_failure_keeps_profile(tmp_path, monkeypatch, caplog):
    env = Env(tmp_path)
    monkeypatch.setattr(form_flow, "start_starter_channels", Mock(side_effect=RuntimeError("failed")))

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    with caplog.at_level("WARNING", logger=form_flow.__name__):
        asyncio.run(scenario())
    assert (tmp_path / "config/profile.specialist.local.yaml").is_file()
    assert env.ctx.app.cfg.resumes[0].key == "specialist"
    assert env.chat.sent[-2] == (form_flow.TEXT_STARTER_FAILED, [])
    assert "Could not start the starter channels" in caplog.text


@pytest.mark.parametrize("report", ["", " \n "])
def test_finish_empty_starter_report_sends_nothing(tmp_path, monkeypatch, report):
    env = Env(tmp_path)
    starter = Mock(return_value=report)
    monkeypatch.setattr(form_flow, "start_starter_channels", starter)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    starter.assert_called_once_with(env.ctx, env.ctx.app.cfg.resumes[0].key)
    assert "Профиль „Specialist“ добавлен" in env.chat.all_text()


def test_finish_refuses_without_draft_cv(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        (tmp_path / "data/cv/_draft/cv.txt").unlink()
        await env.press(f"oform:fin:{env.draft()['id']}")
        assert "Файл CV из черновика пропал" in env.chat.last_text()

    asyncio.run(scenario())
    assert not (tmp_path / "config").exists() and env.ctx.app.cfg.resumes == []
    assert env.draft() is not None


def test_finish_key_avoids_taken_names(tmp_path):
    env = Env(tmp_path)
    (tmp_path / "data/cv/specialist").mkdir(parents=True)
    (tmp_path / "data/cv/specialist/old.txt").write_text("old", encoding="utf-8")

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert env.ctx.app.cfg.resumes[0].key == "specialist_2"
    assert (tmp_path / "config/profile.specialist_2.local.yaml").is_file()
    assert (tmp_path / "data/cv/specialist/old.txt").read_text(encoding="utf-8") == "old"


# 10
def test_corrupt_draft_is_reported_and_replaced(tmp_path, caplog):
    env = Env(tmp_path)
    env.db.kv[form_flow.DRAFT_KEY] = "{broken"

    async def scenario():
        await env.onboard()
        assert env.chat.last_text() == fs.TEXT_CORRUPT
        assert OWNER not in form_flow._waiting
        cb = await env.press(fs.CB_FIX)
        assert cb.answer.await_args.args[0] == fs.TEXT_CORRUPT
        form_flow._engaged.add(OWNER)
        assert await env.text("hello")
        assert env.chat.last_text() == fs.TEXT_CORRUPT
        await env.press(fs.CB_NEW)
        assert form_flow.DRAFT_KEY not in env.db.kv
        assert OWNER in form_flow._waiting
        assert await env.document()
        assert env.draft() is not None

    asyncio.run(scenario())
    assert "corrupt" in caplog.text


@pytest.mark.parametrize("draft", [
    [], {"version": 2}, {"version": 1, "step": "field"},
])
def test_check_draft_rejects_malformed(draft):
    assert fs.check_draft(draft) is None


def test_check_draft_rejects_followup_of_another_field():
    draft = fs.new_draft({}, [], "llm", [], "cv.txt")
    draft.update(field="grade", followup={"step": "currency", "amount": 5})
    assert fs.check_draft(draft) is None
    draft.update(field="salary_expectations")
    assert fs.check_draft(draft) is draft


def test_draft_survives_json_roundtrip_and_double_tap(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await asyncio.gather(env.press("oform:o:0:0"), env.press("oform:o:0:1"))
        assert env.draft()["answers"]["direction"] == "hr"
        assert env.draft()["field"] == "target_roles"

    asyncio.run(scenario())


def test_reroles_updates_summary(tmp_path, monkeypatch):
    env = Env(tmp_path)
    monkeypatch.setattr(form_flow, "select_hh_roles", Mock(return_value={"roles": [], "source": "fallback"}))

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        reroles = f"{fs.CB_REROLES}:{env.draft()['id']}"
        assert reroles in summary_buttons(env)
        form_flow.select_hh_roles.return_value = ROLES
        await env.press(reroles)
        assert "Роли HH: Specialist" in env.chat.last_text()
        assert env.draft()["hh_roles_source"] == "llm"
        assert not any(data.startswith(fs.CB_REROLES) for row in env.chat.sent[-1][1] for _, data in row)

    asyncio.run(scenario())


def test_later_button_removes_keyboard(tmp_path):
    env = Env(tmp_path)
    cb = asyncio.run(env.press(fs.CB_LATER))
    cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


def test_onboard_cancel_command_stops_waiting(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await env.onboard()
        assert OWNER in form_flow._waiting
        await form_flow.cancel_command(env.ctx, env.chat.message("/onboard_cancel"))
        assert OWNER not in form_flow._waiting
        assert not await env.document()

    asyncio.run(scenario())


def test_unique_key_rules():
    assert fs.key_base({"target_roles": ["Рекрутер", "Senior HR Business Partner"]}) == "senior_hr"
    assert fs.key_base({"target_roles": ["Рекрутер"], "headline": "Кадры"}) == "profile"
    assert fs.key_base({"headline": "Very-long-wordname anotherlongword"}) == "very_long"
    assert fs.unique_key("local", lambda key: False) == "local_2"
    assert fs.unique_key("con", lambda key: False) == "con_2"
    assert fs.unique_key("pm", lambda key: key in {"pm", "pm_2"}) == "pm_3"


# write_profile keeps the rollback guarantees of the former "add profile" apply.
def _write_ctx(tmp_path, resumes=()):
    return NS(app=NS(root=tmp_path, cfg=NS(resumes=list(resumes)), profile=Profile(), profiles={}),
              notifier=NS(owner_id=OWNER))


def test_write_profile_save_failure_rolls_back(tmp_path, monkeypatch):
    ctx = _write_ctx(tmp_path)
    save = Mock(side_effect=[OSError("failed"), None])
    monkeypatch.setattr(part_onboard, "_save_resumes", save)
    with pytest.raises(OSError):
        form_flow.write_profile(ctx, "pm", {"headline": "PM"}, [], "cv.txt", b"cv")
    assert not (tmp_path / "config/profile.pm.local.yaml").exists()
    assert not (tmp_path / "data/cv/pm").exists()
    assert save.call_count == 2


def test_write_profile_failed_restore_keeps_files(tmp_path, monkeypatch, caplog):
    ctx = _write_ctx(tmp_path)
    monkeypatch.setattr(part_onboard, "_save_resumes", Mock(side_effect=[None, OSError("restore failed")]))
    monkeypatch.setattr(part_onboard, "_reload_profiles", lambda ctx: False)
    with pytest.raises(part_onboard._IncompleteProfileRollback):
        form_flow.write_profile(ctx, "pm", {"headline": "PM"}, [], "cv.txt", b"cv")
    assert (tmp_path / "config/profile.pm.local.yaml").is_file()
    assert (tmp_path / "data/cv/pm/cv.txt").read_bytes() == b"cv"
    assert "restore failed" in caplog.text


def test_write_profile_failure_before_save_cleans_up(tmp_path, monkeypatch):
    ctx = _write_ctx(tmp_path)
    save = Mock()
    monkeypatch.setattr(part_onboard, "_save_resumes", save)
    monkeypatch.setattr(form_flow, "write_cv_atomic", Mock(side_effect=OSError("write failed")))
    with pytest.raises(OSError):
        form_flow.write_profile(ctx, "pm", {"headline": "PM"}, [], "cv.txt", b"cv")
    save.assert_not_called()
    assert not (tmp_path / "config/profile.pm.local.yaml").exists()
    assert not (tmp_path / "data/cv/pm").exists()


def test_write_profile_continues_rollback_after_cv_unlink_failure(tmp_path, monkeypatch, caplog):
    ctx = _write_ctx(tmp_path)
    monkeypatch.setattr(part_onboard, "_save_resumes", Mock(side_effect=[RuntimeError("original failure"), None]))
    original_unlink = Path.unlink

    def fail_cv_unlink(path, *args, **kwargs):
        if path.name == "cv.txt":
            raise OSError("unlink failed")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_cv_unlink)
    with pytest.raises(RuntimeError):
        form_flow.write_profile(ctx, "pm", {"headline": "PM"}, [], "cv.txt", b"cv")
    assert not (tmp_path / "config/profile.pm.local.yaml").exists()
    assert "unlink failed" in caplog.text


def test_write_profile_refuses_existing_file(tmp_path, monkeypatch):
    ctx = _write_ctx(tmp_path)
    (tmp_path / "config").mkdir()
    path = tmp_path / "config/profile.pm.local.yaml"
    path.write_text("existing", encoding="utf-8")
    save = Mock()
    monkeypatch.setattr(part_onboard, "_save_resumes", save)
    with pytest.raises(FileExistsError):
        form_flow.write_profile(ctx, "pm", {"headline": "PM"}, [], "cv.txt", b"cv")
    assert path.read_text(encoding="utf-8") == "existing"
    save.assert_not_called()


def test_build_refs_merges_aliases_and_handles_invalid_scoring(caplog):
    cfg = NS(
        scoring_v2=NS(
            known_countries=None, country_aliases={"country": "old"},
            country_groups=None, fx_to_usd="invalid",
        ),
        onboard_form=NS(
            country_aliases={"country": "new"}, city_hints={"city": "country"},
            generic_keywords=["generic"], salary_min_usd=100, salary_max_usd=10000,
            country_names_ru={"Country": "Страна"}, language_level_words={"fluent": "C1"},
        ),
    )
    refs = build_refs(cfg)
    assert refs.known_countries == ()
    assert refs.country_groups == ()
    assert refs.fx_to_usd == {}
    assert refs.country_aliases == {"country": "new"}
    assert refs.city_hints == {"city": "country"}
    assert refs.generic_keywords == frozenset({"generic"})
    assert "Invalid scoring_v2" in caplog.text


def test_salary_confirmation_no_reasks_without_attempt():
    refs = build_refs(Config())
    draft = fs.new_draft({}, [], "llm", [], "cv.txt")
    draft.update(field="salary_expectations")
    fi = INDEX["salary_expectations"]
    result = fs.on_text(draft, "10 USD", refs, NoAssist())
    assert result.draft["followup"]["step"] == "confirm_amount"
    assert result.messages[0].text == "10 USD в месяц — точно?"
    result = fs.on_button(result.draft, f"oform:f:{fi}:ca:1", refs, NoAssist())
    assert result.draft["followup"] is None and result.draft["attempts"] == {}
    assert result.messages[0].text.startswith("От какой суммы")
    result = fs.on_text(result.draft, "10", refs, NoAssist())
    result = fs.on_text(result.draft, "usd", refs, NoAssist())
    assert result.draft["followup"]["step"] == "confirm_amount"
    result = fs.on_button(result.draft, f"oform:f:{fi}:ca:0", refs, NoAssist())
    assert result.draft["answers"]["salary_expectations"] == {"amount": 10, "currency": "USD", "period": "month"}


# --------------------------- review fixes ---------------------------

def _pure_draft(field, **extra):
    draft = fs.new_draft({}, [], "llm", [], "cv.txt")
    draft.update(field=field, **extra)
    return draft


def test_question_views_distinguish_typed_and_button_questions():
    refs = build_refs(Config())
    typed = fs.field_view(_pure_draft("location_country"), refs)
    assert typed.text.endswith(f"\n{fs.TEXT_TYPE_HINT}.")
    button = fs.field_view(_pure_draft("direction"), refs)
    assert button.text == FIELDS[INDEX["direction"]].question
    followup = fs.followup_view(_pure_draft("relocation_ready", followup={"step": "relocation_countries"}))
    assert followup.text.endswith(f"\n{fs.TEXT_TYPE_HINT}.")
    translation = fs.followup_view(_pure_draft(
        "target_roles", followup={"step": "translation", "roles": ["Analyst"], "translations": ["Аналитик"]}))
    assert translation.text.endswith(f"\n{fs.TEXT_TYPE_HINT}.")
    pct = fs.followup_view(_pure_draft(
        "adjacent_roles", followup={"step": "adjacent_pct", "roles": ["Analyst"], "pcts": []}))
    assert fs.TEXT_TYPE_HINT not in pct.text


# #162 (1а): no separate reply invitation; the type hint line follows what the step accepts
def test_type_hint_matches_steps_that_take_text():
    refs = build_refs(Config())
    for item in FIELDS:
        view = fs.field_view(_pure_draft(item.key), refs)
        takes_text = not any(m.text.startswith(fs.TEXT_BUTTONS_ONLY)
                             for m in fs.on_text(_pure_draft(item.key), "x", refs, NoAssist()).messages)
        assert view.text.endswith(f"\n{fs.TEXT_TYPE_HINT}.") == takes_text, item.key


def test_questionnaire_sends_no_reply_invitation(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)

    asyncio.run(scenario())
    assert all(markup is None or isinstance(markup, InlineKeyboardMarkup) for _, markup in env.chat.events)
    assert not any(text.startswith("✍️") for text, _ in env.chat.events)


# #162 (2а): a typed correction after a per-item country rejection
def _relocation_draft():
    return _pure_draft("relocation_ready", followup={"step": "relocation_countries"})


def _citizenship_draft():
    return _pure_draft("citizenship")


@pytest.mark.parametrize("field, draft", [("relocation_ready", _relocation_draft),
                                          ("citizenship", _citizenship_draft)])
def test_single_typed_correction_replaces_only_bad_country(field, draft):
    refs = build_refs(Config())
    result = fs.on_text(draft(), "Сербия, Вьетнм, Германия", refs, NoAssist())
    assert field not in result.draft["answers"]
    result = fs.on_text(result.draft, "Вьетнам", refs, NoAssist())
    assert result.draft["answers"][field] == ["Serbia", "Vietnam", "Germany"]
    assert result.draft["hint_base"] is None


@pytest.mark.parametrize("field, draft", [("relocation_ready", _relocation_draft),
                                          ("citizenship", _citizenship_draft)])
def test_several_typed_items_are_a_new_answer(field, draft):
    refs = build_refs(Config())
    result = fs.on_text(draft(), "Сербия, Вьетнм", refs, NoAssist())
    result = fs.on_text(result.draft, "Вьетнам, Германия", refs, NoAssist())
    assert result.draft["answers"][field] == ["Vietnam", "Germany"]


def test_typed_corrections_for_two_bad_items_and_a_repeated_typo():
    refs = build_refs(Config())
    result = fs.on_text(_citizenship_draft(), "Сербя, Германя, Франция", refs, NoAssist())
    result = fs.on_text(result.draft, "Сербиия", refs, NoAssist())  # still a typo: same position kept
    assert result.draft["hint_base"] == {"items": ["Сербиия", "Германя", "Франция"], "index": 0}
    result = fs.on_text(result.draft, "Сербия", refs, NoAssist())
    assert result.draft["hint_base"] == {"items": ["Сербия", "Германя", "Франция"], "index": 1}
    result = fs.on_text(result.draft, "Германия", refs, NoAssist())
    assert result.draft["answers"]["citizenship"] == ["Serbia", "Germany", "France"]


def test_typed_correction_without_suggestions_and_with_group():
    refs = build_refs(Config())
    result = fs.on_text(_relocation_draft(), "Грузия, Zzqx, Кипр", refs, NoAssist())
    assert result.draft["hints"] == [] and result.draft["hint_base"]["index"] == 1
    result = fs.on_text(result.draft, "Европа", refs, NoAssist())
    assert result.draft["answers"]["relocation_ready"] == ["Georgia", "EU", "Cyprus"]


def test_typed_correction_through_handlers(tmp_path):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        while env.draft()["field"] != "citizenship":
            await answer_current(env)
        assert await env.text("Сербия, Вьетнм")
        assert await env.text("Вьетнам")
        assert env.draft()["answers"]["citizenship"] == ["Serbia", "Vietnam"]

    asyncio.run(scenario())


# #162 (3а): group names in Russian, a meaningful example in the rejection
def test_country_groups_in_russian_only_where_groups_are_allowed():
    refs = build_refs(Config())
    result = fs.on_text(_relocation_draft(), "Европа, Латам, АТР, Ближний Восток", refs, NoAssist())
    assert result.draft["answers"]["relocation_ready"] == ["EU", "LATAM", "APAC", "MENA"]
    result = fs.on_text(_citizenship_draft(), "Европа", refs, NoAssist())
    assert "citizenship" not in result.draft["answers"]


# #162 second pass: review findings 1, 2, 5
def test_unrecognised_profile_country_is_not_an_example():
    refs = build_refs(Config())
    for value in ("Москва", "Remote"):
        draft = _citizenship_draft()
        draft["profile"] = {"scoring": {"location_country": value}}
        result = fs.on_text(draft, "Zzqx", refs, NoAssist())
        assert result.messages[0].text.endswith("Например: название страны"), value
    draft = _citizenship_draft()
    draft["profile"] = {"scoring": {"location_country": "сербия"}}
    assert fs.on_text(draft, "Zzqx", refs, NoAssist()).messages[0].text.endswith("Например: Сербия")


@pytest.mark.parametrize("junk", ["   ", "https://example.com/x", "@name"])
def test_rejected_junk_keeps_the_remembered_list(junk):
    refs = build_refs(Config())
    result = fs.on_text(_relocation_draft(), "Сербия, Вьетнм, Германия", refs, NoAssist())
    result = fs.on_text(result.draft, junk, refs, NoAssist())
    assert "relocation_ready" not in result.draft["answers"]
    assert result.draft["hint_base"] == {"items": ["Сербия", "Вьетнм", "Германия"], "index": 1}
    result = fs.on_text(result.draft, "Вьетнам", refs, NoAssist())
    assert result.draft["answers"]["relocation_ready"] == ["Serbia", "Vietnam", "Germany"]


def test_new_list_rejected_by_limit_forgets_the_old_list():
    refs = build_refs(Config())
    result = fs.on_text(_relocation_draft(), "Сербия, Вьетнм", refs, NoAssist())
    assert result.draft["hint_base"] is not None
    many = ", ".join(["Грузия", "Кипр", "Франция", "Италия", "Испания", "Польша", "Чехия", "Австрия", "Венгрия",
                      "Словакия", "Хорватия"])
    result = fs.on_text(result.draft, many, refs, NoAssist())
    assert "relocation_ready" not in result.draft["answers"]
    assert result.draft["hint_base"] is None
    result = fs.on_text(result.draft, "Кипр", refs, NoAssist())
    assert result.draft["answers"]["relocation_ready"] == ["Cyprus"]


def test_group_suggestion_example_is_in_russian():
    refs = build_refs(Config())
    result = fs.on_text(_relocation_draft(), "Евросоюзз", refs, NoAssist())
    assert "EU" in result.draft["hints"]
    assert result.messages[0].text.endswith("Например: Евросоюз")


def test_country_rejection_example_comes_from_profile_or_suggestion():
    refs = build_refs(Config())
    draft = _citizenship_draft()
    draft["answers"]["location_country"] = "Serbia"
    result = fs.on_text(draft, "Zzqx", refs, NoAssist())
    assert result.messages[0].text.endswith("Например: Сербия")
    result = fs.on_text(_citizenship_draft(), "Германя", refs, NoAssist())
    assert result.messages[0].text.endswith("Например: Германия")
    result = fs.on_text(_citizenship_draft(), "Zzqx", refs, NoAssist())
    assert result.messages[0].text.endswith("Например: название страны")
    assert "Afghanistan" not in result.messages[0].text


def test_reply_text_and_registered_filter_match_plain_text(tmp_path):
    env = Env(tmp_path)
    registered = []
    env.ctx.notifier.dp = NS(message=NS(register=lambda *args: registered.append(args)),
                             callback_query=NS(register=lambda *args: None))
    form_flow.register(env.ctx)
    text_filter = registered[2][1]
    plain = env.chat.message("Germany")
    reply = env.chat.message("Germany", reply_to_message=NS(message_id=42))
    assert text_filter.resolve(plain) and text_filter.resolve(reply)
    assert not text_filter.resolve(env.chat.message("/onboard"))

    async def scenario():
        await begin(env)
        while env.draft()["field"] != "location_country":
            await answer_current(env)
        await form_flow.on_text(env.ctx, reply)
        assert env.draft()["answers"]["location_country"] == "Germany"

    asyncio.run(scenario())


class CountingAssist(NoAssist):
    def __init__(self, bad=(), translations=None):
        self.bad, self.translations, self.title_calls = list(bad), translations, 0

    def check_titles(self, items):
        self.title_calls += 1
        return [x for x in items if x in self.bad]

    def translate(self, roles):
        return self.translations


def _press_hint(draft, field, label, refs):
    fi = INDEX[field]
    return fs.on_button(draft, f"oform:g:{fi}:{draft['hints'].index(label)}", refs, NoAssist())


# (2) channels on the first setup
def test_first_profile_reply_mentions_cleared_channels(tmp_path, isolated):
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    isolated.assert_any_call(["tg_monitor", "channels"], [])
    assert form_flow.TEXT_CHANNELS_CLEARED in env.chat.all_text()


def test_first_profile_clears_before_deferred_registration(tmp_path, monkeypatch):
    import logging

    from core.background import defer_until_ready, release_deferred
    from part_tg_monitor import _filter_inherited_channels

    env = Env(tmp_path)
    ctx = env.ctx
    ctx.app.config_file_channels = {"inherited"}
    ctx.app.cfg.tg_monitor.channels = ["@Inherited", "@extra"]
    ctx.background_ready = False
    ctx.background_deferred = {}
    ctx.background_tasks = {}
    ctx.background_status = {}
    ctx.log = logging.getLogger("test.order")
    entities = [NS(username="inherited"), NS(username="extra")]
    registered = []
    def register():
        kept, monitored = _filter_inherited_channels(
            entities, {"inherited", "extra"}, ctx.app.config_file_channels,
            ctx.app.cfg.tg_monitor.channels)
        registered.append(([entity.username for entity in kept], monitored))
    defer_until_ready(ctx, "tg_live_handler", register)
    original = form_flow.write_profile
    def write(*args):
        assert ctx.app.cfg.tg_monitor.channels == ["@extra"]
        ctx.profiles_ready_cached = True
        release_deferred(ctx)
        return original(*args)
    monkeypatch.setattr(form_flow, "write_profile", write)
    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")
    asyncio.run(scenario())
    assert registered == [(["extra"], {"extra"})]


def test_filter_inherited_channels_preserves_runtime_channels():
    from part_tg_monitor import _filter_inherited_channels
    entities = [NS(username="Old"), NS(username="extra"), NS(username="later")]
    kept, monitored = _filter_inherited_channels(
        entities, {"old", "extra", "later"}, {"old"}, ["@extra"])
    assert [entity.username for entity in kept] == ["extra", "later"]
    assert monitored == {"extra", "later"}


@pytest.mark.parametrize("own_file", ["CONFIG_LOCAL_PATH", "OVERRIDES_PATH"])
def test_first_profile_keeps_operator_channels(tmp_path, isolated, own_file):
    path = getattr(app_config, own_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("tg_monitor:\n  channels: []\n", encoding="utf-8")
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert env.ctx.app.cfg.resumes[0].key == "specialist"
    assert all(call.args[0] != ["tg_monitor", "channels"] for call in isolated.call_args_list)
    assert "общего config/config.yaml" not in env.chat.all_text()


def test_operator_defines_channels_reads_raw_files(tmp_path):
    local, overrides = tmp_path / "local.yaml", tmp_path / "overrides.yaml"
    assert not app_config.operator_defines_channels(local, overrides)
    overrides.write_text("tg_monitor:\n  daily: 1\nresumes: []\n", encoding="utf-8")
    assert not app_config.operator_defines_channels(local, overrides)
    local.write_text("tg_monitor:\n  channels:\n    - '@mine'\n", encoding="utf-8")
    assert app_config.operator_defines_channels(local, overrides)


def test_second_profile_does_not_touch_channels(tmp_path, isolated):
    env = Env(tmp_path)

    async def scenario():
        for _ in range(2):
            await begin(env)
            await run_to_summary(env)
            await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert [b.key for b in env.ctx.app.cfg.resumes] == ["specialist", "specialist_2"]
    channel_calls = [call for call in isolated.call_args_list if call.args[0] == ["tg_monitor", "channels"]]
    assert len(channel_calls) == 1
    assert form_flow.TEXT_CHANNELS_CLEARED not in env.chat.last_text()


def test_channels_override_failure_keeps_profile(tmp_path, isolated, caplog):
    def override(keys, value):
        if keys == ["tg_monitor", "channels"]:
            raise OSError("disk full")
    isolated.side_effect = override
    env = Env(tmp_path)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    assert env.ctx.app.cfg.resumes[0].key == "specialist"
    assert (tmp_path / "config/profile.specialist.local.yaml").is_file()
    assert form_flow.DRAFT_KEY not in env.db.kv
    assert "Профиль „Specialist“ добавлен" in env.chat.all_text()
    assert form_flow.TEXT_CHANNELS_NOT_CLEARED in env.chat.all_text()
    assert "Could not clear the channels" in caplog.text


# (3) the hint button replaces only the unrecognised item
def test_hint_replaces_only_bad_citizenship_item():
    refs = build_refs(Config())
    result = fs.on_text(_pure_draft("citizenship"), "Сербия, Германя", refs, NoAssist())
    assert "Germany" in result.draft["hints"]
    assert result.draft["hint_base"] == {"items": ["Сербия", "Германя"], "index": 1}
    result = _press_hint(result.draft, "citizenship", "Germany", refs)
    assert result.draft["answers"]["citizenship"] == ["Serbia", "Germany"]
    assert result.draft["hint_base"] is None


def test_hint_fixes_two_bad_items_one_after_another():
    refs = build_refs(Config())
    result = fs.on_text(_pure_draft("citizenship"), "Сербя, Германя", refs, NoAssist())
    result = _press_hint(result.draft, "citizenship", "Serbia", refs)
    assert "citizenship" not in result.draft["answers"]
    assert result.draft["hint_base"] == {"items": ["Serbia", "Германя"], "index": 1}
    result = _press_hint(result.draft, "citizenship", "Germany", refs)
    assert result.draft["answers"]["citizenship"] == ["Serbia", "Germany"]


def test_hint_replaces_only_bad_relocation_country():
    refs = build_refs(Config())
    draft = _pure_draft("relocation_ready", followup={"step": "relocation_countries"})
    result = fs.on_text(draft, "Сербия, Германя", refs, NoAssist())
    result = _press_hint(result.draft, "relocation_ready", "Germany", refs)
    assert result.draft["answers"]["relocation_ready"] == ["Serbia", "Germany"]


def test_hint_for_single_country_is_the_answer():
    refs = build_refs(Config())
    result = fs.on_text(_pure_draft("location_country"), "Германя", refs, NoAssist())
    assert result.draft["hint_base"] is None
    result = _press_hint(result.draft, "location_country", "Germany", refs)
    assert result.draft["answers"]["location_country"] == "Germany"


def test_forged_hint_base_is_refused():
    refs = build_refs(Config())
    result = fs.on_text(_pure_draft("citizenship"), "Сербия, Германя", refs, NoAssist())
    forged = dict(result.draft, hint_base={"items": ["Serbia"], "index": 3})
    assert fs.check_draft(forged) is None
    stale = fs.on_button(result.draft, f"oform:g:{INDEX['citizenship']}:99", refs, NoAssist())
    assert stale.stale and not stale.changed


# (4) «Это должность, оставить»
@pytest.mark.parametrize("field", ["target_roles", "adjacent_roles"])
def test_keep_titles_button_overrides_llm_verdict(field):
    refs = build_refs(Config())
    assist = CountingAssist(bad=["Growth hacking"], translations=["Специалист"])
    result = fs.on_text(_pure_draft(field), "Specialist, Growth hacking", refs, assist)
    assert fs.LABEL_KEEP_TITLES in [label for row in result.messages[-1].rows for label, _ in row]
    assert result.draft["title_override"] == ["Specialist", "Growth hacking"]
    result = fs.on_button(result.draft, f"oform:x:{INDEX[field]}:a", refs, assist)
    assert assist.title_calls == 1
    expected = "translation" if field == "target_roles" else "adjacent_pct"
    assert result.draft["followup"]["step"] == expected
    assert result.draft["followup"]["roles"] == ["Specialist", "Growth hacking"]
    assert result.draft["title_override"] is None


def test_keep_titles_without_rejection_is_stale():
    refs = build_refs(Config())
    result = fs.on_button(_pure_draft("target_roles"), f"oform:x:{INDEX['target_roles']}:a", refs, NoAssist())
    assert result.stale


# (5) every translation already present is not a failure
def test_existing_translations_skip_the_step_silently(tmp_path):
    env = Env(tmp_path, textgen=FakeTextgen(translate='["Analyst", "Specialist"]'))

    async def scenario():
        await begin(env)
        await answer_current(env)
        assert await env.text("Specialist, Analyst")

    asyncio.run(scenario())
    assert fs.TEXT_NO_TRANSLATION not in env.chat.all_text()
    assert env.draft()["answers"]["target_roles"] == ["Specialist", "Analyst"]
    assert env.draft()["field"] == "grade"


def test_empty_translation_list_is_not_none():
    refs = build_refs(Config())
    result = fs.on_text(_pure_draft("target_roles"), "Рекрутер, Recruiter", refs, CountingAssist(translations=[]))
    assert result.draft["answers"]["target_roles"] == ["Рекрутер", "Recruiter"]
    assert all(fs.TEXT_NO_TRANSLATION not in message.text for message in result.messages)
    result = fs.on_text(_pure_draft("target_roles"), "Рекрутер", refs, CountingAssist(translations=None))
    assert fs.TEXT_NO_TRANSLATION in result.messages[0].text


# (6) list_limit bounds the roles the user enters; the translation is added on top
ROLES_FI = INDEX["target_roles"]


def _roles(count, word="Role"):
    return [f"{word} {n}" for n in range(1, count + 1)]


def _roles_draft(**extra):
    """target_roles asked, direction and grade answered: the next question is adjacent roles."""
    answers = {"direction": FIELDS[INDEX["direction"]].options()[0].value,
               "grade": FIELDS[INDEX["grade"]].options()[3].value}
    return _pure_draft("target_roles", answers=answers, **extra)


def test_six_roles_with_translation_confirmed_stores_twelve():
    refs = build_refs(Config())
    assist = CountingAssist(translations=_roles(6, "Роль"))
    result = fs.on_text(_roles_draft(), ", ".join(_roles(6)), refs, assist)
    assert result.draft["followup"]["step"] == "translation"
    result = fs.on_button(result.draft, f"oform:f:{ROLES_FI}:tr:0", refs, assist)
    assert result.draft["answers"]["target_roles"] == _roles(6) + _roles(6, "Роль")
    assert result.draft["field"] == "adjacent_roles" and result.draft["followup"] is None
    assert result.draft["attempts"] == {}


def test_eleven_typed_roles_rejected_at_input():
    refs = build_refs(Config())
    assist = CountingAssist(translations=_roles(11, "Роль"))
    result = fs.on_text(_roles_draft(), ", ".join(_roles(11)), refs, assist)
    assert result.messages[0].text.startswith(list_limit_reject(10).reason)
    assert result.draft["followup"] is None and "target_roles" not in result.draft["answers"]
    assert result.draft["attempts"] == {"target_roles": 1}


def test_ten_roles_and_ten_translations_accepted():
    refs = build_refs(Config())
    assist = CountingAssist(translations=_roles(10, "Роль"))
    result = fs.on_text(_roles_draft(), ", ".join(_roles(10)), refs, assist)
    result = fs.on_button(result.draft, f"oform:f:{ROLES_FI}:tr:0", refs, assist)
    assert len(result.draft["answers"]["target_roles"]) == 20
    assert result.draft["field"] == "adjacent_roles"
    profile = fs.final_profile(result.draft)
    assert len(profile["target_roles"]) == 20 and fs.key_base(profile) == "role_1"
    assert "Роль 10" in fs.summary_view(result.draft, refs).text


def test_typed_corrected_translation_is_limited_by_itself_and_merged():
    refs = build_refs(Config())
    assist = CountingAssist(translations=_roles(6, "Роль"))
    draft = fs.on_text(_roles_draft(), ", ".join(_roles(6)), refs, assist).draft
    too_long = fs.on_text(draft, ", ".join(_roles(11, "Перевод")), refs, assist)
    assert too_long.messages[0].text.startswith(list_limit_reject(10).reason)
    assert too_long.draft["followup"]["step"] == "translation"
    result = fs.on_text(too_long.draft, ", ".join(_roles(10, "Перевод")), refs, assist)
    assert result.draft["answers"]["target_roles"] == _roles(6) + _roles(10, "Перевод")
    assert result.draft["field"] == "adjacent_roles"


def test_confirmed_cv_list_over_limit_is_rejected_not_truncated():
    refs = build_refs(Config())
    assist = CountingAssist(translations=["Роль"])
    draft = _roles_draft(profile={"target_roles": _roles(12)})
    result = fs.on_button(draft, f"oform:x:{ROLES_FI}:c", refs, assist)
    assert result.messages[0].text.startswith(list_limit_reject(10).reason)
    assert "target_roles" not in result.draft["answers"] and result.draft["followup"] is None
    result = fs.on_text(result.draft, ", ".join(_roles(10)), refs, assist)
    assert result.draft["followup"]["roles"] == _roles(10)


def test_fix_mode_confirm_keeps_stored_answer_with_translation():
    refs = build_refs(Config())
    stored = _roles(6) + _roles(6, "Роль")
    assist = CountingAssist(translations=_roles(6, "Other"))
    draft = _roles_draft(return_to_summary=True)
    draft["answers"]["target_roles"] = list(stored)
    result = fs.on_button(draft, f"oform:x:{ROLES_FI}:c", refs, assist)
    assert result.draft["answers"]["target_roles"] == stored
    assert result.draft["step"] == fs.STEP_SUMMARY and result.draft["attempts"] == {}
    typed = fs.on_text(draft, ", ".join(_roles(11)), refs, assist)
    assert typed.messages[0].text.startswith(list_limit_reject(10).reason)
    assert typed.draft["answers"]["target_roles"] == stored


def test_old_translation_draft_from_kv_continues(tmp_path):
    """A draft saved before the fix (6 roles + 6 translations at the translation step) loads and goes on."""
    env = Env(tmp_path)
    draft = fs.new_draft(dict(CV_DATA), ROLES["roles"], "llm", ["Specialist"], "cv.txt")
    draft.update(step="field", field="target_roles",
                 followup={"step": "translation", "roles": _roles(6), "translations": _roles(6, "Роль")},
                 answers={"direction": FIELDS[INDEX["direction"]].options()[0].value})
    env.db.kv[form_flow.DRAFT_KEY] = json.dumps(draft, ensure_ascii=False)
    assert fs.check_draft(json.loads(env.db.kv[form_flow.DRAFT_KEY])) is not None

    async def scenario():
        return await env.press(f"oform:f:{ROLES_FI}:tr:0")

    cb = asyncio.run(scenario())
    assert env.draft()["answers"]["target_roles"] == _roles(6) + _roles(6, "Роль")
    assert env.draft()["field"] == "grade" and env.draft()["followup"] is None
    assert env.chat.last_text() == "Твой уровень?"
    assert all(fs.TEXT_STALE not in str(call) for call in cb.answer.mock.call_args_list)


# No dead-end loops: every follow-up step leaves itself after repeated presses of any of its buttons.
def _followup_states():
    def at(field, followup):
        return _pure_draft(field, followup=followup)
    plank = {"amount": 10, "currency": "USD", "period": "month"}
    return {
        "translation": [
            at("target_roles", {"step": "translation", "roles": _roles(6), "translations": _roles(6, "Роль")}),
            at("target_roles", {"step": "translation", "roles": _roles(10), "translations": _roles(10, "Роль")})],
        "adjacent_pct": [
            at("adjacent_roles", {"step": "adjacent_pct", "roles": ["Consultant", "Advisor"], "pcts": []}),
            at("adjacent_roles", {"step": "adjacent_pct", "roles": ["  "], "pcts": []})],
        "relocation_countries": [at("relocation_ready", {"step": "relocation_countries"})],
        "currency": [at("salary_expectations", {"step": "currency", "amount": 2500})],
        "confirm_amount": [
            at("salary_expectations", {"step": "confirm_amount", "plank": plank}),
            at("salary_expectations", {"step": "confirm_amount", "plank": {"amount": -5, "currency": "USD"}})],
        "language_level": [
            at("languages", {"step": "language_level", "pairs": [["English", None], ["Serbian", None]]}),
            at("languages", {"step": "language_level", "pairs": [["", None]]})],
    }


def _progress_key(draft, refs):
    state = {key: draft[key] for key in ("step", "field", "followup", "answers", "skipped")}
    return json.dumps(state, sort_keys=True, ensure_ascii=False), fs.current_view(draft, refs)[-1].text


def _followup_buttons(draft):
    return [cb for cb in all_callbacks([fs.followup_view(draft)]) if cb.startswith("oform:f:")]


def test_followup_buttons_never_loop():
    refs = build_refs(Config())
    states = _followup_states()
    assert set(states) == {spec.step for item in FIELDS for spec in item.followups}
    for step, drafts in states.items():
        for start in drafts:
            assert fs.check_draft(start) is not None, (step, start["followup"])
            buttons = _followup_buttons(start)
            if not buttons:
                assert next(spec for item in FIELDS for spec in item.followups if spec.step == step).typed
                assert fs.on_text(start, "Германия", refs, NoAssist()).draft["followup"] is None
                continue
            for position in range(len(buttons)):
                draft = start
                for _ in range(12):
                    if not draft["followup"] or draft["followup"]["step"] != step:
                        break
                    before = _progress_key(draft, refs)
                    result = fs.on_button(draft, _followup_buttons(draft)[position], refs, NoAssist())
                    assert not result.stale, (step, position)
                    assert _progress_key(result.draft, refs) != before, (step, start["followup"], position)
                    draft = result.draft
                else:
                    pytest.fail(f"{step}: still at the step after 12 presses of button {position}")


def test_rejected_button_followup_returns_to_main_question():
    refs = build_refs(Config())
    fi = INDEX["salary_expectations"]
    draft = _pure_draft("salary_expectations",
                        followup={"step": "confirm_amount", "plank": {"amount": -5, "currency": "USD"}})
    result = fs.on_button(draft, f"oform:f:{fi}:ca:0", refs, NoAssist())
    assert result.draft["followup"] is None and result.draft["attempts"] == {"salary_expectations": 1}
    assert result.messages[-1].text.startswith("От какой суммы")
    result = fs.on_text(result.draft, "2500 USD", refs, NoAssist())
    assert result.draft["answers"]["salary_expectations"]["amount"] == 2500


# (7) finishing twice never creates a second profile
class FlakyDB(FakeDB):
    def __init__(self):
        super().__init__()
        self.fail_delete = 0

    def delete_meta(self, key):
        if self.fail_delete:
            self.fail_delete -= 1
            raise RuntimeError("db locked")
        super().delete_meta(key)


@pytest.mark.parametrize("entry", ["onboard", "continue", "finish", "text"])
def test_applied_draft_is_settled_on_next_entry(tmp_path, entry):
    env = Env(tmp_path, db=FlakyDB())

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        draft_id = env.draft()["id"]
        env.db.fail_delete = 1
        await env.press(f"oform:fin:{draft_id}")
        assert env.draft()["applied"] == "specialist"
        assert "Профиль „Specialist“ добавлен" in env.chat.all_text()
        if entry == "onboard":
            await env.onboard()
        elif entry == "continue":
            await env.press(fs.CB_CONTINUE)
        elif entry == "finish":
            await env.press(f"oform:fin:{draft_id}")
        else:
            form_flow._engaged.add(OWNER)
            await form_flow.on_text(env.ctx, env.chat.message("hello"))

    asyncio.run(scenario())
    assert [b.key for b in env.ctx.app.cfg.resumes] == ["specialist"]
    assert not (tmp_path / "config/profile.specialist_2.local.yaml").exists()
    assert "уже создан" in env.chat.last_text()
    assert form_flow.DRAFT_KEY not in env.db.kv
    assert not (tmp_path / "data/cv/_draft").exists()
    assert OWNER not in form_flow._waiting


def test_applied_marker_cleared_after_rollback(tmp_path, monkeypatch):
    env = Env(tmp_path)
    reload_ok = {"value": False}
    original = part_onboard._reload_profiles
    monkeypatch.setattr(part_onboard, "_reload_profiles",
                        lambda ctx: original(ctx) if reload_ok["value"] else False)

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        draft_id = env.draft()["id"]
        await env.press(f"oform:fin:{draft_id}")
        assert env.draft()["applied"] == "specialist" and env.ctx.app.cfg.resumes == []
        reload_ok["value"] = True
        await env.press(f"oform:fin:{draft_id}")

    asyncio.run(scenario())
    assert [b.key for b in env.ctx.app.cfg.resumes] == ["specialist"]
    assert form_flow.DRAFT_KEY not in env.db.kv
    assert "Профиль „Specialist“ добавлен" in env.chat.all_text()


def test_check_draft_accepts_optional_keys():
    draft = fs.new_draft({}, [], "llm", [], "cv.txt")
    draft.update(field="target_roles", applied="specialist", title_override=["A b"],
                 hint_base={"items": ["x", "y"], "index": 1},
                 suggested={"adjacent_roles": {"items": ["X"], "basis": ["Y"], "pending": False}})
    assert fs.check_draft(draft) is draft
    for bad in ({"applied": 5}, {"title_override": []}, {"suggested": {"adjacent_roles": ["X"]}}):
        assert fs.check_draft({**draft, **bad}) is None


# (9) one source for the question text
def test_field_view_uses_core_question_text():
    draft = _pure_draft("target_roles", profile={"target_roles": ["Analyst"]})
    item = FIELDS[INDEX["target_roles"]]
    assert fs.field_view(draft, build_refs(Config())).text == (fs.question_text(item, fs.effective_profile(draft))
                                         + f"\n{fs.TEXT_TYPE_HINT}.")
    assert not hasattr(fs, "NoAssist") and not hasattr(fs, "all_callbacks")
    assert all(len(data.encode()) <= 64 for data in all_callbacks([fs.field_view(draft, build_refs(Config()))]))


# (1) country translated for the HH area lookup
def test_finished_office_profile_location_matches_hh_areas(tmp_path, monkeypatch):
    from core import catalogs
    monkeypatch.setattr(catalogs, "all_hh_areas", lambda: {1: "Москва", 27: "Германия", 99: "Сербия"})
    env = Env(tmp_path)
    fi = INDEX["format_preference"]

    async def scenario():
        await begin(env)
        await run_to_summary(env, {"format_preference": ("press", f"oform:o:{fi}:2")})
        await env.press(f"oform:fin:{env.draft()['id']}")

    asyncio.run(scenario())
    saved = yaml.safe_load((tmp_path / "config/profile.specialist.local.yaml").read_text(encoding="utf-8"))
    assert saved["scoring"]["format_preference"] == ["office"]
    from part_hh.runner import resolve_hh_area
    assert saved["scoring"]["location_country"] == "Germany"
    assert resolve_hh_area("Germany", Config().onboard_form.country_names_ru) == [27]


def test_country_names_ru_cover_known_countries():
    names = Config().onboard_form.country_names_ru
    missing = [c for c in Config().scoring_v2.known_countries if not names.get(c)]
    assert missing == []


# («в») suggestions follow the roles they depend on
def test_suggestions_refresh_only_when_roles_change(tmp_path):
    textgen = FakeTextgen()
    env = Env(tmp_path, textgen=textgen)
    adjacent_fi = INDEX["adjacent_roles"]

    async def scenario():
        await begin(env)
        await run_to_summary(env)
        assert textgen.calls.count("adjacent") == 1 and textgen.calls.count("keywords") == 1
        # Roles unchanged: opening the field again does not ask the LLM.
        await env.press(fs.CB_FIX)
        await env.press(f"oform:fp:{adjacent_fi}")
        assert textgen.calls.count("adjacent") == 1
        await env.press(fs.CB_FIX_BACK)
        # Target roles changed: the next opening asks once and keeps the given answer.
        await env.press(fs.CB_FIX)
        await env.press(f"oform:fp:{INDEX['target_roles']}")
        assert await env.text("Recruiter")
        assert env.draft()["step"] == fs.STEP_SUMMARY
        textgen.routes["adjacent"] = '["Advisor"]'
        await env.press(fs.CB_FIX)
        await env.press(f"oform:fp:{adjacent_fi}")
        assert textgen.calls.count("adjacent") == 2
        text = env.chat.last_text()
        assert "Предлагаю: Advisor" in text and "Сейчас: Consultant (40 %)" in text
        assert {fs.LABEL_TAKE_SUGGESTION, fs.LABEL_KEEP_CURRENT} <= set(env.chat.labels())
        assert "Всё верно" not in env.chat.labels()
        assert env.draft()["answers"]["adjacent_roles"] == [{"name": "Consultant", "pct": 40}]
        await env.press(f"oform:x:{adjacent_fi}:k")
        assert env.draft()["answers"]["adjacent_roles"] == [{"name": "Consultant", "pct": 40}]
        assert env.draft()["step"] == fs.STEP_SUMMARY
        await env.press(fs.CB_FIX)
        await env.press(f"oform:fp:{adjacent_fi}")
        assert textgen.calls.count("adjacent") == 2
        assert fs.LABEL_TAKE_SUGGESTION not in env.chat.labels()
        await env.press(fs.CB_FIX_BACK)
        await env.press(fs.CB_FIX)
        await env.press(f"oform:fp:{INDEX['filter_keywords']}")
        assert textgen.calls.count("keywords") == 2

    asyncio.run(scenario())


def test_take_refreshed_adjacent_suggestion_asks_percentages():
    refs = build_refs(Config())
    draft = _pure_draft("adjacent_roles", answers={"adjacent_roles": [{"name": "Consultant", "pct": 40}]},
                        suggested={"adjacent_roles": {"items": ["Advisor"], "basis": ["X"], "pending": True}})
    result = fs.on_button(draft, f"oform:x:{INDEX['adjacent_roles']}:t", refs, NoAssist())
    assert result.draft["followup"] == {"step": "adjacent_pct", "roles": ["Advisor"], "pcts": []}
    kept = fs.on_button(draft, f"oform:x:{INDEX['adjacent_roles']}:k", refs, NoAssist())
    assert kept.draft["answers"]["adjacent_roles"] == [{"name": "Consultant", "pct": 40}]
    assert kept.draft["suggested"]["adjacent_roles"]["pending"] is False
