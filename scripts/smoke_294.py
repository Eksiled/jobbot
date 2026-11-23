"""Смоук #294: фикстуры и повторная классификация вакансий за 14 дней.

База открывается только для чтения, сетевые запросы и записи не выполняются.
"""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import smoke_live_checks as s  # noqa: E402

SECTION = '#294'


def check_294(install) -> list[s.Result]:
    """Проверяет фикстуры и сравнивает сохранённый способ отклика с новым."""
    from part_tg_monitor.filtering import classify_apply

    fixture = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures' / 'tg_apply_tail_294.json'
    cases = json.loads(fixture.read_text(encoding='utf-8'))
    mismatches = sum(
        classify_apply(case['text'] + '\n' + case['hidden_url'], case['contact'],
                       body_text=case['text']) != tuple(case['expected'])
        for case in cases
    )
    results = [(s.fail if mismatches else s.ok)(
        SECTION, 'фикстуры', f'случаев: {len(cases)}, несовпадений: {mismatches}')]
    if install is None:
        results.append(s.skip(SECTION, 'реплей БД', 'конфиг установки недоступен'))
        return results
    db = Path(install.root) / 'data' / 'db.sqlite'
    if not db.is_file():
        results.append(s.skip(SECTION, 'реплей БД', 'нет БД'))
        return results
    cutoff = (datetime.now(UTC) - timedelta(days=14)).isoformat()
    with closing(s.open_ro(db)) as conn:
        rows = conn.execute(
            "SELECT id, source_channel, message_id, text, recruiter_contact, "
            "apply_method, apply_url, relevance FROM tg_vacancies "
            "WHERE is_test=0 AND created_at >= ? "
            "AND apply_method IN ('site', 'hh', 'linkedin') "
            "AND (recruiter_contact LIKE '%@%' OR recruiter_contact LIKE '%t.me%')",
            (cutoff,),
        ).fetchall()
    changed = []
    for row in rows:
        text = row['text'] or ''
        new = classify_apply(text + '\n' + (row['apply_url'] or ''), row['recruiter_contact'],
                             body_text=text)
        old = (row['apply_method'], row['apply_url'])
        if new != old:
            changed.append((row, old, new))
    relevant = [(row, old, new) for row, old, new in changed if row['relevance'] == 'relevant']
    examples = '; '.join(
        f"{row['id']} {row['source_channel']}/{row['message_id']} {old}→{new}"
        for row, old, new in relevant[:15]
    ) or 'нет'
    results.append(s.ok(
        SECTION, 'реплей БД', f'строк: {len(rows)}, изменено: {len(changed)}, '
        f'из них relevant: {len(relevant)}; примеры: {examples}'))
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    results = s.run_check(SECTION, 'способ отклика TG',
                          lambda: check_294(SimpleNamespace(root=args.root)))
    print(s.format_report(results))
    return s.exit_code(results)


if __name__ == '__main__':
    sys.exit(main())
