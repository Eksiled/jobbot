"""Скоринг v2 в тени (кусок В): расчёт рядом с v1, строка и кнопка на карточке, разбивка, старт."""
import asyncio
import copy
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import core.scoring_v2_shadow_io as shadow_io
import part_onboard
import part_tg_monitor as monitor
from core.config import Config, Profile, ResumeBinding, TgMonitorCfg
from core.context import AppContext
from core.db import DB
from core.scoring import best_key_from_scores, match_lines, profile_for_vacancy
from core.scoring_v2 import CRITERIA, effective_scoring, resolve_preset, score_v2
from core.scoring_v2_shadow import (
    CRITERION_LABELS,
    NO_V2_TEXT,
    SEND_FAILED_TEXT,
    attach_v2,
    check_scoring_v2,
    format_breakdown,
    parse_v2_callback,
    v2_callback_data,
    v2_entry,
    v2_of,
    v2_warnings,
)
from core.scoring_v2_shadow_io import (
    compute_v2,
    init_scoring_v2,
    revalidate_scoring_v2,
    scores_from_json,
    scoring_v2_enabled,
    v2_button_row,
    with_v2,
)
from core.scoring_v2_shadow_io import setup as shadow_setup
from part_habr import runner as habr_runner
from part_habr.logic import HabrVacancy, format_card
from part_hh import runner as hh_runner
from part_tg_outreach import tg_deferred_card

SCORING = {
    "preset": "hr",
    "grade": "lead",
    "location_region": "abroad",
    "location_country": "Serbia",
    "format_preference": "remote_only",
    "employment_preference": "full_time",
    "relocation_ready": ["Georgia"],
    "salary_expectations": [{"amount": 1500, "currency": "USD", "period": "month"}],
    "adjacent_roles": [{"name": "Talent Sourcer", "pct": 40}],
    "weight_overrides": {},
}
FACTS = {
    "role_kind": "target", "vacancy_grade": "lead", "tasks_fit": 0.8, "company_tier": "startup",
    "company_model": "product", "domain": "crypto", "work_format": "remote", "office_country": None,
    "relocation_offered": True, "benefits": False, "salary_min": 3000, "salary_max": 4500,
    "salary_currency": "USD", "salary_period": "month", "pay_currency_kind": "crypto",
    "employment": "full_time", "contract_months": None, "stack_vacancy": [], "detail_level": "medium",
}
POST = "Senior Recruiter\nОбязанности: подбор\nТребования: опыт\nУсловия: удалённо\nЗарплата: 4500 USD"


@pytest.fixture(autouse=True)
def _fresh_v2_runtime(monkeypatch):
    """Свой пул v2 и свой лок доставки на каждый тест: зависшие потоки и чужие event loop не мешают."""
    executor = ThreadPoolExecutor(max_workers=shadow_io.V2_MAX_WORKERS)
    monkeypatch.setattr(shadow_io, "_V2_EXECUTOR", executor)
    monkeypatch.setattr(shadow_io, "_V2_SLOTS", threading.BoundedSemaphore(shadow_io.V2_MAX_WORKERS))
    lock = asyncio.Lock()
    monkeypatch.setattr(monitor, "_delivery_lock", lock)
    monkeypatch.setattr(hh_runner, "_HH_CARD_LOCK", lock)
    yield
    executor.shutdown(wait=False)


_REAL_SLEEP = asyncio.sleep   # часть тестов HH подменяет asyncio.sleep заглушкой


class _Gate:
    """Фейковый extract: первые `block_first` вызовов висят до `release`, остальные отвечают сразу."""

    def __init__(self, block_first=1):
        self.started, self.release, self.calls, self.block_first = threading.Event(), threading.Event(), 0, block_first

    def __call__(self, _text, _profile):
        self.calls += 1
        if self.calls <= self.block_first:
            self.started.set()
            self.release.wait(5)
        return FACTS

    async def wait_started(self):
        while not self.started.is_set():
            await _REAL_SLEEP(0.005)


def _profile(**over) -> Profile:
    return Profile(scoring={**copy.deepcopy(SCORING), **over}, languages=["English"], citizenship=["Russia"],
                   filter_keywords=["recruit"])


def _entry(facts=None) -> dict:
    scoring = effective_scoring(_profile())
    preset = resolve_preset(Config(), scoring)
    return v2_entry(score_v2(facts or FACTS, scoring, preset), preset.name,
                    facts or FACTS)


def test_v2_language_cap_and_format():
    profile = _profile()
    profile.languages = ['English C1', 'Russian native']
    ctx = _ctx(_textgen({**FACTS, 'work_format': 'office'}), profiles={'one': profile})
    entry = asyncio.run(compute_v2(ctx, 'German is required', profile))
    assert entry['score'] == 30
    assert entry['raw_language'] > 30
    assert entry['work_format'] == 'office'
    assert '⚠️ нужен немецкий' in format_breakdown(entry)


def test_old_v2_entry_without_work_format():
    entry = _entry()
    entry.pop('work_format')
    assert v2_of({'one': {'score': 80, 'v2': entry}}).get('work_format') is None


def _ctx(textgen=None, enabled=True, profiles=None, **extra):
    profile = _profile()
    app = NS(cfg=Config(), profile=profile, profiles={"one": profile} if profiles is None else profiles)
    ctx = NS(app=app, textgen=textgen, log=logging.getLogger("test.v2"), **extra)
    if enabled is not None:
        ctx.scoring_v2_enabled = enabled
    return ctx


def _textgen(facts=FACTS, **extra):
    return NS(extract_match_facts=Mock(return_value=facts), **extra)


# --------------------------- Чистое: запись, выбор, разбивка ---------------------------
def test_v2_entry_shape_is_serializable():
    entry = _entry()
    assert type(entry["score"]) is int and entry["preset"] == "hr"
    assert entry["cap"] == 70 and entry["bonuses"] == {"relocation": 7.0}
    assert [item["name"] for item in entry["breakdown"]] == list(CRITERIA)
    assert all(set(item) == {"name", "weight", "value", "contribution"} for item in entry["breakdown"])
    assert entry["salary_bonus"] == {"points": 10.0, "note": "зарплата соответствует ожиданиям или выше"}
    assert json.loads(json.dumps(entry, ensure_ascii=False)) == entry


def test_v2_entry_none_score_is_none_not_zero():
    scoring = effective_scoring(_profile(format_preference="any"))
    preset = resolve_preset(Config(), scoring)
    result = score_v2({}, scoring, preset)
    assert result.score is None and v2_entry(result, "hr") is None
    assert v2_entry(None, "hr") is None


def test_attach_v2_copies_and_touches_only_winner():
    scores = {"a": {"score": 80, "reason": "x"}, "b": {"score": 60, "reason": "y"}}
    result = attach_v2(scores, "a", {"score": 55})
    assert result["a"] == {"score": 80, "reason": "x", "v2": {"score": 55}} and result["b"] == scores["b"]
    assert "v2" not in scores["a"] and result is not scores
    assert attach_v2(scores, "missing", {"score": 55}) is scores
    assert attach_v2({"a": "broken"}, "a", {"score": 55}) == {"a": "broken"}


@pytest.mark.parametrize(("scores", "expected"), [
    ({"a": {"score": 80, "v2": {"score": 55}}}, {"score": 55}),
    ({"a": {"score": 80, "v2": {"score": 55}}, "b": {"score": 90}}, None),   # v2 не у победителя
    ({"a": {"score": 80}}, None),
    ({"a": {"score": 80, "v2": {"score": None}}}, None),
    ({"a": {"score": 80, "v2": {"score": True}}}, None),
    ({"a": {"score": 80, "v2": "55"}}, None),
    ({}, None), (None, None), ("{}", None),
])
def test_v2_of(scores, expected):
    assert v2_of(scores) == expected


def test_v2_key_does_not_change_v1_parsers():
    plain = {"low": {"score": 75, "raw_score": 80, "reason": "a"}, "high": {"score": 75, "raw_score": 95, "reason": "b"}}
    with_key = attach_v2(plain, "high", _entry())
    assert best_key_from_scores(with_key) == best_key_from_scores(plain) == "high"
    # Балл v2 выше v1 у проигравшего не перетягивает выбор (v2 в выборе не участвует).
    assert best_key_from_scores(attach_v2(plain, "low", {"score": 100})) == "high"
    assert match_lines(with_key) == match_lines(plain)   # по умолчанию строки v2 нет
    assert [line for line in match_lines(with_key, show_v2=True) if not line.startswith("🧪")] == match_lines(plain)
    picked = []
    ctx = NS(app=NS(profile_for=lambda key: picked.append(key) or key), log=Mock())
    assert profile_for_vacancy(ctx, {"id": 1, "match_scores": json.dumps(with_key)}) == "high"
    ctx.log.warning.assert_not_called()


@pytest.mark.parametrize(("v2", "shown"), [
    ({"score": 55}, True), ({"score": 0}, True), ({"score": None}, False), ({"score": True}, False),
    ({"score": 55.0}, False), ({"score": "55"}, False), ({}, False), (None, False), ("55", False),
])
def test_match_lines_v2_line(v2, shown):
    scores = {"a": {"score": 80, "reason": "хорошо", "v2": v2}}
    lines = match_lines(scores, show_v2=True)
    assert lines[0].startswith("🎯 Мэтч: 80%")
    # Без show_v2 (например, в черновиках аутрича) строки нет.
    assert match_lines(scores) == match_lines(scores, None, None, False) == ["🎯 Мэтч: 80% · a", "💬 хорошо"]
    if shown:
        assert lines[1] == f"🧪 v2: {v2['score']}%" and lines[2] == "💬 хорошо"
    else:
        assert lines == ["🎯 Мэтч: 80% · a", "💬 хорошо"]


def test_match_lines_without_v2_key_unchanged():
    assert match_lines({"a": {"score": 80, "reason": "ok"}}) == ["🎯 Мэтч: 80% · a", "💬 ok"]
    assert match_lines(None, None, 70) == ["🎯 Мэтч: 70%"]


@pytest.mark.parametrize(("entry", "expected"), [
    (None, []), ({}, []), ({"warnings": "bad"}, []),
    ({"warnings": ("bad",)}, []), ({"warnings": ["first", 42, None, "second"]}, ["first", "second"]),
])
def test_v2_warnings(entry, expected):
    assert v2_warnings(entry) == expected


def test_format_breakdown_text():
    entry = _entry()
    text = format_breakdown(entry)
    lines = text.splitlines()
    assert lines[0] == f"🧪 Разбивка v2: {entry['score']}% (пресет hr)"
    assert "• Задачи — 16% × 80%" in lines
    assert "• Стек — 2% (нет данных)" in lines
    assert all(any(line.startswith(f"• {label} — ") for line in lines) for name, label in CRITERION_LABELS.items() if name in CRITERIA)
    assert "Бонусы: релокация +7" in lines
    assert "Потолок детальности: 70" in lines
    assert any(line.startswith("Пометки: ") and "потолок 70" in line for line in lines)
    assert set(CRITERION_LABELS) == set(CRITERIA) | {"salary"}


def test_format_breakdown_without_bonuses_and_cap():
    text = format_breakdown(_entry({**FACTS, "relocation_offered": False, "detail_level": "full"}))
    assert "Бонусы: нет" in text and "Потолок" not in text


@pytest.mark.parametrize("entry", [None, {}, {"score": None}, {"score": True}, "x", {"score": "70"}])
def test_format_breakdown_broken_entry_is_none(entry):
    assert format_breakdown(entry) is None


def test_format_breakdown_tolerates_garbage_fields():
    text = format_breakdown({"score": 50, "breakdown": [None, {"name": 1}, {"name": "tasks", "weight": "x", "value": True}],
                             "bonuses": ["x"], "cap": "70", "raw": None, "reason": 5})
    assert text.splitlines() == ["🧪 Разбивка v2: 50%", "Пункт — вес × оценка:", "• Задачи — ? (нет данных)", "Бонусы: нет"]


@pytest.mark.parametrize(("data", "expected"), [
    ("v2b:tg:12", ("tg", "12")), ("v2b:hh:130548712", ("hh", "130548712")), ("v2b:habr:1000123", ("habr", "1000123")),
    ("v2b:ats:42", ("ats", "42")),
    ("v2b:li:1", None), ("v2b:tg:", None), ("v2b:tg:1x", None), ("v2b:tg:1:2", None), ("xv2b:tg:1", None),
    ("v2b:tg:" + "1" * 21, None), (None, None), ("", None),
])
def test_callback_roundtrip(data, expected):
    assert parse_v2_callback(data) == expected
    if expected:
        assert v2_callback_data(*expected) == data and len(data.encode()) <= 64


def test_callback_data_rejects_bad_ids():
    assert v2_callback_data("tg", "abc") is None and v2_callback_data("web", 1) is None
    assert v2_callback_data("habr", 5) == "v2b:habr:5"


def test_button_row_only_with_v2():
    with_key = {"a": {"score": 80, "v2": {"score": 55}}}
    row = v2_button_row("tg", 7, with_key)
    assert [(b.text, b.callback_data) for b in row] == [("🧪 разбивка v2", "v2b:tg:7")]
    assert v2_button_row("hh", "42", json.dumps(with_key))[0].callback_data == "v2b:hh:42"
    for scores in ({"a": {"score": 80}}, {"a": {"score": 80, "v2": {"score": None}}}, None, "", "{broken", "[]"):
        assert v2_button_row("tg", 7, scores) == []
    assert v2_button_row("tg", "x", with_key) == []


def test_scores_from_json():
    assert scores_from_json('{"a": 1}') == {"a": 1} and scores_from_json(None) == {}
    assert scores_from_json("{broken") is None and scores_from_json("[1]") is None and scores_from_json(5) is None


# --------------------------- compute_v2 / with_v2 ---------------------------
def test_compute_v2_success():
    textgen = _textgen()
    ctx = _ctx(textgen)
    profile = ctx.app.profiles["one"]
    entry = asyncio.run(compute_v2(ctx, "вакансия", profile))
    assert entry == _entry()
    assert entry["facts"]["salary_min"] == FACTS["salary_min"]
    textgen.extract_match_facts.assert_called_once_with("вакансия", profile)


def test_entry_sanitizes_facts_and_old_entries_render():
    scoring = effective_scoring(_profile())
    preset = resolve_preset(Config(), scoring)
    result = score_v2(FACTS, scoring, preset)
    facts = {"role_title": "  " + "x" * 250 + "  ", "company_tier": "bad", "company_model": "product",
             "detail_level": "empty", "work_format": "remote", "salary_min": True,
             "salary_max": float("inf"), "salary_currency": " USD ", "extra": 1}
    entry = v2_entry(result, preset.name, facts)
    assert entry["facts"] == {"role_title": "x" * 200, "company_tier": None, "company_model": "product",
                              "detail_level": "empty", "work_format": "remote", "salary_min": None,
                              "salary_max": None, "salary_currency": "USD"}
    assert entry["work_format"] == "remote"
    json.dumps(entry, allow_nan=False)
    assert v2_entry(result, preset.name, [])["facts"] == {}
    old = {key: value for key, value in entry.items() if key != "facts"}
    assert v2_of({"a": {"score": 80, "v2": old}}) == old
    assert format_breakdown(old)


def test_compute_v2_uses_own_scoring():
    base, child = _profile(), _profile(grade="senior")
    child.direction = "engineering"
    del child.scoring["preset"]
    ctx = _ctx(_textgen(), profiles={"base": base, "child": child})
    entry = asyncio.run(compute_v2(ctx, "вакансия", child))
    assert entry is not None and entry["preset"] == "neutral"


def test_compute_v2_llm_raises_is_none(caplog):
    textgen = NS(extract_match_facts=Mock(side_effect=RuntimeError("provider down")))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(compute_v2(_ctx(textgen), "вакансия", _profile())) is None
    assert "расчёт v2 не удался: RuntimeError" in caplog.text


@pytest.mark.parametrize("facts", [None, "{}", []])
def test_compute_v2_unparsed_facts_is_none(facts, caplog):
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(compute_v2(_ctx(_textgen(facts)), "вакансия", _profile())) is None
    assert "факты вакансии не извлечены" in caplog.text


def test_compute_v2_no_data_is_none_not_zero(caplog):
    profile = _profile(format_preference="any")
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(compute_v2(_ctx(_textgen({})), "вакансия", profile)) is None
    assert "нет данных для оценки" in caplog.text


def test_compute_v2_unknown_preset_is_none(caplog):
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(compute_v2(_ctx(_textgen()), "вакансия", _profile(preset="nope"))) is None
    assert "неизвестный preset" in caplog.text


@pytest.mark.parametrize("enabled", [False, None, 1, "yes"])
def test_compute_v2_disabled_does_not_call_llm(enabled):
    textgen = _textgen()
    ctx = _ctx(textgen, enabled=enabled)
    assert scoring_v2_enabled(ctx) is False
    assert asyncio.run(compute_v2(ctx, "вакансия", _profile())) is None
    scores = {"one": {"score": 80, "reason": "ok"}}
    assert asyncio.run(with_v2(ctx, "вакансия", scores, "one")) is scores
    textgen.extract_match_facts.assert_not_called()


def _slow_textgen(seconds=0.3, **extra):
    def extract(_text, _profile):
        time.sleep(seconds)
        return FACTS
    return NS(extract_match_facts=Mock(side_effect=extract), **extra)


def test_compute_v2_timeout_is_none_not_verdict(monkeypatch, caplog):
    monkeypatch.setattr(shadow_io, "V2_LLM_TIMEOUT", 0.02)
    textgen = _slow_textgen()
    started = time.monotonic()

    async def run():
        result = await compute_v2(_ctx(textgen), "вакансия", _profile())
        return result, time.monotonic() - started

    with caplog.at_level(logging.WARNING):
        result, waited = asyncio.run(run())
    assert result is None and waited < 0.25   # не ждали зависший вызов
    assert "LLM не ответила" in caplog.text and textgen.extract_match_facts.call_count == 1


def test_default_llm_timeout_is_20_seconds():
    assert shadow_io.V2_LLM_TIMEOUT == 20.0


def test_busy_v2_pool_returns_none_at_once_and_default_pool_still_works(monkeypatch, caplog):
    monkeypatch.setattr(shadow_io, "V2_LLM_TIMEOUT", 0.02)
    gate = _Gate(block_first=shadow_io.V2_MAX_WORKERS)
    ctx = _ctx(NS(extract_match_facts=gate))

    async def run():
        stuck = await asyncio.gather(*(compute_v2(ctx, "вакансия", _profile())
                                       for _ in range(shadow_io.V2_MAX_WORKERS)))
        assert stuck == [None] * shadow_io.V2_MAX_WORKERS   # таймаут; потоки пула всё ещё висят
        monkeypatch.setattr(shadow_io, "V2_LLM_TIMEOUT", 30)   # занятый пул не должен ждать таймаут
        started = time.monotonic()
        with caplog.at_level(logging.WARNING):
            busy = await compute_v2(ctx, "вакансия", _profile())
        waited = time.monotonic() - started
        other = await asyncio.to_thread(lambda: 42)   # общий пул (v1) не занят вызовами v2
        calls_while_busy = gate.calls
        gate.release.set()
        for _ in range(200):   # слот освобождается, когда поток реально закончил
            if shadow_io._V2_SLOTS._value == shadow_io.V2_MAX_WORKERS:
                break
            await asyncio.sleep(0.01)
        monkeypatch.setattr(shadow_io, "V2_LLM_TIMEOUT", 5)
        return busy, waited, other, calls_while_busy, await compute_v2(ctx, "вакансия", _profile())

    busy, waited, other, calls_while_busy, after = asyncio.run(run())
    assert busy is None and waited < 5 and "пул v2 занят" in caplog.text
    assert calls_while_busy == shadow_io.V2_MAX_WORKERS   # занятый пул: вызов не ставится в очередь
    assert other == 42 and after == _entry()


def test_v2_uses_dedicated_executor_not_default_pool(monkeypatch):
    monkeypatch.setattr(shadow_io.asyncio, "to_thread", Mock(side_effect=AssertionError("default pool used")))
    names = []
    textgen = NS(extract_match_facts=lambda _t, _p: names.append(threading.current_thread()) or FACTS)
    assert asyncio.run(compute_v2(_ctx(textgen), "вакансия", _profile())) == _entry()
    assert names[0] in shadow_io._V2_EXECUTOR._threads


def test_compute_v2_rechecks_config_after_hot_reload(caplog):
    textgen = _textgen()
    ctx = _ctx(textgen)
    good = ctx.app.profiles["one"]
    assert asyncio.run(compute_v2(ctx, "вакансия", good)) is not None
    # Профили заменили на лету (/onboard): флаг со старта остался True, конфигурация сломана.
    broken = _profile(preset="nope")
    ctx.app.profiles = {"one": broken}
    textgen.extract_match_facts.reset_mock()
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(compute_v2(ctx, "вакансия", broken)) is None
        scores = {"one": {"score": 80}}
        assert asyncio.run(with_v2(ctx, "вакансия", scores, "one")) is scores
    textgen.extract_match_facts.assert_not_called()
    assert ctx.scoring_v2_enabled is True and "неизвестный preset" in caplog.text
    ctx.app.profiles = {"one": good}   # починили — v2 снова считается без рестарта
    assert asyncio.run(compute_v2(ctx, "вакансия", good)) is not None


def test_compute_v2_rechecks_single_mode_profile():
    textgen = _textgen()
    ctx = _ctx(textgen, profiles={})
    assert asyncio.run(compute_v2(ctx, "вакансия", ctx.app.profile)) is not None
    ctx.app.profile = Profile(scoring={"preset": "hr", "grade": "boss"})
    textgen.extract_match_facts.reset_mock()
    assert asyncio.run(compute_v2(ctx, "вакансия", ctx.app.profile)) is None
    textgen.extract_match_facts.assert_not_called()


def test_compute_v2_without_textgen_is_none():
    assert asyncio.run(compute_v2(_ctx(None), "вакансия", _profile())) is None


def test_with_v2_scores_only_winner():
    profile = _profile()
    textgen = _textgen()
    ctx = _ctx(textgen, profiles={"one": profile, "two": profile})
    scores = {"one": {"score": 60, "reason": "a"}, "two": {"score": 80, "reason": "b"}}
    result = asyncio.run(with_v2(ctx, "вакансия", scores, "two"))
    assert result["two"]["v2"] == _entry() and "v2" not in result["one"] and "v2" not in scores["two"]
    assert textgen.extract_match_facts.call_count == 1


def test_with_v2_uses_precomputed_language_requirements(monkeypatch):
    profile = _profile()
    profile.languages = ['English C1']
    ctx = _ctx(_textgen(), profiles={'one': profile})
    scores = {'one': {'score': 80, 'reason': 'match'}}

    def unexpected_scan(_text):
        raise AssertionError('language requirements were scanned twice')

    monkeypatch.setattr('core.language_req.required_languages', unexpected_scan)
    result = asyncio.run(with_v2(ctx, 'German required', scores, 'one', required={'de'}))
    assert result['one']['v2']['score'] == 30


def test_with_v2_failure_returns_same_scores():
    ctx = _ctx(NS(extract_match_facts=Mock(side_effect=RuntimeError("down"))))
    scores = {"one": {"score": 60}}
    assert asyncio.run(with_v2(ctx, "вакансия", scores, "one")) is scores
    assert asyncio.run(with_v2(ctx, "вакансия", scores, "unknown")) is scores
    assert asyncio.run(with_v2(ctx, "вакансия", None, "one")) is None


# --------------------------- Старт ---------------------------
def test_check_scoring_v2_ok_and_single_mode():
    assert check_scoring_v2(Config(), {"one": _profile()}, None) == []
    assert check_scoring_v2(Config(), {}, _profile()) == []
    assert check_scoring_v2(Config(), None, _profile()) == []


def test_check_scoring_v2_reports_errors_without_raising():
    errors = check_scoring_v2(Config(), {"one": _profile(preset="nope")}, None)
    assert errors and "неизвестный preset" in errors[0]
    assert any("неполный профиль" in e for e in check_scoring_v2(Config(), {}, Profile()))
    crashed = check_scoring_v2(None, {"one": _profile()}, None)
    assert len(crashed) == 1 and "проверка конфигурации упала" in crashed[0]


def test_app_context_flag_defaults_to_disabled():
    assert AppContext.__dataclass_fields__["scoring_v2_enabled"].default is False


def test_init_enables_on_valid_config():
    ctx = _ctx(enabled=None, notifier=NS(send=AsyncMock()))
    assert asyncio.run(init_scoring_v2(ctx)) is True and ctx.scoring_v2_enabled is True
    ctx.notifier.send.assert_not_awaited()


def test_init_broken_preset_disables_with_one_alert(caplog):
    cfg = Config()
    cfg.scoring_v2.presets["hr"]["weights"]["salary"] = 5
    cfg.scoring_v2.presets["hr"]["weights"]["tasks"] = "x"
    ctx = _ctx(enabled=None, notifier=NS(send=AsyncMock()))
    ctx.app.cfg = cfg
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(init_scoring_v2(ctx)) is False
    assert ctx.scoring_v2_enabled is False
    ctx.notifier.send.assert_awaited_once()
    message = ctx.notifier.send.await_args.args[0]
    assert "v2 выключен" in message and "неизвестное имя 'salary'" in message
    assert caplog.text.count("ошибка конфигурации") == 2


def test_init_survives_failed_alert(caplog):
    ctx = _ctx(enabled=None, profiles={"one": _profile(preset="nope")},
               notifier=NS(send=AsyncMock(side_effect=RuntimeError("offline"))))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(init_scoring_v2(ctx)) is True
    assert ctx.scoring_v2_enabled is True and "уведомление об ошибках не отправлено" in caplog.text


def test_revalidate_after_profile_reload_switches_flag_both_ways(caplog):
    ctx = _ctx(_textgen(), notifier=NS(send=AsyncMock()))
    good = ctx.app.profiles

    async def run():
        ctx.app.profiles = {"one": _profile(preset="nope")}
        assert revalidate_scoring_v2(ctx) is True and ctx.scoring_v2_enabled is True
        assert ctx.scoring_v2_disabled_profiles == frozenset({'one'})
        await asyncio.sleep(0)
        ctx.notifier.send.assert_awaited_once()
        assert "v2 выключен для профиля one" in ctx.notifier.send.await_args.args[0]
        assert revalidate_scoring_v2(ctx) is True   # всё ещё сломано — второго уведомления нет
        await asyncio.sleep(0)
        ctx.notifier.send.assert_awaited_once()
        assert await compute_v2(ctx, "вакансия", ctx.app.profiles['one']) is None
        ctx.app.profiles = good
        with caplog.at_level(logging.INFO):
            assert revalidate_scoring_v2(ctx) is True and ctx.scoring_v2_enabled is True
        assert await compute_v2(ctx, "вакансия", good["one"]) == _entry()

    asyncio.run(run())
    assert "профиль one исправлен" in caplog.text
    ctx.notifier.send.assert_awaited_once()


def test_revalidate_skips_uninitialised_context_and_never_raises():
    bare = NS(app=NS(cfg=Config(), profiles={"one": _profile()}, profile=None))
    assert revalidate_scoring_v2(bare) is False and not hasattr(bare, "scoring_v2_enabled")
    broken = NS(app=None, scoring_v2_enabled=True, log=logging.getLogger("test.v2"))
    assert revalidate_scoring_v2(broken) is True   # сбой перепроверки — флаг не трогаем


def test_onboard_profile_reload_revalidates_v2(monkeypatch):
    ctx = _ctx(_textgen(), notifier=NS(send=AsyncMock()))

    def reload(app, textgen=None):
        assert textgen is ctx.textgen
        app.profiles = {"one": _profile(preset="nope")}
        return True

    monkeypatch.setattr(part_onboard, "reload_profiles", reload)

    async def run():
        assert part_onboard._reload_profiles(ctx) is True
        await asyncio.sleep(0)

    asyncio.run(run())
    assert ctx.scoring_v2_enabled is True
    assert ctx.scoring_v2_disabled_profiles == frozenset({'one'})
    ctx.notifier.send.assert_awaited_once()
    monkeypatch.setattr(part_onboard, "reload_profiles", lambda app, textgen=None: setattr(app, "profiles", {"one": _profile()}) or True)
    assert part_onboard._reload_note(ctx) == "" and ctx.scoring_v2_enabled is True


def test_mark_keeps_extra_rows_and_removes_choice_buttons():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from core.notify import _mark

    def button(data):
        return InlineKeyboardButton(text="x", callback_data=data)

    markup = InlineKeyboardMarkup(inline_keyboard=[[button("jbc:tok:0")], [button("jbc:tok:1")], [button("v2b:hh:42")]])
    cb = NS(message=NS(reply_markup=markup, edit_reply_markup=AsyncMock()))
    asyncio.run(_mark(cb))
    kept = cb.message.edit_reply_markup.await_args.kwargs["reply_markup"]
    assert [[b.callback_data for b in row] for row in kept.inline_keyboard] == [["v2b:hh:42"]]
    for rows in ([[button("jbc:tok:0")]], [[button("jb:send:tok"), button("jb:skip:tok")]]):
        cb = NS(message=NS(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), edit_reply_markup=AsyncMock()))
        asyncio.run(_mark(cb))
        cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb = NS(message=NS(edit_reply_markup=AsyncMock()))   # сообщение без клавиатуры — как раньше
    asyncio.run(_mark(cb))
    cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


# --------------------------- Кнопка разбивки ---------------------------
def test_breakdown_handler_send_failure_is_toast_and_warn(tmp_path, caplog):
    db = DB(tmp_path / "send_fail.sqlite")
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant")
        db.update_tg_vacancy(vac_id, match_scores=json.dumps(attach_v2({"one": {"score": 80}}, "one", _entry())))
        ctx, handler, _ = _setup_handler(db)
        ctx.notifier.send.side_effect = RuntimeError("telegram down")
        cb = NS(data=f"v2b:tg:{vac_id}", answer=AsyncMock())
        with caplog.at_level(logging.WARNING):
            asyncio.run(handler(cb))
        cb.answer.assert_awaited_once_with(SEND_FAILED_TEXT)
        assert "разбивка не отправлена: RuntimeError" in caplog.text
    finally:
        db.close()



def _setup_handler(db, owner=1, **ctx_extra):
    register = Mock()
    notifier = NS(send=AsyncMock(), owner_id=owner, dp=NS(callback_query=NS(register=register)))
    ctx = _ctx(enabled=None, notifier=notifier, db=db, **ctx_extra)
    asyncio.run(shadow_setup(ctx))
    register.assert_called_once()
    handler, *filters = register.call_args.args
    return ctx, handler, filters


def test_breakdown_handler_reads_stored_scores(tmp_path):
    db = DB(tmp_path / "v2.sqlite")
    try:
        scores = json.dumps(attach_v2({"one": {"score": 80, "reason": "ok"}}, "one", _entry()), ensure_ascii=False)
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant")
        db.update_tg_vacancy(vac_id, match_scores=scores)
        db.add_hh("42", "Title", "Company", "https://hh.ru/vacancy/42", status="matched")
        db.hh_update_pre_send("42", match_scores=scores)
        db.habr_insert({"habr_id": "9", "title": "T", "company": "C", "url": "u"}, "pending")
        db.habr_save_score("9", "matched", scores, "one", 80, "{}")
        textgen = _textgen()
        ctx, handler, _ = _setup_handler(db, textgen=textgen)
        assert ctx.scoring_v2_enabled is True
        for data in (f"v2b:tg:{vac_id}", "v2b:hh:42", "v2b:habr:9"):
            ctx.notifier.send.reset_mock()
            cb = NS(data=data, answer=AsyncMock())
            asyncio.run(handler(cb))
            ctx.notifier.send.assert_awaited_once_with(format_breakdown(_entry()))
            cb.answer.assert_awaited_once_with()
        textgen.extract_match_facts.assert_not_called()   # разбивка читается из БД, не пересчитывается
    finally:
        db.close()


def test_breakdown_handler_old_card_gets_toast(tmp_path):
    db = DB(tmp_path / "old.sqlite")
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant")
        db.update_tg_vacancy(vac_id, match_scores=json.dumps({"one": {"score": 80, "reason": "ok"}}))
        broken = db.add_tg_vacancy("@jobs", 2, POST + " 2", relevance="relevant")
        db.update_tg_vacancy(broken, match_scores="{broken")
        ctx, handler, _ = _setup_handler(db)
        for data in (f"v2b:tg:{vac_id}", f"v2b:tg:{broken}", "v2b:tg:999", "v2b:hh:999", "v2b:habr:999"):
            cb = NS(data=data, answer=AsyncMock())
            asyncio.run(handler(cb))
            cb.answer.assert_awaited_once_with(NO_V2_TEXT)
        cb = NS(data="v2b:tg:abc", answer=AsyncMock())
        asyncio.run(handler(cb))
        cb.answer.assert_awaited_once_with("Некорректный идентификатор")
        ctx.notifier.send.assert_not_awaited()
    finally:
        db.close()


def test_breakdown_handler_db_failure_is_toast_not_crash(caplog):
    db = NS(get_tg_vacancy=Mock(side_effect=RuntimeError("locked")))
    ctx, handler, _ = _setup_handler(db)
    cb = NS(data="v2b:tg:1", answer=AsyncMock())
    with caplog.at_level(logging.WARNING):
        asyncio.run(handler(cb))
    cb.answer.assert_awaited_once_with(NO_V2_TEXT)
    assert "разбивка не прочитана: RuntimeError" in caplog.text


def test_breakdown_handler_is_owner_only():
    _, _, filters = _setup_handler(NS(), owner=1)
    prefix, owner = filters
    assert prefix.resolve(NS(data="v2b:tg:1")) and not prefix.resolve(NS(data="tgskip:1"))
    assert owner.resolve(NS(from_user=NS(id=1)))
    assert not owner.resolve(NS(from_user=NS(id=2)))


def test_setup_registers_handler_even_if_validation_crashes(caplog):
    register = Mock()
    ctx = NS(app=None, log=logging.getLogger("test.v2"),
             notifier=NS(send=AsyncMock(), owner_id=1, dp=NS(callback_query=NS(register=register))))
    with caplog.at_level(logging.WARNING):
        asyncio.run(shadow_setup(ctx))
    assert ctx.scoring_v2_enabled is False and "проверка на старте упала" in caplog.text
    register.assert_called_once()


def test_triage_extra_rows_are_appended():
    from aiogram.types import InlineKeyboardButton

    from core.notify import Notifier

    async def run():
        nf = Notifier.__new__(Notifier)
        nf._choices, nf.owner_id, nf.bot = {}, 1, NS(send_message=AsyncMock())
        extra = [InlineKeyboardButton(text="🧪 разбивка v2", callback_data="v2b:hh:42")]
        task = asyncio.create_task(nf.triage("card", [("a", "A")], extra_rows=[extra]))
        await asyncio.sleep(0)
        markup = nf.bot.send_message.await_args.kwargs["reply_markup"]
        token = next(iter(nf._choices))
        nf._choices[token][0].set_result("a")
        assert await task == "a"
        return markup

    rows = asyncio.run(run()).inline_keyboard
    assert len(rows) == 2 and rows[0][0].callback_data.startswith("jbc:") and rows[1][0].callback_data == "v2b:hh:42"


# --------------------------- TG ---------------------------
def _tg_ctx(db, textgen, enabled=True, min_match=70):
    profile = _profile()
    ctx = NS(db=db, log=Mock(), notifier=NS(send=AsyncMock()), textgen=textgen,
             app=NS(profile=profile, profiles={"one": profile, "two": profile}, cfg=NS(
                 scoring_v2=Config().scoring_v2, general=NS(timezone="UTC", relocation_penalty=15),
                 tg_monitor=TgMonitorCfg(min_match_score=min_match))))
    if enabled is not None:
        ctx.scoring_v2_enabled = enabled
    return ctx


def _tg_deliver(ctx, vac_id, **extra):
    return asyncio.run(monitor._deliver_row(
        ctx, vac_id, text=POST, apply_text=POST, source="@jobs", mid=1, matched="", reason="", contact="",
        apply_method="none", apply_url=None, sender_id=None, sender_username=None, origin_kind="channel",
        origin_label="jobs", published_dt=None, **extra))


def _tg_buttons(send):
    return [b.callback_data for row in send.await_args.kwargs["reply_markup"].inline_keyboard for b in row]


def test_tg_winner_gets_v2_others_do_not(tmp_path, monkeypatch):
    db = DB(tmp_path / "tg.sqlite")
    textgen = _textgen(match_score=Mock(side_effect=[(72, "первый"), (90, "второй")]))
    ctx = _tg_ctx(db, textgen)
    monkeypatch.setattr(monitor, "_sent_ids", set())
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")
        assert _tg_deliver(ctx, vac_id) == "delivered"
        row = db.get_tg_vacancy(vac_id)
        scores = json.loads(row["match_scores"])
        assert scores["two"]["v2"] == _entry() and "v2" not in scores["one"]
        assert {k: (v["score"], v["reason"]) for k, v in scores.items()} == {"one": (72, "первый"), "two": (90, "второй")}
        assert row["status"] == "digested" and row["match_score"] == 90 and best_key_from_scores(scores) == "two"
        textgen.extract_match_facts.assert_called_once_with(POST, ctx.app.profiles["two"])
        card = ctx.notifier.send.await_args.args[0].splitlines()
        index = next(i for i, line in enumerate(card) if line.startswith("🎯 Мэтч: 90%"))
        assert card[index + 1] == f"🧪 v2: {_entry()['score']}%"
        assert _tg_buttons(ctx.notifier.send)[-1] == f"v2b:tg:{vac_id}"
        # Отложенная карточка показывает строку v2 без кнопки разбивки.
        assert f"🧪 v2: {_entry()['score']}%" in tg_deferred_card(row)
    finally:
        db.close()


def test_tg_v2_failure_keeps_card_without_v2(tmp_path, monkeypatch):
    db = DB(tmp_path / "tg_fail.sqlite")
    textgen = NS(match_score=Mock(return_value=(80, "ok")), extract_match_facts=Mock(side_effect=RuntimeError("down")))
    ctx = _tg_ctx(db, textgen)
    monkeypatch.setattr(monitor, "_sent_ids", set())
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")
        assert _tg_deliver(ctx, vac_id) == "delivered"
        row = db.get_tg_vacancy(vac_id)
        assert row["status"] == "digested" and row["match_score"] == 80
        assert all("v2" not in entry for entry in json.loads(row["match_scores"]).values())
        assert "🧪" not in ctx.notifier.send.await_args.args[0]
        assert _tg_buttons(ctx.notifier.send) == [f"tgdefer:{vac_id}", f"tgskip:{vac_id}"]
    finally:
        db.close()


def test_tg_v2_timeout_does_not_block_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "_V2_TIMEOUT", 0.02)
    db = DB(tmp_path / "tg_slow.sqlite")
    textgen = _slow_textgen(match_score=Mock(return_value=(80, "ok")))
    ctx = _tg_ctx(db, textgen)
    monkeypatch.setattr(monitor, "_sent_ids", set())
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")

        async def run():
            started = time.monotonic()
            result = await monitor._deliver_row(
                ctx, vac_id, text=POST, apply_text=POST, source="@jobs", mid=1, matched="", reason="", contact="",
                apply_method="none", apply_url=None, sender_id=None, sender_username=None, origin_kind="channel",
                origin_label="jobs", published_dt=None)
            return result, time.monotonic() - started

        result, waited = asyncio.run(run())
        row = db.get_tg_vacancy(vac_id)
        assert result == "delivered" and waited < 0.25 and row["status"] == "digested"
        assert all("v2" not in entry for entry in json.loads(row["match_scores"]).values())
        assert "🧪" not in ctx.notifier.send.await_args.args[0]
    finally:
        db.close()


def _tg_call(ctx, vac_id, text, source="@jobs", mid=1):
    return monitor._deliver_row(
        ctx, vac_id, text=text, apply_text=text, source=source, mid=mid, matched="", reason="", contact="",
        apply_method="none", apply_url=None, sender_id=None, sender_username=None, origin_kind="channel",
        origin_label="jobs", published_dt=None)


def test_tg_v2_timeout_sends_card_without_v2_and_releases_lock(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(monitor, "_V2_TIMEOUT", 0.02)
    db = DB(tmp_path / "tg_timeout.sqlite")
    gate = _Gate()
    ctx = _tg_ctx(db, NS(match_score=Mock(return_value=(80, "ok")), extract_match_facts=gate))
    ctx.log = logging.getLogger("test.v2.tg")
    monkeypatch.setattr(monitor, "_sent_ids", set())
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")

        async def run():
            held = []
            task = asyncio.create_task(_tg_call(ctx, vac_id, POST))
            await gate.wait_started()
            held.append(monitor._delivery_lock.locked())
            result = await task
            return result, held, monitor._delivery_lock.locked()

        with caplog.at_level(logging.WARNING):
            result, held, locked_after = asyncio.run(run())
        gate.release.set()
        row = db.get_tg_vacancy(vac_id)
        assert result == "delivered" and row["status"] == "digested" and row["match_score"] == 80
        assert held == [True] and locked_after is False   # лок освобождён обычным порядком
        assert all("v2" not in entry for entry in json.loads(row["match_scores"]).values())
        assert "🧪" not in ctx.notifier.send.await_args.args[0]
        assert _tg_buttons(ctx.notifier.send) == [f"tgdefer:{vac_id}", f"tgskip:{vac_id}"]
        assert "LLM не ответила за 0.02 с" in caplog.text
    finally:
        db.close()


def test_tg_passes_15s_timeout_under_delivery_lock(tmp_path, monkeypatch):
    assert monitor._V2_TIMEOUT == 15.0 and shadow_io.V2_LLM_TIMEOUT == 20.0
    db = DB(tmp_path / "tg_15.sqlite")
    ctx = _tg_ctx(db, _textgen(match_score=Mock(return_value=(80, "ok"))))
    monkeypatch.setattr(monitor, "_sent_ids", set())
    seen = {}

    async def fake_with_v2(_ctx, _text, scores, _best_key, timeout=None, *, required=None):
        seen.update(timeout=timeout, locked=monitor._delivery_lock.locked())
        return scores

    monkeypatch.setattr(monitor, "with_v2", fake_with_v2)
    dedup = Mock(wraps=db.tg_content_digested)
    monkeypatch.setattr(db, "tg_content_digested", dedup)
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")

        async def run():
            return await _tg_call(ctx, vac_id, POST)

        assert asyncio.run(run()) == "delivered"
        assert seen == {"timeout": 15.0, "locked": True}
        assert dedup.call_count == 2   # read-only precheck and authoritative check
    finally:
        db.close()


def test_compute_v2_timeout_parameter_overrides_default(monkeypatch, caplog):
    gate = _Gate()
    ctx = _ctx(NS(extract_match_facts=gate))

    async def run():
        started = time.monotonic()
        result = await compute_v2(ctx, "вакансия", _profile(), timeout=0.02)
        return result, time.monotonic() - started

    with caplog.at_level(logging.WARNING):
        result, waited = asyncio.run(run())
    gate.release.set()
    assert result is None and waited < 1 and "LLM не ответила за 0.02 с" in caplog.text


@pytest.mark.parametrize("case", ["low_match", "disabled"])
def test_tg_v2_not_computed(tmp_path, monkeypatch, case):
    db = DB(tmp_path / "tg_skip.sqlite")
    textgen = _textgen(match_score=Mock(return_value=(50 if case == "low_match" else 80, "ok")))
    ctx = _tg_ctx(db, textgen, enabled=None if case == "disabled" else True)
    monkeypatch.setattr(monitor, "_sent_ids", set())
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")
        result = _tg_deliver(ctx, vac_id)
        row = db.get_tg_vacancy(vac_id)
        assert (result, row["status"]) == (("terminal", "low_match") if case == "low_match" else ("delivered", "digested"))
        textgen.extract_match_facts.assert_not_called()
        assert all("v2" not in entry for entry in json.loads(row["match_scores"]).values())
        if case != "low_match":
            assert "🧪 v2" not in ctx.notifier.send.await_args.args[0]
    finally:
        db.close()


def test_tg_row_computes_v2(tmp_path, monkeypatch):
    db = DB(tmp_path / "tg_smoke.sqlite")
    textgen = _textgen(match_score=Mock(side_effect=[(72, "первый"), (90, "второй")]))
    ctx = _tg_ctx(db, textgen)
    monkeypatch.setattr(monitor, "_sent_ids", set())
    seen = {}
    real = monitor.with_v2

    async def spy(*args, **kwargs):
        seen.update(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(monitor, "with_v2", spy)
    try:
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")
        assert _tg_deliver(ctx, vac_id) == "delivered"
        assert seen == {"timeout": 15.0, "required": set()}
        textgen.extract_match_facts.assert_called_once_with(POST, ctx.app.profiles["two"])
        scores = json.loads(db.get_tg_vacancy(vac_id)["match_scores"])
        assert scores["two"]["v2"] == _entry() and "v2" not in scores["one"]
        assert f"🧪 v2: {_entry()['score']}%" in ctx.notifier.send.await_args.args[0].splitlines()
        assert _tg_buttons(ctx.notifier.send)[-1] == f"v2b:tg:{vac_id}"
    finally:
        db.close()


def test_breakdown_text_is_shared_render(tmp_path):
    db = DB(tmp_path / "bd.sqlite")
    try:
        scores = attach_v2({"one": {"score": 80, "reason": "ok"}}, "one", _entry())
        vac_id = db.add_tg_vacancy("@jobs", 1, POST, relevance="relevant", apply_method="none")
        db.update_tg_vacancy(vac_id, match_scores=json.dumps(scores, ensure_ascii=False))
        plain = db.add_tg_vacancy("@jobs", 2, POST + " 2", relevance="relevant", apply_method="none")
        ctx = NS(db=db)
        assert shadow_io.breakdown_text(ctx, "tg", vac_id) == format_breakdown(_entry())
        assert shadow_io.breakdown_text(ctx, "tg", str(vac_id)) == format_breakdown(_entry())
        assert shadow_io.breakdown_text(ctx, "tg", plain) is None
        assert shadow_io.breakdown_text(ctx, "tg", 999999) is None
    finally:
        db.close()


def test_ats_breakdown_reads_board_row(tmp_path):
    db = DB(tmp_path / 'board.sqlite')
    try:
        scores = attach_v2({'one': {'score': 80, 'reason': 'ok'}}, 'one', _entry())
        assert db.ats_insert({'source': 'jobicy', 'ext_id': '1'}, 'pending')
        ident = db.ats_pending(1)[0]['id']
        db.ats_save_score(ident, 'matched', json.dumps(scores), 'one', 80)
        assert shadow_io.breakdown_text(NS(db=db), 'ats', ident) == format_breakdown(_entry())
    finally:
        db.close()


# --------------------------- HH ---------------------------
VAC = {"id": "1", "title": "Recruiter", "company": "Example", "url": "https://hh.ru/vacancy/1"}
VAC2 = {"id": "2", "title": "HRBP", "company": "Other", "url": "https://hh.ru/vacancy/2"}
V1_SCORES = {"low": {"score": 70, "reason": "low"}, "high": {"score": 95, "reason": "high"}}


def _hh_ctx(tmp_path, monkeypatch, textgen, enabled=True, threshold=50, vacancies=(VAC,)):
    db = DB(tmp_path / "hh.sqlite")
    cfg = Config()
    cfg.hh.search.professional_role = [118]
    cfg.resumes = [ResumeBinding(key="low", title="Low", profile="low.yaml", min_match_score=threshold, professional_role=[118]),
                   ResumeBinding(key="high", title="High", profile="high.yaml", min_match_score=threshold, professional_role=[118])]
    profiles = {"low": _profile(), "high": _profile()}

    @asynccontextmanager
    async def page(_ctx):
        yield object()

    monkeypatch.setattr(hh_runner, "_guarded_page", page)
    monkeypatch.setattr(hh_runner, "ensure_resume_ids", AsyncMock())
    monkeypatch.setattr(hh_runner, "_ANALYSIS_FAILS", {})
    monkeypatch.setattr(hh_runner, "_HH_CARD_LOCK", asyncio.Lock())
    monkeypatch.setattr(hh_runner.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(hh_runner.parser, "collect_vacancies", AsyncMock(return_value=[dict(v) for v in vacancies]))
    monkeypatch.setattr(hh_runner.parser, "fetch_vacancy_text", AsyncMock(return_value=POST))
    monkeypatch.setattr(hh_runner.parser, "parse_published_at", AsyncMock(return_value=None))
    ctx = NS(db=db, log=logging.getLogger("test.v2.hh"), app=NS(cfg=cfg, profiles=profiles), textgen=textgen,
             notifier=NS(send=AsyncMock(), owner_id=1, bot=NS(send_message=AsyncMock())), run_id="run",
             hh_running=False, hh_deferred_active=False, hh_pending={}, hh_pending_key="", hh_stop_requested=False)
    if enabled is not None:
        ctx.scoring_v2_enabled = enabled
    return ctx, db


def _hh_textgen(n=1, **extra):
    return NS(analyze_vacancy=Mock(side_effect=[{"score": 70, "reason": "low"}, {"score": 95, "reason": "high"}] * n),
              **extra)


def _hh_sent(ctx):
    call = ctx.notifier.bot.send_message.await_args
    return call.args[1], [[b.callback_data for b in row] for row in call.kwargs["reply_markup"].inline_keyboard]


def test_hh_winner_gets_v2_others_do_not(tmp_path, monkeypatch):
    textgen = _hh_textgen(extract_match_facts=Mock(return_value=FACTS))
    ctx, db = _hh_ctx(tmp_path, monkeypatch, textgen)
    try:
        asyncio.run(hh_runner.run_hh_cycle(ctx, screen_only=True))
        row = db.hh_get("1")
        scores = json.loads(row["match_scores"])
        assert row["status"] == "matched" and row["match_score"] == 95 and best_key_from_scores(scores) == "high"
        assert row["recommendation_delivered_at"]
        assert scores["high"]["v2"] == _entry() and "v2" not in scores["low"]
        assert "v2" not in json.loads(row["recommendation_data"])
        textgen.extract_match_facts.assert_called_once_with(POST, ctx.app.profiles["high"])
        card, keyboard = _hh_sent(ctx)
        lines = card.splitlines()
        index = next(i for i, line in enumerate(lines) if line.startswith("🎯 Мэтч: 95%"))
        assert lines[index + 1] == f"🧪 v2: {_entry()['score']}%"
        assert keyboard == [["hhapply:1", "hhdefer:1", "hhskip:1"], ["v2b:hh:1"]]
        # Отложенная карточка показывает строку v2 без кнопки разбивки.
        assert f"🧪 v2: {_entry()['score']}%" in hh_runner._deferred_card(row, ctx.app.profiles)
        assert [b.callback_data for b in hh_runner._v2_row_for(ctx, "1")] == ["v2b:hh:1"]
    finally:
        db.close()


@pytest.mark.parametrize("case", ["fails", "disabled", "below_threshold"])
def test_hh_v2_absent_keeps_v1_flow(tmp_path, monkeypatch, case):
    facts = Mock(side_effect=RuntimeError("down")) if case == "fails" else Mock(return_value=FACTS)
    textgen = _hh_textgen(extract_match_facts=facts)
    ctx, db = _hh_ctx(tmp_path, monkeypatch, textgen, enabled=None if case == "disabled" else True,
                      threshold=99 if case == "below_threshold" else 50)
    try:
        asyncio.run(hh_runner.run_hh_cycle(ctx, screen_only=True))
        row = db.hh_get("1")
        assert row["status"] == ("skipped" if case == "below_threshold" else "matched")
        assert json.loads(row["match_scores"]) == V1_SCORES
        assert facts.call_count == (1 if case == "fails" else 0)
        assert hh_runner._v2_row_for(ctx, "1") == [] and hh_runner._v2_row_for(ctx, "404") == []
        if case == "below_threshold":
            ctx.notifier.bot.send_message.assert_not_awaited()
        else:
            card, keyboard = _hh_sent(ctx)
            assert row["recommendation_delivered_at"] and "🧪" not in card
            assert keyboard == [["hhapply:1", "hhdefer:1", "hhskip:1"]]
    finally:
        db.close()


def _hh_matched_row(db, vac=VAC, scores=V1_SCORES):
    db.add_hh(vac["id"], vac["title"], vac["company"], vac["url"], status="matched")
    db.hh_update_pre_send(vac["id"], match_scores=json.dumps(scores, ensure_ascii=False), match_score=95)


@pytest.mark.parametrize("case", ["region_duplicate", "declined", "already_delivered", "no_text", "old_tuple"])
def test_hh_screen_dropped_card_makes_no_v2_call(tmp_path, monkeypatch, case):
    textgen = _textgen()
    ctx, db = _hh_ctx(tmp_path, monkeypatch, textgen)
    try:
        _hh_matched_row(db)
        if case == "region_duplicate":
            db.mark_hh_canonical_delivered(hh_runner.hh_canonical_key(VAC["company"], VAC["title"]))
        elif case == "declined":
            db.hh_decline_if_pre_send("1")
        elif case == "already_delivered":
            db.mark_hh_delivered("1")
        card = (0.7, False, VAC, {"score": 95}, None) + ((POST,) if case != "old_tuple" else ())
        if case == "no_text":
            card = card[:5] + ("",)
        sent = asyncio.run(hh_runner._send_screen_results(ctx, [card], ctx.app.cfg.hh))
        assert sent == (1 if case in ("no_text", "old_tuple") else 0)
        textgen.extract_match_facts.assert_not_called()
        assert json.loads(db.hh_get("1")["match_scores"]) == V1_SCORES
    finally:
        db.close()


def test_hh_card_lock_is_free_during_v2_call(tmp_path, monkeypatch):
    gate = _Gate()
    ctx, db = _hh_ctx(tmp_path, monkeypatch, NS(extract_match_facts=gate))
    lock = asyncio.Lock()
    monkeypatch.setattr(hh_runner, "_HH_CARD_LOCK", lock)
    try:
        _hh_matched_row(db)

        async def run():
            task = asyncio.create_task(hh_runner._send_screen_results(
                ctx, [(0.7, False, VAC, {"score": 95}, None, POST)], ctx.app.cfg.hh))
            await gate.wait_started()
            assert not lock.locked()
            async with lock:   # другая карточка может доставляться, пока v2 висит
                ctx.notifier.bot.send_message.assert_not_awaited()
            assert not task.done()
            gate.release.set()
            return await task

        assert asyncio.run(run()) == 1
        card, keyboard = _hh_sent(ctx)
        assert f"🧪 v2: {_entry()['score']}%" in card and keyboard[-1] == ["v2b:hh:1"]
    finally:
        db.close()


def test_hh_screen_stored_v2_is_reused_not_recomputed(tmp_path, monkeypatch):
    textgen = _textgen()
    ctx, db = _hh_ctx(tmp_path, monkeypatch, textgen)
    try:
        _hh_matched_row(db, scores=attach_v2(V1_SCORES, "high", _entry()))
        assert asyncio.run(hh_runner._send_screen_results(ctx, [(0.7, False, VAC, {"score": 95}, None, POST)],
                                                          ctx.app.cfg.hh)) == 1
        textgen.extract_match_facts.assert_not_called()
        card, keyboard = _hh_sent(ctx)
        assert f"🧪 v2: {_entry()['score']}%" in card and keyboard[-1] == ["v2b:hh:1"]
    finally:
        db.close()


def test_hh_screen_status_changed_during_v2_call_skips_card(tmp_path, monkeypatch):
    ctx, db = _hh_ctx(tmp_path, monkeypatch, None)

    def extract(_text, _profile):
        db.hh_decline_if_pre_send("1")   # владелец отклонил, пока шёл LLM-вызов
        return FACTS

    ctx.textgen = NS(extract_match_facts=Mock(side_effect=extract))
    try:
        _hh_matched_row(db)
        assert asyncio.run(hh_runner._send_screen_results(ctx, [(0.7, False, VAC, {"score": 95}, None, POST)],
                                                          ctx.app.cfg.hh)) == 0
        ctx.notifier.bot.send_message.assert_not_awaited()
        assert db.hh_get("1")["status"] == "declined" and json.loads(db.hh_get("1")["match_scores"]) == V1_SCORES
    finally:
        db.close()


def test_hh_interactive_v2_only_for_cards_actually_shown(tmp_path, monkeypatch):
    textgen = _hh_textgen(2, extract_match_facts=Mock(return_value=FACTS))
    ctx, db = _hh_ctx(tmp_path, monkeypatch, textgen, vacancies=(VAC, VAC2))
    shown = []

    async def dialog(_ctx, **kwargs):
        shown.append((kwargs["vac_id"], kwargs["decide_card"]))
        return hh_runner.ApplyDialogOutcome("stopped")   # прогон прерван после первой карточки

    monkeypatch.setattr(hh_runner, "_dialog_guarded", dialog)
    try:
        asyncio.run(hh_runner.run_hh_cycle(ctx, dry_run=True))
        assert [vac_id for vac_id, _ in shown] == ["1"]
        assert f"🧪 v2: {_entry()['score']}%" in shown[0][1]
        assert json.loads(db.hh_get("1")["match_scores"])["high"]["v2"] == _entry()
        # Вторая прошла порог, но до показа не дошла — LLM-вызова v2 по ней нет.
        assert db.hh_get("2")["match_score"] == 95 and json.loads(db.hh_get("2")["match_scores"]) == V1_SCORES
        assert textgen.extract_match_facts.call_count == 1
    finally:
        db.close()


def test_hh_ensure_v2_never_raises(caplog):
    ctx = _ctx(_textgen(), db=NS(hh_get=Mock(side_effect=RuntimeError("locked"))))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(hh_runner._ensure_v2(ctx, "1", POST)) is False
    assert "оценка v2 не посчитана: RuntimeError" in caplog.text


def test_hh_shadow_not_saved_when_status_changed(tmp_path, caplog):
    db = DB(tmp_path / "hh_race.sqlite")
    try:
        db.add_hh("1", "T", "C", "https://hh.ru/vacancy/1", status="declined")
        ctx = _ctx(_textgen(), db=db)
        scores = {"one": {"score": 80, "reason": "ok"}}
        with caplog.at_level(logging.WARNING):
            assert asyncio.run(hh_runner._shadow_v2(ctx, "1", POST, scores, "one")) is scores
        assert "статус вакансии уже изменился" in caplog.text and db.hh_get("1")["match_scores"] is None
    finally:
        db.close()


# --------------------------- Хабр ---------------------------
@pytest.fixture
def habr(tmp_path, monkeypatch):
    cfg = Config()
    cfg.habr.divisions = ["Рекрутер"]
    cfg.habr.request_pause = [0, 0]
    cfg.hh.min_match_score = 50
    db = DB(tmp_path / "habr.sqlite")
    profiles = {"one": _profile(), "two": _profile()}
    textgen = NS(analyze_vacancy=Mock(side_effect=[{"score": 60, "reason": "a"}, {"score": 90, "reason": "b"}]),
                 extract_match_facts=Mock(return_value=FACTS))
    ctx = NS(app=NS(cfg=cfg, profiles=profiles, profile=profiles["one"]), db=db, textgen=textgen,
             notifier=NS(send=AsyncMock()), log=logging.getLogger("test.v2.habr"), scoring_v2_enabled=True)
    payload = {"list": [{"id": 1, "title": "Recruiter", "remoteWork": True, "company": {"title": "Company"},
                         "divisions": [{"title": "Рекрутер"}]}], "meta": {"currentPage": 1, "totalPages": 1}}
    page = '<script type="application/ld+json">{"@type":"JobPosting","description":"Job"}</script>'
    monkeypatch.setattr(habr_runner.client, "fetch_list_page", AsyncMock(return_value=payload))
    monkeypatch.setattr(habr_runner.client, "fetch_vacancy_html", AsyncMock(return_value=page))
    monkeypatch.setattr(habr_runner.asyncio, "sleep", AsyncMock())
    yield ctx
    db.close()


def _habr_buttons(send):
    return [b.callback_data or b.url for row in send.await_args.kwargs["reply_markup"].inline_keyboard for b in row]


def test_habr_winner_gets_v2_others_do_not(habr):
    ctx = habr
    assert asyncio.run(habr_runner.run_habr_pass(ctx))["sent"] == 1
    row = ctx.db.habr_get("1")
    scores = json.loads(row["match_scores"])
    assert row["status"] == "matched" and row["best_key"] == "two" and row["best_score"] == 90
    assert scores["two"]["v2"] == _entry() and "v2" not in scores["one"]
    assert ctx.textgen.extract_match_facts.call_count == 1
    assert ctx.textgen.extract_match_facts.call_args.args[1] is ctx.app.profiles["two"]
    card = ctx.notifier.send.await_args.args[0].splitlines()
    assert card[0].endswith("мэтч 90%") and card[1] == f"🧪 v2: {_entry()['score']}%"
    assert _habr_buttons(ctx.notifier.send)[-1] == "v2b:habr:1"


def test_habr_redelivery_reads_stored_v2_without_llm(habr):
    ctx = habr
    ctx.notifier.send.side_effect = RuntimeError("send")
    asyncio.run(habr_runner.run_habr_pass(ctx))
    assert not ctx.db.habr_get("1")["delivered_at"]
    ctx.notifier.send.side_effect = None
    asyncio.run(habr_runner.run_habr_pass(ctx))
    assert ctx.db.habr_get("1")["delivered_at"] and ctx.textgen.extract_match_facts.call_count == 1
    assert f"🧪 v2: {_entry()['score']}%" in ctx.notifier.send.await_args.args[0]
    assert _habr_buttons(ctx.notifier.send)[-1] == "v2b:habr:1"


@pytest.mark.parametrize("case", ["fails", "disabled", "below"])
def test_habr_v2_absent_keeps_v1_flow(habr, case):
    ctx = habr
    if case == "fails":
        ctx.textgen.extract_match_facts.side_effect = RuntimeError("down")
    elif case == "disabled":
        del ctx.scoring_v2_enabled
    else:
        ctx.app.cfg.hh.min_match_score = 99
    result = asyncio.run(habr_runner.run_habr_pass(ctx))
    row = ctx.db.habr_get("1")
    assert row["status"] == ("below" if case == "below" else "matched")
    assert json.loads(row["match_scores"]) == {"one": {"score": 60, "reason": "a"}, "two": {"score": 90, "reason": "b"}}
    assert ctx.textgen.extract_match_facts.call_count == (1 if case == "fails" else 0)
    if case == "below":
        assert result["sent"] == 0
    else:
        assert result["sent"] == 1 and "🧪" not in ctx.notifier.send.await_args.args[0]
        assert _habr_buttons(ctx.notifier.send) == ["https://career.habr.com/vacancies/1", "habrapplied:1", "habrdefer:1", "habrskip:1"]


@pytest.mark.parametrize(("v2_score", "shown"), [(55, True), (0, True), (None, False), (True, False), ("55", False)])
def test_habr_format_card_v2_line(v2_score, shown):
    vac = HabrVacancy("1", "Recruiter", "Company", "https://career.habr.com/vacancies/1", [], "", "", "", [], [],
                      True, None, False)
    lines = format_card(vac, {"score": 90}, None, v2_score).splitlines()
    assert (lines[1] == f"🧪 v2: {v2_score}%") is shown
    assert format_card(vac, {"score": 90}, None) == "\n".join(line for line in lines if not line.startswith("🧪"))


def test_salary_warning_serialization_and_cards():
    scoring = effective_scoring(_profile())
    preset = resolve_preset(Config(), scoring)
    facts = {"salary_min": 800, "salary_max": 1000, "salary_currency": "USD", "salary_period": "month",
             "salary_negotiable": True, "tasks_fit": 0.5}
    entry = v2_entry(score_v2(facts, scoring, preset), "hr")
    warning = "⚠️ указано 800–1000 USD, но з/п обсуждается"
    assert entry["warnings"] == [warning]
    assert warning in format_breakdown(entry).splitlines()
    assert format_breakdown({key: value for key, value in entry.items() if key != "warnings"})
    scores = {"a": {"score": 80, "v2": entry}}
    lines = match_lines(scores, show_v2=True)
    assert lines[2] == warning and lines[1].startswith("🧪 v2:")
    assert warning not in match_lines(scores)
    entry["warnings"] = "invalid"
    assert warning not in match_lines(scores, show_v2=True)
    entry["warnings"] = [warning, 42]
    assert match_lines(scores, show_v2=True)[2:] == [warning]
    vac = HabrVacancy("1", "Recruiter", "Company", "https://career.habr.com/vacancies/1", [], "", "", "", [], [],
                      True, None, False)
    lines = format_card(vac, {"score": 90}, None, 55, [warning, 42]).splitlines()
    assert lines[1:3] == ["🧪 v2: 55%", warning]
    assert warning not in format_card(vac, {"score": 90}, None, None, [warning])


@pytest.mark.parametrize("points,display", [(10, "+10"), (-10, "−10"), (0, "0")])
def test_salary_bonus_rendering(points, display):
    entry = {"score": 50, "bonuses": {}, "salary_bonus": {"points": points, "note": "пример"}}
    lines = format_breakdown(entry).splitlines()
    assert lines[lines.index("Бонусы: нет") + 1] == f"Зарплата (бонус): {display} — пример"
    entry["salary_bonus"]["note"] = None
    assert f"Зарплата (бонус): {display}" in format_breakdown(entry).splitlines()


def test_old_salary_breakdown_renders_unchanged():
    entry = {"score": 50, "breakdown": [{"name": "salary", "weight": 0.22, "value": 1}], "bonuses": {}}
    text = format_breakdown(entry)
    assert "• Зарплата — 22% × 100%" in text
    assert "Зарплата (бонус)" not in text
