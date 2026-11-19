"""Re-score legacy Telegram vacancies; defaults to a read-only dry run."""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.agency import agency_verdict, apply_agency_cap  # noqa: E402
from core.catalog import low_info_post  # noqa: E402
from core.config import DB_PATH, Settings, load_app  # noqa: E402
from core.relocation import apply_relocation_penalty, relocation_verdict  # noqa: E402
from core.remote_geo import relocation_ready_codes  # noqa: E402
from core.scoring import apply_low_info_cap, best_key_from_scores, score_profiles  # noqa: E402
from core.scoring_v2 import profile_country  # noqa: E402
from core.text_gen import build_textgen  # noqa: E402

FILTER = """is_test=0 AND status='digested' AND user_feedback IS NULL AND outcome IS NULL
AND (outreach_status IS NULL OR outreach_status IN ('pending','no_contact','needs_manual'))
AND (match_scores IS NULL OR match_scores='')"""


def select_rows(conn, limit=None, ids=None):
    query = f"SELECT * FROM tg_vacancies WHERE {FILTER}"
    params = []
    if ids is not None:
        if not ids:
            return []
        query += f" AND id IN ({','.join('?' for _ in ids)})"
        params.extend(ids)
    query += " ORDER BY id"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    return conn.execute(query, params).fetchall()


def eligible(row):
    return (row is not None and row['is_test'] == 0 and row['status'] == 'digested'
            and row['user_feedback'] is None and row['outcome'] is None
            and row['outreach_status'] in (None, 'pending', 'no_contact', 'needs_manual')
            and row['match_scores'] in (None, ''))


def score_row(text, profiles, score_fn, relocation_penalty, low_info_cap, cfg=None):
    result = score_profiles(score_fn, text, profiles)
    caps = {key: getattr(profile, 'agency_cap', None) for key, profile in profiles.items()}
    verdicts = {key: relocation_verdict(text, profile_country(profile), relocation_ready_codes(profile, cfg))
                for key, profile in profiles.items()}
    scores = apply_agency_cap(result.scores, agency_verdict(text), caps)
    scores = apply_relocation_penalty(scores, verdicts, relocation_penalty)
    scores = apply_low_info_cap(scores, low_info_post(text), low_info_cap)
    key = best_key_from_scores(scores)
    if key is None:
        raise ValueError('No valid profile score')
    return scores, key, scores[key]['score'], scores[key]['reason']


def process_rows(conn, rows, profiles, score_fn, relocation_penalty, low_info_cap,
                 *, apply=False, log=None, cfg=None):
    log = log or logging.getLogger(__name__)
    counts = {'selected': len(rows), 'scored': 0, 'failed': 0, 'written': 0}
    old_hist, new_hist = Counter(), Counter()
    for row in rows:
        try:
            text = '\n'.join(filter(None, (row['text'], row['apply_url'])))
            scores, key, score, reason = score_row(
                text, profiles, score_fn, relocation_penalty, low_info_cap, cfg)
            serialized = json.dumps(scores, ensure_ascii=False)
        except Exception:
            counts['failed'] += 1
            log.warning('Scoring failed for vacancy %s', row['id'], exc_info=True)
            title = ' '.join((row['text'] or '').splitlines()[:1])[:60]
            print(f"{row['id']} | {row['match_score']} -> FAILED | - | "
                  f"{row['source_channel']} | {title}")
            continue
        counts['scored'] += 1
        old_hist[row['match_score']] += 1
        new_hist[score] += 1
        title = ' '.join((row['text'] or '').splitlines()[:1])[:60]
        print(f"{row['id']} | {row['match_score']} -> {score} | {key} | "
              f"{row['source_channel']} | {title}")
        if apply:
            # Exclude concurrent writers between the eligibility check and update.
            try:
                conn.execute('BEGIN IMMEDIATE')
                current = conn.execute('SELECT * FROM tg_vacancies WHERE id=?',
                                       (row['id'],)).fetchone()
                if eligible(current):
                    conn.execute('UPDATE tg_vacancies SET match_score=?, match_reason=?, '
                                 'match_scores=? WHERE id=?',
                                 (score, reason, serialized, row['id']))
                    conn.commit()
                    counts['written'] += 1
                else:
                    conn.rollback()
            except Exception:
                conn.rollback()
                raise
    print(' / '.join(f'{key}: {value}' for key, value in counts.items()))
    print(f'Histogram old: {dict(old_hist)}')
    print(f'Histogram new: {dict(new_hist)}')
    return counts


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError('must be a positive integer')
    return number


def parse_ids(value):
    try:
        return [positive_int(part.strip()) for part in value.split(',')]
    except (ValueError, argparse.ArgumentTypeError) as exc:
        raise argparse.ArgumentTypeError('expected comma-separated positive IDs') from exc


def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=positive_int)
    parser.add_argument('--ids', type=parse_ids)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    log = logging.getLogger(__name__)
    app = load_app()
    conn = (sqlite3.connect(str(DB_PATH), timeout=30) if args.apply else
            sqlite3.connect(DB_PATH.resolve().as_uri() + '?mode=ro', uri=True))
    conn.row_factory = sqlite3.Row
    try:
        textgen = build_textgen(app.cfg.models, Settings(), db=None, log=log,
                                profiles=[app.profile, *app.profiles.values()],
                                country_names_ru=app.cfg.onboard_form.country_names_ru,
                                country_groups=app.cfg.scoring_v2.country_groups)
        if textgen is None:
            print('No text generator configured; cannot score vacancies.', file=sys.stderr)
            return 1
        rows = select_rows(conn, args.limit, args.ids)
        process_rows(conn, rows, app.profiles or {'default': app.profile}, textgen.match_score,
                     getattr(app.cfg.general, 'relocation_penalty', 15),
                     app.cfg.tg_monitor.low_info_cap, apply=args.apply, log=log, cfg=app.cfg)
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main())
