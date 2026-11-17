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


SECTION = "#180"


def check_180(install) -> list:
    """Подключение к `smoke_live_checks`: правило на синтетике, миграция `desc_sig` и схлопывание на копии боевой БД."""
    from scripts import smoke_live_checks as s
    if install is None:
        return [s.skip(SECTION, "смоук #180", "конфиг установки не загрузился")]
    cfg = install.cfg.linkedin
    results = []
    head = 'we are hiring a recruiter to build our people team and hire engineers across the region'
    base = {'company': 'Acme', 'company_slug': 'acme', 'title': 'Recruiter', 'text_head': head, 'date': '2026-11-10'}
    kw = {'window_days': cfg.dedup_window_days, 'min_words': cfg.dedup_min_words, 'min_overlap': cfg.dedup_text_overlap}
    probes = (
        ('повтор: та же вакансия, другая страна', is_repeat(base, {**base, 'date': '2026-11-11'}, **kw), True),
        ('другая позиция той же компании', is_repeat(base, {**base, 'title': 'Senior Recruiter'}, **kw), False),
        ('вне окна дат', is_repeat(base, {**base, 'date': '2027-01-01'}, **kw), False),
        ('нет данных — не повтор (None)', is_repeat(base, {**base, 'text_head': ''}, **kw), None),
    )
    bad = [f'{what}: {got!r}' for what, got, want in probes if got is not want]
    results.append(s.fail(SECTION, "правило is_repeat", "; ".join(bad)) if bad
                   else s.ok(SECTION, "правило is_repeat", "4 сценария (повтор / другая позиция / окно / нет данных)"))
    db_path = Path(install.root) / 'data' / 'db.sqlite'
    if not db_path.is_file():
        return results + [s.skip(SECTION, "копия БД", "базы нет — бот ещё не запускался")]
    with tempfile.TemporaryDirectory(prefix='jobbot_smoke180_') as tmpname:
        dest = Path(tmpname) / 'copy.sqlite'
        try:
            copy_db(db_path, dest)
        except sqlite3.Error as exc:
            return results + [s.skip(SECTION, "копия БД", f"занята/не читается: {type(exc).__name__}")]
        from core.db import DB
        db = DB(dest)
        try:
            cols = {r[1] for r in db.conn.execute('PRAGMA table_info(linkedin_vacancies)')}
            results.append(s.ok(SECTION, "миграция desc_sig на копии", "колонка есть") if 'desc_sig' in cols
                           else s.fail(SECTION, "миграция desc_sig на копии", "колонки desc_sig нет после DB()"))
            rows = [dict(r) for r in db.conn.execute('SELECT * FROM linkedin_vacancies')]
        finally:
            db.close()
    res = analyze(rows, cfg)
    flagged = sum(1 for g in res['groups'] if g['same_location'] or g['short_title'])
    results.append(s.ok(
        SECTION, "схлопывание повторов на копии БД",
        f"записей {len(rows)}, групп norm_key >1 id: {len(res['groups'])}, схлопнется ≤{res['collapsed']} "
        f"(доставленных ≤{res['collapsed_delivered']}; верхняя оценка без текста); возможные ложные склейки: {flagged}"))
    return results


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


def check_180_delivered(install) -> list:
    """Бой-часть #180 на реальных данных (БД `mode=ro`): среди доставленных карточек с `desc_sig` (подпись пишет код фикса — это
    граница «после рестарта», дат из кода не берём) нет пар под `is_repeat`; пары «компания та же, вакансии разные» доставлены обе.
    Мало данных — ⏭ с пометкой «перепрогон позже»."""
    from itertools import combinations

    from part_linkedin.runner import _repeat_rec
    from scripts import smoke_live_checks as s
    section = "#180 бой"
    if install is None:
        return [s.skip(section, "доставленные карточки LinkedIn", "конфиг установки не загрузился")]
    db_path = Path(install.root) / 'data' / 'db.sqlite'
    if not db_path.is_file():
        return [s.skip(section, "доставленные карточки LinkedIn", "базы нет — бот ещё не запускался")]
    try:
        conn = sqlite3.connect(f'file:{db_path.as_posix()}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM linkedin_vacancies WHERE desc_sig IS NOT NULL AND desc_sig<>''")]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [s.skip(section, "доставленные карточки LinkedIn", f"БД не прочитана ({type(exc).__name__}; колонки desc_sig нет — фикс не стартовал)")]
    cfg = install.cfg.linkedin
    kw = {'window_days': cfg.dedup_window_days, 'min_words': cfg.dedup_min_words, 'min_overlap': cfg.dedup_text_overlap}
    delivered = [r for r in rows if r['delivered_at']]
    suppressed = [r for r in rows if r['status'] == 'repeat']
    bad, same_company_ok, unknown = [], [], 0
    for a, b in combinations(delivered, 2):
        verdict = is_repeat(_repeat_rec(a), _repeat_rec(b), **kw)
        if a['norm_key'] == b['norm_key'] and verdict is True:
            bad.append(f"{a['linkedin_id']} + {b['linkedin_id']} ({a['company']} / {a['title']})")
        elif a['company_slug'] and a['company_slug'] == b['company_slug']:
            if verdict is False:      # уверенное «разные вакансии»; None (нет данных) — не вердикт (класс B)
                same_company_ok.append(f"{a['company']}: «{a['title']}» + «{b['title']}»")
            else:
                unknown += 1
    results = [s.fail(section, "среди доставленных карточек с desc_sig нет пар-повторов", "; ".join(bad)) if bad
               else s.ok(section, "среди доставленных карточек с desc_sig нет пар-повторов",
                         f"доставлено с desc_sig: {len(delivered)}, пар-повторов 0; правилом остановлено повторов (status=repeat): {len(suppressed)}; записей с desc_sig {len(rows)}")]
    if same_company_ok:
        results.append(s.ok(section, "разные вакансии одной компании доставляются", f"{len(same_company_ok)} пар: " + "; ".join(same_company_ok[:3])))
    else:
        results.append(s.skip(section, "разные вакансии одной компании доставляются",
                              f"среди {len(delivered)} доставленных с desc_sig уверенных пар «одна компания, разные вакансии» нет (без данных для сравнения: {unknown}) — перепрогон через неделю накопления"))
    if len(delivered) < 10 and not bad:
        results.append(s.skip(section, "доказательная сила прогона", f"доставленных с desc_sig всего {len(delivered)} (<10) — недельный перепрогон обязателен"))
    return results
