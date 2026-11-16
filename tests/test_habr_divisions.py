"""#186 (1б): подбор специализаций Хабра по ролям профиля (part_habr/divisions.py)."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from part_habr import divisions as d

real_load_catalog = d.load_catalog

CATALOG = [
    {"id": 1, "group": "HR", "title": "Рекрутер"},
    {"id": 2, "group": "HR", "title": "HR-менеджер"},
    {"id": 3, "group": "Разработка", "title": "Бэкенд разработчик"},
    {"id": 4, "group": "Разработка", "title": "Фронтенд разработчик"},
]
BY_ID = {c["id"]: c["title"] for c in CATALOG}


def textgen(answer):
    """Фейковая нейросеть: отвечает по ролям из промпта — HR → [1,2], разработчик → [3]."""
    def call(model, prompt, **kw):
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer(prompt)
        return answer
    return NS(_call=Mock(side_effect=call), relevance_model="m")


def by_roles(prompt):
    targets = next(line for line in prompt.splitlines() if line.startswith("Target roles:"))
    return "[1, 2]" if "Recruiter" in targets else "[3]" if "Backend" in targets else "[]"


def test_parse_groups_flattens_and_skips_hidden():
    html = ('<script>x={"groups":[{"id":1,"title":"HR","children":[{"id":5,"title":"Рекрутер \\"гик\\"","hidden":false},'
            '{"id":6,"title":"Скрытая","hidden":true}]}],"other":[1]}</script>')
    assert d.parse_groups(html) == [{"id": 5, "group": "HR", "title": 'Рекрутер "гик"'}]


@pytest.mark.parametrize("html", ["<html></html>", '"groups":[{"id":1', '"groups":[]'])
def test_parse_groups_bad_page(html):
    with pytest.raises(ValueError):
        d.parse_groups(html)


def test_repo_catalog_is_loadable_and_has_hr_and_dev():
    catalog = real_load_catalog()
    assert catalog and len(catalog) > 50
    assert {c["group"] for c in catalog} >= {"HR", "Разработка"}


def test_load_catalog_missing_file_is_none(tmp_path):
    assert real_load_catalog(tmp_path / "nope.json") is None


@pytest.mark.parametrize("raw,want", [
    ("[1, 2]", ["Рекрутер", "HR-менеджер"]), ('```json\n["3"]\n```', ["Бэкенд разработчик"]),
    ("[]", []), ("[1, 1]", ["Рекрутер"]),
    ("[99]", None), ("[true]", None), ('{"a": 1}', None), ("не json", None), (None, None)])
def test_parse_selection(raw, want):
    assert d.parse_selection(raw, BY_ID) == want


def test_selection_differs_by_profile():
    hr = d.select_divisions(["Recruiter", "TA Lead"], textgen(by_roles), CATALOG)
    dev = d.select_divisions(["Backend Engineer"], textgen(by_roles), CATALOG)
    assert hr == ["Рекрутер", "HR-менеджер"] and dev == ["Бэкенд разработчик"]


@pytest.mark.parametrize("gen,roles,catalog", [
    (textgen(RuntimeError("llm down")), ["Recruiter"], CATALOG),   # сбой модели
    (textgen("мусор"), ["Recruiter"], CATALOG),                    # нераспознанный ответ
    (textgen("[1]"), [], CATALOG),                                  # нет ролей
    (textgen("[1]"), ["Recruiter"], None),                          # нет справочника
    (None, ["Recruiter"], CATALOG)])                                # нет нейросети
def test_selection_failure_is_none_not_empty(gen, roles, catalog):
    assert d.select_divisions(roles, gen, catalog) is None


def test_model_says_nothing_matches_is_empty_list():
    assert d.select_divisions(["Астронавт"], textgen("[]"), CATALOG) == []


# ---------- effective_divisions: ручные / кэш / сбой ----------

class Db:
    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value


def make_ctx(roles_by_profile, manual=(), gen=None):
    profiles = {k: NS(target_roles=v) for k, v in roles_by_profile.items()}
    return NS(app=NS(cfg=NS(habr=NS(divisions=list(manual))), profiles=profiles), db=Db(),
              textgen=gen, log=Mock())


@pytest.fixture(autouse=True)
def repo_catalog(monkeypatch):
    monkeypatch.setattr(d, "load_catalog", lambda path=d.CATALOG_PATH: CATALOG)


def test_manual_divisions_are_untouched_and_model_not_called():
    gen = textgen(by_roles)
    ctx = make_ctx({"p": ["Recruiter"]}, manual=["Свои"], gen=gen)
    assert asyncio.run(d.effective_divisions(ctx)) == ["Свои"]
    gen._call.assert_not_called()


@pytest.mark.parametrize("roles,want", [(["Recruiter"], ["Рекрутер", "HR-менеджер"]), (["Backend Engineer"], ["Бэкенд разработчик"])])
def test_effective_divisions_by_profile_and_cached(roles, want):
    gen = textgen(by_roles)
    ctx = make_ctx({"p": roles}, gen=gen)
    assert asyncio.run(d.effective_divisions(ctx)) == want
    assert asyncio.run(d.effective_divisions(ctx)) == want          # второй проход — из кэша
    assert gen._call.call_count == 1 and d.cached_divisions(ctx) == want


def test_cache_is_per_roles_set():
    gen = textgen(by_roles)
    ctx = make_ctx({"p": ["Recruiter"]}, gen=gen)
    asyncio.run(d.effective_divisions(ctx))
    ctx.app.profiles = {"p": NS(target_roles=["Backend Engineer"])}
    assert asyncio.run(d.effective_divisions(ctx)) == ["Бэкенд разработчик"] and gen._call.call_count == 2


def test_failure_is_empty_not_cached_and_retried():
    ctx = make_ctx({"p": ["Recruiter"]}, gen=textgen(RuntimeError("down")))
    assert asyncio.run(d.effective_divisions(ctx)) == [] and ctx.db.kv == {}
    ctx.textgen = textgen(by_roles)
    assert asyncio.run(d.effective_divisions(ctx)) == ["Рекрутер", "HR-менеджер"]


def test_no_roles_means_no_filter_and_no_call():
    gen = textgen(by_roles)
    ctx = make_ctx({"p": []}, gen=gen)
    assert asyncio.run(d.effective_divisions(ctx)) == [] and not gen._call.called


def test_roles_of_all_profiles_are_merged():
    gen = textgen(lambda prompt: json.dumps([1, 3]))
    ctx = make_ctx({"a": ["Recruiter"], "b": ["Backend Engineer", "Recruiter"]}, gen=gen)
    assert d.profile_roles(ctx) == ["Recruiter", "Backend Engineer"]
    assert asyncio.run(d.effective_divisions(ctx)) == ["Рекрутер", "Бэкенд разработчик"]
