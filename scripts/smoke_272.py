"""Read-only live-data smoke for v2 lines on triage cards (works on a DB copy)."""
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = '#272'


def _check_screen(name, rows, profiles):
    from core.scoring_v2_shadow import v2_of
    from core.scoring_v2_shadow_io import scores_from_json
    from part_hh.runner import _deferred_card
    from part_tg_outreach import tg_deferred_card
    from scripts import smoke_live_checks as s

    violations = []
    with_v2 = 0
    for source, ident, row in rows:
        try:
            expected = v2_of(scores_from_json(row['match_scores']))
            with_v2 += int(expected is not None)
            card = (_deferred_card(row, profiles) if source == 'hh'
                    else tg_deferred_card(row, '', profiles))
            if expected is not None:
                if f"🧪 v2: {expected['score']}%" not in card:
                    violations.append(f'{source}:{ident}')
            elif '🧪 v2' in card:
                violations.append(f'{source}:{ident}')
        except Exception as exc:  # noqa: BLE001 — report each bad card and continue
            violations.append(f'{source}:{ident} ({type(exc).__name__})')
    detail = f'карточек: {len(rows)}, с v2: {with_v2}, нарушений: {len(violations)}'
    if violations:
        return s.fail(SECTION, name, detail + '; ' + ', '.join(violations[:3]))
    return s.ok(SECTION, name, detail)


def check_272(install) -> list:
    from scripts import smoke_live_checks as s

    if install is None:
        return [s.skip(SECTION, 'строка v2', 'конфиг установки не загрузился')]
    path = Path(install.root) / 'data' / 'db.sqlite'
    if not path.is_file():
        return [s.skip(SECTION, 'строка v2', 'базы нет')]

    from core.db import DB
    from core.metrics import no_reaction_cutoff

    with tempfile.TemporaryDirectory() as tmp:
        copy_path = Path(tmp) / 'db.sqlite'
        src = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True)
        try:
            dst = sqlite3.connect(copy_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        db = DB(copy_path)
        try:
            deferred = [('hh', row['vacancy_id'], row) for row in db.hh_deferred()]
            deferred += [('tg', row['id'], row) for row in db.tg_deferred()]
            cutoff = no_reaction_cutoff(datetime.now(UTC), install.cfg.metrics.no_reaction_days)
            items = db.no_reaction_items(cutoff, install.cfg.metrics.no_reaction_since)
            no_reaction = [
                ('hh', item['vacancy_id'], db.hh_get(item['vacancy_id']))
                if item['source'] == 'hh' else ('tg', item['id'], db.get_tg_vacancy(item['id']))
                for item in items
            ]
            return [_check_screen('отложенные', deferred, install.profiles),
                    _check_screen('пропущенное', no_reaction, install.profiles)]
        finally:
            db.close()


if __name__ == '__main__':
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    from scripts import smoke_live_checks as live

    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    for res in check_272(live.load_install(root)):
        print(res.line())
