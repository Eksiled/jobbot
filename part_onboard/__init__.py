"""Профили в Telegram: анкета по CV (form_flow), список, правка, удаление и привязка HH-резюме."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from pathlib import Path

import yaml
from aiogram import F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.config import (
    Profile,
    ResumeBinding,
    is_single_mode,
    reload_profiles,
    set_override,
)
from core.cv_store import (
    execute_profile_archive,
    is_windows_reserved,
    plan_profile_archive,
)
from core.direction import DIRECTION_LABELS, MARKERS, direction_label, profile_direction
from core.scoring import effective_roles
from core.scoring_v2_shadow_io import revalidate_scoring_v2
from part_onboard import form_flow

_LOG = logging.getLogger(__name__)
_profile_flow: dict[int, dict] = {}
_bg_tasks: set = set()


def profile_allowed(root, resumes):
    return bool(resumes) and not is_single_mode(Path(root))


def _binding(key, data, groups, hh_title, cv_path=""):
    # The model validates callback limits; the filename additionally requires a safe component.
    if is_windows_reserved(key):
        raise ValueError("Ключ совпадает с зарезервированным именем Windows (con, nul, com1…) — выбери другой")
    binding = ResumeBinding(key=key, title=data.get("headline") or key,
                            profile=f"config/profile.{key}.local.yaml", hh_title=hh_title,
                            hh_id="", professional_role=_role_ids(groups), cv_path=cv_path)
    if key.casefold() == "local" or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("Ключ может содержать только латинские буквы, цифры, _ и -")
    return binding


def _role_ids(groups):
    ids = []
    for role in groups:
        try:
            ids.append(int(role["id"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            _LOG.warning("Invalid HH role candidate", exc_info=True)
    return list(dict.fromkeys(ids))


def _save_resumes(cfg, resumes):
    set_override(["resumes"], [b.model_dump() for b in resumes])
    cfg.resumes = resumes


def _cv_dir_taken(root, key):
    directory = Path(root) / "data" / "cv" / key
    return directory.exists() and (not directory.is_dir() or any(directory.iterdir()))


def _profile_file_taken(root, key) -> bool:
    return ((Path(root) / f"config/profile.{key}.yaml").exists()
            or (Path(root) / f"config/profile.{key}.local.yaml").exists())


def _delete_binding(cfg, key):
    if len(cfg.resumes) <= 1 or not any(b.key == key for b in cfg.resumes):
        return False
    _save_resumes(cfg, [b for b in cfg.resumes if b.key != key])
    return True


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=callback) for text, callback in row]
        for row in rows])


def _reload_profiles(ctx) -> bool:
    """Перечитать профили и перепроверить конфигурацию скоринга v2 (флаг в обе стороны)."""
    ok = reload_profiles(ctx.app, getattr(ctx, 'textgen', None))
    revalidate_scoring_v2(ctx)
    if ok:
        try:
            from core.background import refresh_profiles_ready, release_deferred
            refresh_profiles_ready(ctx)
            release_deferred(ctx)
        except Exception:
            _LOG.warning('Could not start deferred background tasks', exc_info=True)
    return ok


def _reload_note(ctx):
    return "" if _reload_profiles(ctx) else (" ⚠️ Профили не перечитаны: один из файлов профилей невалиден — "
                                              "при перезапуске бот не поднимется. Проверь лог.")


def _atomic_profile_write(path, content):
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


class _InvalidProfileChange(Exception):
    pass


class _IncompleteProfileRollback(Exception):
    pass


def update_profile_yaml(ctx, binding, changes: dict):
    path = ctx.app.root / binding.profile
    original = path.read_text(encoding='utf-8')
    profile = yaml.safe_load(original)
    if not isinstance(profile, dict):
        raise ValueError('Профиль должен быть YAML-словарём')
    profile.update(changes)
    try:
        Profile.model_validate(profile)
    except ValueError as exc:
        raise _InvalidProfileChange from exc
    _atomic_profile_write(path, yaml.safe_dump(profile, allow_unicode=True, sort_keys=False))
    if not _reload_profiles(ctx):
        try:
            _atomic_profile_write(path, original)
        except Exception:
            _LOG.warning('Не удалось восстановить профиль при откате', exc_info=True)
        raise _InvalidProfileChange


async def _save_hh_title(ctx, message, flow, title, hh_id="", duplicate=False, deferred=False):
    from part_hh import runner
    title = title.strip()
    if not title:
        await message.answer("Название не может быть пустым. Введи точное название резюме HH.")
        return
    if not deferred and runner._HH_LOCK.locked():
        _profile_flow.pop(ctx.notifier.owner_id, None)
        async def save_after_run():
            try:
                async with runner._HH_LOCK:
                    await _save_hh_title(ctx, message, flow, title, hh_id, duplicate, deferred=True)
            except Exception:
                _LOG.warning("Не удалось отложенно сохранить HH-резюме", exc_info=True)
                try:
                    await message.answer("Не удалось сохранить HH-резюме; проверь лог.")
                except Exception:
                    _LOG.warning("Не удалось сообщить об ошибке HH-резюме", exc_info=True)
        task = asyncio.create_task(save_after_run())
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
        await message.answer("Идёт прогон HH — привязка сохранится сразу после него.")
        return
    cfg = ctx.app.cfg
    key = flow["key"]
    if not profile_allowed(ctx.app.root, cfg.resumes) or not any(b.key == key for b in cfg.resumes):
        if not deferred:
            _profile_flow.pop(ctx.notifier.owner_id, None)
        await message.answer("Профиль не найден или изменение профилей недоступно в этом режиме.")
        return
    try:
        _save_resumes(cfg, [b.model_copy(update={"hh_title": title, "hh_id": hh_id}) if b.key == key else b
                            for b in cfg.resumes])
    except Exception:
        _LOG.warning("Не удалось сохранить HH-резюме", exc_info=True)
        await message.answer("Не удалось сохранить HH-резюме; проверь лог.")
        return
    ctx.hh_resume_ids_resolved = False
    ctx.hh_resume_ids_attempts = 0
    if hh_id:
        ctx.resume_ids[key] = hh_id
    else:
        ctx.resume_ids.pop(key, None)
    cache_note = ""
    try:
        try:
            cached = json.loads(ctx.db.get_meta('hh_resume_ids') or '{}')
        except (ValueError, TypeError):
            cached = {}
        if not isinstance(cached, dict):
            cached = {}
        if hh_id:
            cached[key] = hh_id
        else:
            cached.pop(key, None)
        ctx.db.set_meta('hh_resume_ids', json.dumps(cached))
    except Exception:
        _LOG.warning("Не удалось сохранить ID резюме HH", exc_info=True)
        cache_note = " ⚠️ Не удалось обновить кэш ID резюме — после перезапуска может использоваться прежнее резюме; проверь лог."
    if not deferred:
        _profile_flow.pop(ctx.notifier.owner_id, None)
    note = (" На HH несколько резюме с таким названием — сохранён id выбранного." if duplicate else "")
    if not hh_id:
        note += " Название не сверено с HH: если оно не совпадёт посимвольно, отклики пойдут с резюме по умолчанию."
    await message.answer(f"✅ HH-резюме привязано: {title}" + note + _reload_note(ctx) + cache_note)


async def _fetch_hh_resumes(ctx, message, flow):
    from part_hh import parser, runner
    from part_hh.block import report_block, report_relogin
    owner = ctx.notifier.owner_id
    try:
        entries = await runner.list_hh_resumes(ctx)
        reason = "Резюме HH не найдены." if not entries else None
    except runner.HHBusy:
        reason = "HH сейчас занят."
    except runner.HHPaused:
        reason = "HH сейчас на паузе."
    except parser.HHCheckUnknown:
        _LOG.warning("HH block state unknown; skip this run")
        reason = "Не удалось проверить блокировку HH; повтори позже."
    except parser.HHLoggedOut:
        _LOG.warning("Не удалось прочитать резюме HH: вход или капча", exc_info=True)
        try:
            await report_relogin(ctx)
        except Exception:
            _LOG.warning("Не удалось сообщить о блокировке HH", exc_info=True)
        reason = "HH требует входа или решения капчи."
    except parser.HHBlocked:
        _LOG.warning("Не удалось прочитать резюме HH: вход или капча", exc_info=True)
        try:
            await report_block(ctx)
        except Exception:
            _LOG.warning("Не удалось сообщить о блокировке HH", exc_info=True)
        reason = "HH требует входа или решения капчи."
    except Exception:
        _LOG.warning("Не удалось прочитать резюме HH", exc_info=True)
        reason = "Ошибка чтения HH; проверь лог."
    if _profile_flow.get(owner) is not flow:
        return
    try:
        if reason:
            flow["step"] = "profedit_hh"
            await message.answer(reason + " Введи точное название резюме HH, посимвольно как в окне отклика. "
                                 "/addprofile_cancel — отмена.")
            return
        flow.update(step="profedit_hh_pick", entries=entries)
        rows = [[(title, f"profile:hhpick:{i}")] for i, (title, _) in enumerate(entries)]
        prompt = await message.answer("Выбери резюме HH:", reply_markup=_kb(
            rows + [[("✖ Отмена", "profile:hhcancel")]]))
        if _profile_flow.get(owner) is flow:
            flow["prompt_id"] = prompt.message_id
    except Exception:
        _LOG.warning("Не удалось отправить список резюме HH", exc_info=True)
        if _profile_flow.get(owner) is flow:
            _profile_flow.pop(owner, None)


def _profiles_text(resumes):
    lines = [f"👥 Профили ({len(resumes)})"]
    for binding in resumes:
        title = binding.hh_title or "⚠️ резюме не привязано"
        lines.append(f"\n{binding.title}\n   HH: {title} · ролей {len(effective_roles(binding))}")
    return "\n".join(lines)


async def profile_menu(ctx, cb, action):
    cfg = ctx.app.cfg
    if action.startswith('profdir:'):
        parts = action.split(':')
        if len(parts) != 3 or parts[2] not in MARKERS:
            await cb.answer('Некорректное направление.', show_alert=True)
            return
        _, key, direction = parts
        binding = next((b for b in cfg.resumes if b.key == key), None)
        if not binding or not profile_allowed(ctx.app.root, cfg.resumes):
            await cb.answer('Профиль не найден.', show_alert=True)
            return
        try:
            update_profile_yaml(ctx, binding, {'direction': direction})
        except Exception:
            _LOG.warning('Не удалось изменить направление профиля', exc_info=True)
            await cb.answer('Не удалось сохранить профиль; проверь лог.', show_alert=True)
            return
        await profile_menu(ctx, cb, f'profedit:{key}')
        return
    if action == "prof":
        _profile_flow.pop(ctx.notifier.owner_id, None)
        rows = [[("➕ Добавить из CV", "set:profadd"), ("✏️ Редактировать", "set:profedit"),
                 ("🗑 Удалить", "set:profdel")]]
        if form_flow.remind_is_off(ctx):
            rows.append([("📝 Продолжить анкету", form_flow.fs.CB_CONTINUE)])
        await cb.message.edit_text(_profiles_text(cfg.resumes), reply_markup=_kb(
            rows + [[("✍️ Стиль писем", "ostyle:menu")], [("⬅ Назад", "set:menu")]]))
    elif action == "profedit" or action.startswith(("profedit:", "profedit_title:", "profedit_headline:", "profedit_hh:", "profedit_dir:", "profredo:")):
        if not profile_allowed(ctx.app.root, cfg.resumes):
            await cb.answer("Изменение профилей недоступно в этом режиме.", show_alert=True)
            return
        if action == "profedit":
            rows = [[(b.title, f"set:profedit:{b.key}")] for b in cfg.resumes]
            await cb.message.edit_text("Выбери профиль для редактирования:", reply_markup=_kb(
                rows + [[("⬅ Назад", "set:prof")]]))
        else:
            field, key = action.split(":", 1)
            if not any(b.key == key for b in cfg.resumes):
                await cb.answer("Профиль не найден.", show_alert=True)
                return
            if field == "profedit":
                profile = getattr(ctx.app, 'profiles', {}).get(key)
                explicit = getattr(profile, 'direction', '')
                inferred = profile_direction(profile) if profile else None
                current = direction_label(explicit) if explicit else f"авто: {direction_label(inferred) if inferred else 'не определено'}"
                await cb.message.edit_text(f"Что изменить?\nНаправление: {current}", reply_markup=_kb([
                    [("Название", f"set:profedit_title:{key}"),
                     ("Headline", f"set:profedit_headline:{key}"),
                     ("Роли", f"set:rolesp:{key}")],
                    [("🔗 HH-резюме", f"set:profedit_hh:{key}")],
                    [("🧭 Направление", f"set:profedit_dir:{key}")],
                    [("🔁 Пройти анкету заново", f"set:profredo:{key}")],
                    [("✖ Отмена", "set:prof")]]))
            elif field == "profredo":
                _profile_flow.pop(ctx.notifier.owner_id, None)
                await form_flow.start_redo(ctx, cb, key)
                return
            elif field == 'profedit_dir':
                await cb.message.edit_text('Выбери направление:', reply_markup=_kb(
                    [[(label, f'set:profdir:{key}:{direction}')] for direction, label in DIRECTION_LABELS.items()]
                    + [[('⬅ Назад', f'set:profedit:{key}')]]))
            elif field == "profedit_hh":
                form_flow.disengage(ctx.notifier.owner_id)
                flow = {"step": "profedit_hh_loading", "key": key}
                _profile_flow[ctx.notifier.owner_id] = flow
                await cb.answer()
                await cb.message.answer("Читаю список резюме HH…")
                task = asyncio.create_task(_fetch_hh_resumes(ctx, cb.message, flow))
                _bg_tasks.add(task)
                task.add_done_callback(_bg_tasks.discard)
                return
            else:
                form_flow.disengage(ctx.notifier.owner_id)
                _profile_flow[ctx.notifier.owner_id] = {"step": field, "key": key}
                label = "название" if field == "profedit_title" else "headline"
                await cb.message.answer(f"Введи новое {label}. /addprofile_cancel — отмена.")
    elif action == "profdel":
        rows = [[(b.title, f"set:profdel:{b.key}")] for b in cfg.resumes]
        await cb.message.edit_text("Выбери профиль для удаления:", reply_markup=_kb(
            rows + [[("⬅ Назад", "set:prof")]]))
    elif action.startswith("profdel:"):
        key = action.split(":", 1)[1]
        if len(cfg.resumes) <= 1 or not any(b.key == key for b in cfg.resumes):
            await cb.answer("Нельзя удалить последний профиль или профиль не найден.", show_alert=True)
            return
        await cb.message.edit_text(f"Удалить профиль {key}? Файлы будут перенесены в архив.", reply_markup=_kb([
            [("🗑 Удалить", f"set:profdelok:{key}"), ("✖ Отмена", "set:prof")]]))
    else:
        key = action.split(":", 1)[1]
        if not profile_allowed(ctx.app.root, cfg.resumes):
            await cb.answer("Режим одного оператора: изменение профилей недоступно.", show_alert=True)
            return
        binding = next((b for b in cfg.resumes if b.key == key), None)
        try:
            deleted = _delete_binding(cfg, key)
        except Exception:
            _LOG.warning("Не удалось удалить профиль", exc_info=True)
            await cb.answer("Не удалось сохранить изменения; проверь лог.", show_alert=True)
            return
        if not deleted:
            await cb.answer("Нельзя удалить последний профиль или профиль не найден.", show_alert=True)
            return
        note = _reload_note(ctx)
        moves = []
        try:
            archive, moves, cv_dir = plan_profile_archive(ctx.app.root, key, binding.profile, cfg.resumes)
            moved = execute_profile_archive(archive, moves, cv_dir)
            taken = (_profile_file_taken(ctx.app.root, key)
                     or _cv_dir_taken(ctx.app.root, key))
        except Exception:
            _LOG.warning("Не удалось архивировать файлы профиля %s; запланированные источники: %s",
                         key, [str(source) for source, _ in moves], exc_info=True)
            await cb.message.edit_text("⚠️ Профиль удалён, но не удалось архивировать файлы; "
                                       "часть файлов могла остаться на месте, ключ может быть занят. "
                                       "Проверь лог." + note)
        else:
            status = "Ключ может быть занят: общий или защищённый файл сохранён." if taken else "Ключ свободен."
            if moved:
                actual_archive = moved[0][1].parents[len(moves[0][1].relative_to(archive).parts) - 1]
                result = f"Файлы перенесены в {actual_archive.relative_to(ctx.app.root).as_posix()}/."
            else:
                result = "Ничего не архивировано."
            await cb.message.edit_text(f"✅ Профиль удалён. {result} {status}" + note)
    await cb.answer()


async def _profile_text(ctx, message):
    flow = _profile_flow.get(ctx.notifier.owner_id)
    if not flow:
        return
    if flow["step"] == "profedit_hh":
        await _save_hh_title(ctx, message, flow, message.text or "")
    elif flow["step"] in ("profedit_title", "profedit_headline"):
        cfg = ctx.app.cfg
        binding = next((b for b in cfg.resumes if b.key == flow["key"]), None)
        if not profile_allowed(ctx.app.root, cfg.resumes) or binding is None:
            _profile_flow.pop(ctx.notifier.owner_id, None)
            await message.answer("Профиль не найден или изменение профилей недоступно в этом режиме.")
            return
        value = (message.text or "").strip()
        if not value:
            await message.answer("Текст не может быть пустым. Введи новое значение.")
            return
        try:
            if flow["step"] == "profedit_title":
                resumes = [b.model_copy(update={"title": value}) if b.key == binding.key else b
                           for b in cfg.resumes]
                _save_resumes(cfg, resumes)
            else:
                update_profile_yaml(ctx, binding, {'headline': value})
        except _InvalidProfileChange:
            _LOG.warning("Невалидный профиль: изменение отменено", exc_info=True)
            await message.answer("Файл профиля невалиден — изменение отменено; проверь лог.")
            return
        except Exception:
            _LOG.warning("Не удалось изменить профиль", exc_info=True)
            await message.answer("Не удалось прочитать или сохранить профиль; проверь файл и лог.")
            return
        _profile_flow.pop(ctx.notifier.owner_id, None)
        await message.answer("✅ Профиль изменён." +
                             (_reload_note(ctx) if flow["step"] == "profedit_title" else ""))


async def _profile_callback(ctx, cb):
    owner = ctx.notifier.owner_id
    flow = _profile_flow.get(owner)
    if cb.data.startswith("profile:hhpick:") or cb.data == "profile:hhcancel":
        if not flow or flow.get("step") != "profedit_hh_pick" or flow.get("prompt_id") != cb.message.message_id:
            await cb.answer("Эта кнопка устарела.", show_alert=True)
            return
        if cb.data == "profile:hhcancel":
            _profile_flow.pop(owner, None)
            await cb.message.edit_text("Изменение профиля отменено.")
        else:
            try:
                index = int(cb.data.rsplit(":", 1)[1])
                if index < 0:
                    raise IndexError
                title, hh_id = flow["entries"][index]
            except (ValueError, IndexError):
                await cb.answer("Эта кнопка устарела.", show_alert=True)
                return
            duplicate = sum(entry[0] == title for entry in flow["entries"]) > 1
            await _save_hh_title(ctx, cb.message, flow, title, hh_id, duplicate)
        await cb.answer()
        return
    await cb.answer("Эта кнопка устарела.", show_alert=True)


async def start_profile(ctx, cb):
    """«➕ Добавить из CV»: the same questionnaire as /onboard."""
    _profile_flow.pop(ctx.notifier.owner_id, None)
    await cb.answer()
    await form_flow.start(ctx, cb.message)


async def start_onboard(ctx, message):
    """/onboard and «📄 Настройка по CV»: start or resume the questionnaire."""
    _profile_flow.pop(ctx.notifier.owner_id, None)
    await form_flow.start(ctx, message)


async def setup(ctx) -> None:
    dp, owner = ctx.notifier.dp, ctx.notifier.owner_id

    async def start(message):
        await start_onboard(ctx, message)

    async def welcome(message):
        from core.onboard_gate import READY_HELP_TEXT, WELCOME_TEXT
        if getattr(ctx, 'profiles_ready_cached', False):
            await message.answer(READY_HELP_TEXT)
        else:
            await message.answer(WELCOME_TEXT)
            await start_onboard(ctx, message)

    async def profile_cancel(message):
        _profile_flow.pop(owner, None)
        await message.answer("Изменение профиля отменено.")

    async def profile_text(message):
        await _profile_text(ctx, message)

    async def profile_callback(cb):
        await _profile_callback(ctx, cb)

    def profile_step(*steps):
        return lambda message: _profile_flow.get(owner, {}).get("step") in steps

    dp.message.register(welcome, Command("start"), F.from_user.id == owner)
    dp.message.register(start, Command("onboard"), F.from_user.id == owner)
    dp.message.register(profile_cancel, Command("addprofile_cancel"), F.from_user.id == owner)
    dp.message.register(profile_text, F.text & ~F.text.startswith("/"), F.from_user.id == owner,
                        profile_step("profedit_title", "profedit_headline", "profedit_hh"))
    dp.callback_query.register(profile_callback, F.data.startswith("profile:"), F.from_user.id == owner)
    form_flow.register(ctx)
    ctx.scheduler.add_job(form_flow.remind_tick, "interval", minutes=ctx.app.cfg.onboard.remind_check_minutes,
                          args=[ctx], id="onboard_remind", replace_existing=True)
    from part_onboard import style_flow
    style_flow.register(ctx)
    from part_onboard import manner_flow
    manner_flow.register(ctx)
    await manner_flow.migrate_voice(ctx)      # #193: манера/правила голоса профилей → одна общая запись
    from part_onboard import voice_rules_flow
    voice_rules_flow.register(ctx)
    from part_onboard import phrase_offer_flow
    phrase_offer_flow.register(ctx)      # #262: правки приветствия/завершения/представления → наборы установки
