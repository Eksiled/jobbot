"""Pure timing rules for retrying Telegram vacancies."""
from datetime import UTC, datetime, timedelta


def _as_utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def retry_decision(row_created_at, retry_last_at, retry_count, now, *,
                   interval_min, max_age_h, max_attempts):
    now = _as_utc(now)
    created = _as_utc(row_created_at)
    if retry_count >= max_attempts:
        return "cap"
    if now - created >= timedelta(hours=max_age_h):
        return "expire"
    last = _as_utc(retry_last_at) if retry_last_at else created
    delay = timedelta(minutes=interval_min * 2 ** max(retry_count - 1, 0))
    return "due" if now - last >= delay else "wait"
