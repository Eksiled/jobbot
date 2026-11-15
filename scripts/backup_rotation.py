"""Plan and apply independent retention policies for SQLite backups."""

import argparse
import re
import sys
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path

_DAILY = re.compile(r"db\.sqlite\.daily\.(\d{8}-\d{6})\Z", re.ASCII)
_MANUAL = re.compile(r"db\.sqlite\.(\d{8}-\d{6})(\.[A-Za-z0-9_-]+(\.\d+)?)?\Z", re.ASCII)


def _classify(name: str) -> tuple[str, datetime] | None:
    if name.lower().endswith(".json"):  # rescreen/audit logs, not DB copies
        return None
    for kind, pattern in (("daily", _DAILY), ("manual", _MANUAL)):
        match = pattern.fullmatch(name)
        if match:
            try:
                stamp = datetime.strptime(match.group(1), "%Y%m%d-%H%M%S")
            except ValueError:
                return None
            return kind, stamp
    return None


def plan_deletions(names: Iterable[str], now: datetime, keep_days: int = 14) -> list[str]:
    """Return names beyond the daily date count or manual age limit."""
    if keep_days < 1:
        raise ValueError("keep_days must be at least 1")
    daily = defaultdict(list)
    deletions = []
    for name in names:
        classified = _classify(name)
        if classified is None:
            continue
        kind, stamp = classified
        if kind == "daily":
            daily[stamp.date()].append((stamp, name))
        elif now - stamp > timedelta(days=keep_days):
            deletions.append(name)
    for index, day in enumerate(sorted(daily, reverse=True)):
        copies = sorted(daily[day], reverse=True)
        deletions.extend(name for _, name in (copies if index >= keep_days else copies[1:]))
    return sorted(deletions)


def _ascii(value: object) -> str:
    return str(value).encode("ascii", "backslashreplace").decode("ascii")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--keep-days", type=int, default=14)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--protect")
    args = parser.parse_args(argv)
    if args.keep_days < 1:
        parser.error("--keep-days must be at least 1")
    try:
        if args.dry_run and not args.dir.exists():  # свежая установка: бэкапов ещё нет — план пуст, не сбой
            names = []
        else:
            names = [entry.name for entry in args.dir.iterdir() if entry.is_file() and not entry.is_symlink()]
    except OSError as exc:
        print(f"WARN: cannot list directory: {_ascii(exc)}", file=sys.stderr)
        return 2

    candidates = [name for name in plan_deletions(names, datetime.now(), args.keep_days) if name != args.protect]
    removed = set()
    failed = False
    for name in candidates:
        if args.dry_run:
            print(f"would delete: {_ascii(name)}")
            removed.add(name)
            continue
        try:
            (args.dir / name).unlink()
        except FileNotFoundError:
            removed.add(name)
        except OSError as exc:
            print(f"WARN: cannot delete {_ascii(name)}: {_ascii(exc)}", file=sys.stderr)
            failed = True
        else:
            print(f"deleted: {_ascii(name)}")
            removed.add(name)
    kept = {"daily": 0, "manual": 0}
    for name in names:
        classified = _classify(name)
        if classified and name not in removed:
            kept[classified[0]] += 1
    suffix = " (dry run)" if args.dry_run else ""
    print(f"rotation: daily kept {kept['daily']}, manual kept {kept['manual']}, deleted {len(removed)}{suffix}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
