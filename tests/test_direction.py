"""Чистая классификация направлений каталога."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.db import DB
from core.direction import (
    classify_direction,
    classify_domain,
    direction_scores,
    domain_scores,
    profile_direction,
    strip_contacts,
)
from core.text_gen import TextGen
from part_tg_monitor.hashtag_discovery import direction_hit
from scripts.catalog_label_directions import classify_with_llm


@pytest.mark.parametrize(("posts", "expected"), [
    (["Ищем рекрутера", "Talent acquisition specialist"], "hr"),
    (["Backend developer", "Ищем разработчика"], "engineering"),
    (["SMM specialist", "Ищем маркетолога"], "marketing"),
    (["Crypto trader", "Финансовый аналитик в крипто"], "finance"),
])
def test_clear_direction(posts, expected):
    assert classify_direction(posts)[0] == expected


def test_mixed_and_weak_channels():
    assert classify_direction(["HR recruiter", "Рекрутер", "Backend developer", "DevOps"])[0] == "mixed"
    assert classify_direction(["recruiter", "developer"]) == ("mixed", 0.0)
    assert classify_direction([]) == ("other", 0.0)
    assert classify_direction(["Ищем рекрутера"]) == ("other", 0.0)
    assert classify_direction(["crypto fintech", "crypto fintech"]) == ("other", 0.0)


def test_domain_boundaries_and_thresholds():
    scores = domain_scores(["inquiring occasion shift definition скрипт"])
    assert all(value == 0 for value in scores.values())
    assert classify_domain(["acquiring casino HFT крипто DeFi protocol", "HFT job"]) == "hft"
    assert classify_domain(["DeFi protocol", "DeFi protocol job"]) == "crypto"
    assert classify_domain(["casino job", "casino role"] + [f"unrelated {i}" for i in range(9)]) == "none"
    assert classify_domain(["casino job", "casino role"] + [f"unrelated {i}" for i in range(8)]) == "igaming"
    assert classify_domain([], " Криптовалюты ") == "crypto"
    assert classify_domain(["nothing"], "Букмекерство") == "igaming"
    assert classify_domain([], "криптовалюты") == "none"


def test_counts_posts_and_word_boundaries():
    scores = direction_scores(["recruiter recruiter recruiter", "recruiter", "through"])
    assert scores["hr"] == 2
    assert all(value == 0 for value in direction_scores([]).values())
    assert direction_scores(["through"])["hr"] == 0


def test_reposts_count_once_for_direction_and_domain():
    posts = ["Talent Acquisition & Recruitment Assistant"] * 4 + [
        "Packer", "Driver", "Waiter", "Cashier",
    ]
    assert direction_scores(posts)["hr"] == 1
    assert classify_direction(posts)[0] != "hr"
    assert domain_scores([" Crypto\tjob ", "crypto job", "CRYPTO\nJOB"])["crypto"] == 1
    assert direction_scores([" Recruiter\tjob ", "recruiter job", "RECRUITER\nJOB"])["hr"] == 1


def test_domain_share_uses_distinct_posts():
    posts = ["crypto one", "crypto two"] + [f"unrelated {i}" for i in range(8)]
    assert classify_domain(posts + [" unrelated 0 "] * 10) == "crypto"


@pytest.mark.parametrize("text", [
    "Packer part-time, Contact HR: +65 12345678",
    "Сотрудничаем с кадровых агентств", "для кадровых агентств",
    "Developer: пишите рекрутеру @x", "through hryvnia chrome",
    "Developer: contact the recruiter @name", "Developer: reach out to our recruiter @name",
    "Developer: send cv to hr @name", "Developer: резюме присылайте рекрутеру @name",
    "Developer: hr — @name",
    "Developer https://t.me/hr_manager @recruiter hr@example.com",
    "Developer. Контакт: рекрутер @x", "Developer. Пишите нашему рекрутеру @x",
    "Contact our recruitment manager @x", "Contact our talent acquisition lead @x",
    "Contact recruitment manager: +7 (999) 123-45-67",
    "Пишите нашему рекрутеру",
    "Developer для рекрутинговых агентств",
])
def test_contacts_do_not_make_posts_hr(text):
    assert direction_scores([text])["hr"] == 0
    assert not direction_hit(text, "hr")


def test_qa_contact_does_not_label_channel_hr():
    post = "QA engineer. Связаться с HR - @Kokoc_Global_HR"
    assert direction_scores([post])["hr"] == 0
    assert classify_direction([post, post + " Remote"])[0] == "engineering"
    assert not direction_hit(post, "hr")


def test_strip_contacts_preserves_non_contact_segments():
    assert strip_contacts("Senior Recruiter\nУдалённо\nКонтакт: @x") == (
        "Senior Recruiter\nУдалённо\n"
    )
    assert strip_contacts("Role: Recruiter, contact @x") == "Role: Recruiter"


@pytest.mark.parametrize("separator", [":", ",", "|", "–", "—", " - "])
def test_contact_clause_keeps_role_prefix(separator):
    text = f"Recruiter{separator} пишите @x"
    assert strip_contacts(text) == "Recruiter"
    assert direction_scores([text])["hr"] == 1


@pytest.mark.parametrize(("text", "expected"), [
    ("Recruiter | Remote | $3000 | @contact", 1),
    ("HR Manager в @binance_jobs", 1),
    ("Talent Acquisition Lead — @company", 1),
    ("Открыта позиция рекрутера, пишите @x", 1),
    ("По всем вопросам обращайтесь к рекрутеру Анне", 0),
    ("Связаться с HR - @Kokoc_Global_HR", 0),
    ("Developer: hr — @name", 0),
    ("Contact our recruitment manager @x", 0),
    ("Developer. Пишите нашему рекрутеру @x", 0),
    ("Developer. Контакт: рекрутер @x", 0),
    ("Ищем Recruiter @jobs", 1),
    ("Рекрутер @jobs", 1),
    ("Вакансия\nRecruiter @jobs", 1),
    ("Developer vacancy; HR manager: @alice", 0),
    ("HR specialist: @alice", 0),
    ("Ищем developer, пишите HR manager", 0),
    ("Recruiter, пишите @x", 1),
    ("HR: @anna", 0),
])
def test_contact_address_preserves_vacancy_role(text, expected):
    assert direction_scores([text])["hr"] == expected
    assert direction_hit(text, "hr") == bool(expected)


def test_strip_contact_role_address_pair():
    assert strip_contacts("Developer: hr — @name") == "Developer: "
    assert strip_contacts("HR: @anna") == ""
    assert strip_contacts("HR Manager в @binance_jobs") == "HR Manager в "


def test_direction_scores_strips_each_distinct_post_once(monkeypatch):
    from core import direction

    original = direction.strip_contacts
    strip = Mock(side_effect=original)
    monkeypatch.setattr(direction, "strip_contacts", strip)
    direction_scores(["Recruiter @contact", " recruiter @contact ", "Developer"])
    assert strip.call_count == 2


@pytest.mark.parametrize("text", [
    "Ищем IT-рекрутера", "Вакансия: HR-менеджер", "HR менеджера",
    "HR Business Partner (remote)", "Senior Recruiter", "Talent Acquisition Lead",
    "HRBP в финтех", "Head of HR", "Специалист по подбору персонала",
    "Вакансия: Рекрутер - удалённо", "Recruiter — Remote", "Recruiter: Remote",
    "Recruitment Specialist — Remote", "Recruitment Partner — Remote", "HRD — Remote",
    "Специалист по рекрутингу", "Ищем рекрутера, резюме на @hr_bot",
    "Senior Recruiter\nУдалённо\nКонтакт: @x", "Developer: recruiter: Alice",
])
def test_hr_roles_in_posts(text):
    assert direction_scores([text])["hr"] == 1
    assert direction_hit(text, "hr")


@pytest.mark.parametrize(("text", "direction"), [
    ("Developer: contact our account manager @x", "sales"),
    ("Разработчик: пишите администратору @x", "support_ops"),
    ("Разработчик: пишите менеджеру по продажам @x", "sales"),
])
def test_other_contact_roles_are_not_vacancies(text, direction):
    assert direction_scores([text])[direction] == 0
    assert not direction_hit(text, direction)


def test_profile_direction_retains_original_markers():
    def profile(headline, direction=''):
        return SimpleNamespace(headline=headline, direction=direction, target_roles=[])

    assert profile_direction(profile("Senior IT Recruiter / Talent Acquisition")) == "hr"
    assert profile_direction(profile("Recruitment Lead / Executive Search")) == "hr"
    assert profile_direction(profile("Recruiter", "product")) == "product"
    assert profile_direction(profile("HR Tech Project Manager / Recruitment Automation Lead")) == "hr"


@pytest.mark.parametrize(("text", "domain"), [
    ("acquiring new clients", "fintech"),
    ("quantitative research skills", "hft"),
    ("dapper", "web3"),
    ("payments twice a month", "fintech"),
])
def test_domain_markers_avoid_broad_prefix_matches(text, domain):
    assert domain_scores([text])[domain] == 0
    assert classify_domain([text, text]) != domain


def test_payment_documents_are_not_fintech_but_payment_system_is():
    assert domain_scores(['работа с платёжными документами'])['fintech'] == 0
    assert domain_scores(['платёжная система для мерчантов'])['fintech'] > 0


@pytest.mark.parametrize(("text", "domain"), [
    ("quantitative trading", "hft"), ("quantitative trader", "hft"),
    ("merchant acquiring", "fintech"), ("payment provider", "fintech"),
    ("payment processing", "fintech"), ("payment gateway", "fintech"),
    ("payments company", "fintech"), ("crypto", "crypto"), ("крипто", "crypto"),
])
def test_specific_domain_markers_remain_recognized(text, domain):
    assert classify_domain([text, text + " job"]) == domain


def test_designation_is_not_a_design_role():
    posts = ["The designated person handles operations", "State your designation"]
    assert direction_scores(posts)["design"] == 0
    assert classify_direction(posts)[0] != "design"


def test_confidence_reflects_ambiguity():
    clear = classify_direction(["recruiter", "senior recruiter", "lead recruiter"])[1]
    borderline = classify_direction(["recruiter", "senior recruiter", "backend developer"])[1]
    assert 0 <= borderline < clear <= 1


def test_direction_llm_uses_persistent_cache(tmp_path):
    db_path = tmp_path / "cache.sqlite"
    db = DB(db_path)
    llm = TextGen.__new__(TextGen)
    llm.relevance_model = "model"
    llm.db = db
    llm._call = Mock(return_value="HR")
    try:
        assert classify_with_llm(llm, "prompt") == "hr"
        db.close()
        db = DB(db_path)
        llm.db = db
        assert classify_with_llm(llm, "prompt") == "hr"
        llm._call.assert_called_once()
    finally:
        db.close()
