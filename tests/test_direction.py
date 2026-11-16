"""Чистая классификация направлений каталога."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.db import DB
from core.direction import (
    _distinct_posts,
    apply_job_share,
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


@pytest.mark.parametrize(("label", "jobs", "total", "expected"), [
    ("hr", 3, 10, "hr"), ("engineering", 29, 100, "other"),
    ("hr", 0, 0, "other"),
])
def test_apply_job_share_boundaries(label, jobs, total, expected):
    assert apply_job_share(label, jobs, total, 0.3) == expected


def test_job_share_counts_normalized_duplicates_once():
    jobs = [" Recruiter\tjob ", "recruiter job", "another job"]
    posts = jobs + [f"other post {i}" for i in range(8)] + [" OTHER  post 0 "] * 10
    assert apply_job_share("hr", len(_distinct_posts(jobs)), len(_distinct_posts(posts)), 0.3) == "other"


def test_label_script_applies_share_after_llm(monkeypatch, capsys):
    import sys

    from scripts import catalog_label_directions as script

    row = {"tier": "shortlist", "posts_seen": 10, "spam_share": 0,
           "username": "example", "category": None}
    db = Mock()
    db.get_catalog.return_value = [row]
    posts = ["job one", "job two", " JOB  ONE "] + [f"article {i}" for i in range(8)]
    monkeypatch.setattr(sys, "argv", ["label", "--llm"])
    monkeypatch.setattr(script, "load_app", lambda: SimpleNamespace(
        cfg=SimpleNamespace(onboard=SimpleNamespace(direction_min_job_share=0.3))))
    monkeypatch.setattr(script, "Settings", lambda: SimpleNamespace(deepseek_api_key=""))
    monkeypatch.setattr(script, "DB", lambda path: db)
    constructor = Mock(return_value=Mock())
    monkeypatch.setattr(script, "TextGen", constructor)
    monkeypatch.setattr(script, "collect_from_pools", lambda pattern: {"example": {"texts": posts}})
    monkeypatch.setattr(script, "looks_like_job_post", lambda text: "job" in text.lower())
    monkeypatch.setattr(script, "classify_direction", lambda texts: ("hr", 1.0))
    monkeypatch.setattr(script, "classify_domain", lambda texts, category: "crypto")
    monkeypatch.setattr(script, "classify_with_llm", lambda llm, prompt: ("engineering", "fintech"))

    script.main()

    assert constructor.call_args.kwargs["request_attempts"] == 1
    call = db.upsert_catalog_channel.call_args
    assert call.kwargs["direction"] == "other"
    assert call.kwargs["domain"] == "fintech"
    assert set(call.kwargs) == {"direction", "domain"}
    output = capsys.readouterr().out
    assert "job share=2/10=20.00%" in output
    assert "Понижено по доле вакансий: 1" in output


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("posts,category,domain", [(["article"], "Криптовалюты", "crypto")])
def test_label_script_clears_stale_direction_without_jobs(monkeypatch, capsys, dry_run, posts, category, domain):
    import sys

    from scripts import catalog_label_directions as script

    row = {"tier": "shortlist", "posts_seen": 5, "spam_share": 0,
           "username": "example", "category": category}
    db = Mock()
    db.get_catalog.return_value = [row]
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [row]
    monkeypatch.setattr(sys, "argv", ["label", "--dry-run"] if dry_run else ["label"])
    monkeypatch.setattr(script, "load_app", lambda: SimpleNamespace(
        cfg=SimpleNamespace(onboard=SimpleNamespace(direction_min_job_share=0.3))))
    monkeypatch.setattr(script, "DB", lambda path: db)
    monkeypatch.setattr(script, "connect_readonly", lambda path: conn)
    monkeypatch.setattr(script, "collect_from_pools", lambda pattern: {"example": {"texts": posts}})
    monkeypatch.setattr(script, "looks_like_job_post", lambda text: False)

    script.main()

    if dry_run:
        db.upsert_catalog_channel.assert_not_called()
    else:
        db.upsert_catalog_channel.assert_called_once_with(
            "example", direction="other", domain=domain)
    output = capsys.readouterr().out
    assert "Размечено: 1; пропущено: 0" in output
    assert "без вакансий → other: 1" in output


@pytest.mark.parametrize("dry_run", [False, True])
def test_label_script_skips_channels_without_pool_posts(monkeypatch, capsys, dry_run):
    import sys

    from scripts import catalog_label_directions as script

    rows = [{"tier": "shortlist", "posts_seen": 5, "spam_share": 0,
             "username": name, "category": None} for name in ("empty", "missing")]
    db = Mock()
    db.get_catalog.return_value = rows
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = rows
    monkeypatch.setattr(sys, "argv", ["label", "--dry-run"] if dry_run else ["label"])
    monkeypatch.setattr(script, "load_app", lambda: SimpleNamespace(
        cfg=SimpleNamespace(onboard=SimpleNamespace(direction_min_job_share=0.3))))
    monkeypatch.setattr(script, "DB", lambda path: db)
    monkeypatch.setattr(script, "connect_readonly", lambda path: conn)
    monkeypatch.setattr(script, "collect_from_pools", lambda pattern: {"empty": {"texts": []}})

    script.main()

    db.upsert_catalog_channel.assert_not_called()
    output = capsys.readouterr().out
    assert "Размечено: 0; пропущено: 2" in output
    assert "нет постов в пулах: 2" in output
    assert "без вакансий → other: 0" in output


@pytest.mark.parametrize("text", ["Системный администратор Linux", "администратор баз данных"])
def test_technical_administrators_are_not_ops(text):
    assert direction_scores([text])["ops"] == 0


@pytest.mark.parametrize("text", ["администратор офиса", "администратор салона",
                                  "администратор ресепшн", "администратор клиники",
                                  "администратор магазина", "office administrator"])
def test_office_administrators_are_ops(text):
    assert direction_scores([text])["ops"] == 1


def test_customer_success_markers_exclude_generic_client_manager():
    assert direction_scores(["менеджер по работе с клиентами"])["customer_success"] == 0
    for role in ("customer success", "client success", "customer success менеджер"):
        assert direction_scores([role])["customer_success"] == 1


def test_profile_media_synonym_matches_whole_word():
    from core.direction import map_target_domains

    for value in ("медиабаинг", "медиабайер"):
        assert map_target_domains([value]) == ([], [value])
    assert map_target_domains(["Медиа / финтех"]) == (["media", "fintech"], [])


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


@pytest.mark.parametrize("text", [
    "Ищем backend-разработчика, удалённо",
    "Senior Recruiter — Remote",
    "Вакансия: бухгалтер, удалённая работа",
    "Hiring a UX designer, remote",
])
def test_mixed_direction_hits_any_role(text):
    # Aggregator tags (#удаленная_работа и т.п.) постят вакансии любого направления:
    # mixed = хит маркера хотя бы одного конкретного направления, без KeyError (#135).
    assert direction_hit(text, "mixed")


@pytest.mark.parametrize("text", [
    "Просто мысли о поиске работы",
    "Розыгрыш призов! Подпишись и отметь друга",
])
def test_mixed_direction_skips_posts_without_role(text):
    assert not direction_hit(text, "mixed")


@pytest.mark.parametrize("direction", ["other", "unknown_direction"])
def test_markerless_direction_does_not_crash(direction, caplog):
    # Класс B: направление без маркеров не роняет прогон — WARN один раз, хитов нет.
    import logging

    from core import direction as direction_module

    direction_module._warned_markerless.discard(direction)
    with caplog.at_level(logging.WARNING):
        assert not direction_hit("Ищем рекрутера", direction)
        assert not direction_hit("Ищем рекрутера", direction)
    assert caplog.text.count(f"no post markers for direction: {direction}") == 1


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


def test_role_markers_do_not_match_editorial_or_tutorial():
    posts = ["Hiring a recruiter. Editorial experience required",
             "Hiring a recruiter. Editorial experience required remote"]
    assert classify_direction(posts)[0] == "hr"
    assert direction_scores(posts)["content"] == 0
    assert direction_scores(["Python tutorial"])["education"] == 0
    assert profile_direction(SimpleNamespace(headline="Python tutorial", target_roles=[])) is None
    assert direction_scores(["English tutor"])["education"] == 1
    for role in ("content editor", "copy editor", "video editor", "news editor",
                 "managing editor", "editor-in-chief"):
        assert direction_scores([role])["content"] == 1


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
    llm._call = Mock(return_value='{"direction":"hr","domain":"crypto"}')
    try:
        assert classify_with_llm(llm, "prompt") == ("hr", "crypto")
        db.close()
        db = DB(db_path)
        llm.db = db
        assert classify_with_llm(llm, "prompt") == ("hr", "crypto")
        llm._call.assert_called_once()
    finally:
        db.close()


def test_new_domain_and_direction_markers():
    from core.direction import direction_scores, domain_scores

    examples = {'edtech': 'online school', 'healthtech': 'digital health', 'traveltech': 'traveltech',
                'proptech': 'proptech', 'foodtech': 'food delivery', 'hrtech': 'ATS platform',
                'legaltech': 'legaltech', 'adtech': 'martech', 'ecommerce': 'retail',
                'gamedev': 'game studio', 'ai_ml': 'ai startup', 'b2b_saas': 'saas',
                'marketplace': 'marketplace platform', 'logistics': 'logistics company', 'telecom': 'telecom',
                'cybersecurity': 'cybersecurity company', 'govtech': 'govtech', 'media': 'newsroom'}
    for domain, text in examples.items():
        assert domain_scores([text])[domain] == 1
    assert domain_scores(['медиабайер'])['media'] == 0
    assert domain_scores(['stats', 'hr'])['hrtech'] == 0
    for direction, text in {'legal': 'юрист', 'content': 'copywriter',
                            'customer_success': 'customer success manager',
                            'security': 'security engineer', 'ops': 'office manager',
                            'education': 'преподаватель', 'support_ops': 'customer support'}.items():
        assert direction_scores([text])[direction] == 1
    assert direction_scores(['office manager'])['support_ops'] == 0


@pytest.mark.parametrize('text', [
    'умение работать с нейросетями', 'использовать нейросети', 'с помощью нейросетей',
    'интегрировать языковые модели (LLM)', 'использовать искусственный интеллект для аналитики',
    'НейроПеро — нейросеть для копирайтеров', 'experience with machine learning and generative AI',
])
def test_ai_skills_and_tool_ads_are_not_ai_companies(text):
    assert domain_scores([text])['ai_ml'] == 0


@pytest.mark.parametrize('text', [
    'AI startup', 'AI-компания', 'AI lab', 'LLM platform',
    'разработчик нейросетей', 'AI-продукт', 'ML-платформа', 'computer vision company',
])
def test_ai_company_markers(text):
    assert domain_scores([text])['ai_ml'] == 1


@pytest.mark.parametrize(('text', 'domain'), [
    ('Менеджер маркетплейсов (Wildberries, Ozon)', 'marketplace'),
    ('работа с маркетплейсами', 'marketplace'),
    ('опыт работы с ATS', 'hrtech'), ('supply chain manager', 'logistics'),
    ('инженер по информационной безопасности', 'cybersecurity'),
    ('cybersecurity skills', 'cybersecurity'), ('government relations manager', 'govtech'),
    ('медиа-байер', 'media'), ('работа с недвижимостью', 'proptech'),
    ('туристические поездки', 'traveltech'),
])
def test_domain_skills_and_roles_are_not_company_markers(text, domain):
    assert domain_scores([text])[domain] == 0


def test_marketplace_company_marker():
    assert domain_scores(['Наш маркетплейс для продавцов'])['marketplace'] == 1


def test_profile_domains_and_direction(caplog):
    from types import SimpleNamespace as NS

    from core.direction import map_target_domains, profile_direction, profile_target_domains

    for values, expected in [
        (['blockchain', 'блокчейн', 'web3'], (['crypto', 'web3'], [])),
        (['крипта', 'финтех', 'HFT', 'web3', 'IT'], (['crypto', 'fintech', 'hft', 'web3'], ['IT'])),
        (['IT', 'финтех', 'крипто', 'iGaming', 'trading / HFT', 'продуктовые IT-компании'],
         (['fintech', 'crypto', 'igaming', 'hft'], ['IT', 'продуктовые IT-компании'])),
        (['HR Tech', 'Recruitment Automation', 'AI / Automation', 'B2B SaaS', 'IT-рекрутмент'],
         (['hrtech', 'ai_ml', 'b2b_saas'], ['IT-рекрутмент']))]:
        assert map_target_domains(values) == expected
    for headline in ['Senior IT Recruiter / Talent Acquisition', 'Recruitment Lead / Executive Search',
                     'HR Tech Project Manager / Recruitment Automation Lead']:
        assert profile_direction(NS(headline=headline)) == 'hr'
    product = NS(direction='product', target_domains=['HR Tech'], headline='')
    hr = NS(direction='hr', target_domains=['crypto', 'IT'], headline='')
    app = NS(profiles={'product': product, 'hr': hr}, cfg=NS(hashtag=NS(target_direction=None)))
    assert profile_target_domains(app) == {'product': ['hrtech'], 'hr': ['crypto'],
                                           'mixed': ['hrtech', 'crypto']}
    assert 'IT' in caplog.text


def test_profile_word_sets_by_direction_and_union():
    from types import SimpleNamespace as NS

    from core.direction import profile_word_sets

    qa = NS(direction='engineering', headline='', target_roles=['QA Engineer', ' '],
            filter_keywords=['qa', 'QA engineer', 'тестировщик'])
    hr = NS(direction='hr', headline='', target_roles=['Recruiter'], filter_keywords=['рекрут', None])
    lost = NS(direction='', headline='', target_roles=['Wizard'], filter_keywords=['magic'])
    app = NS(profiles={'qa': qa, 'hr': hr, 'lost': lost}, profile=None)
    assert profile_word_sets(app) == {
        'engineering': ['QA Engineer', 'qa', 'тестировщик'],
        'hr': ['Recruiter', 'рекрут'],
        'mixed': ['QA Engineer', 'qa', 'тестировщик', 'Recruiter', 'рекрут']}
    single = NS(profiles={}, profile=NS(direction='hr', headline='', target_roles=[],
                                        filter_keywords=[]))
    assert profile_word_sets(single) == {'hr': [], 'mixed': []}


def test_llm_json_validation_and_cache():
    llm = Mock(relevance_model='model')
    llm.db.cache_get.return_value = None
    for answer, expected in [('```json\n{"direction":"product","domain":"hrtech"}\n```', ('product', 'hrtech')),
                             ('{"direction":"invalid","domain":"crypto"}', (None, 'crypto')),
                             ('garbage', (None, None))]:
        llm.db.cache_set.reset_mock()
        llm._call.return_value = answer
        assert classify_with_llm(llm, 'prompt') == expected
        assert llm.db.cache_set.called == all(value is not None for value in expected)
    llm.db.cache_get.return_value = '{"direction":"hr","domain":null}'
    llm._call.return_value = '{"direction":"hr","domain":"crypto"}'
    assert classify_with_llm(llm, 'prompt') == ('hr', 'crypto')


@pytest.mark.parametrize('partial', [
    '{"direction":"hr","domain":"invalid"}',
    '{"direction":"invalid","domain":"crypto"}',
])
def test_llm_partial_response_is_retried(partial):
    llm = Mock(relevance_model='model')
    llm.db.cache_get.return_value = None
    llm._call.side_effect = [partial, '{"direction":"hr","domain":"crypto"}']
    assert None in classify_with_llm(llm, 'prompt')
    llm.db.cache_set.assert_not_called()
    assert classify_with_llm(llm, 'prompt') == ('hr', 'crypto')
    llm.db.cache_set.assert_called_once()
