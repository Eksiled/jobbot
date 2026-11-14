import logging

import pytest

from core import remote_geo
from core.config import Config, Profile
from core.relocation import vacancy_countries


def test_default_eu_relocation_covers_every_preset_member(caplog, monkeypatch):
    cfg = Config()
    members = cfg.scoring_v2.country_groups['EU']
    expected = {
        'AT', 'BE', 'BG', 'HR', 'CY', 'CZ', 'DK', 'EE', 'FI', 'FR',
        'DE', 'GR', 'HU', 'IE', 'IT', 'LV', 'LT', 'LU', 'MT', 'NL',
        'PL', 'PT', 'RO', 'SK', 'SI', 'ES', 'SE',
    }
    assert len(members) == 27
    member_codes = [vacancy_countries(member) for member in members]
    assert all(len(codes) == 1 for codes in member_codes)
    assert set().union(*member_codes) == expected
    monkeypatch.setattr(remote_geo, '_warned_relocation', set())
    with caplog.at_level(logging.WARNING, logger=remote_geo.logger.name):
        result = remote_geo.relocation_ready_codes(
            Profile(scoring={'relocation_ready': ['EU']}), cfg
        )
    assert result == expected
    assert 'Unknown relocation country' not in caplog.text


def test_czechia_is_detected_as_czech_republic():
    assert vacancy_countries('Czechia') == {'CZ'}
    assert vacancy_countries('Czech Republic') == {'CZ'}
    assert not vacancy_countries('Czechian')


@pytest.mark.parametrize(('code', 'texts'), [
    ('AT', ('Работа в Австрии', 'Austria office', 'офис в Вене', 'Vienna office')),
    ('BE', ('Работа в Бельгии', 'Belgium office', 'офис в Брюсселе', 'Brussels office')),
    ('HR', ('Работа в Хорватии', 'Croatia office', 'офис в Загребе', 'Zagreb office')),
    ('DK', ('Работа в Дании', 'Denmark office', 'офис в Копенгагене', 'Copenhagen office')),
    ('FI', ('Работа в Финляндии', 'Finland office', 'офис в Хельсинки', 'Helsinki office')),
    ('GR', ('Работа в Греции', 'Greece office', 'офис в Афинах', 'Athens office')),
    ('HU', ('Работа в Венгрии', 'Hungary office', 'офис в Будапеште', 'Budapest office')),
    ('LU', ('Работа в Люксембурге', 'Luxembourg office', 'город Люксембург')),
    ('RO', ('Работа в Румынии', 'Romania office', 'офис в Бухаресте', 'Bucharest office')),
    ('SK', ('Работа в Словакии', 'Slovakia office', 'офис в Братиславе', 'Bratislava office')),
    ('SI', ('Работа в Словении', 'Slovenia office', 'офис в Любляне', 'Ljubljana office')),
    ('SE', ('Работа в Швеции', 'Sweden office', 'офис в Стокгольме', 'Stockholm office')),
])
def test_new_eu_countries_and_capitals(code, texts):
    for text in texts:
        assert code in vacancy_countries(text), text


@pytest.mark.parametrize('text', [
    'Пульсирующая вена, работа в медицине',
    'Катетер в вене пациента',
    'Experience in a hungaryish product and greekness',
    'StockholmOffice and ViennaOffice',
    'Knowledge of AT, BE, HR, DK, FI, GR, HU, LU, RO, SK, SI, SE',
])
def test_new_aliases_do_not_match_common_words_or_substrings(text):
    assert not vacancy_countries(text)
