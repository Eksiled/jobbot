"""Автовключение источников после первой анкеты (#177): правила, проба LinkedIn, оболочка, кнопка «Выключить»."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from urllib.error import HTTPError, URLError

import pytest
import yaml
from aiogram.types import InlineKeyboardButton

from core import config as app_config
from core import settings_menu
from core import sources_autoenable as sa
from core.config import Config
from part_linkedin.source import classify_probe, probe_guest_search
from part_onboard import sources_flow

HINT = "/panel → Роли"


# ---------- чистые правила ----------

def decide(**kw):
    args = dict(has_hh_roles=True, starter_ok=True, linkedin_probe=sa.PROBE_OK)
    args.update(kw)
    return {d.source: d for d in sa.plan_autoenable(**args)}


def test_everything_enabled_when_data_is_enough():
    d = decide()
    assert all(d[s].enable for s in sa.SOURCES)


def test_hh_without_roles_is_not_enabled():
    d = decide(has_hh_roles=False)
    assert not d[sa.HH].enable and d[sa.HH].reason == "no_roles"
    text, buttons = sa.build_message(list(d.values()), roles_hint=HINT)
    assert "Фон HH выключен: добавь роли" in text and HINT in text
    assert sa.HH not in [s for _, s in buttons]


def test_discovery_waits_for_starter_channels():
    d = decide(starter_ok=False)
    assert not d[sa.DISCOVERY].enable and d[sa.DISCOVERY].reason == "no_starter"


@pytest.mark.parametrize("probe,reason", [(sa.PROBE_UNREACHABLE, "unreachable"), (sa.PROBE_UNKNOWN, "unknown")])
def test_linkedin_not_enabled_when_unavailable_or_unknown(probe, reason):
    d = decide(linkedin_probe=probe)
    assert not d[sa.LINKEDIN].enable and d[sa.LINKEDIN].reason == reason
    text, _ = sa.build_message(list(d.values()), roles_hint=HINT)
    if probe == sa.PROBE_UNREACHABLE:
        assert "LinkedIn недоступен из вашей сети — нужен прокси" in text
    else:
        assert "нужен прокси" not in text   # сбой проверки ≠ вердикт «заблокирован»


def test_linkedin_untouched_without_probe():
    assert sa.LINKEDIN not in decide(linkedin_probe=None)


def test_explicit_sources_are_skipped_and_mentioned():
    explicit = frozenset({sa.HH, sa.DISCOVERY})
    decisions = sa.plan_autoenable(has_hh_roles=True, starter_ok=True, linkedin_probe=sa.PROBE_OK, explicit=explicit)
    assert [d.source for d in decisions] == [sa.LINKEDIN, sa.HABR]
    text, _ = sa.build_message(decisions, explicit, roles_hint=HINT)
    assert "HH: ты уже настроил сам" in text


def test_habr_needs_neither_roles_nor_probe_nor_starter():
    d = decide(has_hh_roles=False, starter_ok=False, linkedin_probe=None)
    assert d[sa.HABR].enable
    text, buttons = sa.build_message(list(d.values()), roles_hint=HINT)
    assert ("Выключить Хабр", sa.HABR) in buttons and "Хабр Карьера включён" in text
    assert "подберу по твоим ролям" in text   # специализации подбираются по ролям профиля (1б)


def test_habr_message_for_custom_divisions_does_not_promise_selection():
    text, _ = sa.build_message([sa.Decision(sa.HABR, True)], roles_hint=HINT, habr_custom_divisions=True)
    assert "Специализации заданы тобой" in text and "подберу" not in text


def test_habr_explicit_off_is_respected():
    explicit = frozenset({sa.HABR})
    assert sa.HABR not in {d.source for d in sa.plan_autoenable(
        has_hh_roles=True, starter_ok=True, linkedin_probe=sa.PROBE_OK, explicit=explicit)}
    assert sa.is_explicit({"habr": {"enabled": False}}, sa.HABR) and not sa.is_explicit({}, sa.HABR)
    text, buttons = sa.build_message([], explicit, roles_hint=HINT)
    assert "Хабр Карьера: ты уже настроил сам" in text and not buttons


def test_is_explicit_sees_false_values():
    assert sa.is_explicit({"hh": {"screen_enabled": False}}, sa.HH)
    assert sa.is_explicit({"discovery": {"auto_enabled": True}}, sa.DISCOVERY)
    assert not sa.is_explicit({"hh": {"nanny_enabled": False}}, sa.HH)
    assert not sa.is_explicit({}, sa.LINKEDIN)


def test_buttons_only_for_enabled_sources():
    text, buttons = sa.build_message(list(decide(has_hh_roles=False).values()), roles_hint=HINT)
    assert [s for _, s in buttons] == [sa.DISCOVERY, sa.LINKEDIN, sa.HABR]
    assert "Выключить" in text


# ---------- проба LinkedIn ----------

PAGE = "<html>" + "x" * 100 + "</html>"
CHALLENGE = '<html><meta http-equiv="refresh" content="0;url=https://www.linkedin.com/authwall"></html>'


@pytest.mark.parametrize("status,body,net,want", [
    (200, PAGE, False, "ok"), (200, "", False, "ok"), (429, None, False, "ok"),
    (200, CHALLENGE, False, "unreachable"), (403, None, False, "unreachable"),
    (999, None, False, "unreachable"), (None, None, True, "unreachable"),
    (500, None, False, "unknown"), (503, None, False, "unknown"), (404, None, False, "unknown")])
def test_classify_probe(status, body, net, want):
    assert classify_probe(status, body, net) == want


class Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def opener_returning(result):
    seen = {}

    def opener(request, timeout):
        seen["url"], seen["timeout"] = request.full_url, timeout
        if isinstance(result, Exception):
            raise result
        return result
    opener.seen = seen
    return opener


def test_probe_uses_guest_endpoint_without_login_and_with_timeout():
    opener = opener_returning(Resp(200, PAGE))
    assert probe_guest_search(opener) == "ok"
    assert "jobs-guest/jobs/api/seeMoreJobPostings/search" in opener.seen["url"]
    assert opener.seen["timeout"] <= 15


@pytest.mark.parametrize("error,want", [
    (HTTPError("u", 429, "Too Many", {}, None), "ok"), (HTTPError("u", 999, "x", {}, None), "unreachable"),
    (HTTPError("u", 502, "x", {}, None), "unknown"), (URLError("reset"), "unreachable"),
    (TimeoutError(), "unreachable")])
def test_probe_errors(error, want):
    assert probe_guest_search(opener_returning(error)) == want


# ---------- оболочка ----------

class Msg:
    def __init__(self):
        self.sent = []

    async def answer(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))


@pytest.fixture
def overrides(tmp_path, monkeypatch):
    path = tmp_path / "overrides.yaml"
    monkeypatch.setattr(app_config, "OVERRIDES_PATH", path)
    return path


def make_ctx(screen=False, discovery=True, linkedin=False):
    cfg = Config()
    cfg.hh.screen_enabled, cfg.discovery.enabled, cfg.discovery.auto_enabled = screen, discovery, discovery
    cfg.linkedin.enabled = linkedin
    return NS(app=NS(cfg=cfg))


async def _autoenable(ctx, msg, binding, **kwargs):
    kwargs.setdefault("roles_hint", HINT)
    await sources_flow.send(msg, await sources_flow.apply_autoenable(ctx, binding, **kwargs))


def run(ctx, msg, *, roles=(1,), first=True, starter_ok=True, probe="ok", write=None):
    binding = NS(key="k", professional_role=list(roles))
    asyncio.run(_autoenable(
        ctx, msg, binding, first_profile=first, starter_ok=starter_ok, probe=Mock(return_value=probe),
        write=write or app_config.set_override))


def test_first_profile_enables_everything_and_persists(overrides):
    ctx, msg = make_ctx(discovery=False), Msg()
    run(ctx, msg)
    cfg = ctx.app.cfg
    assert (cfg.hh.screen_enabled, cfg.discovery.enabled, cfg.discovery.auto_enabled, cfg.linkedin.enabled,
            cfg.habr.enabled) == (True,) * 5
    saved = yaml.safe_load(overrides.read_text(encoding="utf-8"))
    assert saved == {"hh": {"screen_enabled": True}, "discovery": {"enabled": True, "auto_enabled": True},
                     "linkedin": {"enabled": True}}   # Хабр включён по умолчанию — не пишем (2а)
    _, markup = msg.sent[0]
    data = [b.callback_data for r in markup.inline_keyboard for b in r]
    assert data == ["set:srcoff:hh", "set:srcoff:disc", "set:srcoff:li", "set:srcoff:habr"]
    assert all(len(d.encode()) <= 64 for d in data)


def test_second_profile_does_nothing(overrides):
    ctx, msg, probe = make_ctx(), Msg(), Mock()
    asyncio.run(_autoenable(ctx, msg, NS(key="k", professional_role=[1]), first_profile=False,
                            starter_ok=True, probe=probe))
    assert msg.sent == [] and not overrides.exists() and not probe.called and not ctx.app.cfg.hh.screen_enabled


def test_no_roles_keeps_hh_off_live_only_without_marking_it_as_user_choice(overrides):
    ctx, msg = make_ctx(screen=True), Msg()   # screen_enabled=True унаследован из общего config.yaml
    run(ctx, msg, roles=())
    assert ctx.app.cfg.hh.screen_enabled is False
    saved = yaml.safe_load(overrides.read_text(encoding="utf-8")) if overrides.exists() else {}
    assert "hh" not in (saved or {})   # ключа нет → первый /addrole сможет включить фон
    assert "Фон HH выключен: добавь роли" in msg.sent[0][0]
    assert "после этого фон включится сам" in msg.sent[0][0]


def test_linkedin_unreachable_stays_off_and_says_proxy(overrides):
    ctx, msg = make_ctx(), Msg()
    run(ctx, msg, probe="unreachable")
    assert ctx.app.cfg.linkedin.enabled is False
    assert "linkedin" not in yaml.safe_load(overrides.read_text(encoding="utf-8"))
    assert "нужен прокси" in msg.sent[0][0]


def test_probe_crash_is_not_a_verdict(overrides):
    ctx, msg = make_ctx(), Msg()
    binding = NS(key="k", professional_role=[1])
    asyncio.run(_autoenable(ctx, msg, binding, first_profile=True, starter_ok=True,
                            probe=Mock(side_effect=RuntimeError("boom"))))
    assert ctx.app.cfg.linkedin.enabled is False and "нужен прокси" not in msg.sent[0][0]


def test_user_choice_in_overrides_is_not_overwritten(overrides):
    overrides.write_text(yaml.safe_dump({"hh": {"screen_enabled": False}, "linkedin": {"enabled": False}}),
                         encoding="utf-8")
    ctx, msg, probe = make_ctx(), Msg(), Mock(return_value="ok")
    asyncio.run(_autoenable(ctx, msg, NS(key="k", professional_role=[1]), first_profile=True,
                            starter_ok=True, probe=probe))
    saved = yaml.safe_load(overrides.read_text(encoding="utf-8"))
    assert saved["hh"]["screen_enabled"] is False and saved["linkedin"]["enabled"] is False
    assert not probe.called   # LinkedIn уже решён пользователем — лишний запрос не шлём
    assert ctx.app.cfg.hh.screen_enabled is False
    assert "ты уже настроил сам" in msg.sent[0][0]


def test_starter_failure_keeps_discovery_off(overrides):
    ctx, msg = make_ctx(discovery=True), Msg()
    run(ctx, msg, starter_ok=False)
    assert ctx.app.cfg.discovery.auto_enabled is False
    assert yaml.safe_load(overrides.read_text(encoding="utf-8"))["discovery"] == {
        "enabled": False, "auto_enabled": False}


def test_write_failure_rolls_back_live_config_and_says_so(overrides):
    ctx, msg = make_ctx(), Msg()
    run(ctx, msg, write=Mock(side_effect=OSError("disk")))
    assert ctx.app.cfg.hh.screen_enabled is False and ctx.app.cfg.linkedin.enabled is False
    assert "не удалось сохранить настройку" in msg.sent[0][0]
    data = [b.callback_data for r in msg.sent[0][1].inline_keyboard for b in r]
    assert data == ["set:srcoff:habr"]   # Хабр уже включён по умолчанию и не пишется — кнопка «Выключить» остаётся


def test_habr_already_on_is_not_written_to_overrides(overrides):
    ctx, msg = make_ctx(), Msg()
    assert ctx.app.cfg.habr.enabled is True
    write = Mock(side_effect=lambda path, value: app_config.set_override(path, value))
    run(ctx, msg, write=write)
    assert ["habr", "enabled"] not in [c.args[0] for c in write.call_args_list]
    assert "habr" not in yaml.safe_load(overrides.read_text(encoding="utf-8"))
    assert "set:srcoff:habr" in [b.callback_data for r in msg.sent[0][1].inline_keyboard for b in r]


def test_habr_off_by_inherited_config_is_enabled_and_written(overrides):
    ctx, msg = make_ctx(), Msg()
    ctx.app.cfg.habr.enabled = False   # выключен в config.local.yaml, но в overrides ключа нет → не выбор пользователя
    run(ctx, msg)
    assert ctx.app.cfg.habr.enabled is True
    assert yaml.safe_load(overrides.read_text(encoding="utf-8"))["habr"] == {"enabled": True}


def test_unreadable_overrides_does_nothing(overrides):
    overrides.write_text("a: [unclosed", encoding="utf-8")
    ctx, msg = make_ctx(), Msg()
    run(ctx, msg)
    assert msg.sent == [] and ctx.app.cfg.hh.screen_enabled is False


# ---------- кнопка «Выключить» ----------

def test_source_off_button_switches_off_and_drops_only_its_button(monkeypatch):
    setter = Mock()
    monkeypatch.setattr(settings_menu, "set_override", setter)
    ctx = make_ctx(screen=True, discovery=True)
    rows = [[InlineKeyboardButton(text=t, callback_data=d)] for t, d in (("a", "set:srcoff:hh"), ("b", "set:srcoff:disc"))]
    message = NS(reply_markup=NS(inline_keyboard=rows), edit_reply_markup=AsyncMock())
    cb = NS(data="set:srcoff:disc", message=message, answer=AsyncMock())
    asyncio.run(settings_menu._source_off(ctx, cb, "disc"))
    assert ctx.app.cfg.discovery.enabled is False and ctx.app.cfg.discovery.auto_enabled is False
    assert ctx.app.cfg.hh.screen_enabled is True
    assert [c.args for c in setter.call_args_list] == [
        (["discovery", "enabled"], False), (["discovery", "auto_enabled"], False)]
    kept = message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert [b.callback_data for r in kept for b in r] == ["set:srcoff:hh"]


def test_source_off_unknown_source_is_stale(monkeypatch):
    setter = Mock()
    monkeypatch.setattr(settings_menu, "set_override", setter)
    cb = NS(data="set:srcoff:zzz", message=NS(), answer=AsyncMock())
    asyncio.run(settings_menu._source_off(make_ctx(), cb, "zzz"))
    assert not setter.called and cb.answer.await_args.args == ("Кнопка устарела",)


def test_send_failure_keeps_sources_enabled_and_warns(overrides, caplog):
    ctx = make_ctx()

    class Broken:
        async def answer(self, *a, **k):
            raise RuntimeError("telegram down")

    run(ctx, Broken())
    assert ctx.app.cfg.hh.screen_enabled is True and ctx.app.cfg.linkedin.enabled is True
    assert yaml.safe_load(overrides.read_text(encoding="utf-8"))["hh"] == {"screen_enabled": True}
    assert "Could not send the sources auto-enable message" in caplog.text


def test_set_source_rolls_back_to_previous_values_on_write_failure():
    cfg = Config()
    cfg.discovery.enabled, cfg.discovery.auto_enabled = True, False
    calls = []

    def write(path, value):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk")

    assert sa.set_source(cfg, sa.DISCOVERY, True, write) is False
    assert (cfg.discovery.enabled, cfg.discovery.auto_enabled) == (True, False)


# ---------- первый /addrole включает фон HH (2а) ----------

def addrole_env(monkeypatch, screen=False):
    from core.config import HhCfg, HhSearchCfg
    monkeypatch.setattr(settings_menu.catalogs, "all_hh_roles", lambda: {7: "Рекрутёр"})
    monkeypatch.setattr(settings_menu.catalogs, "add_role", Mock())
    monkeypatch.setattr(settings_menu, "set_override", app_config.set_override)   # настоящая запись во tmp-overrides
    binding = NS(key="a", title="A", professional_role=[], min_match_score=None, model_dump=lambda: {"key": "a"})
    cfg = NS(hh=HhCfg(search=HhSearchCfg(professional_role=[]), screen_enabled=screen), resumes=[binding])
    monkeypatch.setattr(settings_menu, "set_binding_field", lambda res, key, field, value: [
        NS(key="a", title="A", professional_role=value, min_match_score=None, model_dump=lambda: {"key": "a"})])
    dp = NS(message=NS(register=Mock()), callback_query=NS(register=Mock()))
    ctx = NS(notifier=NS(dp=dp, owner_id=1), app=NS(cfg=cfg, profiles={}), log=Mock())
    asyncio.run(settings_menu.setup(ctx))
    callback = dp.callback_query.register.call_args.args[0]

    def call(data):
        cb = NS(data=f"set:{data}", answer=AsyncMock(), message=NS(answer=AsyncMock(), edit_text=AsyncMock()))
        asyncio.run(callback(cb))
        return cb.message.answer.call_args.args[0] if cb.message.answer.call_args else ""
    return cfg, call


def test_first_addrole_enables_hh_when_user_did_not_touch_it(overrides, monkeypatch):
    cfg, call = addrole_env(monkeypatch)
    assert "Фон HH включён" in call("pickroleb:a:7")
    assert cfg.hh.screen_enabled is True
    assert yaml.safe_load(overrides.read_text(encoding="utf-8"))["hh"] == {"screen_enabled": True}
    assert "Фон HH включён" not in call("pickroleb:a:7")   # повторный /addrole — без повторного сообщения


def test_addrole_does_not_touch_hh_switched_off_by_user(overrides, monkeypatch):
    overrides.write_text(yaml.safe_dump({"hh": {"screen_enabled": False}}), encoding="utf-8")
    cfg, call = addrole_env(monkeypatch)
    assert "Фон HH включён" not in call("pickroleb:a:7")
    assert cfg.hh.screen_enabled is False
    assert yaml.safe_load(overrides.read_text(encoding="utf-8"))["hh"]["screen_enabled"] is False


def test_addrole_when_hh_already_on_says_nothing(overrides, monkeypatch):
    cfg, call = addrole_env(monkeypatch, screen=True)
    assert "Фон HH включён" not in call("pickroleb:a:7")


def test_role_checkbox_enables_hh_by_same_rule(overrides, monkeypatch):
    cfg, call = addrole_env(monkeypatch)
    assert call("roleb:a:7") == settings_menu.HH_ON_NOTE
    assert cfg.hh.screen_enabled is True
    assert yaml.safe_load(overrides.read_text(encoding="utf-8"))["hh"] == {"screen_enabled": True}


def test_role_checkbox_does_not_touch_hh_switched_off_by_user(overrides, monkeypatch):
    overrides.write_text(yaml.safe_dump({"hh": {"screen_enabled": False}}), encoding="utf-8")
    cfg, call = addrole_env(monkeypatch)
    assert call("roleb:a:7") != settings_menu.HH_ON_NOTE
    assert cfg.hh.screen_enabled is False


def test_role_checkbox_removal_does_nothing(overrides, monkeypatch):
    cfg, call = addrole_env(monkeypatch)
    cfg.resumes[0].professional_role = [7]
    assert call("roleb:a:7") != settings_menu.HH_ON_NOTE   # роль была → галочку сняли
    assert cfg.hh.screen_enabled is False
    assert "hh" not in yaml.safe_load(overrides.read_text(encoding="utf-8"))
