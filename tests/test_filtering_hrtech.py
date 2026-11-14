from pathlib import Path

import pytest
import yaml

from core.config import NegationCfg
from part_tg_monitor.filtering import _kw_hit, keyword_match

# Ключи HR-профиля (бывший глобальный список tg_monitor.filter.keywords, #148 п.2):
# ключи теперь живут только в профиле (filter_keywords / role_exclude). Здесь —
# реалистичный HR-набор для проверки семантики матча; стоп-слова — глобальные из config.yaml.
HR_KEYWORDS = [
    "recruit", "рекрут", "talent acquisition", "hr менеджер", "hr специалист", "hr-специалист",
    "менеджер по персоналу", "менеджер по подбору", "специалист по подбору", "специалист по персоналу",
    "подбор сотрудник", "поиск персонала", "поиск кандидатов", "хайринг", "наём", "ресёчер", "hiring",
    "staffing", "ta manager", "ta lead", "ta specialist", "talent partner", "talent sourcer", "sourcer",
    "найм", "sourcing", "headhunt", "хедхантер", "ресечер", "подбор персонала", "подбор кадров", "hrbp",
    "hr manager", "hr generalist", "hr business partner", "hr lead", "head of hr", "hr-менеджер", "эйчар",
    "people partner", "recruitment automation", "recruiting automation", "sourcing automation",
    "hr automation", "hr tech", "hrtech", "hr-tech", "ta operations", "talent acquisition operations",
    "recruiting operations", "recruitment operations", "автоматизация подбора", "автоматизация рекрут",
    "hr-технологии",
]
HR_ROLE_EXCLUDE = ["массов", "mass hiring", "volume hiring", "mass recruit"]


@pytest.fixture
def tg_filter():
    config_path = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
    with config_path.open(encoding="utf-8") as config_file:
        stop_words = yaml.safe_load(config_file)["tg_monitor"]["filter"]["stop_words"]
    return {"keywords": list(HR_KEYWORDS), "role_exclude": list(HR_ROLE_EXCLUDE), "stop_words": stop_words}


def _hr_profile():
    from core.config import Profile
    return Profile(filter_keywords=list(HR_KEYWORDS), role_exclude=list(HR_ROLE_EXCLUDE))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Recruitment Automation Specialist", "pass"),
        ("Менеджер по найму", "pass"),
        ("Специалист по найму персонала", "pass"),
        ("Sourcing Specialist", "pass"),
        ("HR Tech Project Manager", "pass"),
        ("автоматизация подбора", "pass"),
        ("Backend Developer", "reject"),
        ("Руководитель проектов строительства жилых домов", "reject"),
        ("Project Manager, логистика", "reject"),
        ("Специалист по кадровому учёту", "reject"),
        ("Recruitment Lead", "pass"),
        ("Руководитель проектов: автоматизация подбора", "pass"),
    ],
)
def test_hrtech_keyword_match(tg_filter, text, expected):
    decision, _, _ = keyword_match(text, tg_filter["keywords"], tg_filter["stop_words"], NegationCfg())
    assert decision == expected


def test_people_ops_keywords(tg_filter):
    assert "people ops" not in tg_filter["keywords"]
    assert "people operations" not in tg_filter["keywords"]
    assert "people program" not in tg_filter["keywords"]


def test_people_operations_manager_rejected(tg_filter):
    decision, _, _ = keyword_match(
        "People Operations Manager", tg_filter["keywords"], tg_filter["stop_words"], NegationCfg()
    )
    assert decision == "reject"


# Короткий/служебный англ. нефинальный токен ('ta', 'of') матчится точным словом,
# а не префиксом — поэтому 'ta manager' не ловит 'task/target/...', 'head of hr' не ловит
# 'head offer hr' и 'head office hrd'.
@pytest.mark.parametrize("text", ["task manager", "target manager", "taxi manager", "table manager", "target lead", "head offer hr", "head office hrd"])
def test_english_nonfinal_tokens_do_not_match_prefixes(tg_filter, text):
    assert keyword_match(text, tg_filter["keywords"], [], NegationCfg())[0] != "pass"


@pytest.mark.parametrize("text", ["ta manager", "TA Lead", "head of hr"])
def test_exact_english_nonfinal_tokens_match(tg_filter, text):
    assert keyword_match(text, tg_filter["keywords"], [], NegationCfg())[0] == "pass"


@pytest.mark.parametrize("text", ["подбор сотрудника", "подбору сотрудников"])
def test_employee_singular_and_plural_match(text):
    assert _kw_hit(text, "подбор сотрудник") is True


def test_hh_title_supplies_hr_context(tg_filter):
    keywords = tg_filter["keywords"]
    description = "Работа с международной командой и проведение интервью."
    assert keyword_match(description, keywords, [], NegationCfg())[0] != "pass"
    assert keyword_match("Digital recruiter\n" + description, keywords, [], NegationCfg())[0] == "pass"


@pytest.mark.parametrize("text", ["подбору персонала", "подбором персонала", "по подбору персонала", "подбор персонала"])
def test_phrase_matches_inflected_nonfinal_word(text):
    assert _kw_hit(text, "подбор персонала") is True


@pytest.mark.parametrize("text", ["Менеджер по подбору персонала", "HR менеджер", "точечный хайринг", "Talent Acquisition Manager"])
def test_expanded_hr_keywords(tg_filter, text):
    assert keyword_match(text, tg_filter["keywords"], [], NegationCfg())[0] == "pass"


@pytest.mark.parametrize("text", ["user acquisition", "customer acquisition"])
def test_acquisition_alone_is_not_hr_context(tg_filter, text):
    assert keyword_match(text, tg_filter["keywords"], [], NegationCfg())[0] != "pass"


def test_keyword_phrase_matches_newline(tg_filter):
    decision, matched, _ = keyword_match(
        "Talent Acquisition\nOperations Lead", tg_filter["keywords"], tg_filter["stop_words"], NegationCfg()
    )
    assert decision == "pass"
    assert "talent acquisition operations" in matched


@pytest.mark.parametrize("keyword", [
    "recruitment automation", "recruiting automation", "sourcing automation",
    "hr automation", "hr tech", "hrtech", "hr-tech", "ta operations",
    "talent acquisition operations", "recruiting operations", "recruitment operations",
    "автоматизация подбора", "автоматизация рекрут", "hr-технологии",
])
def test_new_keyword_matches(tg_filter, keyword):
    assert keyword in tg_filter["keywords"]
    decision, matched, _ = keyword_match(keyword, tg_filter["keywords"], tg_filter["stop_words"], NegationCfg())
    assert decision == "pass"
    assert keyword in matched


@pytest.mark.parametrize("text", [
    "Менеджер по массовому подбору персонала", "Рекрутер на массовый подбор",
    "массовому подбору", "mass hiring specialist", "volume hiring recruiter",
    "mass recruitment specialist",
])
def test_role_exclude_rejects_mass_hiring(tg_filter, text):
    for stop_words in (tg_filter["role_exclude"],
                       tg_filter["stop_words"] + tg_filter["role_exclude"]):
        decision, _, reason = keyword_match(text, tg_filter["keywords"], stop_words, NegationCfg())
        assert decision == "reject"
        assert reason.startswith("стоп-слово:")


@pytest.mark.parametrize("text", [
    "Менеджер по подбору персонала", "Digital recruiter", "Talent Acquisition Manager",
])
def test_role_exclude_keeps_target_roles(tg_filter, text):
    for stop_words in (tg_filter["role_exclude"],
                       tg_filter["stop_words"] + tg_filter["role_exclude"]):
        assert keyword_match(text, tg_filter["keywords"], stop_words, NegationCfg())[0] == "pass"


def test_tg_classify_rejects_role_before_llm(tg_filter):
    import asyncio
    from types import SimpleNamespace

    from core.config import TgFilterCfg
    from part_tg_monitor import _classify

    f = TgFilterCfg(stop_words=tg_filter["stop_words"], llm_on_keyword_match_only=False)
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=f)),
                                              profile=_hr_profile()))
    result = asyncio.run(_classify(ctx, "Рекрутер на массовый подбор"))
    assert result[0] == "rejected"
    assert result[2] == "role_exclude: массов"


def test_tg_classify_cuts_hybrid_without_remote_requirement(tg_filter):
    import asyncio
    from types import SimpleNamespace

    from core.config import TgFilterCfg
    from core.relocation import OFFICE_CUT_REASON
    from part_tg_monitor import _classify

    f = TgFilterCfg(stop_words=tg_filter['stop_words'], require_remote=False)
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=f)),
                                              profile=_hr_profile()))
    result = asyncio.run(_classify(ctx, 'Рекрутер, гибридный формат'))
    assert result[0] == 'rejected' and result[2] == OFFICE_CUT_REASON
