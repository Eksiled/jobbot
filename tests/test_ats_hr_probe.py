"""Offline tests for ATS research classification and URL parsing."""

from urllib.error import HTTPError

import pytest

from scripts.ats_hr_probe import (
    MAX_BYTES,
    Fetcher,
    detect_remote,
    extract_board,
    is_hr_title,
    is_target_company,
    read_boards,
)


def test_read_boards(tmp_path):
    openpyxl = pytest.importorskip('openpyxl')
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = 'Vacancies'
    sheet.append(['Company', 'Original URL', 'Apply URL', 'ATS'])
    sheet.append(['First', 'https://boards.greenhouse.io/acme/jobs/1'])
    sheet.append(['Second', None, 'https://boards.greenhouse.io/acme/jobs/2'])
    sheet.append(['Other', 'https://example.com/jobs', None, 'Custom ATS'])
    sheet.append(['Short'])
    sheet.append([None, 'https://boards.greenhouse.io/ignored', None, 'Ignored'])
    path = tmp_path / 'boards.xlsx'
    workbook.save(path)
    workbook.close()

    boards, skipped = read_boards(path)

    assert boards == {('greenhouse', 'acme'): {'First', 'Second'}}
    assert skipped == {'Custom ATS': {'Other'}, 'Не указан': {'Short'}}


def test_read_boards_requires_headers(tmp_path):
    openpyxl = pytest.importorskip('openpyxl')
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = 'Vacancies'
    sheet.append(['Company', 'Original URL', 'Apply URL'])
    path = tmp_path / 'missing_header.xlsx'
    workbook.save(path)
    workbook.close()

    with pytest.raises(ValueError, match='Vacancies sheet must contain'):
        read_boards(path)


@pytest.mark.parametrize(('url', 'expected'), [
    ('https://boards.greenhouse.io/acme/jobs/1', ('greenhouse', 'acme')),
    ('https://job-boards.eu.greenhouse.io/acme', ('greenhouse', 'acme')),
    ('https://jobs.eu.lever.co/acme/123', ('lever_eu', 'acme')),
    ('https://jobs.lever.co/acme', ('lever', 'acme')),
    ('https://jobs.ashbyhq.com/acme', ('ashby', 'acme')),
    ('https://apply.workable.com/acme/', ('workable', 'acme')),
    ('https://careers.smartrecruiters.com/Acme/jobs', ('smartrecruiters', 'Acme')),
    ('https://acme.jobs.personio.com/job/1', ('personio', 'acme')),
    ('https://boards.greenhouse.io.evil.test/acme', None),
    ('https://evil.test/boards.greenhouse.io/acme', None),
    ('https://boards.greenhouse.io/', None),
    ('https://boards.greenhouse.io/%2e%2e', None),
    ('https://user@jobs.lever.co/acme', None),
    ('not a url', None),
])
def test_extract_board(url, expected):
    assert extract_board(url) == expected


@pytest.mark.parametrize('title', [
    'Senior Recruiter', 'Talent Acquisition Partner', 'Sourcer',
    'Recruiting Sourcing Lead', 'People Operations Manager', 'HRBP',
    'Head of People', 'People & Culture Lead', 'Employer Branding Manager',
    'Рекрутер', 'Специалист по подбору персонала', 'HR Manager',
])
def test_hr_titles(title):
    assert is_hr_title(title)


@pytest.mark.parametrize('title', [
    'HR Software Engineer', 'Recruiting Developer', 'HR Data Scientist',
    'HR Analyst', 'Sourcing Manager', 'Three.js Developer', 'Recruitment Analyst',
])
def test_non_hr_titles(title):
    assert not is_hr_title(title)


@pytest.mark.parametrize(('location', 'explicit', 'expected'), [
    ('Remote - Europe', (), True), ('Anywhere', (), True),
    ('Удалённая работа', (), True), ('Remotely located', (), None),
    ('Berlin', (), None), ('Remote', (False,), False),
    ('London', ('remote',), True), ('Remote', ('hybrid',), False),
    ('Berlin', ('unrecognized',), None),
    ('Hybrid / Remote', (), False), ('Remote or Hybrid', (), False),
    ('London (On-site)', (), False), ('Гибрид, Москва', (), False),
    ('Office', (), False),
    ('Remote (no office required)', (), True), ('No office', (), True),
    ('Remote, without office', (), True), ('Remote, не нужен офис', (), True),
    ('Удалённо, без офиса', (), True), ('Офис не нужен', (), True),
    ('Hybrid, no office on Fridays', (), False),
    ('WITHOUT AN OFFICE needed', (), True), ('без офиса, on-site', (), False),
    ('No office', (False,), False), ('Hybrid, no office', (True,), True),
])
def test_detect_remote(location, explicit, expected):
    assert detect_remote(location, *explicit) is expected


@pytest.mark.parametrize(('company', 'expected'), [
    ('Wise', True), ('Wise Payments', True), ('Otherwise', False),
    ('Crypto.com', True), ('IMC Trading', True), ('IMCO', False),
])
def test_is_target_company(company, expected):
    assert is_target_company(company) is expected


@pytest.mark.parametrize(('retry_after', 'expected'), [
    ('300', 300), ('tomorrow', 60), ('-10', 60), ('1000', 900),
])
def test_fetcher_retry_after(retry_after, expected):
    now = [0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            return b'ok'

    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise HTTPError(request.full_url, 429, 'rate limited', {'Retry-After': retry_after}, None)
        return Response()

    fetcher = Fetcher(sleep=sleep, clock=lambda: now[0], opener=opener)
    assert fetcher.get('https://example.com/jobs') == b'ok'
    assert expected in sleeps
    assert len(calls) == 2


def test_fetcher_cooldown_after_second_429():
    now = [0]
    calls = []

    def sleep(seconds):
        now[0] += seconds

    def opener(request, timeout):
        calls.append(now[0])
        raise HTTPError(request.full_url, 429, 'rate limited', {'Retry-After': '300'}, None)

    fetcher = Fetcher(sleep=sleep, clock=lambda: now[0], opener=opener)
    with pytest.raises(HTTPError):
        fetcher.get('https://example.com/jobs')
    second_429_at = calls[-1]
    with pytest.raises(HTTPError):
        fetcher.get('https://example.com/other')
    assert calls[2] >= second_429_at + 300


def test_fetcher_rejects_oversized_response():
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            assert size == MAX_BYTES + 1
            return b'x' * size

    fetcher = Fetcher(opener=lambda request, timeout: Response())
    with pytest.raises(ValueError, match='response too large'):
        fetcher.get('https://example.com/jobs')
