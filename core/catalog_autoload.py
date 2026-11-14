"""Load the bundled catalog without overwriting operator data."""
import asyncio
import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from core.catalog_transfer import CatalogFormatError, parse_payload
from core.config import PROJECT_ROOT
from core.db import backup_database, utcnow_iso

BUNDLED_CATALOG_PATH = PROJECT_ROOT / "data" / "catalog" / "channel_catalog.json"
META_KEY = "catalog_autoload"
BACKUP_META_KEY = "catalog_autoload_backup"
SKIPPED_META_KEY = "catalog_autoload_skipped"
BACKUP_TAG = "pre_catalog_autoload"


def _datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def decide(stored: dict | None, sha256: str, exported_at: str) -> str:
    if stored is None:
        return "load"
    if stored.get("sha256") == sha256:
        return "skip_same"
    old = _datetime(stored["exported_at"])
    return "load" if _datetime(exported_at) > old else "skip_older"


def parse_exported_at(payload) -> str:
    value = payload.get("exported_at") if isinstance(payload, dict) else None
    if not isinstance(value, str):
        raise CatalogFormatError("invalid exported_at")
    try:
        _datetime(value)
    except (ValueError, OverflowError) as exc:
        raise CatalogFormatError("invalid exported_at") from exc
    return value


def parse_stored(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        value = json.JSONDecoder().decode(raw.strip())
    except (AttributeError, TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    try:
        _datetime(value.get("exported_at"))
    except (TypeError, ValueError, OverflowError):
        return None
    return value


@dataclass
class AutoloadResult:
    status: str
    added: int = 0
    filled: int = 0
    rejected: int = 0
    backup: Path | None = None
    error: str | None = None


def load_bundled_catalog(db, path=BUNDLED_CATALOG_PATH) -> AutoloadResult:
    try:
        data = Path(path).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        raw = db.get_meta(META_KEY)
        stored = parse_stored(raw)
        if raw is not None and stored is None:
            logging.getLogger(__name__).warning("Corrupt catalog autoload marker; retrying first load")
        if stored is not None and stored.get("sha256") == digest:
            return AutoloadResult("skipped_same")
        if stored is not None and db.get_meta(SKIPPED_META_KEY) == digest:
            return AutoloadResult("skipped_older")
        payload = json.loads(data)
        rows = parse_payload(payload)
        exported_at = parse_exported_at(payload)
        if decide(stored, digest, exported_at) == "skip_older":
            db.set_meta(SKIPPED_META_KEY, digest)
            logging.getLogger(__name__).warning(
                "Catalog file differs from the loaded catalog but its exported_at is not later; "
                "it is NOT loaded. Re-export it with scripts/catalog_export.py to load it."
            )
            return AutoloadResult("skipped_older")
        backup = None
        if stored is None and db.get_meta(BACKUP_META_KEY) is None:
            backup = backup_database(db.path, BACKUP_TAG)
            db.set_meta(BACKUP_META_KEY, json.dumps({
                "filename": backup.name, "timestamp": utcnow_iso(),
            }))
        plan, added, filled = db.import_catalog_with_marker(rows, marker_key=META_KEY, marker={
            "sha256": digest, "exported_at": exported_at, "loaded_at": utcnow_iso(),
        })
        return AutoloadResult("loaded", added, filled, len(plan.rejected), backup)
    except (OSError, UnicodeError, ValueError, sqlite3.Error, OverflowError) as exc:
        return AutoloadResult("failed", error=str(exc))


async def stop_autoload(task, timeout: float = 2.0) -> None:
    """Cancel the loader without holding up shutdown indefinitely."""
    if task is None:
        return
    try:
        if not task.done():
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=timeout)
        for finished in done:
            if not finished.cancelled():
                error = finished.exception()
                if error is not None:
                    logging.getLogger(__name__).error("Catalog autoload task failed: %s", error)
    except asyncio.CancelledError:
        logging.getLogger(__name__).warning("Catalog autoload shutdown was cancelled")
    except Exception:
        logging.getLogger(__name__).exception("Could not stop catalog autoload task")


async def autoload_catalog(ctx, path=BUNDLED_CATALOG_PATH) -> AutoloadResult:
    try:
        result = await asyncio.to_thread(load_bundled_catalog, ctx.db, path)
        if result.status == "loaded":
            ctx.log.info("Catalog loaded: added=%s filled=%s rejected=%s",
                         result.added, result.filled, result.rejected)
            if result.rejected:
                ctx.log.warning("Catalog rejected %s rows", result.rejected)
        elif result.status == "failed":
            ctx.log.warning("Catalog autoload failed: %s", result.error)
        else:
            ctx.log.info("Catalog autoload: %s", result.status)
    except Exception as exc:
        ctx.log.exception("Unexpected catalog autoload failure")
        result = AutoloadResult("failed", error=str(exc))
    if result.status == "failed":
        try:
            await ctx.notifier.send(
                f"⚠️ Каталог каналов из файла репозитория не загружен: {result.error}. "
                "Бот работает дальше, загрузка повторится при следующем старте."
            )
        except Exception:
            ctx.log.exception("Could not send catalog autoload failure notification")
    return result
