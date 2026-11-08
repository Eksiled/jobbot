import asyncio
import re

# Shared by HH and Telegram delivery paths.
delivery_lock = asyncio.Lock()
_HH_URL = re.compile(r'(?<![\w.@-])(?:https?://)?(?:www\.)?hh\.ru/vacancy/([0-9]+)(?![\w-])', re.I)
_STATUS = {'skipped': 'отсеяна', 'sent': 'отклик отправлен', 'matched': 'подобрана', 'found': 'найдена', 'drafted': 'черновик', 'failed': 'ошибка обработки'}

def tg_hh_block_reason(row) -> str | None:
    if row is None:
        return None
    status, reason = row['status'], row['skip_reason']
    if status in {'sent', 'submitting'} or (status == 'skipped' and reason == 'уже откликались'):
        return 'Уже откликались на эту вакансию HH — повторно не отправляю.'
    if status == 'needs_manual':
        return f'Эта вакансия HH требует ручной проверки ({reason or "причина не указана"}) — повторно не отправляю.'
    return None

def extract_hh_ids(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_HH_URL.findall(text or '')))

def delivery_decision(ids, shown, statuses):
    if any(v in shown for v in ids):
        return False, []
    return True, [_STATUS.get(status, status) for status in statuses if status]
