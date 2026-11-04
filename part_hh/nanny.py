"""HH-няня (браузер-версия): читает твою страницу откликов HH и тащит статусы.

Путь API заблокирован (развилка), поэтому через Playwright + залогиненный профиль
.hh_profile читаем hh.ru/applicant/negotiations — ЧТЕНИЕ своих данных, без действий.
Детектит статусы (приглашение/отказ/просмотрено), шлёт алерт и авто-заполняет метрики
исходов (/responded для HH больше не нужен). TG-отклики на HH не отражаются — там ручной.

Браузер под общим _HH_LOCK (не конфликтует со скринингом/откликом/тестом).
"""
from __future__ import annotations

from core.context import AppContext
from part_hh.block import paused, report_block, report_relogin
from part_hh.browser import hh_page, is_logged_out
from part_hh.parser import is_blocked, is_login_redirect
from part_hh.runner import _HH_LOCK

NEG_URL = "https://hh.ru/applicant/negotiations"

# HH outcome is derived from an exact status badge extracted from one response card.
# Кнопка «Отказаться от отклика» не является бейджем и не классифицируется.
_STATUS_LABELS = {
    "interview": "📞 Приглашение/интервью",
    "reject": "❌ Отказ",
    "reply": "👁 Просмотрен работодателем (HH)",
    "offer": "✅ Выход на работу",
    "pending": "⏳ Ожидание / не просмотрен",
}
_EXPLICIT_STATUSES = {
    "приглашение": "interview",
    "приглашение на собеседование": "interview",
    "собеседование": "interview",
    "выход на работу": "offer",
    "отказ": "reject",
    "работодатель отказал": "reject",
    "работодатель отказал вам": "reject",
    "вам отказали": "reject",
    "вам отказано": "reject",
    "просмотрен": "reply",
    "просмотрено": "reply",
    "просмотрен работодателем": "reply",
    "просмотрено работодателем": "reply",
    "не просмотрен": "pending",
    "не просмотрено": "pending",
    "ожидание": "pending",
}
# Карточка = ТВОЙ отклик (а не рекомендованная вакансия на той же странице), если есть
# кнопки отклика: у рекомендации — «Откликнуться», у отклика — чат/усилить/отзыв/удалить
# («Удалить» есть на КАЖДОЙ карточке отклика, в т.ч. по закрытой вакансии без чата/усиления).
_NEG_MARKERS = ("перейти в чат", "усилить отклик", "оставить отзыв", "удалить")


def _is_application(text: str) -> bool:
    """True, если карточка — твой отклик (кнопки чат/усилить/отзыв), а не рекомендация. Чистая."""
    low = _normalize_text(text)
    return any(m in low for m in _NEG_MARKERS)


def _normalize_text(text: str) -> str:
    """Normalize HH whitespace, including NBSP and narrow NBSP, before matching."""
    return " ".join((text or "").replace("\u00a0", " ").replace("\u202f", " ").split()).casefold()


def _origin_tag(applied_by: str | None) -> str:
    """Пометка происхождения отклика в сводке няни — отклики бота видны особо. Чистая."""
    return " — 🤖 отклик бота" if applied_by == "bot" else " — ручной"

# Locate the nearest response card using its response actions, then extract an exact
# status badge from that card only. Page navigation and neighboring cards must never
# participate in outcome classification.
_EXTRACT_JS = r"""() => {
  const norm = value => (value || '').replace(/[\u00a0\u202f]/g, ' ').replace(/\s+/g, ' ').trim().toLocaleLowerCase('ru');
  const ids = el => new Set([...el.querySelectorAll('a[href*="/vacancy/"]')]
    .map(link => (link.href.match(/\/vacancy\/(\d+)/) || [])[1]).filter(Boolean));
  const actions = ['перейти в чат', 'усилить отклик', 'оставить отзыв', 'удалить'];
  const hasActions = el => actions.some(label => norm(el.innerText).includes(label));
  const statusLabels = new Set([
    'приглашение', 'приглашение на собеседование', 'собеседование', 'выход на работу', 'отказ',
    'работодатель отказал', 'работодатель отказал вам', 'вам отказали', 'вам отказано',
    'просмотрен', 'просмотрено', 'просмотрен работодателем', 'просмотрено работодателем', 'не просмотрен',
    'не просмотрено', 'ожидание'
  ]);
  const seen = {}; const out = [];
  document.querySelectorAll('a[href*="/vacancy/"]').forEach(a => {
    const m = a.href.match(/\/vacancy\/(\d+)/); if(!m) return;
    const id = m[1]; if (seen[id]) return;
    let box = null, node = a;
    for (let i=0;i<12 && node; i++, node=node.parentElement) {
      if (ids(node).size === 1 && hasActions(node)) { box = node; break; }
    }
    if (!box) return;
    seen[id] = 1;
    const status = [...box.querySelectorAll('*')]
      .map(node => norm(node.innerText)).find(value => statusLabels.has(value)) || null;
    out.push({id, title:(a.innerText||'').trim().slice(0,100),
              text:(box.innerText||'').slice(0,1200), status});
  });
  return out;
}"""


def _classify(text: str):
    """Classify one explicit HH status badge, never arbitrary card/page text."""
    outcome = _EXPLICIT_STATUSES.get(_normalize_text(text))
    if outcome:
        return outcome, _STATUS_LABELS[outcome]
    return None, None


async def run_nanny(ctx: AppContext, announce: bool = False) -> dict:
    """Открыть страницу откликов HH, прочитать статусы, обновить метрики + алерты."""
    if paused(ctx):
        return {"items": 0, "changes": 0, "blocked": True}
    nf = ctx.notifier
    async with _HH_LOCK:
        if paused(ctx):
            return {"items": 0, "changes": 0, "blocked": True}
        try:
            async with hh_page() as page:   # launch + гарантированный teardown браузера
                await page.goto(NEG_URL, wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(2500)
                if is_login_redirect(page.url):
                    # Редирект откликов на вход = разлогин (не капча): ловим ДО is_blocked,
                    # иначе ушёл бы совет «реши капчу» вместо «перелогинься».
                    from core.background import mark_progress
                    mark_progress(ctx, "hh_access", "няня: HH разлогинен (редирект на вход)")
                    await report_relogin(ctx)
                    return {"items": 0, "changes": 0, "blocked": True}
                if await is_blocked(page):
                    from core.background import mark_progress
                    mark_progress(ctx, "hh_access", "няня: HH просит вход/капчу")
                    await report_block(ctx)
                    return {"items": 0, "changes": 0, "blocked": True}
                if await is_logged_out(page):
                    from core.background import mark_progress
                    mark_progress(ctx, "hh_access", "няня: HH разлогинен")
                    await report_relogin(ctx)
                    return {"items": 0, "changes": 0, "blocked": True}
                items = await page.evaluate(_EXTRACT_JS)
                from core.background import mark_progress
                mark_progress(ctx, "hh_access", "няня: страница откликов доступна")
                negs = [it for it in items if _is_application(it.get("text", ""))]
                from collections import defaultdict
                groups: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
                for it in negs:
                    vid, title = it["id"], it["title"]
                    # это отклик -> фиксируем как «отправлен» (в т.ч. ручные), для воронки
                    ctx.db.add_hh(vid, title, "", f"https://hh.ru/vacancy/{vid}", status="sent")
                    ctx.db.mark_applied(vid)
                    outcome, label = _classify(it.get("status") or "")
                    if not outcome:
                        continue
                    row = ctx.db.hh_get(vid)
                    prev = (row["outcome"] if row and "outcome" in row.keys() else None)
                    stored_outcome = None if outcome == "pending" else outcome
                    if stored_outcome != prev:   # только изменения, подтверждённые бейджем карточки
                        if stored_outcome is None:
                            ctx.db.clear_hh_outcome(vid)
                        else:
                            ctx.db.mark_outcome(vid, stored_outcome)
                        origin = row["applied_by"] if row and "applied_by" in row.keys() else None
                        groups[label].append((title, origin))
                changes = sum(len(v) for v in groups.values())
                ctx.db.log("hh", "nanny", result="ok", detail=f"negs={len(negs)} changes={changes}")
                # Одно сгруппированное сообщение (а не по штуке на каждый отказ)
                if changes:
                    lines = [f"🧷 HH-няня: изменений статуса — {changes} "
                             f"(всего откликов на HH {len(negs)}):"]
                    for label in ("📞 Приглашение/интервью", "❌ Отказ", "👁 Просмотрен работодателем (HH)",
                                  "✅ Выход на работу", "⏳ Ожидание / не просмотрен"):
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
    from core.background import background_sleep, mark_progress
    await background_sleep(ctx, "hh_nanny", 300, "стартовая пауза")
    while True:
        cfg = ctx.app.cfg.hh
        reason = ("выключена" if not getattr(cfg, "nanny_enabled", False) else
                  "мониторинг на паузе" if not ctx.monitoring_active else
                  "HH занят" if ctx.hh_running else "интервал между проверками")
        try:
            mark_progress(ctx, "hh_nanny", "проверка условий")
            if not paused(ctx) and getattr(cfg, "nanny_enabled", False) and ctx.monitoring_active \
                    and not ctx.hh_running:
                mark_progress(ctx, "hh_nanny", "чтение статусов HH")
                result = await run_nanny(ctx)
                if result.get("blocked"):
                    reason = "HH просит вход/капчу"
                elif result.get("error"):
                    reason = "ошибка последней проверки HH"
        except Exception as exc:
            mark_progress(ctx, "hh_nanny", "ошибка цикла", error=type(exc).__name__)
            reason = "пауза после ошибки"
            ctx.log.exception("[nanny] loop")
        hours = max(1, getattr(ctx.app.cfg.hh, "nanny_every_hours", 4))
        await background_sleep(ctx, "hh_nanny", hours * 3600, reason)
