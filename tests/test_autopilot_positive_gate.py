import json
from datetime import UTC, datetime

import pytest
from test_scoring_v2_profiles import profiles

from core.autopilot import autopilot_checks, extract_salary, first_failure, shadow_threshold_table
from core.config import Config, Profile, TgOutreachCfg


def checks(text, score=80, username='recruiter', cfg=None):
    profile, _ = profiles()
    profile.direction = 'hr'
    profile.target_roles = ['Recruiter', 'Рекрутер']
    config = Config(tg_outreach=cfg or TgOutreachCfg())
    return {c.name: c for c in autopilot_checks(text, profile, config, profiles={'p': profile},
                                                 score=score, username=username)}


@pytest.mark.parametrize(('name', 'bad', 'good'), [
    ('full_time', 'part-time', 'Full-time / Part-time flexibility'),
    ('not_mass', 'массовый подбор', 'не массовый подбор'),
    ('format', 'офис', 'удалённо'),
    ('grade', 'стажёр', 'international recruitment'),
    ('salary', '$2,000', '$8,000'),
    ('single_vacancy', '4 роли', 'одна роль'),
    ('languages', 'Требования: свободный немецкий', 'испанский будет плюсом'),
    ('no_location_restriction', 'только граждане РФ', 'оформление по ТК РФ'),
    ('no_scam', 'без оклада', 'оклад и бонус'),
])
def test_gate_checks(name, bad, good):
    cfg = TgOutreachCfg(autopilot_min_salary_usd=5000)
    prefix = '' if name == 'format' else 'Удалённо\nRecruiter\n'
    assert not checks(prefix + bad, cfg=cfg)[name].ok
    assert checks(prefix + good, cfg=cfg)[name].ok


@pytest.mark.parametrize(('text', 'expected'), [
    ('$5 000–7 000', (7000, 'USD')), ('$6,000–8,000/month', (8000, 'USD')),
    ('от 250 000 ₽', (250000, 'RUB')), ('60 000 - 90 000 р.', (90000, 'RUB')),
    ('3 500–4 500 $', (4500, 'USD')), ('€6,000–7,500', (7500, 'EUR')),
    ('не указана', None),
])
def test_salary(text, expected):
    assert extract_salary(text) == expected


@pytest.mark.parametrize(('name', 'text', 'ok'), [
    ('languages', 'Remote Senior Recruiter. German required, Spanish is a plus', False),
    ('languages', 'English C1, Spanish is a plus', True),
    ('languages', 'Spanish – fluent / native (required)', False),
    ('languages', 'Требования: свободный немецкий', False),
    ('languages', 'испанский будет плюсом', True),
    ('languages', 'свободные русский и турецкий', False),
    ('no_scam', 'Этапы: интервью с HR, тестовое задание, финал', True),
    ('no_scam', 'Для отклика заполните анкету: forms.gle/xyz', False),
    ('no_scam', 'Сначала заполните анкету', False),
    ('no_scam', 'docs.google.com/forms/xyz', False),
    ('no_location_restriction', 'Remote or relocation to Dubai — we provide visa and work authorization', True),
    ('no_location_restriction', 'Candidates must have the right to work in the UK', False),
    ('single_vacancy', 'Открыта 1 вакансия', True),
    ('single_vacancy', '2 вакансии', False),
    ('grade', 'Senior Recruiter, remote. Mentor interns', True),
    ('grade', 'Стажёр в HR-отдел', False),
    ('grade', 'Internship program for recruiters', False),
    ('grade', 'Вакансия: Младший HR-агент / рекрутер', False),
    ('grade', 'We’re hiring a Talent Acquisition Specialist in international Fintech company - a role for a recruiter who wants to hire for commercial roles (sales and support, partnerships and business development) at junior and mid level, fast and with real sourcing muscle', True),
    ('full_time', 'Remote Recruiter', True),
])
def test_review_gate_cases(name, text, ok):
    assert checks(text)[name].ok is ok


@pytest.mark.parametrize(('text', 'expected'), [
    ('Founded in 2024\n$5000/month', (5000, 'USD')),
    ('Salary: 3500-$4500', (4500, 'USD')),
    ('Founded in 2024', None),
])
def test_review_salary_cases(text, expected):
    assert extract_salary(text) == expected


def test_grade_and_language_boundaries():
    assert checks('Recruiter\nRemote\nEnglish C1\ninternal international')['grade'].ok
    assert checks('Recruiter\nRemote\nEnglish C1')['languages'].ok
    assert not checks('Junior Recruiter\nRemote')['grade'].ok
    assert not checks('Recruiter\nRemote\n#junior')['grade'].ok
    assert checks('Recruiter\nRemote\nот junior до lead')['grade'].ok
    assert not checks('Recruiter\nRemote\nmust be based in the US')['no_location_restriction'].ok
    assert not checks('Recruiter\nRemote', username='SomeBot')['no_scam'].ok
    assert not checks('Recruiter\nRemote', score=None)['match'].ok
    assert first_failure(list(checks('Recruiter\nRemote', score=79).values())).name == 'match'


def test_location_restriction_does_not_accept_unknown_candidate_geography():
    profile = Profile()
    config = Config()
    result = autopilot_checks('Must be based in the US', profile, config,
                              profiles={'p': profile}, score=80)
    assert not next(c for c in result if c.name == 'no_location_restriction').ok


def test_location_restriction_requires_known_matching_residence():
    config = Config()
    profile = Profile(scoring={'location_country': 'United States'})
    def passes(candidate):
        result = autopilot_checks('Must be based in the US', candidate, config,
                                  profiles={'p': candidate}, score=80)
        return next(c for c in result if c.name == 'no_location_restriction').ok
    assert passes(profile)
    assert not passes(Profile(scoring={'location_country': 'Germany',
                                        'relocation_ready': ['United States']}))


@pytest.mark.parametrize('text', [
    '📌 Recruiter\n📍 Локация: удалённо\n💼 Формат: full-time\n🌍 Международный стартап (NDA), развивающий направления Media Buying и собственные digital-продукты\n\nЧто делать:\n— Вести полный цикл найма: от брифинга с hiring manager до выхода кандидата на работу\n— Разрабатывать стратегии поиска и проводить глубокий ресерч рынка под каждую вакансию',
    '#vacancy #вакансия\n\nTalent Acquisition Manager | AI / AdTech\n\nI’m looking for a strong Talent Acquisition Manager to join a fast-growing AI company.\n\n📍 Remote | CET or west, up to UTC+4\n💰 Competitive base salary + performance bonus\n⏰ Full-time / Part-time flexibility\n\nWhat you’ll do:\n- Build and optimize recruitment processes from scratch.\n- Lead proactive sourcing and market mapping.',
    '#iGaming #вакансия #recruiter #vacancy\n\nИщу рекрутера в команду медиабаинга 🚀\n\nЧто для нас важно:\n— ты нанимал(а) байеров всех грейдов, от junior до lead и head\n— у тебя есть кейсы, когда ты приводил(а) в компанию целые команды/юниты и сильных хедов\n\nЧто мы предлагаем:\n— достойную оплату\n— удалённую работу\n\nКонтакт: @Diana_HRtraff',
])
def test_real_fragments(text):
    assert all(c.ok for c in checks(text).values())


def test_multiple_roles_fragment():
    text = 'Открыты 4 роли к нам в агенство 💜\n\n 📌 TeamLead HR на LATAM — чтобы развивать команду\n\n 📌Рекрутер с английским— для полного цикла подбора\n\n 📌Рекрутер в Digital & iGaming— для поиска talent\n\n 📌Executive Recruiter — для закрытия senior-позиций'
    assert not checks(text)['single_vacancy'].ok
    assert not checks('Агентство\n' + text.split('\n', 1)[1])['single_vacancy'].ok


@pytest.mark.parametrize('fragment', [
    '— Закрывать около 6-8 вакансий в месяц.',
    'до выхода кандидата (3–4 вакансии в месяц).',
    '3 вакансии в квартал', '3 вакансии в неделю', '3 вакансии ежемесячно',
    '3 openings per month', '3 openings a month', '3 positions per quarter',
    'Закрытие примерно 4 вакансий', 'закрыть 4 вакансии',
    'close about 4 positions', 'closing approximately 4 openings',
])
def test_workload_is_not_multiple_vacancies(fragment):
    assert checks('Recruiter\n' + fragment)['single_vacancy'].ok


def test_workload_does_not_mask_another_vacancy_count():
    text = 'Recruiter\nЗакрывать 4 вакансии в месяц. Открыты 4 роли'
    assert not checks(text)['single_vacancy'].ok


def test_title_and_tool_are_not_role_bullets():
    text = '📌 Recruiter\n— Уверенное владение LinkedIn Recruiter, Boolean Search и X-Ray Search'
    assert checks(text)['single_vacancy'].ok
    assert checks('Заголовок\n— LinkedIn Recruiter\n— LinkedIn Recruiter')['single_vacancy'].ok
    assert checks('Заголовок\n— ' + 'x' * 30 + ' Recruiter\n— Recruiter')['single_vacancy'].ok
    assert not checks('Заголовок\n— ' + 'x' * 28 + ' Recruiter\n— Recruiter')['single_vacancy'].ok


def test_threshold_table():
    now = datetime.now(UTC)
    cs = [c._asdict() for c in checks('Recruiter\nRemote', score=72).values()]
    cs.append({'name': 'draft', 'ok': True, 'detail': 'ok'})
    row = {'checks': json.dumps(cs), 'score': 72, 'outreach_status': 'sent', 'vacancy_created_at': now.isoformat()}
    table = shadow_threshold_table([row, {**row, 'checks': None}], now, 3)
    assert [(r['would_send'], r['decided'], r['agreed']) for r in table] == [(1, 1, 1), (0, 0, 0), (0, 0, 0), (0, 0, 0)]
