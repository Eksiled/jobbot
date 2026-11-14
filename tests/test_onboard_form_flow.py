"""Tests for the onboarding questionnaire flow (#150): handlers over a dict-backed kv."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from aiogram.dispatcher.event.bases import SkipHandler

import part_onboard
from core.config import Config, Profile
from core.cv_store import read_draft_cv
from core.onboard_form import FIELDS, missing_fields
from core.scoring_v2 import missing_scoring_fields
from part_onboard import form_flow
from part_onboard import form_state as fs
from part_onboard.form_flow import build_refs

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


class Chat:
    def __init__(self):
        self.sent = []

    async def _answer(self, text, reply_markup=None, **kwargs):
        rows = ([[(b.text, b.callback_data) for b in row] for row in reply_markup.inline_keyboard]
                if reply_markup else [])
        self.sent.append((text, rows))
        return NS(message_id=len(self.sent))

    def message(self, text=None, document=None):
        return NS(text=text, document=document, answer=self._answer, edit_reply_markup=AsyncMock(), message_id=0)

    def callbacks(self):
        return [data for _, rows in self.sent for row in rows for _, data in row]

    def labels(self, index=-1):
        return [label for row in self.sent[index][1] for label, _ in row]

    def last_text(self):
        return self.sent[-1][0]

    def all_text(self):
        return "\n".join(text for text, _ in self.sent)


class Env:
    def __init__(self, root, db=None, textgen=None):
        self.chat = Chat()
        self.db = db or FakeDB()
        self.ctx = NS(app=NS(root=root, cfg=Config(), profile=Profile(), profiles={}),
                      notifier=NS(owner_id=OWNER, bot=NS(download=self._download)),
                      db=self.db, textgen=textgen or FakeTextgen())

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
        cb = NS(data=data, message=self.chat.message(), answer=AsyncMock())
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
    "target_domains": ("press", "oform:x:{fi}:s"), "contacts": ("press", "oform:x:{fi}:s"),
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


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    form_flow.reset_state()
    override = Mock()
    monkeypatch.setattr(part_onboard, "set_override", override)
    monkeypatch.setattr(form_flow, "select_hh_roles", Mock(return_value=ROLES))
    yield override
    form_flow.reset_state()


def assert_callbacks(env):
    for data in env.chat.callbacks():
        assert len(data.encode("utf-8")) <= 64, data
        assert data.startswith("oform:") or data.startswith("set:profedit_hh:"), data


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
    assert saved["seniority"] == "Senior"
    assert saved["salary_expectation"] == "от 2500 USD/мес"
    assert saved["location"] == "Germany"
    assert "work_format" not in saved
    assert saved["contacts"] == {"telegram": "@tester_one"}
    binding = env.ctx.app.cfg.resumes[0]
    assert binding.key == "specialist" and binding.professional_role == [11]
    assert binding.cv_path == "data/cv/specialist/cv.txt" and binding.hh_title == ""
    isolated.assert_called_once_with(["resumes"], [b.model_dump() for b in env.ctx.app.cfg.resumes])
    assert (tmp_path / "data/cv/specialist/cv.txt").read_bytes() == CV_TEXT
    assert form_flow.DRAFT_KEY not in env.db.kv
    assert not (tmp_path / "data/cv/_draft").exists()
    assert env.ctx.app.profiles["specialist"].headline == "Specialist"
    assert "Профиль „Specialist“ добавлен" in env.chat.last_text()
    assert ("🔗 Привязать HH-резюме", "set:profedit_hh:specialist") in env.chat.sent[-1][1][0]
    assert_callbacks(env)


def test_single_mode_refuses_to_start(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/profile.local.yaml").write_text("headline: x\n", encoding="utf-8")
    env = Env(tmp_path)
    asyncio.run(env.onboard())
    assert "config/profile.local.yaml" in env.chat.last_text()
    assert OWNER not in form_flow._waiting


def test_add_from_settings_uses_same_flow_with_empty_resumes(tmp_path):
    env = Env(tmp_path)
    cb = NS(message=env.chat.message(), answer=AsyncMock())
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
        await env.press(f"oform:o:{fi}:4")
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
        assert draft["field"] == "adjacent_roles" and draft["suggested"]["adjacent_roles"] == []
        assert env.chat.last_text() == FIELDS[INDEX["adjacent_roles"]].question_no_prefill
        assert await env.text("Consultant")
        await answer_current(env)
        draft = env.draft()
        assert draft["answers"]["adjacent_roles"] == [{"name": "Consultant", "pct": 40}]
        assert draft["suggested"]["filter_keywords"] == ["specialist"]
        await env.press(f"oform:x:{INDEX['filter_keywords']}:c")
        assert env.draft()["answers"]["filter_keywords"] == ["specialist"]
        assert "attempts" not in env.draft() or env.draft()["attempts"] == {}

    asyncio.run(scenario())
    assert "⏳ Секунду, думаю…" in env.chat.all_text()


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
    assert isolated.call_count == 2 and isolated.call_args.args[1] == []
    assert env.draft()["step"] == fs.STEP_SUMMARY
    assert read_draft_cv(tmp_path, "cv.txt") == CV_TEXT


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
        assert fs.CB_REROLES in summary_buttons(env)
        form_flow.select_hh_roles.return_value = ROLES
        await env.press(fs.CB_REROLES)
        assert "Роли HH: Specialist" in env.chat.last_text()
        assert env.draft()["hh_roles_source"] == "llm"
        assert fs.CB_REROLES not in [data for row in env.chat.sent[-1][1] for _, data in row]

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
    result = fs.on_text(draft, "10 USD", refs, fs.NoAssist())
    assert result.draft["followup"]["step"] == "confirm_amount"
    assert result.messages[0].text == "10 USD в месяц — точно?"
    result = fs.on_button(result.draft, f"oform:f:{fi}:ca:1", refs, fs.NoAssist())
    assert result.draft["followup"] is None and result.draft["attempts"] == {}
    assert result.messages[0].text.startswith("От какой суммы")
    result = fs.on_text(result.draft, "10", refs, fs.NoAssist())
    result = fs.on_text(result.draft, "usd", refs, fs.NoAssist())
    assert result.draft["followup"]["step"] == "confirm_amount"
    result = fs.on_button(result.draft, f"oform:f:{fi}:ca:0", refs, fs.NoAssist())
    assert result.draft["answers"]["salary_expectations"] == {"amount": 10, "currency": "USD", "period": "month"}
