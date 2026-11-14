"""Pure validation and planning for catalog transfers."""
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from core.catalog_labels import KINDS, LIVENESS, PURPOSES
from core.direction import DIRECTIONS

FORMAT_NAME = "jobbot.channel_catalog"
FORMAT_VERSION = 1
# Owner state and future columns are excluded unless explicitly listed here.
# Adding a column is backward compatible: old files lack it, old bots ignore it.
EXPORT_COLUMNS = (
    "username", "channel_id", "title", "subscribers", "peer_type", "category",
    "language", "country", "posts_seen", "job_posts", "job_rate", "spam_share",
    "avg_views", "posts_per_day", "first_post_ts", "last_post_ts", "direction",
    "domain", "quality_score", "tier", "sample_posts",
    "kind", "purpose", "purpose_direction", "liveness", "labeled_at",
)
# Columns also filled on EXISTING rows, only where the local value is NULL
# (per column). Each must be listed in EXPORT_COLUMNS as well.
FILL_COLUMNS = ("sample_posts", "kind", "purpose", "purpose_direction", "liveness", "labeled_at")
# Label columns accept only known values: a wrong label is rejected with the row,
# never written (the onboarding selects channels by these labels).
LABEL_VALUES = {"kind": KINDS, "purpose": PURPOSES, "purpose_direction": DIRECTIONS,
                "liveness": LIVENESS}
COLUMN_TYPES = {column: (str,) for column in EXPORT_COLUMNS}
for _column in ("subscribers", "posts_seen", "job_posts"):
    COLUMN_TYPES[_column] = (int,)
for _column in ("job_rate", "spam_share", "avg_views", "posts_per_day", "quality_score"):
    COLUMN_TYPES[_column] = (int, float)


class CatalogFormatError(ValueError):
    """Invalid catalog transfer envelope."""


def build_export(rows: Iterable[Mapping], *, exported_at: str) -> dict:
    clean = [{column: row.get(column) for column in EXPORT_COLUMNS} for row in rows]
    clean.sort(key=lambda row: row["username"] or "")
    return {"format": FORMAT_NAME, "version": FORMAT_VERSION, "exported_at": exported_at,
            "columns": list(EXPORT_COLUMNS), "rows": clean}


def parse_payload(payload: object) -> list[dict]:
    if not isinstance(payload, dict):
        raise CatalogFormatError("payload must be an object")
    if payload.get("format") != FORMAT_NAME:
        raise CatalogFormatError("unknown catalog format")
    version = payload.get("version")
    if type(version) is not int or version != FORMAT_VERSION:
        raise CatalogFormatError(f"unknown format version {version!r}, this bot supports {FORMAT_VERSION}")
    if not isinstance(payload.get("rows"), list):
        raise CatalogFormatError("rows must be a list")
    return payload["rows"]


def normalize_row(raw) -> tuple[dict | None, str | None]:
    if not isinstance(raw, dict):
        return None, "row must be an object"
    username = raw.get("username")
    if not isinstance(username, str):
        return None, "invalid username"
    username = username.strip().lstrip("@").lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{3,31}", username):
        return None, "invalid username"
    clean = {"username": username}
    for column in EXPORT_COLUMNS[1:]:
        value = raw.get(column)
        if value is None:
            continue
        if type(value) not in COLUMN_TYPES[column]:
            return None, f"invalid type for {column}"
        if column == "sample_posts" and not valid_sample_posts(value):
            return None, "invalid sample_posts"
        if column in LABEL_VALUES and value not in LABEL_VALUES[column]:
            return None, f"invalid {column}"
        clean[column] = value
    return clean, None


def valid_sample_posts(value: str) -> bool:
    """True when the stored text is a JSON array of strings."""
    try:
        texts = json.loads(value)
    except (TypeError, ValueError):
        return False
    return isinstance(texts, list) and all(isinstance(text, str) for text in texts)


def fillable(row: Mapping, local: Mapping) -> bool:
    """Would importing `row` fill any FILL_COLUMNS value that is NULL in `local`?"""
    return any(row.get(column) is not None and local.get(column) is None
               for column in FILL_COLUMNS)


@dataclass
class ImportPlan:
    to_add: list[dict]
    skipped_existing: list[str]
    rejected: list[tuple[int, str]]
    # Existing usernames carrying non-null FILL_COLUMNS values.
    to_fill: list[dict] = field(default_factory=list)


def plan_import(raw_rows, existing_usernames: Iterable[str]) -> ImportPlan:
    existing = {name.strip().lstrip("@").lower() for name in existing_usernames}
    seen = set()
    plan = ImportPlan([], [], [])
    for index, raw in enumerate(raw_rows):
        row, reason = normalize_row(raw)
        if row is None:
            plan.rejected.append((index, reason))
            continue
        name = row["username"]
        if name in seen:
            plan.rejected.append((index, "duplicate in file"))
        elif name in existing:
            if any(row.get(column) is not None for column in FILL_COLUMNS):
                plan.to_fill.append(row)
            else:
                plan.skipped_existing.append(name)
        else:
            plan.to_add.append(row)
        seen.add(name)
    return plan
