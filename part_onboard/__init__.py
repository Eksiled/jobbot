"""Загрузка CV и подтверждение предложенных настроек в Telegram."""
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
    CONFIG_DIR,
    Profile,
    ResumeBinding,
    is_single_mode,
    reload_profiles,
    set_override,
)
from core.cv_read import read_cv
from core.cv_store import (
    cv_rel_path,
    cv_target,
    execute_profile_archive,
    is_windows_reserved,
    plan_profile_archive,
    safe_cv_filename,
    write_cv_atomic,
)
from core.direction import DIRECTION_LABELS, MARKERS, direction_label, profile_direction
from core.onboard import (
    build_config_suggestions,
    build_profile_yaml,
    extract_from_cv,
    onboard,
    select_hh_roles,
)
from core.scoring import effective_roles
from core.scoring_v2_shadow_io import revalidate_scoring_v2

_awaiting: set[int] = set()
_pending: dict[int, dict] = {}
_generation: dict[int, int] = {}
_MAX_SIZE = 5 * 1024 * 1024
_LOG = logging.getLogger(__name__)
_profile_flow: dict[int, dict] = {}
_bg_tasks: set = set()


def _profile_allowed(root, resumes):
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


def _update_profile_yaml(ctx, binding, changes: dict):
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
    if not _profile_allowed(ctx.app.root, cfg.resumes) or not any(b.key == key for b in cfg.resumes):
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
        if not binding or not _profile_allowed(ctx.app.root, cfg.resumes):
            await cb.answer('Профиль не найден.', show_alert=True)
            return
        try:
            _update_profile_yaml(ctx, binding, {'direction': direction})
        except Exception:
            _LOG.warning('Не удалось изменить направление профиля', exc_info=True)
            await cb.answer('Не удалось сохранить профиль; проверь лог.', show_alert=True)
            return
        await profile_menu(ctx, cb, f'profedit:{key}')
        return
    if action == "prof":
        _profile_flow.pop(ctx.notifier.owner_id, None)
        await cb.message.edit_text(_profiles_text(cfg.resumes), reply_markup=_kb([
            [("➕ Добавить из CV", "set:profadd"), ("✏️ Редактировать", "set:profedit"),
             ("🗑 Удалить", "set:profdel")],
            [("⬅ Назад", "set:menu")]]))
    elif action == "profedit" or action.startswith(("profedit:", "profedit_title:", "profedit_headline:", "profedit_hh:", "profedit_dir:")):
        if not _profile_allowed(ctx.app.root, cfg.resumes):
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
                    [("✖ Отмена", "set:prof")]]))
            elif field == 'profedit_dir':
                await cb.message.edit_text('Выбери направление:', reply_markup=_kb(
                    [[(label, f'set:profdir:{key}:{direction}')] for direction, label in DIRECTION_LABELS.items()]
                    + [[('⬅ Назад', f'set:profedit:{key}')]]))
            elif field == "profedit_hh":
                flow = {"step": "profedit_hh_loading", "key": key}
                _profile_flow[ctx.notifier.owner_id] = flow
                await cb.answer()
                await cb.message.answer("Читаю список резюме HH…")
                task = asyncio.create_task(_fetch_hh_resumes(ctx, cb.message, flow))
                _bg_tasks.add(task)
                task.add_done_callback(_bg_tasks.discard)
                return
            else:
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
        if not _profile_allowed(ctx.app.root, cfg.resumes):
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


async def start_profile(ctx, cb):
    owner = ctx.notifier.owner_id
    if not _profile_allowed(ctx.app.root, ctx.app.cfg.resumes):
        await cb.answer("Режим одного оператора (profile.local.yaml) или нет профилей: добавление недоступно.",
                        show_alert=True)
        return
    _profile_flow[owner] = {"step": "document"}
    await cb.message.answer("Пришли файл CV (.docx/.pdf/.txt/.md) одним сообщением.\n/addprofile_cancel — отмена.")
    await cb.answer()


def _extract_profile(path, textgen):
    data = extract_from_cv(read_cv(path), textgen)
    return data, select_hh_roles(data["target_roles"], data["hh_role_names"], textgen)


def _suggest_key(data):
    value = next(iter(data.get("target_roles") or []), None) or data.get("headline") or "profile"
    words = re.findall(r"[a-z0-9]+", value.lower())[:2]
    key = "_".join(words)[:16].rstrip("_")
    return key if key and key != "local" else "profile"


async def _profile_document(ctx, message):
    owner = ctx.notifier.owner_id
    flow = _profile_flow.get(owner)
    if not flow or flow.get("step") != "document":
        return
    doc = message.document
    suffix = Path(doc.file_name or "").suffix.lower()
    if suffix not in {".docx", ".pdf", ".txt", ".md"} or doc.file_size is None or doc.file_size > _MAX_SIZE:
        await message.answer("Нужен файл .docx/.pdf/.txt/.md размером до 5 МБ.")
        return
    flow["step"] = "processing"
    await message.answer("⏳ Читаю CV…")

    async def process():
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ("cv" + suffix)
                await ctx.notifier.bot.download(doc, destination=path)
                if path.stat().st_size > _MAX_SIZE:
                    raise ValueError("файл превышает 5 МБ")
                cv_bytes = path.read_bytes()
                data, selection = await asyncio.to_thread(_extract_profile, path, ctx.textgen)
        except Exception:
            _LOG.warning("Не удалось обработать CV профиля", exc_info=True)
            if _profile_flow.get(owner) is flow:
                flow["step"] = "document"
                await message.answer("Не удалось обработать CV; проверь лог и попробуй ещё раз.")
            return
        if _profile_flow.get(owner) is not flow:
            return
        flow.update(step="key", data=data, roles=selection["roles"], roles_source=selection["source"], cv_bytes=cv_bytes,
                    cv_name=safe_cv_filename(doc.file_name, suffix))
        await message.answer(
            "🔑 Придумай короткий ключ профиля — технический идентификатор "
            "латиницей (буквы, цифры, _ или -).\n\n"
            "Это не видимое название: оно автоматически возьмётся из CV. "
            "Ключ нужен для имени файла профиля и внутренних ссылок.\n\n"
            f"Например: {_suggest_key(data)}"
        )
    task = asyncio.create_task(process())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def _profile_text(ctx, message):
    flow = _profile_flow.get(ctx.notifier.owner_id)
    if not flow:
        return
    if flow["step"] == "profedit_hh":
        await _save_hh_title(ctx, message, flow, message.text or "")
    elif flow["step"] in ("profedit_title", "profedit_headline"):
        cfg = ctx.app.cfg
        binding = next((b for b in cfg.resumes if b.key == flow["key"]), None)
        if not _profile_allowed(ctx.app.root, cfg.resumes) or binding is None:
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
                _update_profile_yaml(ctx, binding, {'headline': value})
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
    elif flow["step"] == "key":
        key = (message.text or "").strip()
        try:
            binding = _binding(key, flow["data"], flow["roles"], "")
            if (any(b.key == key for b in ctx.app.cfg.resumes) or
                    (ctx.app.root / binding.profile).exists() or
                    _profile_file_taken(ctx.app.root, key) or
                    _cv_dir_taken(ctx.app.root, key)):
                raise ValueError("Ключ или файл уже существует")
        except ValueError as exc:
            await message.answer(f"Некорректный или занятый ключ: {exc}. Введи другой.")
            return
        except OSError:
            _LOG.warning("Не удалось проверить ключ профиля", exc_info=True)
            await message.answer("Не удалось проверить ключ. Попробуй ещё раз или введи другой ключ.")
            return
        flow.update(step="hh_title", key=key)
        prompt = await message.answer("Введи точное название резюме HH, посимвольно как в окне отклика, "
                                      "или нажми «Привязать позже» (будет использовано резюме по умолчанию).",
                                      reply_markup=_kb([[("Привязать позже", "profile:later")]]))
        flow["prompt_id"] = prompt.message_id
    elif flow["step"] == "hh_title":
        await _profile_review(ctx, message, message.text or "")


def _roles_warning(source):
    return {"fallback": "⚠️ Нейросеть не ответила — роли подобраны запасным поиском, проверь",
            "unavailable": "⚠️ Справочник ролей HH недоступен — роли не подобраны"}.get(source, "")


async def _profile_review(ctx, message, hh_title, edit=False):
    flow = _profile_flow.get(ctx.notifier.owner_id)
    if not flow or flow.get("step") != ("review" if edit else "hh_title"):
        return
    flow.update(step="review", hh_title=hh_title)
    b = _binding(flow["key"], flow["data"], flow["roles"], hh_title)
    roles = [f"{role.get('name', '—')} (ID: {role.get('id', '—')})" for role in flow["roles"]]
    if not b.professional_role:
        roles = ["⚠️ Не подобраны: на HH профиль не ищется, пока не добавишь роли — /panel → HH → 👔 Роли"]
    warning = _roles_warning(flow.get("roles_source"))
    rows = [[("✅ Добавить", "profile:apply"), ("✖ Отмена", "profile:cancel")]]
    if warning:
        rows.append([("🔁 Подобрать ещё раз", "profile:reroles")])
    render = message.edit_text if edit else message.answer
    sent = await render(f"📋 Профиль: {b.key}\nНазвание: {b.title}\nРоли: {', '.join(roles) or '—'}\n"
                                f"{warning + chr(10) if warning else ''}"
                                f"Направление: {direction_label(flow['data']['direction']) if flow['data'].get('direction') else 'авто'}\n"
                                f"HH: {hh_title or '⚠️ не привязано'}\nФайл: {b.profile}\n"
                                f"CV: data/cv/{b.key}/{flow['cv_name']}",
                                reply_markup=_kb(rows))
    flow["review_id"] = message.message_id if edit else sent.message_id


async def _profile_callback(ctx, cb):
    owner = ctx.notifier.owner_id
    flow = _profile_flow.get(owner)
    if cb.data == "profile:reroles":
        if not flow or flow.get("step") != "review" or flow.get("review_id") != cb.message.message_id:
            await cb.answer("Нет данных онбординга, начни /onboard", show_alert=True)
            return
        flow["_reroles_seq"] = flow.get("_reroles_seq", 0) + 1
        seq = flow["_reroles_seq"]
        await cb.answer("Подбираю роли…")
        try:
            selection = await asyncio.to_thread(select_hh_roles, flow["data"]["target_roles"],
                                                flow["data"]["hh_role_names"], ctx.textgen)
        except Exception as exc:
            _LOG.warning("Failed to retry HH role selection", exc_info=True)
            await cb.message.answer(f"Не удалось подобрать роли: {str(exc)[:200] or type(exc).__name__}. Попробуй ещё раз.")
            return
        if (_profile_flow.get(owner) is not flow or flow.get("step") != "review"
                or flow.get("review_id") != cb.message.message_id or flow.get("_reroles_seq") != seq):
            return
        if flow["roles"] == selection["roles"] and flow.get("roles_source") == selection["source"]:
            await cb.message.answer("Роли не изменились: " + (_roles_warning(selection["source"]) or "подобраны нейросетью"))
            return
        flow.update(roles=selection["roles"], roles_source=selection["source"])
        await _profile_review(ctx, cb.message, flow["hh_title"], edit=True)
        return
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
    if cb.data == "profile:later" and (not flow or flow.get("step") != "hh_title" or
                                       flow.get("prompt_id") != cb.message.message_id):
        await cb.answer("Эта кнопка устарела.", show_alert=True)
        return
    if cb.data in {"profile:apply", "profile:cancel"} and (
            not flow or flow.get("step") != "review" or flow.get("review_id") != cb.message.message_id):
        await cb.answer("Это подтверждение устарело.", show_alert=True)
        return
    if cb.data == "profile:cancel":
        _profile_flow.pop(owner, None)
        await cb.message.edit_text("Добавление профиля отменено.")
    elif cb.data == "profile:later":
        await _profile_review(ctx, cb.message, "")
    elif flow and flow.get("step") == "review":
        cfg = ctx.app.cfg
        if not _profile_allowed(ctx.app.root, cfg.resumes):
            await cb.answer("Добавление профилей недоступно в этом режиме.", show_alert=True)
            return
        try:
            cv_path = cv_target(ctx.app.root, flow["key"], flow["cv_name"])
            b = _binding(flow["key"], flow["data"], flow["roles"], flow["hh_title"],
                         cv_rel_path(ctx.app.root, cv_path))
            path = ctx.app.root / b.profile
            if (any(item.key == b.key for item in cfg.resumes) or path.exists()
                    or _profile_file_taken(ctx.app.root, b.key)
                    or _cv_dir_taken(ctx.app.root, b.key)):
                flow["step"] = "key"
                await cb.message.answer("Ключ или файл уже существует. Введи другой ключ.")
                await cb.answer()
                return
            base_contacts = None
            if not flow["data"].get("contacts"):
                default_profile = None
                if cfg.resumes:
                    profiles = getattr(ctx.app, "profiles", {}) or {}
                    default_profile = profiles.get(getattr(cfg.resumes[0], "key", None))
                if default_profile is None:
                    default_profile = getattr(ctx.app, "profile", None)
                contacts = getattr(default_profile, "contacts", None)
                base_contacts = contacts if isinstance(contacts, dict) and contacts else None
            profile = build_profile_yaml(flow["data"], base_contacts)
            try:
                Profile.model_validate(profile)
            except ValueError as exc:
                raise _InvalidProfileChange from exc
            previous = list(cfg.resumes)
            created_dir = not cv_path.parent.exists()
            created_profile = False
            wrote_cv = False
            save_reached = False
            try:
                with path.open("x", encoding="utf-8") as fh:
                    created_profile = True
                    yaml.safe_dump(profile, fh, allow_unicode=True, sort_keys=False)
                write_cv_atomic(cv_path, flow["cv_bytes"])
                wrote_cv = True
                save_reached = True
                _save_resumes(cfg, [*cfg.resumes, b])
                if not _reload_profiles(ctx):
                    raise _InvalidProfileChange
            except Exception:
                if save_reached:
                    try:
                        _save_resumes(cfg, previous)
                    except Exception as exc:
                        _LOG.warning("Не удалось восстановить список резюме при откате", exc_info=True)
                        raise _IncompleteProfileRollback from exc
                if wrote_cv:
                    try:
                        cv_path.unlink(missing_ok=True)
                    except Exception:
                        _LOG.warning("Не удалось удалить CV при откате", exc_info=True)
                try:
                    if created_dir and cv_path.parent.exists() and not any(cv_path.parent.iterdir()):
                        cv_path.parent.rmdir()
                except Exception:
                    _LOG.warning("Не удалось удалить каталог CV при откате", exc_info=True)
                if created_profile:
                    try:
                        path.unlink(missing_ok=True)
                    except Exception:
                        _LOG.warning("Не удалось удалить профиль при откате", exc_info=True)
                raise
        except _IncompleteProfileRollback:
            await cb.answer("Откат не завершён: профиль мог остаться в настройках; проверь лог.", show_alert=True)
            return
        except _InvalidProfileChange:
            _LOG.warning("Невалидный профиль: добавление отменено", exc_info=True)
            await cb.answer("Файл профиля невалиден — изменение отменено; проверь лог.", show_alert=True)
            return
        except Exception:
            _LOG.warning("Не удалось сохранить профиль", exc_info=True)
            await cb.answer("Не удалось сохранить профиль; проверь лог и файл профиля.", show_alert=True)
            return
        try:
            from core.privacy import refresh_private_values
            refresh_private_values(getattr(ctx, 'textgen', None), [Profile.model_validate(profile)])
        except Exception:
            _LOG.warning("Не удалось обновить защиту контактов профиля")
        _profile_flow.pop(owner, None)
        await cb.message.edit_text("✅ Профиль добавлен.")
    else:
        await cb.answer("Нет активного подтверждения.", show_alert=True)
        return
    await cb.answer()


def apply_onboard(result: dict, out_dir=CONFIG_DIR, cv_path: str = "") -> list[Path]:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    paths = [Path(out_dir) / "profile.local.yaml", Path(out_dir) / "config.local.yaml"]
    config = dict(result["config"])
    if cv_path:
        config["cv_path"] = cv_path
    for path, content in zip(paths, (result["profile"], config), strict=False):
        with path.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(content, fh, allow_unicode=True, sort_keys=False)
    return paths


def summary_text(result: dict, *, multi_profile=False) -> str:
    profile = result.get("profile") or {}
    config = result.get("config") or {}
    keywords = profile.get("filter_keywords") or []
    def items(values):
        return ", ".join(str(value) for value in (values or [])) or "—"
    lines = ["📋 Предложенные настройки", f"Целевая сфера: {profile.get('target_sphere') or '—'}",
             f"Направление: {direction_label(profile['direction']) if profile.get('direction') else 'авто'}",
             f"Целевые роли: {items(profile.get('target_roles'))}",
             f"Целевые домены: {items(profile.get('target_domains'))}",
             f"Ключевые слова: {items(keywords[:12])}"]
    if (config.get("tg_monitor") or {}).get("channels") == []:
        lines.append("Каналы: пусто — после применения подбери /channels")
    roles = result.get("hh_roles") or []
    if roles:
        lines.append("HH — назначенные роли: " + ", ".join(
            f"{role.get('name', '—')} (ID: {role.get('id', '—')})" for role in roles))
    else:
        lines.append("HH — роли не подобраны: добавь /panel → HH → 👔 Роли" if multi_profile
                     else "HH — роли не подобраны: добавь /addrole <слово>")
    warning = _roles_warning(result.get("hh_roles_source"))
    if warning:
        lines.append(warning)
    return "\n".join(lines)


def _keyboard(force=False, source=None):
    action = ("⚠️ Да, перезаписать", "onb:apply_force") if force else ("✅ Применить", "onb:apply")
    rows = [[
        InlineKeyboardButton(text=action[0], callback_data=action[1]),
        InlineKeyboardButton(text="✖ Отмена", callback_data="onb:cancel"),
    ]]
    if _roles_warning(source):
        rows.append([InlineKeyboardButton(text="🔁 Подобрать ещё раз", callback_data="onb:reroles")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _reset_onboard(owner):
    _generation[owner] = _generation.get(owner, 0) + 1
    _awaiting.discard(owner)
    _pending.pop(owner, None)


async def start_onboard(ctx, message):
    owner = ctx.notifier.owner_id
    _reset_onboard(owner)
    _profile_flow.pop(owner, None)
    _awaiting.add(owner)
    await message.answer("Пришли файл резюме (.docx/.pdf/.txt/.md) ОДНИМ сообщением.\n/onboard_cancel — отмена.")


async def setup(ctx) -> None:
    dp, owner, bot, textgen = ctx.notifier.dp, ctx.notifier.owner_id, ctx.notifier.bot, ctx.textgen
    app = ctx.app

    async def profile_cancel(message):
        _profile_flow.pop(owner, None)
        await message.answer("Изменение профиля отменено.")

    async def profile_document(message):
        await _profile_document(ctx, message)

    async def profile_text(message):
        await _profile_text(ctx, message)

    async def profile_callback(cb):
        await _profile_callback(ctx, cb)

    def profile_step(*steps):
        return lambda message: _profile_flow.get(owner, {}).get("step") in steps

    dp.message.register(profile_cancel, Command("addprofile_cancel"), F.from_user.id == owner)
    dp.message.register(profile_document, F.document, F.from_user.id == owner, profile_step("document"))
    dp.message.register(profile_text, F.text & ~F.text.startswith("/"), F.from_user.id == owner,
                        profile_step("key", "hh_title", "profedit_title", "profedit_headline", "profedit_hh"))
    dp.callback_query.register(profile_callback, F.data.startswith("profile:"), F.from_user.id == owner)

    def reset():
        _reset_onboard(owner)

    async def start(message):
        await start_onboard(ctx, message)

    async def cancel(message):
        reset()
        await message.answer("Онбординг отменён.")

    async def on_document(message):
        if owner not in _awaiting:
            return
        document = message.document
        suffix = Path(document.file_name or "").suffix.lower()
        if suffix not in {".docx", ".pdf", ".txt", ".md"}:
            await message.answer("Нужен файл .docx/.pdf/.txt/.md")
            return
        if document.file_size is None or document.file_size > _MAX_SIZE:
            await message.answer("Размер файла неизвестен или превышает 5 МБ. Пришли файл меньшего размера.")
            return
        _awaiting.discard(owner)
        generation = _generation.get(owner, 0)
        await message.answer("⏳ Читаю CV…")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ("cv" + suffix)
                await bot.download(document, destination=path)
                if path.stat().st_size > _MAX_SIZE:
                    raise ValueError("файл превышает 5 МБ")
                cv_bytes = path.read_bytes()
                result = await asyncio.to_thread(onboard, path, CONFIG_DIR, textgen)
        except Exception as exc:
            _LOG.warning("Не удалось обработать CV: %s", exc, exc_info=True)
            if _generation.get(owner, 0) == generation:
                await message.answer(f"Не удалось обработать CV: {str(exc)[:200] or type(exc).__name__}")
            return
        if _generation.get(owner, 0) != generation:
            return
        result["_cv"] = (safe_cv_filename(document.file_name, suffix), cv_bytes)
        _pending[owner] = result
        sent = await message.answer(summary_text(result, multi_profile=bool(app.cfg.resumes)), reply_markup=_keyboard(source=result.get("hh_roles_source")))
        result["_summary_id"] = sent.message_id

    async def on_reroles(cb):
        data = _pending.get(owner)
        if data is None or data.get("_summary_id") != cb.message.message_id:
            await cb.answer("Нет данных онбординга, начни /onboard", show_alert=True)
            return
        generation = _generation.get(owner, 0)
        data["_reroles_seq"] = data.get("_reroles_seq", 0) + 1
        seq = data["_reroles_seq"]
        await cb.answer("Подбираю роли…")
        try:
            selection = await asyncio.to_thread(select_hh_roles, data["profile"]["target_roles"],
                                                data["hh_role_names"], textgen)
        except Exception as exc:
            _LOG.warning("Failed to retry HH role selection", exc_info=True)
            await cb.message.answer(f"Не удалось подобрать роли: {str(exc)[:200] or type(exc).__name__}. Попробуй ещё раз.")
            return
        if (_generation.get(owner, 0) != generation or _pending.get(owner) is not data
                or data.get("_reroles_seq") != seq or data.get("_overwrite_confirmed")):
            return
        if data["hh_roles"] == selection["roles"] and data.get("hh_roles_source") == selection["source"]:
            await cb.message.answer("Роли не изменились: " + (_roles_warning(selection["source"]) or "подобраны нейросетью"))
            return
        data["hh_roles"], data["hh_roles_source"] = selection["roles"], selection["source"]
        data["config"]["resumes"] = build_config_suggestions({}, selection["roles"])["resumes"]
        await cb.message.edit_text(summary_text(data, multi_profile=bool(app.cfg.resumes)), reply_markup=_keyboard(source=selection["source"]))

    async def on_apply(cb):
        data = _pending.get(owner)
        if data is None:
            await cb.answer("Нет данных онбординга, начни /onboard", show_alert=True)
            return
        if cb.data == "onb:apply_force" and not data.get("_overwrite_confirmed"):
            await cb.answer("Сначала подтверди применение", show_alert=True)
            return
        # Переопределение существующего сетапа: локальные файлы ЛИБО активные resumes (у владельца
        # сетап в config.yaml через resumes — profile.local.yaml его перекроет, см. Фазу 2/1).
        would_override = ((CONFIG_DIR / "profile.local.yaml").exists()
                          or (CONFIG_DIR / "config.local.yaml").exists()
                          or bool(getattr(app.cfg, "resumes", None)))
        if would_override and cb.data != "onb:apply_force":
            data["_reroles_seq"] = data.get("_reroles_seq", 0) + 1
            data["_overwrite_confirmed"] = True
            await cb.message.edit_text(
                "⚠️ Применение создаст/перезапишет config/profile.local.yaml и config/config.local.yaml — они "
                "ПЕРЕОПРЕДЕЛЯТ текущий профиль (в т.ч. активные resumes). Точно применить?",
                reply_markup=_keyboard(True))
            await cb.answer()
            return
        try:
            name, contents = data["_cv"]
            cv_path = cv_target(app.root, "local", name)
            try:
                old_files = {p for p in cv_path.parent.iterdir() if p.is_file()} if cv_path.parent.exists() else set()
                old_contents = cv_path.read_bytes() if cv_path in old_files else None
                write_cv_atomic(cv_path, contents)
            except Exception:
                _LOG.warning("Не удалось сохранить CV", exc_info=True)
                raise
            try:
                apply_onboard(data, CONFIG_DIR, cv_rel_path(app.root, cv_path))
            except Exception:
                _LOG.warning("Не удалось применить настройки после сохранения CV", exc_info=True)
                if cv_path in old_files:
                    try:
                        write_cv_atomic(cv_path, old_contents)
                    except Exception:
                        _LOG.warning("Не удалось восстановить прежний CV при откате", exc_info=True)
                else:
                    try:
                        cv_path.unlink(missing_ok=True)
                    except OSError:
                        _LOG.warning("Не удалось удалить новый CV при откате", exc_info=True)
                raise
            for old in old_files - {cv_path}:
                try:
                    old.unlink()
                except OSError:
                    _LOG.warning("Не удалось удалить старый CV: %s", old, exc_info=True)
        except Exception:
            _LOG.exception("Не удалось применить настройки онбординга")
            await cb.answer("Не удалось сохранить настройки; проверь лог.", show_alert=True)
            return
        try:
            from core.privacy import refresh_private_values
            refresh_private_values(getattr(ctx, 'textgen', None), [Profile.model_validate(data.get('profile', {}))])
        except Exception:
            _LOG.warning("Не удалось обновить защиту контактов профиля")
        _pending.pop(owner, None)
        roles_path = "/panel → HH → 👔 Роли" + ("" if app.cfg.resumes else " или /addrole")
        await cb.message.edit_text("✅ Применено: config/profile.local.yaml / config/config.local.yaml. Перезапусти бота "
                                   "(stop_bot.bat → start_bot.bat), чтобы загрузить новый профиль. "
                                   f"Роли HH назначены автоматически — поправить можно в {roles_path}. Каналы подбери командой /channels.")
        await cb.answer()

    async def on_cancel(cb):
        reset()
        await cb.message.edit_text("Онбординг отменён.")
        await cb.answer()

    dp.message.register(start, Command("onboard"), F.from_user.id == owner)
    dp.message.register(cancel, Command("onboard_cancel"), F.from_user.id == owner)
    dp.message.register(on_document, F.document, F.from_user.id == owner)
    dp.callback_query.register(on_apply, F.data.in_({"onb:apply", "onb:apply_force"}), F.from_user.id == owner)
    dp.callback_query.register(on_reroles, F.data == "onb:reroles", F.from_user.id == owner)
    dp.callback_query.register(on_cancel, F.data == "onb:cancel", F.from_user.id == owner)
