r"""Смоук #279: настройки и остановка многостраничной выдачи HH.

Только чтение: откликов и записи в боевую БД нет, профиль браузера — КОПИЯ.
Офлайн-проверка выполняется всегда, живой HH — при JOBBOT_SMOKE_HH=1.
Запуск: .venv\Scripts\python.exe scripts\smoke_279.py --root C:\path\to\install
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
import tempfile
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import smoke_live_checks as s  # noqa: E402

SECTION = '#279'
_LIVE = 'живая выдача HH'
_IGNORED = {'SingletonLock', 'SingletonCookie', 'SingletonSocket', 'lockfile',
            'Cache', 'Code Cache', 'GPUCache', 'GrShaderCache', 'ShaderCache',
            'GraphiteDawnCache', 'DawnCache', 'Crashpad'}


def _copy_ignore(_directory, names):
    return {name for name in names if name in _IGNORED or name.startswith('BrowserMetrics')}


def _copy_unlocked(src, dst, failed):
    try:
        return shutil.copy2(src, dst)
    except OSError:
        failed.append(src)
        return dst


async def _collect(cfg, search, conn, profile):
    from part_hh.browser import hh_page
    from part_hh.parser import collect_vacancies

    is_seen = lambda vid: conn.execute(  # noqa: E731
        'SELECT 1 FROM hh_applications WHERE vacancy_id=?', (vid,)).fetchone() is not None
    stats = {}
    async with hh_page(headless=True, cfg=cfg.hh, user_data_dir=profile) as page:
        cards = await collect_vacancies(
            page, cfg.hh.base_url, search, is_seen=is_seen,
            max_pages=cfg.hh.max_pages_per_pass, page_delay=cfg.hh.page_delay_seconds,
            stop_seen_share=cfg.hh.stop_seen_share, stats=stats)
    new_ids = [card['id'] for card in cards if not is_seen(card['id'])]
    ids = ', '.join(map(str, new_ids[:5])) or 'нет'
    return (f"страниц {stats['pages']}, карточек {stats['cards']}, новых {stats['new']} "
            f"против hh_applications, стоп: {stats['stop']}; новые ID: {ids}")


def check_279(install) -> list[s.Result]:
    from part_hh.parser import HHBlocked, HHCheckUnknown, page_stop_reason

    if install is None:
        return [s.skip(SECTION, 'настройки и выдача HH', 'конфиг установки недоступен')]
    cfg = install.cfg
    hh = cfg.hh
    results = [s.ok(SECTION, 'настройки HH',
                    f'max_pages_per_pass={hh.max_pages_per_pass}, '
                    f'page_delay_seconds={hh.page_delay_seconds}, stop_seen_share={hh.stop_seen_share}')]
    reasons = [page_stop_reason(n, [str(n)], set(), max_pages=hh.max_pages_per_pass,
                                stop_seen_share=hh.stop_seen_share)
               for n in range(1, hh.max_pages_per_pass + 1)]
    seen = page_stop_reason(1, ['seen'], {'seen'}, max_pages=hh.max_pages_per_pass,
                            stop_seen_share=hh.stop_seen_share)
    good = reasons == [None] * (hh.max_pages_per_pass - 1) + ['max_pages'] and seen == 'seen'
    results.append((s.ok if good else s.fail)(SECTION, 'офлайн: остановка страниц',
                                               f'новые: {reasons}; виденная: {seen}'))
    if os.environ.get('JOBBOT_SMOKE_HH') != '1':
        results.append(s.skip(SECTION, _LIVE, 'нужен JOBBOT_SMOKE_HH=1 (живой HH, только чтение)'))
        return results
    root = Path(install.root)
    profile = root / 'part_hh' / '.hh_profile'
    if not profile.is_dir():
        results.append(s.skip(SECTION, _LIVE, 'нет профиля HH'))
        return results
    if any((profile / name).exists() or (profile / name).is_symlink()
           for name in ('SingletonLock', 'lockfile')):
        results.append(s.skip(SECTION, _LIVE, 'профиль HH сейчас открыт ботом — повторить позже'))
        return results
    db = root / 'data' / 'db.sqlite'
    if not db.is_file():
        results.append(s.skip(SECTION, _LIVE, 'нет БД'))
        return results
    tmp = None
    try:
        from core.scoring import build_hh_search
        from part_hh.runner import _hh_search_has_roles, resolve_hh_area

        search = build_hh_search(cfg.hh, cfg.resumes, install.profiles,
                                 lambda c: resolve_hh_area(c, cfg.onboard_form.country_names_ru))
        if not _hh_search_has_roles(search):
            results.append(s.skip(SECTION, _LIVE, 'нет поисковых ролей HH'))
            return results
        tmp = Path(tempfile.mkdtemp(prefix='jobbot_smoke279_'))
        copy = tmp / 'profile'
        failed = []
        shutil.copytree(profile, copy, ignore=_copy_ignore,
                        copy_function=lambda src, dst: _copy_unlocked(src, dst, failed))
        if failed:
            results.append(s.skip(SECTION, _LIVE,
                                  f'профиль HH занят: не скопировано {len(failed)} файлов — повторить позже'))
        else:
            with closing(s.open_ro(db)) as conn:
                detail = asyncio.run(_collect(cfg, search, conn, copy))
            results.append(s.ok(SECTION, _LIVE, detail))
    except (HHBlocked, HHCheckUnknown) as exc:
        results.append(s.fail(SECTION, _LIVE, f'{type(exc).__name__}: проход остановлен как в бою, без повторов'))
    except Exception as exc:  # noqa: BLE001 — ошибка живой проверки попадает в отчёт
        results.append(s.fail(SECTION, _LIVE, f'{type(exc).__name__}: {exc}'))
    finally:
        if tmp is not None:
            for attempt in range(5):
                try:
                    shutil.rmtree(tmp)
                except OSError:
                    if tmp.exists() and attempt < 4:
                        time.sleep(1)
                if not tmp.exists():
                    break
            if tmp.exists():
                warning = f'копия профиля HH с куками осталась: {tmp} — удалить вручную'
                logging.getLogger('jobbot').warning('%s', warning)
                results[-1] = replace(results[-1], detail=f'{results[-1].detail}; WARN: {warning}')
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    results = s.run_check(SECTION, 'смоук HH', lambda: check_279(s.load_install(args.root)))
    print(s.format_report(results))
    return s.exit_code(results)


if __name__ == '__main__':
    sys.exit(main())

