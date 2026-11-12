"""Manual smoke orchestration; all vacancies pass through monitor ingestion."""
import asyncio
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

from aiogram.filters import Command

from core.config import LettersCfg
from core.cv_store import cv_path_allowed
from core.scoring import best_key_from_scores, effective_cv_path, profile_for_vacancy
from core.scoring_v2_shadow_io import breakdown_text
from core.text_gen import pick_variant
from part_tg_monitor.smoke import (
    FIXTURES,
    CheckResult,
    FixtureResult,
    check_draft,
    check_pipeline,
    check_v2,
    render_report,
)

_SMOKE_LOCK = asyncio.Lock()
_SMOKE_TASKS = set()


async def run_smoke(ctx):
    if _SMOKE_LOCK.locked():
        await ctx.notifier.send('Смоук уже идёт')
        return
    async with _SMOKE_LOCK:
        try:
            from part_tg_monitor import _process_message

            deleted = ctx.db.delete_test_tg_vacancies()
            await ctx.notifier.send(f'🧪 Смоук: прогоняю {len(FIXTURES)} тестовых вакансий (удалено прошлых: {deleted})…')
            results = []
            base = time.time_ns() // 1000
            for index, fixture in enumerate(FIXTURES, 1):
                info = {}
                result = FixtureResult(fixture)
                try:
                    msg = SimpleNamespace(message=fixture.text, id=base + index, date=datetime.now(UTC), entities=None)
                    result.delivered = await _process_message(
                        ctx, None, None, set(), SimpleNamespace(id='🧪smoke'), msg,
                        is_test=True, smoke_title=f'🧪 СМОУК — тестовая вакансия {index}/{len(FIXTURES)}: {fixture.title}',
                        smoke_info=info)
                    row = ctx.db.get_tg_vacancy(info['vac_id']) if 'vac_id' in info else None
                    if row:
                        result.score = row['match_score']
                        result.raw_score = info.get('raw_score')
                        if not result.delivered:
                            status = row['status']
                            result.detail = ('LLM сбой' if row['relevance'] == 'error' else
                                             f"{row['relevance']}: {info.get('reason') or ''}" if row['relevance'] not in ('relevant', 'maybe') else
                                             f"low_match (сырой {info.get('gate_raw_score')})" if status == 'low_match' else
                                             'duplicate' if status == 'duplicate' else 'ошибка отправки')
                    else:
                        result.detail = 'запись не создана'
                    penalty = getattr(ctx.app.cfg.general, 'relocation_penalty', 15)
                    result.checks.extend(check_pipeline(fixture, row, info=info, penalty=penalty))
                    if result.delivered:
                        # v2 — отдельный блок отчёта: сбой проверки не трогает старые проверки и другие фикстуры.
                        try:
                            v2 = info.get('v2')
                            breakdown = breakdown_text(ctx, 'tg', info['vac_id']) if v2 is not None else None
                            result.v2_checks = check_v2(
                                fixture, v2, card_line=info.get('v2_line') is True,
                                buttons=info.get('v2_buttons', ()), breakdown=breakdown,
                                reason=info.get('v2_reason', ''))
                        except Exception:
                            ctx.log.warning('[smoke] v2 check failed for %s', fixture.key, exc_info=True)
                            result.v2_checks = [CheckResult('v2: ошибка проверки', False)]
                    if fixture.key in ('code_phrase', 'relocation', 'plain_remote'):
                        cv_exists = False
                        try:
                            if row is None or ctx.textgen is None:
                                raise ValueError('vacancy or text generator unavailable')
                            profile = profile_for_vacancy(ctx, row, '[smoke]')
                            letters = getattr(ctx.app.cfg, 'letters', None) or LettersCfg()
                            variant = pick_variant(letters.variant_mode, letters.voice_share)
                            scores = json.loads(row['match_scores'] or '{}')
                            key = best_key_from_scores(scores)
                            cv = effective_cv_path(ctx, key)
                            try:
                                path = cv_path_allowed(ctx.app.root, cv) if cv else None
                                cv_exists = bool(path and path.is_file())
                            except (OSError, RuntimeError):
                                ctx.log.warning('[smoke] CV path check failed', exc_info=True)
                            draft = await asyncio.to_thread(ctx.textgen.outreach, fixture.text, profile,
                                                            with_signature=False, variant=variant, has_cv=cv_exists)
                            result.checks.extend(check_draft(fixture, draft, contacts=getattr(profile, 'contacts', {}),
                                                             cv_exists=cv_exists))
                        except Exception:
                            ctx.log.warning('[smoke] draft generation/check failed for %s', fixture.key, exc_info=True)
                            result.checks.extend(check_draft(fixture, None, cv_exists=cv_exists))
                except Exception:
                    ctx.log.exception('[smoke] fixture failed: %s', fixture.key)
                    result.detail = 'ошибка обработки'
                    result.checks.append(CheckResult('обработка вакансии', False))
                results.append(result)
            await ctx.notifier.send(render_report(results))
        except Exception as exc:
            ctx.log.exception('[smoke] run failed')
            try:
                await ctx.notifier.send(f'🧪 Смоук прервался: {type(exc).__name__} — см. лог')
            except Exception:
                ctx.log.warning('[smoke] failed to send interruption notice', exc_info=True)


def register_smoke(ctx):
    async def on_smoke(_message):
        if _SMOKE_LOCK.locked() or _SMOKE_TASKS:
            await ctx.notifier.send('Смоук уже идёт')
            return
        task = asyncio.create_task(run_smoke(ctx))
        _SMOKE_TASKS.add(task)
        def finished(done):
            _SMOKE_TASKS.discard(done)
            if not done.cancelled() and done.exception() is not None:
                ctx.log.error('[smoke] run failed', exc_info=(type(done.exception()), done.exception(), done.exception().__traceback__))
        task.add_done_callback(finished)
    ctx.notifier.dp.message.register(on_smoke, Command('smoke'))
