"""Read-only Telegram dialog scanner; message contents only leave for classification."""
import asyncio
import random
from datetime import UTC, timedelta

from core.config import TgRepliesCfg
from core.flood import flood_seconds, in_flood_backoff, set_flood_backoff
from part_tg_outreach.locks import send_lock
from part_tg_outreach.replies import (
    Msg,
    build_classify_prompt,
    merge_outcome,
    parse_classification,
    plan_dialog,
    to_utc,
)
from part_tg_outreach.routing import contact_key, target_username

_lock = asyncio.Lock()


def replies_config(cfg):
    return getattr(cfg.tg_outreach, "replies", None) or TgRepliesCfg()


async def scan_replies(ctx, announce: bool = False) -> dict:
    async with _lock:
        cfg = replies_config(ctx.app.cfg)
        client = ctx.tg_client
        if not cfg.enabled:
            return {'skipped': 'disabled'}
        if client is None or not client.is_connected():
            return {'skipped': 'disconnected'}
        if in_flood_backoff(ctx):
            return {'skipped': 'flood_backoff'}
        if not ctx.monitoring_active:
            return {'skipped': 'monitoring_inactive'}
        rows = ctx.db.tg_reply_candidates()
        contacts = {}
        for row in rows:
            username = target_username(row['recruiter_contact'], row['sender_username'])
            if username:
                contacts.setdefault(contact_key(username), []).append(row)
        result = {'dialogs': 0, 'manual': 0, 'outcomes': 0}
        changes = []
        if contacts:
            earliest = min(to_utc(row['created_at']) for group in contacts.values() for row in group)
            earliest -= timedelta(hours=cfg.pre_ingest_grace_hours)
            try:
                async for dialog in client.iter_dialogs(limit=cfg.dialogs_limit):
                    entity = dialog.entity
                    if not dialog.is_user or getattr(entity, 'bot', False) or getattr(entity, 'is_self', False):
                        continue
                    usernames = [getattr(entity, 'username', None)] + [
                        getattr(item, 'username', None) for item in (getattr(entity, 'usernames', None) or [])]
                    keys = {contact_key(name) for name in usernames if name}
                    matched = {row['id']: row for key in keys for row in contacts.get(key, [])}
                    if not matched:
                        continue
                    if result['dialogs']:
                        await asyncio.sleep(random.uniform(*cfg.delay_seconds))
                    result['dialogs'] += 1
                    peer_id = entity.id
                    username = next((name for name in usernames if name and contact_key(name) in contacts), str(peer_id))
                    try:
                        cursor_key = f'tg_replies_cursor:{peer_id}'
                        failures_key = f'tg_replies_failures:{peer_id}'
                        failures = int(ctx.db.get_meta(failures_key) or 0)
                        cursor = int(ctx.db.get_meta(cursor_key) or 0)
                        current_value = ctx.db.get_meta(f'tg_replies_current:{peer_id}')
                        known = int(current_value) if current_value else None
                        if known not in matched:
                            known = None
                        messages = []
                        async for msg in client.iter_messages(entity, min_id=cursor, reverse=True,
                                                              offset_date=earliest, limit=cfg.messages_per_dialog):
                            at = msg.date
                            if at.tzinfo is None:
                                at = at.replace(tzinfo=UTC)
                            messages.append(Msg(msg.id, at.astimezone(UTC).isoformat(), bool(msg.out), msg.message or '',
                                                media=getattr(msg, 'media', None) is not None,
                                                service=getattr(msg, 'action', None) is not None))
                        last_in_ids = ctx.db.tg_thread_last_in_ids(peer_id)
                        plan = plan_dialog(messages, [(r['id'], r['created_at']) for r in matched.values()],
                                           {r['id'] for r in matched.values() if r['outreach_status'] == 'sent'},
                                           known, cfg.pre_ingest_grace_hours, last_in_ids)
                        async with send_lock:
                            for vac_id, at in plan.manual_applied.items():
                                current_row = ctx.db.get_tg_vacancy(vac_id)
                                if current_row is not None and current_row['outreach_status'] != 'sent':
                                    if ctx.db.tg_mark_applied_manual(vac_id, at):
                                        result['manual'] += 1
                        for vac_id, msg in plan.first_out.items():
                            ctx.db.tg_thread_upsert(peer_id, username, vac_id, first_out_msg_id=msg.id, first_out_at=msg.at_iso)
                        failed = False
                        classification_failed = False
                        for vac_id, incoming in plan.incoming.items():
                            if incoming.interview_link:
                                cls = 'interview'
                            elif not incoming.texts or ctx.textgen is None:
                                cls = 'reply'
                            else:
                                try:
                                    raw = await asyncio.to_thread(ctx.textgen.classify_short, build_classify_prompt(incoming.texts))
                                    cls = parse_classification(raw)
                                except Exception as exc:
                                    ctx.log.warning('[tg_replies] classification failed peer=%s vacancy=%s error=%s',
                                                    peer_id, vac_id, type(exc).__name__)
                                    cls = None
                                if cls is None:
                                    classification_failed = True
                                    if failures >= cfg.max_classify_failures:
                                        ctx.log.warning('[tg_replies] classification fallback peer=%s vacancy=%s', peer_id, vac_id)
                                        cls = 'reply'
                                    else:
                                        ctx.log.warning('[tg_replies] classification unavailable peer=%s vacancy=%s', peer_id, vac_id)
                                        failed = True
                                        continue
                            prev = matched[vac_id]['outcome']
                            new = merge_outcome(prev, cls)
                            if new:
                                updated = ctx.db.tg_set_outcome_if(vac_id, new, prev)
                                if not updated:
                                    current_row = ctx.db.get_tg_vacancy(vac_id)
                                    if current_row is None:
                                        failed = True
                                        ctx.log.warning('[tg_replies] vacancy missing after outcome conflict peer=%s vacancy=%s', peer_id, vac_id)
                                        continue
                                    prev = current_row['outcome']
                                    new = merge_outcome(prev, cls)
                                    if new:
                                        updated = ctx.db.tg_set_outcome_if(vac_id, new, prev)
                                        if not updated:
                                            failed = True
                                            ctx.log.warning('[tg_replies] outcome conflict peer=%s vacancy=%s', peer_id, vac_id)
                                            continue
                                if new and updated:
                                    result['outcomes'] += 1
                                    changes.append((new, username, vac_id))
                            ctx.db.tg_thread_upsert(peer_id, username, vac_id, last_in_msg_id=incoming.last_id,
                                                    last_in_at=incoming.last_at, last_class=cls)
                        if classification_failed:
                            ctx.db.set_meta(failures_key, str(failures + 1))
                        elif not failed:
                            ctx.db.set_meta(failures_key, '0')
                        if not failed and plan.max_id:
                            ctx.db.tg_replies_save_cursor(peer_id, plan.max_id, plan.last_vacancy)
                    except Exception as exc:
                        secs = flood_seconds(exc)
                        if secs is not None:
                            ctx.log.warning('[tg_replies] flood wait peer=%s', peer_id, exc_info=True)
                            set_flood_backoff(ctx, secs)
                            break
                        ctx.log.warning('[tg_replies] dialog failed peer=%s', peer_id, exc_info=True)
            except Exception as exc:
                secs = flood_seconds(exc)
                if secs is not None:
                    ctx.log.warning('[tg_replies] dialog listing flood wait', exc_info=True)
                    set_flood_backoff(ctx, secs)
                else:
                    raise
        if result['manual'] or changes:
            labels = {'interview': '📞 собес', 'reject': '❌ отказ', 'reply': '💬 ответ', 'offer': '✅ оффер'}
            lines = [f"📬 TG-отклики: откликнулся вручную — {result['manual']}; ответы:"]
            lines.extend(f"  {labels[kind]} — @{username.lstrip('@')} (вакансия #{vac_id})" for kind, username, vac_id in changes)
            try:
                await ctx.notifier.send('\n'.join(lines))
            except Exception:
                ctx.log.warning('[tg_replies] notification failed', exc_info=True)
        elif announce:
            try:
                await ctx.notifier.send('📬 TG-отклики: без изменений')
            except Exception:
                ctx.log.warning('[tg_replies] notification failed', exc_info=True)
        ctx.db.log('tg', 'replies', result='ok', detail=f"dialogs={result['dialogs']} manual={result['manual']} outcomes={result['outcomes']}")
        return result
