"""Смоук B97 (#180): сколько повторов LinkedIn «одна вакансия в разных странах» схлопнет правило `core/repeat_rule`.

Только чтение: копия боевой БД через backup API из `mode=ro` во временный каталог, без сети и без записей в `data/`.
В боевой БД нет текста описания (колонка `desc_sig` появляется с фикса), поэтому текст здесь НЕ сравнивается:
подпись подставляется одинаковая для всех строк — результат это ВЕРХНЯЯ оценка по паре компания+позиция+окно дат.
Ложные склейки (разные вакансии с одним названием) смотреть глазами по списку: «одинаковая локация» и «общее название».

Запуск: `python scripts/smoke_180.py [корень установки]` (по умолчанию — корень этого репозитория).
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import LinkedInCfg  # noqa: E402
from core.repeat_rule import is_repeat  # noqa: E402

_PLACEHOLDER = 'x ' * 64   # одинаковая подпись текста: текст в боевой БД не хранится


def copy_db(src: Path, dest: Path) -> None:
    ro = sqlite3.connect(f'file:{src.as_posix()}?mode=ro', uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            ro.backup(out)
        finally:
            out.close()
    finally:
        ro.close()


def analyze(rows: list[dict], cfg: LinkedInCfg) -> dict:
    """rows — записи linkedin_vacancies (dict). Возвращает счётчики и список групп."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if row['norm_key']:
            groups[row['norm_key']].append(row)
    out_groups, collapsed_all, collapsed_delivered = [], 0, 0
    for key, members in groups.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: (r['posted_at'] or r['created_at'] or '', r['id']))
        kept: list[dict] = []
        dropped: list[dict] = []
        for row in members:
            rec = _rec(row)
            if any(is_repeat(rec, _rec(k), window_days=cfg.dedup_window_days, min_words=cfg.dedup_min_words,
                             min_overlap=cfg.dedup_text_overlap) is True for k in kept):
                dropped.append(row)
            else:
                kept.append(row)
        collapsed_all += len(dropped)
        collapsed_delivered += sum(1 for r in dropped if r['delivered_at'])
        locs = [(r['location'] or '').strip().casefold() for r in members]
        out_groups.append({
            'key': key, 'members': members, 'dropped': dropped,
            'same_location': len(set(locs)) < len(locs),
            'short_title': len(key.split('\x1f')[-1].split()) <= 2,
        })
    return {'groups': out_groups, 'collapsed': collapsed_all, 'collapsed_delivered': collapsed_delivered}


def _rec(row: dict) -> dict:
    return {'company': row['company'], 'company_slug': row['company_slug'], 'title': row['title'],
            'text_head': _PLACEHOLDER, 'date': row['posted_at'] or row['created_at']}


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding='utf-8')
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent
    cfg = LinkedInCfg()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / 'copy.sqlite'
        copy_db(root / 'data' / 'db.sqlite', dest)
        conn = sqlite3.connect(dest)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute('SELECT * FROM linkedin_vacancies')]
        finally:
            conn.close()
    res = analyze(rows, cfg)
    total_delivered = sum(1 for r in rows if r['delivered_at'])
    print(f'Записей LinkedIn: {len(rows)}, доставлено: {total_delivered}')
    print(f'Групп norm_key с несколькими id: {len(res["groups"])}')
    print(f'Схлопнется (верхняя оценка, без текста; окно {cfg.dedup_window_days} дн.): {res["collapsed"]} записей, '
          f'из них уже доставленных карточек: {res["collapsed_delivered"]}')
    print('\nПодозрение на ложную склейку (одинаковая локация или короткое общее название) и группы целиком:')
    for g in res['groups']:
        flag = ' ⚠' if g['same_location'] or g['short_title'] else ''
        company, title = g['key'].split('\x1f')
        print(f'- {company} | {title}{flag} — схлопнется {len(g["dropped"])} из {len(g["members"])}')
        for r in g['members']:
            mark = '× повтор' if r in g['dropped'] else '  оставить'
            print(f'    {mark}  id={r["linkedin_id"]} {r["posted_at"] or r["created_at"]} [{r["location"]}] {r["status"]}'
                  f'{" доставлено" if r["delivered_at"] else ""}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
