"""Offline tests for ATS research classification and URL parsing."""

import pytest

from scripts.ats_hr_probe import detect_remote, extract_board, is_hr_title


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
])
def test_detect_remote(location, explicit, expected):
    assert detect_remote(location, *explicit) is expected
