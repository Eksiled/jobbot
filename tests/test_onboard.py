import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from docx import Document

from core.config import Profile
from core.cv_read import read_cv
from core.onboard import (
    ONBOARD_PROMPT,
    _clean_experience,
    build_config_suggestions,
    build_profile_yaml,
    extract_from_cv,
    onboard,
    resolve_hh_roles,
)
from part_onboard import _profiles_text


def test_new_operator_channels_do_not_inherit(tmp_path, monkeypatch):
    import core.config as config_module
    from part_onboard import summary_text

    for name in ('EXTRA_CHANNELS_PATH', 'REMOVED_CHANNELS_PATH', 'OVERRIDES_PATH'):
        monkeypatch.setattr(config_module, name, tmp_path / name)
    proposal = build_config_suggestions({})
    assert proposal['tg_monitor']['channels'] == []
    config = tmp_path / 'config.yaml'
    local = tmp_path / 'local.yaml'
    profile = tmp_path / 'profile.yaml'
    profile_local = tmp_path / 'profile.local.yaml'
    config.write_text(yaml.safe_dump({'tg_monitor': {'channels': ['@owner']}}), encoding='utf-8')
    local.write_text(yaml.safe_dump(proposal, allow_unicode=True), encoding='utf-8')
    profile.write_text('{}', encoding='utf-8')
    profile_local.write_text('{}', encoding='utf-8')
    app = config_module.load_app(config, profile, local, profile_local)
    assert app.cfg.tg_monitor.channels == []
    assert '/channels' in summary_text({'config': proposal})
    assert '/channels' not in summary_text({'config': {}})


def test_product_cv_cleanup_and_contacts(caplog):
    data = {'headline': 'Senior Product Manager', 'target_roles': ['Product Manager'],
            'experience': [{'company': 'A', 'role': 'Project Manager'}],
            'reject_examples': ['Project Manager', 'Recruiter'],
            'filter_keywords': ['product manager', 'product', 'метрики', 'финтех', 'e-commerce',
                                'discovery', 'roadmap', 'продакт менеджер']}
    result = extract_from_cv('Telegram: @pm_ivanov', textgen(json.dumps(data)))
    assert result['contacts']['telegram'] == '@pm_ivanov'
    assert result['reject_examples'] == ['Recruiter']
    assert result['filter_keywords'] == ['product manager', 'продакт менеджер']
    assert 'discarded' in caplog.text


def test_contact_evidence_and_ambiguity(caplog):
    from core.onboard import extract_contacts
    assert extract_contacts('email user@example.com; @first_user @second_user') == {'email': 'user@example.com'}
    assert extract_contacts('TG: t.me/First_user @second_user')['telegram'] == '@First_user'
    result = extract_from_cv('Email: person@example.com https://t.me/Real_user', textgen(json.dumps({
        'contacts': {'telegram': '@Real_user', 'email': 'fake@example.com', 'website': 'https://fake.example'}})))
    assert result['contacts'] == {'telegram': '@Real_user', 'email': 'person@example.com'}


def test_cv_extraction_finds_late_unlabeled_telegram_and_prefers_labeled():
    cv = 'Experience\n' * 29 + '@first_user'
    assert extract_from_cv(cv, textgen('{}'))['contacts']['telegram'] == '@first_user'
    assert extract_from_cv(cv + '\nTelegram: @chosen_user', textgen('{}'))['contacts']['telegram'] == '@chosen_user'


@pytest.mark.parametrize(('cv', 'expected'), [
    ('Experience: @acme_jobs', {}),
    ('тг: @ivan_pm', {'telegram': '@ivan_pm'}),
    ('Telegram — @ivan_pm', {'telegram': '@ivan_pm'}),
    ('телеграмм @ivan_pm', {'telegram': '@ivan_pm'}),
])
def test_telegram_requires_label_or_link(cv, expected):
    from core.onboard import extract_contacts

    assert extract_contacts(cv) == expected


def test_rejects_only_overlap_complete_roles():
    from core.onboard import _clean_rejects

    assert _clean_rejects(['Sales Manager', 'Marketing Manager'], ['Manager']) == [
        'Sales Manager', 'Marketing Manager']
    assert _clean_rejects(['Project Manager', 'Recruiter'], ['Senior Project Manager', 'Recruiter']) == []


def test_rejects_match_stemmed_contiguous_role_words():
    from core.onboard import _clean_rejects

    rejects = ['Product Management Lead', 'Project Manager', 'Sales Manager', 'Product Designer', 'Product Analyst']
    assert _clean_rejects(rejects, ['Product Manager']) == rejects[1:]
    assert _clean_rejects(['Менеджер проекта'], ['Менеджер проектов']) == []
    assert _clean_rejects(['Sales Manager'], ['Manager']) == ['Sales Manager']
    assert _clean_rejects(['Product Lead Manager'], ['Product Manager']) == ['Product Lead Manager']


def test_rejects_suffix_stemming_preserves_distinct_roles():
    from core.onboard import _clean_rejects

    rejects = ['Production Manager', 'Product Management Lead']
    assert _clean_rejects(rejects, ['Product Manager']) == ['Production Manager']
    assert _clean_rejects(['Менеджер проекта'], ['Менеджер проектов']) == []
    assert _clean_rejects(['Recruiter', 'Recruiter Lead', 'Sales'], ['Recruiter']) == [
        'Recruiter Lead', 'Sales']
    assert _clean_rejects(['Recruitment'], ['Recruiter']) == []
    assert _clean_rejects(['Production'], ['Product']) == ['Production']
    assert _clean_rejects(['Products'], ['Product']) == []


def test_broad_keywords_do_not_override_role_markers():
    from core.onboard import _clean_keywords

    roles = ['hr', 'recruiter', 'рекрутер', 'маркетолог', 'дизайнер', 'бухгалтер',
             'трейдер', 'разработчик', 'developer', 'designer']
    assert _clean_keywords({'filter_keywords': ['маркетинг', 'trading', 'finance', 'ux', *roles]}) == roles
    assert _clean_keywords({'target_roles': ['finance'], 'filter_keywords': ['finance']}) == ['finance']


def test_telegram_service_paths_share_the_core_set():
    from core.onboard import _TG_RESERVED
    from core.text_match import TG_SERVICE_PATHS
    from part_tg_monitor.discovery import _SKIP

    assert _SKIP is TG_SERVICE_PATHS
    assert all(re.fullmatch(_TG_RESERVED, path) for path in TG_SERVICE_PATHS)
    assert not re.fullmatch(_TG_RESERVED, 'ordinary_channel')


@pytest.mark.parametrize('path', [
    'joinchat/AbCdEf123', '+AbCdEf123', 's/channelname', 'addstickers/pack',
    'share/url', 'c/123', 'proxy', 'iv', 'addlist/example', 'channelname/post',
])
def test_telegram_service_paths_are_not_contacts(path):
    from core.onboard import extract_contacts

    cv = 'https://t.me/' + path
    assert 'telegram' not in extract_contacts(cv)
    assert 'telegram' not in extract_from_cv(cv, textgen(json.dumps({'contacts': {'telegram': '@joinchat'}})))['contacts']


@pytest.mark.parametrize('punctuation', ['.', ','])
def test_email_sentence_punctuation(punctuation):
    from core.onboard import extract_contacts

    assert extract_contacts('Contact: person@example.com' + punctuation) == {'email': 'person@example.com'}


def test_role_keyword_is_kept_when_also_a_skill():
    from core.onboard import _clean_keywords

    assert _clean_keywords({'skills': ['Product Manager'], 'filter_keywords': ['Product Manager']}) == [
        'Product Manager']


def test_keyword_fallback_and_role_boundary():
    data = {'headline': 'Senior Project Manager', 'target_roles': ['Recruiter'],
            'reject_examples': ['Project Manager', 'Sales Manager', 'Recruiter'],
            'filter_keywords': ['product', 'fintech']}
    result = extract_from_cv('CV', textgen(json.dumps(data)))
    assert result['filter_keywords'] == ['Recruiter']
    assert result['reject_examples'] == ['Sales Manager']
    result = extract_from_cv('CV', textgen(json.dumps({'filter_keywords': ['crypto recruiter']})))
    assert result['filter_keywords'] == ['crypto recruiter']


@pytest.mark.parametrize('field,value', [
    ('role', 'ФРИЛАНСЕР'), ('period', 'self-employed'),
    ('highlights', ['ИП']), ('role', 'independent contractor'),
    ('role', 'индивидуальный предприниматель'), ('role', 'самозанятый'),
])
def test_experience_retains_unnamed_freelance(field, value):
    entry = {'company': '', 'role': '', 'period': '', 'highlights': []}
    entry[field] = value
    cv_text = value if isinstance(value, str) else value[0]
    assert _clean_experience([entry], cv_text) == [{**entry, 'company': 'Фриланс'}]


def test_unnamed_freelance_requires_cv_evidence(caplog):
    entry = {'company': '', 'role': 'Фрилансер', 'period': '', 'highlights': []}
    assert _clean_experience([entry], 'Опыт рекрутера') == []
    assert 'discarded' in caplog.text
    assert _clean_experience([{**entry, 'role': 'Recruiter'}], 'Фриланс') == []


@pytest.mark.parametrize('role', ['Recruiter', 'типография'])
def test_experience_drops_unnamed_non_freelance(role, caplog):
    assert _clean_experience([{'company': '', 'role': role}], '') == []
    assert 'discarded' in caplog.text


def test_profiles_text_formats_bindings_and_fallback_roles():
    profiles = [
        SimpleNamespace(key='technical_key', title='Лид рекрутмента', hh_title='Recruitment Lead',
                        professional_role=[1, 2, 2]),
        SimpleNamespace(key='other_key', title='ПМ HR-tech', hh_title='', professional_role=[]),
    ]
    hh = SimpleNamespace(search=SimpleNamespace(professional_role=[3, 4, 5]))
    text = _profiles_text(profiles, hh)
    assert '👥 Профили (2)' in text
    assert 'Лид рекрутмента\n   HH: Recruitment Lead · ролей 2' in text
    assert 'ПМ HR-tech\n   HH: ⚠️ резюме не привязано · ролей 3' in text
    assert 'technical_key' not in text and 'other_key' not in text
    assert '⭐' not in text


def textgen(response):
    return SimpleNamespace(relevance_model="model", _call=Mock(return_value=response))


def test_read_text_encodings_and_whitespace(tmp_path):
    path = tmp_path / "cv.txt"
    path.write_bytes(("Опыт работы  специалистом\n\n" * 5).encode("cp1251"))
    assert read_cv(path) == "\n".join(["Опыт работы специалистом"] * 5)
    path.write_text("A " * 50, encoding="utf-8")
    assert read_cv(path).count("A") == 50


def test_read_docx_order_and_table(tmp_path):
    doc = Document()
    doc.add_paragraph("First paragraph " * 3)
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Table content " * 3
    doc.add_paragraph("Final paragraph " * 3)
    path = tmp_path / "cv.docx"
    doc.save(path)
    text = read_cv(path)
    assert text.index("First") < text.index("Table") < text.index("Final")


def test_read_pdf_all_pages(tmp_path, monkeypatch):
    path = tmp_path / "cv.pdf"
    path.touch()
    pages = [SimpleNamespace(extract_text=lambda: "First page " * 5),
             SimpleNamespace(extract_text=lambda: "Second page " * 5)]
    monkeypatch.setattr("core.cv_read.PdfReader", lambda _: SimpleNamespace(pages=pages))
    assert "First page" in read_cv(path) and "Second page" in read_cv(path)


def test_invalid_cv(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_cv(tmp_path / "missing.txt")
    path = tmp_path / "cv.txt"
    path.write_text("  ", encoding="utf-8")
    with pytest.raises(ValueError, match="пустой"):
        read_cv(path)
    path = tmp_path / "broken.docx"
    path.write_bytes(b"invalid")
    with pytest.raises(ValueError):
        read_cv(path)
    path = tmp_path / "cv.jpg"
    path.touch()
    with pytest.raises(ValueError):
        read_cv(path)


@pytest.mark.parametrize("fenced", [False, True])
def test_extract(fenced):
    raw = json.dumps({"name": "Test", "target_roles": ["Recruiter"]})
    generator = textgen(f"```json\n{raw}\n```" if fenced else raw)
    result = extract_from_cv("CV {text}", generator)
    assert result["name"] == "Test"
    assert result["target_roles"] == ["Recruiter"]
    assert result["skills"] == [] and result["summary"] == ""
    generator._call.assert_called_once_with("model", ONBOARD_PROMPT.format(cv_text="CV {text}"),
                                            max_tokens=4000, effort="low", temperature=0.2)


def test_onboard_prompt_requests_workplace_facts():
    for text in ('"metrics"', '"experience"', 'ТОЛЬКО из текста CV',
                 'никогда не выдумывай числа, компании или результаты', 'metrics = []',
                 'Один факт = одно место работы', 'не переноси тип бизнеса или продукт'):
        assert text in ONBOARD_PROMPT


def test_extract_and_profile_keep_workplace_facts():
    data = {"metrics": ["Example Co: 20 проектов"],
            "experience": [{"company": "Example Co", "role": "PM", "period": "2020–2022",
                            "highlights": ["SaaS lead-gen"]}, {"role": "Recruiter"}]}
    extracted = extract_from_cv("CV 20", textgen(json.dumps(data)))
    assert extracted["metrics"] == data["metrics"]
    assert extracted["experience"] == [data["experience"][0]]
    profile = build_profile_yaml(extracted)
    assert profile["metrics"] == extracted["metrics"]
    assert profile["experience"] == extracted["experience"]
    loaded = yaml.safe_load(yaml.safe_dump(profile, allow_unicode=True))
    assert Profile.model_validate(loaded).experience == extracted["experience"]


@pytest.mark.parametrize("metrics", [None, "bad"])
def test_extract_discards_malformed_metrics(metrics, caplog):
    result = extract_from_cv("CV", textgen(json.dumps({"metrics": metrics, "name": "Test"})))
    assert result["metrics"] == [] and result["name"] == "Test"
    assert "Invalid metrics" in caplog.text


def test_extract_keeps_valid_metrics_from_partial_list(caplog):
    result = extract_from_cv("CV", textgen(json.dumps({"metrics": ["valid", 42, "  ", "also valid"]})))
    assert result["metrics"] == ["valid", "also valid"]
    assert "Invalid metrics item" in caplog.text


def test_extract_drops_experience_without_company(caplog):
    items = [{"company": " ", "role": "PM", "highlights": ["Fact"]}, {"role": "Recruiter"}]
    result = extract_from_cv("CV", textgen(json.dumps({"experience": items})))
    assert result["experience"] == []
    assert "Invalid experience item" in caplog.text


def test_extract_drops_unsupported_numbers_in_facts(caplog):
    data = {"metrics": ["Company: 10 hires", "Company: 10 and 99 hires", "No numbers"],
            "experience": [{"company": "Company", "highlights": ["10 hires", "99 hires", "Led team"]}]}
    result = extract_from_cv("CV: 10 hires", textgen(json.dumps(data)))
    assert result["metrics"] == ["Company: 10 hires", "No numbers"]
    assert result["experience"][0]["highlights"] == ["10 hires", "Led team"]
    metrics_log = next(record.getMessage() for record in caplog.records
                       if "in metrics item" in record.getMessage())
    highlight_log = next(record.getMessage() for record in caplog.records
                         if "in experience highlight" in record.getMessage())
    assert "Company: 10 and 99 hires" in metrics_log and "['99']" in metrics_log
    assert "99 hires" in highlight_log and "['99']" in highlight_log
    assert "Company" in highlight_log


@pytest.mark.parametrize("cv_number", ["22 742", "22\u00a0742"])
def test_extract_normalizes_number_formatting(cv_number):
    metrics = ["Company: 22742", "Company: 22 742", "Company: 1.5"]
    result = extract_from_cv(f"CV: {cv_number}; 1,5", textgen(json.dumps({"metrics": metrics})))
    assert result["metrics"] == metrics


def test_extract_discards_malformed_experience_items(caplog):
    valid = {"company": "Company", "role": "PM", "period": "2024", "highlights": ["Fact"]}
    items = [valid, "bad", {"company": 1}, {"role": "PM", "period": None},
             {"company": "Company", "highlights": [42]}, {"company": "", "role": "  "}]
    result = extract_from_cv("CV", textgen(json.dumps({"experience": items})))
    assert result["experience"] == [valid]
    assert "Invalid experience item" in caplog.text


def test_extract_discards_malformed_experience_list(caplog):
    result = extract_from_cv("CV", textgen(json.dumps({"experience": {}})))
    assert result["experience"] == []
    assert "Invalid experience" in caplog.text


@pytest.mark.parametrize("raw", ["bad answer", "[]", '{"skills": "bad"}'])
def test_extract_rejects_bad_response(raw):
    with pytest.raises(ValueError, match="Некорректный ответ"):
        extract_from_cv("CV", textgen(raw))


def test_build_and_onboard(tmp_path, monkeypatch):
    monkeypatch.setattr("core.onboard.select_hh_roles", lambda *args: {"roles": [], "source": "llm"})
    cv = tmp_path / "cv.md"
    cv.write_text("Experience " * 10, encoding="utf-8")
    real_profile = tmp_path / "profile.local.yaml"
    real_config = tmp_path / "config.local.yaml"
    real_profile.write_text("original", encoding="utf-8")
    real_config.write_text("original", encoding="utf-8")
    data = {"experience_domains": ["crypto"], "filter_keywords": ["hr"], "role_exclude": ["sales"]}
    result = onboard(cv, tmp_path, textgen(json.dumps(data)))
    assert result["profile"] == build_profile_yaml(data)
    assert result["profile"]["domains"] == ["crypto"]
    assert result["config"] == build_config_suggestions(data)
    assert result["config"]["resumes"][0]["professional_role"] == []
    assert result["config"]["hh"]["search"] == {"professional_role": [], "schedule": "remote"}
    assert yaml.safe_load(result["proposed_paths"][0].read_text(encoding="utf-8")) == result["profile"]
    assert real_profile.read_text() == real_config.read_text() == "original"


def test_roles_offline(monkeypatch):
    monkeypatch.setattr("core.onboard.all_hh_roles", Mock(side_effect=AssertionError("network")))
    catalog = {"categories": [{"roles": [{"id": "1", "name": "Руководитель проектов"},
                                           {"id": "2", "name": "Менеджер проектов"}]}]}
    result = resolve_hh_roles(["Руководитель проектов", "Несуществующая роль"], catalog)
    assert result[0]["candidates"][0] == {"id": "1", "name": "Руководитель проектов"}
    assert result[1]["candidates"] == []


def test_roles_deduplicate_before_top_three():
    repeated = {"id": "107", "name": "Руководитель проектов"}
    other = {"id": "108", "name": "Руководитель проектов и программ"}
    catalog = {"categories": [{"roles": [repeated]}, {"roles": [repeated]},
                              {"roles": [repeated, other]}]}
    result = resolve_hh_roles(["Руководитель проектов"], catalog)
    assert result[0]["candidates"] == [repeated, other]


def test_network_error(monkeypatch):
    monkeypatch.setattr("core.onboard.all_hh_roles", Mock(side_effect=OSError("offline")))
    assert resolve_hh_roles(["role"]) == []


def test_onboard_roles_and_work_format(tmp_path, monkeypatch):
    monkeypatch.setattr("core.onboard.select_hh_roles", lambda *args: {"roles": [
        {"id": 12, "name": "Role"}, {"id": 13, "name": "Other"}], "source": "llm"})
    cv = tmp_path / "cv.txt"
    cv.write_text("experience " * 20, encoding="utf-8")
    result = onboard(cv, tmp_path, textgen(json.dumps({"work_format": "office"})))
    assert result["config"]["resumes"][0]["professional_role"] == [12, 13]
    assert result["profile"]["work_format"] == "office"
    assert result["profile"]["location"].startswith("TODO:")
    assert build_profile_yaml({})["work_format"] == "remote"


def test_profile_inherits_base_contacts_only_when_empty():
    base = {"telegram": "@base", "email": "base@example.com"}
    assert build_profile_yaml({}, base)["contacts"] == base
    assert build_profile_yaml({"contacts": {}}, base)["contacts"] == base
    assert build_profile_yaml({"contacts": {"telegram": "@cv"}}, base)["contacts"] == {"telegram": "@cv"}
    extracted = extract_from_cv("cv Telegram: @valid_user", textgen(json.dumps({"contacts": {"telegram": "@valid_user"}})))
    assert build_profile_yaml(extracted, base)["contacts"] == {"telegram": "@valid_user"}


@pytest.mark.parametrize('direction, expected', [('product', 'product'), ('other', ''), ([], ''), (None, '')])
def test_onboard_direction(direction, expected):
    extracted = extract_from_cv('cv', textgen(json.dumps({'direction': direction})))
    assert extracted['direction'] == expected
    assert build_profile_yaml(extracted)['direction'] == expected


@pytest.mark.parametrize('contacts', ['invalid', ['invalid'], {'telegram': 42}])
def test_extract_ignores_malformed_optional_contacts(contacts):
    extracted = extract_from_cv('cv', textgen(json.dumps({
        'contacts': contacts, 'target_roles': ['Recruiter'], 'skills': ['Hiring'],
    })))
    assert extracted['contacts'] == {}
    assert extracted['target_roles'] == ['Recruiter'] and extracted['skills'] == ['Hiring']
    assert build_profile_yaml(extracted, {'telegram': '@base'})['contacts'] == {'telegram': '@base'}


@pytest.mark.parametrize('base', ['invalid', ['invalid'], 42])
def test_profile_ignores_non_dict_base_contacts(base):
    assert build_profile_yaml({}, base)['contacts'] == {}


def test_config_suggestions_skip_invalid_role_ids(caplog):
    roles = [
        {"id": "12"}, {"id": "invalid"}, {}, {"id": None}, {"id": "12"},
    ]
    result = build_config_suggestions({}, roles)
    assert result["resumes"][0]["professional_role"] == [12]
    assert "Invalid HH role candidate id" in caplog.text


def test_select_hh_roles_closed_catalog_and_fenced_json(caplog):
    from core.onboard import select_hh_roles

    catalog = {"categories": [{"roles": [{"id": "1", "name": "Тестировщик"},
                                          {"id": "2", "name": "Менеджер"}]}]}
    gen = textgen('```json\n["1", 1]\n```')
    assert select_hh_roles(["QA Engineer"], [], gen, catalog) == {"roles": [{"id": 1, "name": "Тестировщик"}], "source": "llm"}
    assert select_hh_roles(["Менеджер проектов"], [], textgen('[1, 999]'), catalog) == {"roles": [], "source": "fallback"}
    assert "unknown ID: 999" in caplog.text


@pytest.mark.parametrize("response", [None, "garbage", '[1, true]', '{"id": 1}'])
def test_select_hh_roles_fallback_all_matches(response):
    from core.onboard import select_hh_roles

    catalog = {"categories": [{"roles": [{"id": str(i), "name": f"Тестировщик {i}"}
                                          for i in range(1, 6)]}]}
    gen = None if response is None else textgen(response)
    assert [r["id"] for r in select_hh_roles(["Тестировщик"], [], gen, catalog)["roles"]] == list(range(1, 6))


@pytest.mark.parametrize("query,role,expected", [
    ("менеджер", "Менеджер", False),
    ("менеджер", "Менеджер проектов", False),
    ("Тестировщик", "Тестировщик", True),
    ("Руководитель проектов", "Руководитель проектов", True),
    ("Senior руководитель проектов", "Руководитель проектов", True),
    ("QA-инженер", "Тестировщик", False),
    ("тест", "Тестировщик", False),
    ("  ТЕСТИРОВЩИК! ", "Тестировщик", True),
])
def test_fallback_hh_role_matches(query, role, expected):
    from core.onboard import _fallback_hh_role_matches

    assert _fallback_hh_role_matches(query, role) is expected


def test_select_hh_roles_prompt_budget():
    from core.onboard import select_hh_roles

    catalog = {"categories": [{"roles": [{"id": "1", "name": "Tester"}]}]}
    gen = textgen("[]")
    gen._call = Mock(return_value="[]")
    targets = [f"target{i}-" + "x" * 100 for i in range(11)]
    hints = [f"hint{i}-" + "y" * 100 for i in range(11)]
    select_hh_roles(targets, hints, gen, catalog)
    args, kwargs = gen._call.call_args
    assert kwargs["max_tokens"] == 500
    assert json.dumps([item[:80] for item in targets[:10]], ensure_ascii=False) in args[1]
    assert json.dumps([item[:80] for item in hints[:10]], ensure_ascii=False) in args[1]
    assert "target10-" not in args[1] and "hint10-" not in args[1]


def test_select_hh_roles_exception_and_empty_verdict(monkeypatch):
    from core.onboard import select_hh_roles

    catalog = {"categories": [{"roles": [{"id": "1", "name": "Tester"}]}]}
    gen = textgen("[]")
    gen._call = Mock(side_effect=RuntimeError("offline"))
    assert select_hh_roles(["Tester"], [], gen, catalog) == {"roles": [{"id": 1, "name": "Tester"}], "source": "fallback"}
    assert select_hh_roles(["Tester"], [], textgen("[]"), catalog) == {"roles": [], "source": "llm"}
    monkeypatch.setattr("core.onboard.all_hh_roles", Mock(side_effect=OSError("offline")))
    assert select_hh_roles(["Tester"], [], textgen("[1]")) == {"roles": [], "source": "unavailable"}


def test_fallback_generic_phrases_and_input_limits():
    from core.onboard import select_hh_roles

    catalog = {"categories": [{"roles": [{"id": "1", "name": "Руководитель отдела персонала"},
                                            {"id": "2", "name": "Руководитель отдела продаж"},
                                            {"id": "3", "name": "Tester"}]}]}
    assert select_hh_roles(["Руководитель отдела"], [], None, catalog)["roles"] == []
    assert select_hh_roles(["Руководитель отдела персонала"], [], None, catalog)["roles"] == [
        {"id": 1, "name": "Руководитель отдела персонала"}]
    assert select_hh_roles(["head of"], [], None, catalog)["roles"] == []
    assert select_hh_roles(["x"] * 10 + ["Tester"], [], None, catalog)["roles"] == []
    assert select_hh_roles(["x" * 80 + " Tester"], [], None, catalog)["roles"] == []


def test_role_selection_propagates_programming_errors_and_uses_catalog(monkeypatch):
    from core.onboard import select_hh_roles

    fetch = Mock(return_value={1: "Tester"})
    monkeypatch.setattr("core.onboard.all_hh_roles", fetch)
    gen = textgen("[]")
    gen._call = Mock(side_effect=AttributeError("provider error"))
    assert select_hh_roles(["Tester"], [], gen)["source"] == "fallback"
    fetch.assert_called_once_with()
    gen._call.side_effect = TypeError("bug")
    assert select_hh_roles(["Tester"], [], gen)["source"] == "fallback"
    with pytest.raises(TypeError):
        select_hh_roles([object()], [], gen)


def test_empty_roles_catalog_is_retried(monkeypatch):
    import core.catalogs as catalogs

    fetch = Mock(side_effect=[{"categories": []}, {"categories": [{"roles": [{"id": "1", "name": "Tester"}]}]}])
    monkeypatch.setattr(catalogs, '_roles_cache', None)
    monkeypatch.setattr(catalogs, '_fetch_json', fetch)
    assert catalogs.all_hh_roles() == {}
    assert catalogs._roles_cache is None
    assert catalogs.all_hh_roles() == {1: 'Tester'}
    assert fetch.call_count == 2


def test_role_selection_reuses_catalog_cache(monkeypatch):
    import core.catalogs as catalogs
    from core.onboard import select_hh_roles

    fetch = Mock(return_value={"categories": [{"roles": [{"id": "1", "name": "Tester"}]}]})
    monkeypatch.setattr(catalogs, '_roles_cache', None)
    monkeypatch.setattr(catalogs, '_fetch_json', fetch)
    select_hh_roles(['Tester'], [], None)
    select_hh_roles(['Tester'], [], None)
    fetch.assert_called_once_with('https://api.hh.ru/professional_roles')
