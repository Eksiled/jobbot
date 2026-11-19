import pytest
from test_scoring_v2_profiles import profiles

from core.autopilot import _format_block
from core.config import Config, TgOutreachCfg
from core.relocation import RELOC_ABROAD, relocation_verdict, work_format


@pytest.mark.parametrize(('text', 'expected'), [
    ('Офис в Москве, английский по желанию', 'onsite'),
    ('офис в Москва-Сити при необходимости', 'unclear'),
    ('HR Recruiter: по желанию офис в Москве', 'unclear'),
    ('optional office (Cyprus)', 'unclear'),
    ('if you want office (Cyprus)', 'unclear'),
    ('optional, office (Cyprus)', 'onsite'),
    ('optional; office (Cyprus)', 'onsite'),
    ('optional. office (Cyprus)', 'onsite'),
    ('optional! office (Cyprus)', 'onsite'),
    ('optional? office (Cyprus)', 'onsite'),
    ('optional\n office (Cyprus)', 'onsite'),
    ('optional ' + 'x' * 40 + ' office (Cyprus)', 'onsite'),
    ('office (Cyprus) ' + 'x' * 40 + ' optional', 'onsite'),
    ('владение Office (Teams, Word)', 'unclear'),
    ('Office (OneDrive)', 'unclear'),
    ('Office (SharePoint)', 'unclear'),
    ('Recruiter для middle office, Финансы', 'unclear'),
    ('front office, Операции', 'unclear'),
    ('офис в г. Москве по желанию', 'unclear'),
    ('Офис в г. Москве', 'onsite'),
    ('по желанию в г. Москве офис (Cyprus)', 'unclear'),
    ('Office: Limassol', 'onsite'),
    ('Офис: Лимассол', 'onsite'),
    ('Знание MS Office: Excel, Word', 'unclear'),
    ('Microsoft Office: Limassol', 'unclear'),
    ('back office: Limassol', 'unclear'),
    ('Office: Word', 'unclear'),
    ('Офис: Bitrix24', 'unclear'),
    ('Офис в Москве не обязателен', 'unclear'),
    ('Офис в Москве необязателен', 'unclear'),
    ('Office (Cyprus) not required', 'unclear'),
    ('Office (Cyprus) not mandatory', 'unclear'),
])
def test_office_review_regressions(text, expected):
    assert work_format(text) == expected

POST_23184 = (
    '#vacancy #cyprus #limassol #affiliatemarketing #Recruiter #hr #Igaming\n\n'
    'Igaming Recruiter (mid+/Senior) - office (Cyprus)\n\n'
    '⚙️Полная занятость\n📍Офис в Лимассоле'
)


@pytest.mark.parametrize('text', [
    'Локация: #office', '#office', '#офис', 'Офис в Лимассоле',
    '📍Офис в Лимассоле', '- Офис в Лимассоле', 'office (Cyprus)',
    'Igaming Recruiter (mid+/Senior) - office (Cyprus)', 'офис в Дубае',
    'Формат: офис', 'Формат работы: офис', 'Office-based', 'office, Limassol',
    'офисе в Лимассоле', 'location: office', 'format: #office', 'work format: office',
])
def test_office_formats(text):
    assert work_format(text) == 'onsite'
    assert work_format('remote; ' + text) == 'remote'
    assert work_format('hybrid; ' + text) == 'hybrid'


@pytest.mark.parametrize('text', [
    'back office', 'back-office', 'офис-менеджер', 'офисный менеджер',
    'Office Manager', 'без офиса', 'офис не нужен', 'no office', 'офиса нет',
    '#officemanager', '#backoffice', 'Microsoft Office', 'MS Office', 'офис в центре',
])
def test_non_office_formats(text):
    assert work_format(text) == 'unclear'


@pytest.mark.parametrize('text', [
    'Уверенное владение MS Excel и пакетом MS Office (Outlook, Word, PowerPoint, Project), знание 1С',
    '1С:ЗУП, КонсультантПлюс или Гарант, MS Office (Word, Excel).',
    'КДП, ЕФС-1, СФР, 1С:ЗУП 8.3, MS Office, Word, Excel',
    'Штатное расписание, 1С, MS Office, Bitrix24',
    'навыки работы в SCAD Office, ЛИРА-САПР или аналогичных программах',
    'производство, back office, B2B/B2C/B2G, финансы',
    '📍 Локация: Москва, офис в Москва-Сити при необходимости.',
    '#msoffice',
    'office (Word)', 'office, Excel', 'office, Bitrix24',
    'офис в Москве по желанию', 'офис в Москве опционально',
    'office (Cyprus) if needed', 'office (Cyprus) optional',
])
def test_office_false_positives(text):
    assert work_format(text) == 'unclear'


@pytest.mark.parametrize('text', [
    'Work mode: Office, Limassol, Cyprus.',
    '1- Location: Head Office, Baghdad, Iraq',
    'Igaming Recruiter (mid+/Senior) - office (Cyprus)',
    '– Офис в Москва-Сити, Пресненская набережная, 12',
    '#hr #рекрутинг #office', 'Локация: #office',
    '💼 Формат: офис, full-time',
    'офис в Москве по желанию; office (Cyprus)',
])
def test_office_true_positives(text):
    assert work_format(text) == 'onsite'


def test_remote_no_office():
    assert work_format('remote, no office') == 'remote'


@pytest.mark.parametrize(('text', 'expected'), [
    ('International Recruitment Lead\n\nУровень: #middle+\nСтрана: #CY\nЛокация: #office', 'onsite'),
    (POST_23184, 'onsite'),
    ('#vacancy #limassol #office #fulltime #igaming #betting #recruiter \n\n'
     '🚀 Recruiter (Affiliate Hiring) - iGaming\n📍 Локация: Лимасол, Кипр\n'
     '🏢 Формат: Работа из офиса', 'onsite'),
    # A bare city location currently leaves the format unclear.
    ('#vacancy #limassol \n\n🔥 Ищем Senior Recruiter (Full-Cycle)\n\n'
     'Локация: Лимассол, Кипр \n\nЗанятость: Полный день', 'unclear'),
])
def test_production_fragments(text, expected):
    assert work_format(text) == expected


def test_foreign_office_blocks_even_if_profile_lists_relocation():
    location = 'Белград; готов к переезду: Грузия, Кипр'
    assert relocation_verdict(POST_23184, location) == RELOC_ABROAD

    profile, _ = profiles()
    profile.scoring['location_country'] = 'Serbia'
    assert _format_block(POST_23184, profile, Config()) == 'офис/гибрид за рубежом, релокация не упомянута'


def test_autopilot_threshold_default():
    assert TgOutreachCfg().autopilot_min_match == 80


@pytest.mark.parametrize(('text', 'expected'), [
    ('Human Resources Business Partner\nв Компания — финтех.\nОфис (Санкт-Петербург).\nПодробности у Имя, его пост на LinkedIn.', 'onsite'),
    ('Офис, Москва', 'onsite'),
    ('Офис (Санкт-Петербург) или удалёнка', 'remote'),
    ('Офис (по желанию)', 'unclear'),
])
def test_russian_office_with_city_in_parens_is_onsite(text, expected):
    # B105: «Офис (Город)» по-русски не распознавался (был только латинский office)
    assert work_format(text) == expected
