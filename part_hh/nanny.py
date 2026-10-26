"""HH-няня (браузер-версия): читает твою страницу откликов HH и тащит статусы.

Путь API заблокирован (развилка), поэтому через Playwright + залогиненный профиль
.hh_profile читаем hh.ru/applicant/negotiations — ЧТЕНИЕ своих данных, без действий.
Детектит статусы (приглашение/отказ/просмотрено), шлёт алерт и авто-заполняет метрики
исходов (/responded для HH больше не нужен). TG-отклики на HH не отражаются — там ручной.

Браузер под общим _HH_LOCK (не конфликтует со скринингом/откликом/тестом).
"""
from __future__ import annotations

import asyncio
import re

from core.context import AppContext
from part_hh.browser import hh_page
from part_hh.parser import is_blocked
from part_hh.runner import _HH_LOCK

NEG_URL = "https://hh.ru/applicant/negotiations"

# Статусы читаем точными регэкспами, а не голой подстрокой.
# КРИТИЧНО: не путать «Отказаться от отклика» (кнопка отзыва СВОЕГО отклика, есть
# почти на каждом активном) с «Отказ» работодателя. Поэтому reject требует либо
# явного адресата («вам/работодатель отказал»), либо отдельного слова «Отказ»
# (\b-границы: в «Отказаться» границы нет → не матчит).
_INVITE_RE = re.compile(r"приглашени|пригласил|собеседовани|\bинтервью\b|назначен[оа]\s+встреч", re.I)
_REJECT_RE = re.compile(r"вам\s+отказал|вам\s+отказано|отказ\s+работодател|"
                        r"работодатель\s+отказал|ваш\s+отклик\s+отклон|\bотказ\b", re.I)
# reply требует «Просмотрено», но НЕ «Не просмотрено» (тоже содержит подстроку).
_REPLY_RE = re.compile(r"(?<!не )просмотрен|ваш\s+отклик\s+рассмотрен|"
                       r"ответ\s+работодател|новое\s+сообщени", re.I)
_STATUS = [("interview", _INVITE_RE, "📞 Приглашение/интервью"),
           ("reject", _REJECT_RE, "❌ Отказ"),
           ("reply", _REPLY_RE, "👁 Просмотрен работодателем (HH)")]
# Карточка = ТВОЙ отклик (а не рекомендованная вакансия на той же странице), если есть
# кнопки отклика: у рекомендации — «Откликнуться», у отклика — чат/усилить/отзыв/удалить
# («Удалить» есть на КАЖДОЙ карточке отклика, в т.ч. по закрытой вакансии без чата/усиления).
_NEG_MARKERS = ("перейти в чат", "усилить отклик", "оставить отзыв", "удалить")


def _is_application(text: str) -> bool:
    """True, если карточка — твой отклик (кнопки чат/усилить/отзыв), а не рекомендация. Чистая."""
    low = (text or "").lower()
    return any(m in low for m in _NEG_MARKERS)


def _origin_tag(applied_by: str | None) -> str:
    """Пометка происхождения отклика в сводке няни — отклики бота видны особо. Чистая."""
    return " — 🤖 отклик бота" if applied_by == "bot" else " — ручной"

# Карточка целиком = МАКСИМАЛЬНЫЙ предок ссылки вакансии, всё ещё содержащий ровно ОДНУ
# ссылку на вакансию. Статус-бейдж («Отказ»/«Приглашение») — отдельный <span>-сосед
# контент-блока, присоединяется только на уровне корня карточки; порог по длине его
# обрезал (контент-блок сам >220) → няня не видела «Отказ» (B30). Рост до корня его включает,
# но НЕ склеивает соседей (на их уровне ссылок уже >1 — останавливаемся).
_EXTRACT_JS = r"""() => {
  const nlinks = el => el ? el.querySelectorAll('a[href*="/vacancy/"]').length : 0;
  const seen = {}; const out = [];
  document.querySelectorAll('a[href*="/vacancy/"]').forEach(a => {
    const m = a.href.match(/\/vacancy\/(\d+)/); if(!m) return;
    const id = m[1]; if (seen[id]) return;
    let box = a;
    for (let i=0;i<12 && box.parentElement && nlinks(box.parentElement) <= 1; i++){
      box = box.parentElement;
    }
    seen[id] = 1;
    out.push({id, title:(a.innerText||'').trim().slice(0,100),
              text:(box.innerText||'').slice(0,800)});
  });
  return out;
}"""


def _classify(text: str):
    t = text or ""
    for outcome, rx, label in _STATUS:
        if rx.search(t):
            return outcome, label
    return None, None


async def run_nanny(ctx: AppContext, announce: bool = False) -> dict:
    """Открыть страницу откликов HH, прочитать статусы, обновить метрики + алерты."""
    nf = ctx.notifier
    async with _HH_LOCK:
        try:
            async with hh_page() as page:   # launch + гарантированный teardown браузера
                await page.goto(NEG_URL, wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(2500)
                if await is_blocked(page):
                    await nf.send("🧷 HH-няня: HH просит вход/капчу — зайди на hh.ru в браузере профиля.")
                    return {"items": 0, "changes": 0, "blocked": True}
                items = await page.evaluate(_EXTRACT_JS)
                negs = [it for it in items if _is_application(it.get("text", ""))]
                from collections import defaultdict
                groups: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
                for it in negs:
                    vid, title = it["id"], it["title"]
                    # это отклик -> фиксируем как «отправлен» (в т.ч. ручные), для воронки
                    ctx.db.add_hh(vid, title, "", f"https://hh.ru/vacancy/{vid}", status="sent")
                    ctx.db.mark_applied(vid)
                    outcome, label = _classify(it["text"])
                    if not outcome:
                        continue
                    row = ctx.db.hh_get(vid)
                    prev = (row["outcome"] if row and "outcome" in row.keys() else None)
                    if outcome != prev:   # только НОВЫЕ изменения статуса
                        ctx.db.mark_outcome(vid, outcome)
                        origin = row["applied_by"] if row and "applied_by" in row.keys() else None
                        groups[label].append((title, origin))
                changes = sum(len(v) for v in groups.values())
                ctx.db.log("hh", "nanny", result="ok", detail=f"negs={len(negs)} changes={changes}")
                # Одно сгруппированное сообщение (а не по штуке на каждый отказ)
                if changes:
                    lines = [f"🧷 HH-няня: изменений статуса — {changes} "
                             f"(всего откликов на HH {len(negs)}):"]
                    for label in ("📞 Приглашение/интервью", "❌ Отказ", "👁 Просмотрен работодателем (HH)"):
                        g = groups.get(label)
                        if g:
                            lines.append(f"\n{label} ({len(g)}):")
                            lines += [f"  • {t[:55]}{_origin_tag(o)}" for t, o in g[:15]]
                            if len(g) > 15:
                                lines.append(f"  …и ещё {len(g) - 15}")
                    await nf.send("\n".join(lines))
                elif announce:
                    await nf.send(f"🧷 HH-няня: откликов на HH {len(negs)}, новых изменений нет.")
                return {"items": len(negs), "changes": changes, "blocked": False}
        except Exception as e:
            ctx.log.exception("[nanny]")
            await nf.send(f"🧷 HH-няня: ошибка — {e}")
            return {"items": 0, "changes": 0, "error": str(e)}


async def nanny_loop(ctx: AppContext) -> None:
    """Фоновая HH-няня: раз в nanny_every_hours читает статусы откликов."""
    await asyncio.sleep(300)   # дать старту устояться
    while True:
        cfg = ctx.app.cfg.hh
        try:
            if getattr(cfg, "nanny_enabled", False) and ctx.monitoring_active \
                    and not ctx.hh_running:
                await run_nanny(ctx)
        except Exception:
            ctx.log.exception("[nanny] loop")
        hours = max(1, getattr(ctx.app.cfg.hh, "nanny_every_hours", 4))
        await asyncio.sleep(hours * 3600)
