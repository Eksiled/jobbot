import pytest

from core.vacancy_grade import GRADE_IC, GRADE_LEAD, grade_source, vacancy_grade


@pytest.mark.parametrize('title', [
    'Head of Recruitment / TA Lead (Digital & Executive Search)',
    'Руководитель команды подбора', 'HR Director / HR Директор (Gamedev)',
    'Операционный директор/Head of Recruitment', 'International Recruitment Lead',
    'TeamLead/Project Manager в маркетинговое агентство',
    'Senior Recruiting Automation Lead (hh.ru) / Ведущий специалист по автоматизации рекрутинга (hh.ru)',
    'Руководитель отдела подбора персонала', 'Лид рекрутер', 'Лид-рекрутер',
    'Head of Recruitment',
    'team-lead', 'team lead', 'Chief People Officer', 'VP', 'Vice President',
    'CHRO', 'HRD', 'начальника отдела', 'тимлида', 'РУКОВОДИТЕЛЯ',
    'Lead Generalist', 'Руководитель отдела подбора',
    'Ищем руководителя направления подбора', 'HR Директор', 'Тимлид рекрутинга',
])
def test_lead_titles(title):
    assert vacancy_grade(title) == GRADE_LEAD


@pytest.mark.parametrize('title', [
    'Рекрутер', 'Старший рекрутер', 'Senior Recruiter',
    'Recruiter/ Senior Recruiter (HFT)', 'Sourcer', 'Менеджер по подбору персонала',
    'Talent Acquisition Manager', 'HR Business Partner / HR бизнес-партнёр',
    'HR Manager / HR Generalist (IT / Fintech)', 'Executive Recruiter',
    'Ведущий эксперт по оценке персонала', 'Headhunter в IT', 'Lead generation manager',
    'Специалист по лидогенерации', '', 'HRBP', 'People Partner', 'CPO',
    'headhunting', 'headcount', 'leadgen', 'lead-gen', 'лидер',
    'Lead Gen Manager', 'Lead-gen specialist', 'Рекрутер в директорский офис',
    'руководительский', 'начальнический', 'IT Head-hunter', 'Head hunter',
    'head-hunting', 'Рекрутер / лид-генерация кандидатов',
])
def test_ic_titles(title):
    assert vacancy_grade(title) == GRADE_IC


def test_grade_source_prefers_title_and_limits_post():
    post = '\nРекрутер\n\nОписание\nУсловия\nЕщё строка\nРуководитель отдела'
    assert grade_source('  Head of Recruitment  ', post) == 'Head of Recruitment'
    assert grade_source(' ', post) == 'Рекрутер\nОписание\nУсловия'
    assert vacancy_grade(grade_source('', post)) == GRADE_IC
    assert grade_source('', '') == ''
    assert grade_source(None, 'Рекрутер\nx') == 'Рекрутер\nx'
    assert vacancy_grade(grade_source(None, None)) == GRADE_IC
