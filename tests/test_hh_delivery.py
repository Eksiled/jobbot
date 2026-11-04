from core.db import DB
from core.hh_delivery import delivery_decision, extract_hh_ids


def test_hh_link_and_decision(tmp_path):
    db = DB(tmp_path / 'db.sqlite')
    ids = extract_hh_ids('Работа https://hh.ru/vacancy/138226615?from=tg')
    assert ids == ('138226615',)
    assert delivery_decision(ids, set(), ['skipped']) == (True, ['отсеяна'])
    db.mark_hh_delivered(ids[0])
    assert delivery_decision(ids, {i for i in ids if db.hh_delivered(i)}, ['skipped'])[0] is False
    db.close()
    db = DB(tmp_path / 'db.sqlite')
    assert db.hh_delivered(ids[0])
    db.close()

def test_hh_link_boundaries_and_absence():
    assert extract_hh_ids('no link') == ()
    assert extract_hh_ids('evilhh.ru/vacancy/123 hh.ru/vacancy/123abc') == ()
    assert extract_hh_ids('hh.ru/vacancy/1234') == ('1234',)
    assert delivery_decision((), set(), []) == (True, [])

def test_hh_link_with_trailing_path():
    assert extract_hh_ids('hh.ru/vacancy/138226615/') == ('138226615',)
    assert extract_hh_ids('hh.ru/vacancy/138226615/responses') == ('138226615',)
    assert extract_hh_ids('hh.ru/vacancy/1234abc') == ()
    assert extract_hh_ids('evilhh.ru/vacancy/123') == ()
