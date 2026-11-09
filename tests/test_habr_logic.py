import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from part_habr.logic import (
    division_matches,
    format_card,
    is_fresh,
    is_transient_analysis,
    norm_key,
    parse_list,
    parse_meta,
    parse_vacancy_page,
    scoring_text,
)

FIXTURES = Path(__file__).parent / 'fixtures' / 'habr'


def test_fixture_and_tolerant_list():
    payload = json.loads((FIXTURES / 'list_page.json').read_text(encoding='utf-8'))
    items = parse_list(payload, 'https://career.habr.com/')
    assert len(items) == 3
    assert all(v.habr_id.isdigit() and v.title == v.title.strip() and v.url.endswith('/' + v.habr_id) for v in items)
    assert isinstance(items[0].divisions, list) and isinstance(items[0].grade, str)
    items = parse_list({'list': [None, {'id': 'x', 'title': 'X'}, {'id': 12, 'title': ' X '}]}, 'https://example.com')
    assert len(items) == 1 and items[0].title == 'X' and items[0].remote
    items = parse_list({'list': [{'id': 1, 'title': 'x', 'remoteWork': False},
                                 {'id': 2, 'title': 'x', 'remoteWork': None}]}, 'https://x')
    assert not items[0].remote and items[1].remote
    assert parse_meta({}) == (1, 1)


def test_divisions_and_page():
    vac = parse_list({'list': [{'id': 1, 'title': 'x', 'divisions': [{'title': 'Менеджер проекта'}]}]}, 'https://x')[0]
    assert division_matches(vac, ['  МЕНЕДЖЕР   ПРОЕКТА '])
    assert not division_matches(vac, ['Ассистент менеджера проекта'])
    desc = parse_vacancy_page((FIXTURES / 'vacancy_page.html').read_text(encoding='utf-8'))
    assert desc and '<p>' not in desc
    assert parse_vacancy_page('<html></html>') is None
    assert parse_vacancy_page('<script type="application/ld+json">[{"@graph":[{"@type":"JobPosting","description":"<p>A &amp; B</p><p>C</p>"}]}]</script>') == 'A & B\nC'


def test_keys_age_card_and_transient():
    assert norm_key('«Ёлка»', ' HR—Manager ') == norm_key('елка', 'hr manager')
    assert not norm_key('', 'x')
    now = datetime.now(UTC)
    assert is_fresh(None, now, 14) and not is_fresh((now - timedelta(days=15)).isoformat(), now, 14)
    vac = parse_list({'list': [{'id': 1, 'title': 'x', 'predictedSalary': {'formatted': '100'}}]}, 'https://x')[0]
    card = format_card(vac, {'score': 80, 'summary': 'x' * 5000}, 'sent')
    assert len(card) <= 3500 and card.endswith(vac.url)
    card = format_card(vac, {'score': 80}, 'sent')
    assert 'прогноз Хабра: 100' in card and 'статус: sent' in card
    assert 'Похоже' not in format_card(vac, {'score': 80}, None)
    assert len(scoring_text(vac, 'x' * 9000)) == 8000
    assert is_transient_analysis({'score': None}) and is_transient_analysis({'score': 0, 'reason': 'ответ LLM не распознан'})
    assert not is_transient_analysis({'score': 0})


def test_missing_date_is_silent_but_invalid_date_warns(caplog):
    now = datetime.now(UTC)
    assert is_fresh(None, now, 14) and is_fresh('', now, 14)
    assert not caplog.records
    assert is_fresh('invalid', now, 14)
    assert len(caplog.records) == 1
