"""HH-няня (браузер-версия): читает твою страницу откликов HH и тащит статусы.

Путь API заблокирован (развилка), поэтому через Playwright + залогиненный профиль
.hh_profile читаем hh.ru/applicant/negotiations — ЧТЕНИЕ своих данных, без действий.
Детектит статусы (приглашение/отказ/просмотрено), шлёт алерт и авто-заполняет метрики
исходов (/responded для HH больше не нужен). TG-отклики на HH не отражаются — там ручной.

Браузер под общим _HH_LOCK (не конфликтует со скринингом/откликом/тестом).
"""
from __future__ import annotations

import asyncio

from core.context import AppContext
from part_hh.browser import launch_hh
from part_hh.parser import is_blocked
from part_hh.runner import _HH_LOCK

NEG_URL = "https://hh.ru/applicant/negotiations"

# ключевые слова статуса -> (outcome для метрик, метка для алерта)
_STATUS_MAP = [
    (("приглаш", "собеседован", "интервью", "назначен"), "interview", "📞 Приглашение/интервью"),
    (("отказ", "не подош", "вам отказали", "отклонён", "отклонен"), "reject", "❌ Отказ"),
    (("просмотрен", "рассмотрен", "прочитан", "ответ работодател", "новое сообщени"),
     "reply", "👁 Отклик рассмотрен"),
]
# признак, что элемент — именно отклик (а не рекомендованная вакансия на странице)
_NEG_MARKERS = ("отклик", "приглаш", "отказ", "просмотр", "рассмотр", "сообщени", "резюме")

_EXTRACT_JS = r"""() => {
  const seen = {}; const out = [];
  document.querySelectorAll('a[href*="/vacancy/"]').forEach(a => {
    const m = a.href.match(/\/vacancy\/(\d+)/); if(!m) return;
    const id = m[1]; if (seen[id]) return;
    let box = a.closest('[data-qa]') || a.parentElement;
    for (let i=0;i<5 && box && box.parentElement; i++){
      if ((box.innerText||'').length > 60) break; box = box.parentElement;
    }
    seen[id] = 1;
    out.push({id, title:(a.innerText||'').trim().slice(0,100),
              text:(box ? box.innerText : '').slice(0,500)});
  });
  return out;
}"""


def _classify(text: str):
    t = (text or "").lower()
    for keys, outcome, label in _STATUS_MAP:
        if any(k in t for k in keys):
            return outcome, label
    return None, None


async def run_nanny(ctx: AppContext, announce: bool = False) -> dict:
    """Открыть страницу откликов HH, прочитать статусы, обновить метрики + алерты."""
    nf = ctx.notifier
    async with _HH_LOCK:
        pw = bctx = None
        try:
            pw, bctx = await launch_hh(headless=True)
            page = bctx.pages[0] if bctx.pages else await bctx.new_page()
            await page.goto(NEG_URL, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(2500)
            if await is_blocked(page):
                await nf.send("🧷 HH-няня: HH просит вход/капчу — зайди на hh.ru в браузере профиля.")
                return {"items": 0, "changes": 0, "blocked": True}
            items = await page.evaluate(_EXTRACT_JS)
            negs = [it for it in items
                    if any(kw in (it.get("text", "").lower()) for kw in _NEG_MARKERS)]
            from collections import defaultdict
            groups: dict[str, list[str]] = defaultdict(list)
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
                    groups[label].append(title)
            changes = sum(len(v) for v in groups.values())
            ctx.db.log("hh", "nanny", result="ok", detail=f"negs={len(negs)} changes={changes}")
            # Одно сгруппированное сообщение (а не по штуке на каждый отказ)
            if changes:
                lines = [f"🧷 HH-няня: изменений статуса — {changes} "
                         f"(всего откликов на HH {len(negs)}):"]
                for label in ("📞 Приглашение/интервью", "❌ Отказ", "👁 Отклик рассмотрен"):
                    g = groups.get(label)
                    if g:
                        lines.append(f"\n{label} ({len(g)}):")
                        lines += [f"  • {t[:60]}" for t in g[:15]]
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
        finally:
            try:
                if bctx is not None:
                    await bctx.close()
                if pw is not None:
                    await pw.stop()
            except Exception:
                pass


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
