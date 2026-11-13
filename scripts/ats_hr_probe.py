"""One-time public ATS board research; cached responses are snapshots, not live data."""

import argparse
import csv
import json
import random
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 20 * 1024 * 1024
OUTPUT = ROOT / 'data' / 'ats_probe'
DEFAULT_XLSX = r'C:\Users\1\Desktop\Доноры\itrelocate_companies.xlsx'
HOSTS = {
    'boards.greenhouse.io': 'greenhouse', 'job-boards.greenhouse.io': 'greenhouse',
    'job-boards.eu.greenhouse.io': 'greenhouse', 'jobs.lever.co': 'lever',
    'jobs.eu.lever.co': 'lever_eu', 'jobs.ashbyhq.com': 'ashby',
    'apply.workable.com': 'workable', 'jobs.smartrecruiters.com': 'smartrecruiters',
    'careers.smartrecruiters.com': 'smartrecruiters',
}
SLUG = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')
REMOTE = re.compile(r'\b(?:remote|anywhere|удал[её]нн?\w*)\b', re.I)
HR = re.compile(r'\b(?:recruiter\w*|recruiting|talent\s+acquisition|talent\s+partner|sourcer\w*|people\s+partner|people\s+operations|people\s+ops|hrbp|hr\s+business\s+partner|human\s+resources|hr|head\s+of\s+people|people\s*(?:&|and)\s*culture|talent\s+management|employer\s+branding|рекрутер\w*|подбор\w*\s+персонала)\b', re.I)
EXCLUDE = re.compile(r'\b(?:engineer\w*|developer\w*|scientist\w*|analyst\w*\b(?!.*\bpeople\b))\b', re.I)
TARGETS = ('Binance', 'Bybit', 'Coinbase', 'Kraken', 'Crypto.com', 'OKX', 'Stripe', 'TradingView', 'Optiver', 'IMC', 'DV Trading', 'Revolut', 'Wise', 'N26', 'Nubank', 'Deutsche Bank')


def extract_board(url):
    """Return (ATS, slug), with Lever's EU region retained in the ATS key."""
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url.strip())
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 80, 443):
            return None
        host = parsed.hostname.lower()
    except ValueError:
        return None
    personio = re.fullmatch(r'([a-z0-9][a-z0-9-]*)\.jobs\.personio\.(?:de|com)', host)
    if personio:
        return 'personio', personio.group(1)
    ats = HOSTS.get(host)
    slug = parsed.path.split('/')[1] if parsed.path.startswith('/') else ''
    if ats and SLUG.fullmatch(slug):
        return ats, slug
    return None


def is_hr_title(title):
    title = title or ''
    sourcing = re.search(r'\bsourcing\b', title, re.I) and re.search(r'\b(?:recruit\w*|talent)\b', title, re.I)
    return bool((HR.search(title) or sourcing) and not EXCLUDE.search(title))


def detect_remote(location='', *explicit):
    """Explicit true/false takes priority; absent or unrecognized data stays unknown."""
    for value in explicit:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            value = value.strip().lower().replace('_', '-').replace(' ', '-')
            if value in ('remote', 'fully-remote', 'true'):
                return True
            if value in ('on-site', 'onsite', 'office', 'hybrid', 'false'):
                return False
    location, negated_office = re.subn(
        r'\b(?:(?:no|without)\s+(?:an?\s+)?office\b|без\s+офис\w*|'
        r'не\s+нуж\w*\s+офис\w*|офис\w*\s+не\s+нуж\w*)',
        ' ', location or '', flags=re.I,
    )
    if re.search(r'\b(?:hybrid|on-site|onsite|in-office|office-based|office|гибрид\w*|офис\w*)\b', location, re.I):
        return False
    return True if negated_office or REMOTE.search(location) else None


def is_target_company(company):
    return any(re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', company, re.I) for name in TARGETS)


def _cell(row, header, key):
    index = header[key]
    return row[index] if index < len(row) else None


def read_boards(path):
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = workbook['Vacancies'].iter_rows(values_only=True)
        header = {str(v).strip().lower(): i for i, v in enumerate(next(rows)) if v is not None}
        required = ('company', 'original url', 'apply url', 'ats')
        if any(key not in header for key in required):
            raise ValueError('Vacancies sheet must contain: ' + ', '.join(required))
        boards, skipped = defaultdict(set), defaultdict(set)
        for row in rows:
            company = str(_cell(row, header, 'company') or '').strip()
            if not company:
                continue
            found = {board for board in (extract_board(_cell(row, header, 'original url')), extract_board(_cell(row, header, 'apply url'))) if board}
            if found:
                for board in found:
                    boards[board].add(company)
            else:
                skipped[str(_cell(row, header, 'ats') or 'Не указан').strip()].add(company)
        return boards, skipped
    finally:
        workbook.close()


def endpoint(ats, slug):
    slug = quote(slug, safe='')
    return {
        'greenhouse': f'https://boards-api.greenhouse.io/v1/boards/{slug}/jobs',
        'lever': f'https://api.lever.co/v0/postings/{slug}?mode=json',
        'lever_eu': f'https://api.eu.lever.co/v0/postings/{slug}?mode=json',
        'ashby': f'https://api.ashbyhq.com/posting-api/job-board/{slug}',
        'workable': f'https://apply.workable.com/api/v1/widget/accounts/{slug}',
        'smartrecruiters': f'https://api.smartrecruiters.com/v1/companies/{slug}/postings',
        'personio': f'https://{slug}.jobs.personio.de/xml',
    }[ats]


class Fetcher:
    def __init__(self, sleep=time.sleep, clock=time.monotonic, opener=urlopen):
        self.requested = False
        self.sleep = sleep
        self.clock = clock
        self.opener = opener
        self.cooldowns = {}

    def get(self, url):
        host = urlsplit(url).hostname
        for attempt in range(2):
            if self.requested:
                self.sleep(random.uniform(1.0, 2.5))
            remaining = self.cooldowns.get(host, 0) - self.clock()
            if remaining > 0:
                self.sleep(remaining)
            self.requested = True
            try:
                with self.opener(Request(url, headers={'User-Agent': 'jobbot-research/1.0'}), timeout=20) as response:
                    data = response.read(MAX_BYTES + 1)
                    if len(data) > MAX_BYTES:
                        raise ValueError('response too large')
                    return data
            except HTTPError as exc:
                if exc.code != 429:
                    raise
                retry_after = exc.headers.get('Retry-After', '') if exc.headers else ''
                delay = min(900, max(60, int(retry_after))) if re.fullmatch(r'[+-]?[0-9]+', retry_after) else 60
                self.cooldowns[host] = self.clock() + delay
                if attempt:
                    raise
                self.sleep(delay)


def fetch_board(fetcher, ats, slug):
    raw_dir = OUTPUT / 'raw'
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / f'{ats}__{slug}.{ "xml" if ats == "personio" else "json"}'
    if path.exists():
        data = path.read_bytes()
        return parse_payload(ats, data)
    url = endpoint(ats, slug)
    if ats == 'smartrecruiters':
        pages = []
        offset = 0
        for _ in range(10):
            raw = fetcher.get(url + '?' + urlencode({'limit': 100, 'offset': offset}))
            page = json.loads(raw)
            jobs = page['content']
            total = page['totalFound']
            if not isinstance(jobs, list) or not isinstance(total, int) or total < 0:
                raise ValueError('Invalid SmartRecruiters page')
            pages.append(page)
            offset += len(jobs)
            if offset >= total:
                break
            if not jobs:
                raise ValueError('Incomplete SmartRecruiters pagination')
        else:
            raise ValueError('SmartRecruiters pagination exceeded 10 pages')
        data = json.dumps(pages, ensure_ascii=False).encode('utf-8')
    else:
        data = fetcher.get(url)
    parsed = parse_payload(ats, data)
    path.write_bytes(data)
    return parsed


def parse_payload(ats, data):
    if ats == 'personio':
        root = ElementTree.fromstring(data)
        if root.tag != 'workzag-jobs':
            raise ValueError('Unexpected Personio XML root')
        return root.findall('.//position')
    payload = json.loads(data)
    if ats == 'smartrecruiters':
        if not isinstance(payload, list) or not payload:
            raise ValueError('Invalid SmartRecruiters cached pages')
        jobs = [job for page in payload for job in page['content']]
        if len(jobs) < payload[-1]['totalFound']:
            raise ValueError('Incomplete SmartRecruiters cached pages')
    elif ats in ('lever', 'lever_eu'):
        jobs = payload
    elif ats == 'workable':
        jobs = payload['jobs']
    else:
        jobs = payload['jobs']
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        raise ValueError('Unexpected jobs payload')
    return jobs


def normalize(ats, slug, company, job):
    if ats == 'personio':
        title = job.findtext('name', '')
        location = ', '.join(filter(None, (job.findtext('office'), job.findtext('subcompany'))))
        job_id = job.findtext('id', '')
        url = job.findtext('url', '') or (f'https://{slug}.jobs.personio.de/job/{quote(job_id, safe="")}' if job_id else '')
        return dict(ats=ats, slug=slug, company=company, title=title, location=location,
                    remote=detect_remote(location), url=url, department=job.findtext('department', ''))
    categories = job.get('categories') or {}
    loc = job.get('location') or ''
    if isinstance(loc, dict):
        location = ', '.join(str(loc.get(k) or '') for k in ('name', 'city', 'region', 'country')).strip(', ')
        explicit = loc.get('remote')
    else:
        location, explicit = str(loc), None
    location = location or str(categories.get('location') or '')
    department = job.get('department') or categories.get('department') or categories.get('team') or ''
    if isinstance(department, dict):
        department = department.get('name', '')
    return dict(ats=ats, slug=slug, company=company, title=job.get('title') or job.get('name') or job.get('text') or '',
                location=location, remote=detect_remote(location, job.get('isRemote'), job.get('remote'), job.get('telecommuting'), explicit, job.get('workplaceType'), categories.get('workplaceType')),
                url=job.get('absolute_url') or job.get('hostedUrl') or job.get('jobUrl') or job.get('shortlink') or job.get('ref') or job.get('url') or '', department=department)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--xlsx', default=DEFAULT_XLSX)
    parser.add_argument('--limit', type=int, help='Maximum number of boards')
    args = parser.parse_args()
    if args.limit is not None and args.limit < 0:
        parser.error('--limit must be nonnegative')
    boards, skipped = read_boards(args.xlsx)
    selected = sorted(boards.items())
    if args.limit is not None:
        selected = selected[:args.limit]
    stats, errors, all_jobs = defaultdict(Counter), [], []
    fetcher = Fetcher()
    for index, ((ats, slug), companies) in enumerate(selected, 1):
        stats[ats]['attempted'] += 1
        try:
            jobs = fetch_board(fetcher, ats, slug)
            # A board can have multiple spreadsheet aliases; count its jobs once.
            company = sorted(companies, key=str.casefold)[0]
            normalized = [normalize(ats, slug, company, job) for job in jobs]
            all_jobs.extend(normalized)
            stats[ats]['ok'] += 1
        except Exception as exc:
            stats[ats]['error'] += 1
            errors.append((ats, slug, str(exc)))
        if index % 25 == 0:
            print(f'Обработано досок: {index}/{len(selected)}', flush=True)
    hr = [job for job in all_jobs if is_hr_title(job['title'])]
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with (OUTPUT / 'hr_jobs.csv').open('w', encoding='utf-8-sig', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=['ats', 'slug', 'company', 'title', 'location', 'remote', 'url', 'department'])
        writer.writeheader()
        writer.writerows(hr)
    lines = ['# Исследование HR-вакансий в публичных ATS', '', 'Кэш содержит снимки предыдущих запусков; ошибки исключены из подсчёта вакансий.', '', '| ATS | Досок обработано | Успешно | Ошибки |', '| --- | ---: | ---: | ---: |']
    for ats, counts in sorted(stats.items()):
        lines.append(f"| {ats} | {counts['attempted']} | {counts['ok']} | {counts['error']} |")
    lines += ['', f'Всего вакансий: {len(all_jobs)}', f'HR-вакансий: {len(hr)}', f'HR удалённо: {sum(j["remote"] is True for j in hr)}', f'HR с неизвестной удалённостью: {sum(j["remote"] is None for j in hr)}', '', '## Топ-30 компаний по числу HR-вакансий', '']
    for company, count in Counter(j['company'] for j in hr).most_common(30):
        lines.append(f'- {company}: {count}')
    lines += ['', '## HR-вакансии целевых компаний', '']
    for job in hr:
        if is_target_company(job['company']):
            lines.append(f'- {job["company"]}: {job["title"]} — {job["location"]} ({job["url"]})')
    lines += ['', '## Пропущенные ATS: число компаний', '']
    for ats, companies in sorted(skipped.items()):
        lines.append(f'- {ats}: {len(companies)}')
    lines += ['', '## Ошибки досок', '']
    for ats, slug, error in errors:
        lines.append(f'- {ats}/{slug}: {error}')
    (OUTPUT / 'summary.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
