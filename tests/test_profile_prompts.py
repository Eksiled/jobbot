from pathlib import Path

import pytest
import yaml

from core.config import Profile
from core.text_gen import TextGen, _domain_names


def prompts_for(profile):
    generator = TextGen.__new__(TextGen)
    generator.db = None
    generator.fallback = None
    generator.relevance_model = "test"
    prompts = []

    def call(model, prompt, **kwargs):
        prompts.append(prompt)
        return ("RELEVANT\nok", "50\nok", '{"score": 50}')[len(prompts) - 1]

    generator._call = call
    generator.relevance("вакансия", profile)
    generator.match_score("вакансия", profile)
    generator.analyze_vacancy("вакансия", profile)
    return prompts


def test_profile_matching_fields_and_defaults():
    empty = Profile()
    assert (empty.target_sphere, empty.seniority) == ("", "")
    assert (empty.relevant_examples, empty.reject_examples, empty.target_domains) == ([], [], [])
    profile = Profile(target_sphere="PM", seniority="Lead", relevant_examples=["PM"],
                      reject_examples=["QA"], target_domains=["IT"], domains=["other"])
    assert profile.target_domains == ["IT"] and profile.domains == ["other"]
    assert profile.relevant_examples == ["PM"] and profile.reject_examples == ["QA"]
    assert profile.target_sphere == "PM" and profile.seniority == "Lead"


def test_owner_fields_are_used_in_actual_prompts():
    path = Path(__file__).resolve().parents[1] / "config" / "profile.example.yaml"
    profile = Profile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    relevance, match, analyze = prompts_for(profile)
    assert profile.target_sphere in relevance
    for example in profile.relevant_examples + profile.reject_examples:
        assert example in relevance
    for prompt in (match, analyze):
        assert profile.target_sphere in prompt and profile.seniority in prompt
        assert _domain_names(profile.target_domains) in prompt  # codes shown as labels


def test_relevance_cache_key_differs_by_profile():
    """Инвариант мультиюзера: relevance() кэширует С УЧЁТОМ профиля (ключ от промпта).
    Иначе HR-бот и PM-бот на одной вакансии схлопнут вердикт (кросс-профиль коллизия)."""
    class _DB:
        def __init__(self):
            self.keys = []
        def cache_get(self, key):
            self.keys.append(key)
            return None
        def cache_set(self, *a, **k):
            pass

    def key_for(profile):
        g = TextGen.__new__(TextGen)
        g.db = _DB()
        g.fallback = None
        g.relevance_model = "test"
        g._call = lambda model, prompt, **kw: "RELEVANT\nок"
        g.relevance("вакансия", profile)
        return g.db.keys[0]

    hr = Profile(target_sphere="HR / рекрутинг / подбор", relevant_examples=["Рекрутер"],
                 reject_examples=["Project Manager"])
    pm = Profile(target_sphere="управление IT-проектами", relevant_examples=["Project Manager"],
                 reject_examples=["Рекрутер"])
    assert key_for(hr) != key_for(pm)


@pytest.mark.parametrize("profile", [Profile(), Profile(target_sphere="project management",
                         relevant_examples=["Project Manager"], reject_examples=["QA"])])
def test_minimal_and_other_profiles_render(profile):
    relevance, match, analyze = prompts_for(profile)
    assert all("вакансия" in prompt for prompt in (relevance, match, analyze))
    if profile.target_sphere:
        assert profile.target_sphere in relevance
        assert "должность в HR / рекрутинге" not in relevance
