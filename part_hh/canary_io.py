"""Read-only HH page inspection and daily canary scheduling."""
import asyncio
import json
import random
import shutil
from datetime import datetime, timedelta

from core.background import background_sleep, mark_progress
from core.config import PROJECT_ROOT
from core.timeutils import tz_of
from part_hh import block, browser, canary, parser, runner

SNAPSHOT_ROOT = PROJECT_ROOT / 'data' / 'hh_snapshots'
_sleep = asyncio.sleep


def _inconclusive(kind, code, reason):
    return canary.PageVerdict(kind, 'inconclusive', (), reason, code)


async def _send(ctx, text, **kwargs):
    try:
        await ctx.notifier.send(text, **kwargs)
    except Exception:
        ctx.log.warning('HH canary: notification failed', exc_info=True)


async def _handle_report(ctx, report, *, manual=False, notify_inconclusive=False):
    if report.status == 'ok':
        pause = ctx.db.get_meta('hh_markup_broken')
        source = ctx.db.get_meta('hh_markup_broken_source')
        if manual:
            message = canary.format_ok(report)
            if pause:
                message += '\nАвто-отклик на паузе — сними кнопкой или /hh_on.'
                if source == 'modal':
                    message += ('\nПауза из-за формы отклика (поле письма) — канарейка её не проверяет; '
                                'проверь отклик вручную и сними паузу кнопкой.')
            await _send(ctx, message, **({'reply_markup': block.markup_resume_keyboard()} if pause else {}))
        elif (pause and source == 'canary'
              and ctx.db.get_meta('hh_markup_recovered_notified') != pause):
            try:
                await ctx.notifier.send(canary.format_recovered(), reply_markup=block.markup_resume_keyboard())
                ctx.db.set_meta('hh_markup_recovered_notified', pause)
            except Exception:
                ctx.log.warning('HH canary: notification failed', exc_info=True)
        else:
            ctx.log.info('HH canary: markup OK')
    elif report.status == 'inconclusive':
        message = canary.format_inconclusive(report)
        ctx.log.warning('%s', message)
        if manual or (notify_inconclusive and _should_notify(report)):
            await _send(ctx, message)


def _only_reason(report, code):
    inconclusive = [v for v in report.verdicts if v.status == 'inconclusive']
    return bool(inconclusive) and all(v.code == code for v in inconclusive)


def _should_notify(report):
    return not _only_reason(report, 'paused')


async def run_canary(ctx, *, manual: bool = False, retry: bool = False) -> canary.CanaryReport:
    verdicts = []
    stamp = 'canary_' + canary.run_stamp(datetime.now(tz_of(ctx.app.cfg)))
    folder = SNAPSHOT_ROOT / stamp
    snapshot_rel = f'data/hh_snapshots/{stamp}'
    if block.paused(ctx):
        verdicts.append(_inconclusive('vacancy', 'paused', 'HH на паузе (капча/разлогин)'))
    elif ctx.hh_running or runner._HH_LOCK.locked():
        verdicts.append(_inconclusive('vacancy', 'busy', 'HH занят'))
    else:
        try:
            async with runner._guarded_page(ctx) as page:
                base = ctx.app.cfg.hh.base_url.rstrip('/')
                candidates = [str(v) for v in ctx.db.hh_canary_candidates(limit=3) if str(v).isascii() and str(v).isdigit()]
                opened = 0
                stopped = False

                async def inspect(kind, url, filename):
                    nonlocal opened, stopped
                    if opened:
                        await _sleep(random.uniform(20, 60))
                    opened += 1
                    try:
                        resp = await page.goto(url, wait_until='domcontentloaded', timeout=60000)
                        await page.wait_for_timeout(random.randint(1800, 3000))
                        status = resp.status if resp else None
                        try:
                            folder.mkdir(parents=True, exist_ok=True)
                            (folder / filename).write_text(await page.content(), encoding='utf-8')
                        except Exception:
                            ctx.log.warning('HH canary: snapshot failed', exc_info=True)
                        if parser.is_login_redirect(page.url):
                            await block.report_relogin(ctx)
                            stopped = True
                            return _inconclusive(kind, 'relogin', 'разлогин')
                        state = await parser.is_blocked(page)
                        if state is True:
                            await block.report_block(ctx)
                            stopped = True
                            return _inconclusive(kind, 'blocked', 'капча/блок')
                        if state is None:
                            stopped = True
                            return _inconclusive(kind, 'error', 'не удалось проверить блок')
                        if await browser.is_logged_out(page):
                            await block.report_relogin(ctx)
                            stopped = True
                            return _inconclusive(kind, 'relogin', 'разлогин')
                        markers = (*canary.MARKERS[kind], canary.APPLICANT_MENU)
                        counts = {m.key: await page.locator(m.selector).count() for m in markers}
                        not_found = archived = already = False
                        if kind == 'vacancy':
                            body = await page.locator('body').inner_text()
                            not_found, archived = canary.vacancy_page_flags(body)
                            again = await page.locator("[data-qa='vacancy-response-link-top-again']").count()
                            already = bool(again and not counts['respond_button'])
                        expect_items = True
                        if kind == 'negotiations':
                            expect_items = ctx.db.hh_has_sent()
                        elif kind == 'resumes':
                            try:
                                cached_ids = json.loads(ctx.db.get_meta('hh_resume_ids') or '{}')
                            except (ValueError, TypeError):
                                ctx.log.warning('HH canary: invalid cached resume IDs', exc_info=True)
                                cached_ids = {}
                            expect_items = bool(cached_ids or any(binding.hh_id for binding in ctx.app.cfg.resumes))
                        return canary.evaluate(canary.PageFacts(kind, counts, status, not_found, archived, already,
                                                               expect_items=expect_items))
                    except Exception as exc:
                        ctx.log.warning('HH canary: page inspection failed', exc_info=True)
                        return _inconclusive(kind, 'error', type(exc).__name__)

                vacancy = _inconclusive('vacancy', 'no_candidates', 'нет вакансий-кандидатов в БД')
                confirmation = False
                for index, vac_id in enumerate(candidates):
                    if index >= 2 and not confirmation:
                        break
                    vacancy = await inspect('vacancy', f'{base}/vacancy/{vac_id}', f'vacancy_{vac_id}.html')
                    if vacancy.status == 'broken' and tuple(m.key for m in vacancy.missing) == ('respond_button',):
                        if confirmation:
                            break
                        confirmation = True
                        if index + 1 == len(candidates):
                            vacancy = _inconclusive('vacancy', 'respond_unconfirmed', 'кнопка не найдена на единственной вакансии — нужна вторая для подтверждения')
                            break
                        continue
                    if stopped or vacancy.status != 'inconclusive' or vacancy.code != 'vacancy_unavailable':
                        break
                    if confirmation:
                        vacancy = _inconclusive('vacancy', 'respond_unconfirmed', 'кнопка не найдена на единственной вакансии — нужна вторая для подтверждения')
                        break
                verdicts.append(vacancy)
                for kind in ('negotiations', 'resumes'):
                    if stopped:
                        verdicts.append(_inconclusive(kind, 'stopped', 'проверка остановлена'))
                    else:
                        verdicts.append(await inspect(kind, f'{base}/applicant/{kind}', f'{kind}.html'))
                report = canary.CanaryReport(tuple(verdicts))
                if report.status == 'broken':
                    already_paused = block.markup_paused(ctx)
                    alert = canary.format_broken_alert(report, snapshot_rel)
                    await block.report_markup_broken(ctx, text=alert, source='canary')
                    if manual and already_paused:
                        await _send(ctx, alert, reply_markup=block.markup_resume_keyboard())
        except runner.HHPaused:
            verdicts.append(_inconclusive('vacancy', 'paused', 'HH на паузе (капча/разлогин)'))
        except Exception as exc:
            ctx.log.warning('HH canary: browser failed', exc_info=True)
            verdicts.append(_inconclusive('vacancy', 'error', type(exc).__name__))
    try:
        if SNAPSHOT_ROOT.exists():
            dirs = [p.name for p in SNAPSHOT_ROOT.iterdir() if p.is_dir() and not p.is_symlink()]
            for name in canary.runs_to_delete(dirs, ctx.app.cfg.hh.canary_keep_runs):
                shutil.rmtree(SNAPSHOT_ROOT / name)
    except Exception:
        ctx.log.warning('HH canary: snapshot rotation failed', exc_info=True)
    report = canary.CanaryReport(tuple(verdicts))
    ctx.db.log('hh', 'canary', result=report.status)
    await _handle_report(ctx, report, manual=manual, notify_inconclusive=retry)
    return report


async def canary_loop(ctx):
    rng = random.Random()
    while True:
        cfg = ctx.app.cfg
        if not cfg.hh.canary_enabled:
            await background_sleep(ctx, 'hh_canary', 1800, 'выключено')
            continue
        now = datetime.now(tz_of(cfg))
        target = canary.pick_run_time(now, ctx.db.get_meta('hh_canary_last_date'), cfg.hh.canary_hours, rng)
        while cfg.hh.canary_enabled and (target - datetime.now(tz_of(cfg))).total_seconds() > 0:
            seconds = (target - datetime.now(tz_of(cfg))).total_seconds()
            await background_sleep(ctx, 'hh_canary', min(1800, max(0, seconds)), 'ожидание')
            cfg = ctx.app.cfg
        if not cfg.hh.canary_enabled:
            continue
        now = datetime.now(tz_of(cfg))
        if now.date() != target.date() or now >= target + timedelta(minutes=10):
            ctx.log.info('HH canary: missed slot, rescheduling')
            continue
        today = now.date().isoformat()
        ctx.db.set_meta('hh_canary_last_date', today)
        if not ctx.monitoring_active:
            ctx.log.info('HH canary: monitoring inactive, skipping today')
        else:
            mark_progress(ctx, 'hh_canary', 'проверка')
            report = await run_canary(ctx)
            busy_all_day = _only_reason(report, 'busy')
            now = datetime.now(tz_of(cfg))
            end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=cfg.hh.canary_hours[1])
            retried = False
            while canary.should_retry(report.status):
                busy = _only_reason(report, 'busy')
                if not busy and retried:
                    break
                retry_at = datetime.now(tz_of(cfg)) + timedelta(minutes=rng.uniform(8, 15) if busy else rng.uniform(60, 120))
                if retry_at >= end:
                    if not busy and _should_notify(report):
                        await _send(ctx, canary.format_inconclusive(report))
                    elif busy_all_day:
                        await _send(ctx, 'ℹ️ Канарейка HH: сегодня не запустилась — HH был занят весь день. Проверю завтра.')
                    break
                while cfg.hh.canary_enabled and ctx.monitoring_active and (retry_at - datetime.now(tz_of(cfg))).total_seconds() > 0:
                    await background_sleep(ctx, 'hh_canary', min(1800, max(0, (retry_at - datetime.now(tz_of(cfg))).total_seconds())), 'повтор')
                    cfg = ctx.app.cfg
                if (cfg.hh.canary_enabled and ctx.monitoring_active
                        and datetime.now(tz_of(cfg)) < end
                        and datetime.now(tz_of(cfg)).date().isoformat() == today):
                    if not busy:
                        retried = True
                    report = await run_canary(ctx, retry=False)
                    busy_all_day = busy_all_day and _only_reason(report, 'busy')
                else:
                    if not busy and _should_notify(report):
                        await _send(ctx, canary.format_inconclusive(report))
                    elif busy_all_day and cfg.hh.canary_enabled and ctx.monitoring_active:
                        await _send(ctx, 'ℹ️ Канарейка HH: сегодня не запустилась — HH был занят весь день. Проверю завтра.')
                    break
            if retried and report.status == 'inconclusive' and not _only_reason(report, 'busy') and _should_notify(report):
                await _send(ctx, canary.format_inconclusive(report))
