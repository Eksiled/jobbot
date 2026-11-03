"""Daily I/O boundary for funnel anomalies."""
import json
from datetime import date, timedelta

from core.anomalies import evaluate
from core.metrics import _local_day_bounds_utc


async def check_anomalies(ctx):
    cfg = ctx.app.cfg
    if not cfg.anomalies.enabled:
        return
    try:
        start, end, today_date = _local_day_bounds_utc(ctx)
        today = ctx.db.funnel(start, end)
        rows = ctx.db.get_daily_metrics(cfg.anomalies.consecutive_days)
        by_date = {row["date"]: json.loads(row["data"]) for row in rows}
        today["_active"] = today_date in by_date
        day = date.fromisoformat(today_date)
        recent = [by_date.get((day - timedelta(days=i)).isoformat(), {})
                  for i in range(1, cfg.anomalies.consecutive_days)]
        states = evaluate(today, recent, cfg)
    except Exception:
        ctx.log.warning("[anomalies] failed to read funnel metrics; retry later", exc_info=True)
        return
    for code, state in states.items():
        try:
            was_active = ctx.db.alert_active(code)
            if isinstance(state, str) and not was_active:
                await ctx.notifier.send(state)
                ctx.db.log("alerts", "sent", target=code)
            elif state is False and was_active:
                ctx.db.log("alerts", "resolved", target=code)
        except Exception:
            ctx.log.warning("[anomalies] failed to process rule %s; retry later", code, exc_info=True)
