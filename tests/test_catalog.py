"""Тесты каталога каналов (core/catalog.py) — чистые правила, без сети/БД."""
from __future__ import annotations

import time

import pytest

import core.catalog as catalog
from core.catalog import (
    broadcast_texts,
    catalog_tier,
    channel_quality,
    channel_spam_share,
    confidence,
    job_post_features,
    job_rate,
    job_signal,
    looks_like_job_post,
    normalize_post,
)
from part_tg_monitor.filtering import _kw_hit


def test_salary_long_number_without_currency_is_fast():
    start = time.perf_counter()
    assert not job_post_features(" " + "1" * 5000 + " ")["salary"]
    assert time.perf_counter() - start < 0.5


def test_structural_threshold_applies_to_prose_markers():
    assert not looks_like_job_post("Responsibilities: hiring", min_signals=100)


def test_seeker_hashtag_after_blank_lines():
    assert not looks_like_job_post("\n\n#резюме\nОпыт работы: подбор\nЗарплата: $1000")
    assert job_post_features("\n\nIsh joyi kerak")["seeker"]


@pytest.mark.parametrize("text", [
    "Ищем рекрутера / чат-оператора!\nНе колл-центр, без опыта — обучим!\nЗ/п от 600, выплаты каждую неделю\nЖильё, переезд за наш счёт\n📩 @someone",
    "Открыт набор: Рекрутер/чат-менеджер\nОпыт не обязателен\n900+ в месяц",
    "⭐ ВАКАНСИИ В АГЕНТСТВЕ ⭐\nИщем кандидатов в команду!\n• Чаттеры (Операторы OnlyFans)\n • Доход: ставка $150 + 20% с продаж\n • График: смены на выбор\n • Обязанности: ведение диалогов",
    "Привет! Я представляю вебкам-студию.\nРасширяем команду и приглашаем операторов и рекрутеров к удалённой работе.\nУсловия оплаты, график и обязанности обсуждаются.\nTelegram: @somestudio",
    "🩷 Вакансия: тимлид рекрутеров (скаутов) 🩷\n💲 Пассивный заработок с каждой смены модели\n💲 Бонусы за количество моделей\n🩷 куча оферов для вебки, of / fansly 🩷\nписать: @someone",
    "Ищем скаутов моделей!\nЗ/п от $1000, обучение\n📍 Удалённо\n💼 Агентство",
    "Оператор стримов без опыта\nРаботаем с моделями\nЗ/п от 00",
    "🔥 GLOBAL OTC — FIAT FIRST ➡️ USDT SECOND!\nВакансия: менеджер\nWe pay fiat first, best exchange rates",
    "Требуется помощник для P2P-арбитража\nДоход от 3000 $ в месяц\nОбязанности: сделки на биржах",
    "Обменяем USDT по лучшему курсу!\nПиши @someexchange",
])
def test_anti_genre_vetoes_disguised_posts(text):
    assert job_post_features(text)["anti_genre"]
    assert not looks_like_job_post(text)


@pytest.mark.parametrize("text", [
    "💻 Оператор чата интернет-магазина (удалённо)\n💰 Заработная плата: 50 000 – 100 000 ₽\nОбязанности: ответы клиентам",
    "💼 ВАКАНСИЯ: ЧАТ-МЕНЕДЖЕР В СФЕРЕ ТУРИЗМА\nОбязанности: переписка с клиентами\nЗарплата: от 60 000 ₽",
    "ML Engineer\nОбязанности: обучать ML-модели, деплоить модели в прод\nТребования: Python, PyTorch\nЗарплата: от 300 000 ₽",
    "AI / ML Engineer (Python)\nОпыт работы: 1–3 года\nЗадачи: обучение и верификация модели, стриминг данных\nЗарплата: от 250 000 ₽",
    "Product Manager — финтех платежи\nЗаработная плата: 2 000 – 2 500 USDT\nЗадачи: верификация моделей скоринга, OTC-провайдеры\nФормат: удалённо",
    "Бизнес-аналитик\nЗадачи: описывать бизнес-модель продукта\nУсловия: удалённо",
    "Ищем операторов колл-центра\nОбязанности: входящие звонки\nЗарплата: от 50 000 ₽\nГрафик: 5/2",
    "Backend Engineer, P2P payments (fintech)\nRequirements: Go, PostgreSQL\nWe offer: remote, $5000",
    "OTC Trader\nТребования: опыт на крипто-рынке, понимание ликвидности USDT\nУсловия: удалённо, бонусы\nКонтакты: резюме @somefund",
    "#вакансия #HR #рекрутер #удаленка\n💰 HR-специалист / рекрутер в онлайн-школу\n🎯 Что нужно делать:\n▪️ Искать менеджеров по продажам\n▪️ Проводить собеседования",
    "#Вакансия\n\nМы — криптоброкер. Через нас можно легально покупать и продавать USDT.\nИщем персональных менеджеров с клиентской базой в крипте, OTC.\n\nЧто важно:\n• опыт продаж\nУсловия: % от оборота",
])
def test_anti_genre_preserves_vacancies(text):
    assert not job_post_features(text)["anti_genre"]
    assert looks_like_job_post(text)


@pytest.mark.parametrize("marker", [
    "ЧАТ ОПЕРАТОРОВ", "рекрутер | чат-менеджеры",
    "onlyfans", "ОНЛИФАНСЕ", "fansly", "manyvids", "loyalfans", "chaturbate",
    "stripchat", "стрипчат", "вебкам-студия", "webcam studio", "cam model", "вебки", "вебка", "вебку", "вебке",
    "моделей и чаттеров", "модель чат-оператор", "модели и оператор стримов",
    "смены модели", "fiat first", "we pay fiat", "pay fiat first", "обмен usdt",
    "обменяем usdt", "usdt ⇄", "sell usdt", "продать usdt", "p2p-арбитраж", "p2p-арбитражный бизнес",
    "p2p арбитраж", "арбитраж p2p", "арбитраж на p2p", "связки p2p", "p2p связками",
    "OTC USDT fiat", "OTC USDT фиат", "OTC USDT exchange rates", "OTC USDT курс обмена",
    "OTC USDT commissions",
])
def test_anti_genre_marker_variants(marker):
    assert job_post_features(marker)["anti_genre"]


@pytest.mark.parametrize("separator", ["-", "–", " — ", " "])
def test_chat_operator_separators(separator):
    assert job_post_features(f"чат{separator}оператора")["anti_genre"]


def test_online_chat_operator_is_a_vacancy():
    text = "Требуется онлайн-чат оператор банка\nОбязанности: консультации клиентов\nЗарплата: 55 000 ₽"
    assert looks_like_job_post(text)
    assert not job_post_features(text)["anti_genre"]


@pytest.mark.parametrize("compound_separator", ["-", "–", " — ", " "])
@pytest.mark.parametrize("role_separator", ["/", "|", "\\", "-", "–", "—"])
@pytest.mark.parametrize("space", ["", " "])
def test_recruiter_chat_manager_separators(compound_separator, role_separator, space):
    text = f"рекрутеры{space}{role_separator}{space}чат{compound_separator}менеджеры"
    assert job_post_features(text)["anti_genre"]


@pytest.mark.parametrize("text", [
    "суперчат-оператор", "чат-менеджер", "оператор чата",
    "xonlyfansx", "супервебкам", "модели данных", "моделирование", "скаутов",
    "fiat firsthand", "обмен usdtcoin", "отцом usdt fiat",
    "OTC USDT fiat\nТребования: опыт", "OTC fiat", "OTC USDT",
])
def test_anti_genre_requires_word_boundaries_and_combinations(text):
    assert not job_post_features(text)["anti_genre"]


@pytest.mark.parametrize("text", [
    "Оператор поддержки (удалённо)\nТребования: ПК с вебкамерой и гарнитурой\nЗарплата: 60 000 ₽",
    "Support Agent (remote)\nRequirements: laptop with a webcam\nSalary: $800",
    "ML Engineer\nОбязанности: обучать модели ранжирования и деплоить их в прод, писать пайплайны данных и следить за метриками качества.\nО продукте: платформа для скаутов футбольных талантов\nЗарплата: $5000",
])
def test_anti_genre_preserves_device_and_distant_scout_vacancies(text):
    assert not job_post_features(text)["anti_genre"]
    assert looks_like_job_post(text)


@pytest.mark.parametrize("text", [
    "Вакансия: вебкам-студия", "Vacancy: webcam studio",
    "Скаут— поиск моделей", "Ищем скаутов моделей!",
    "Ищем моделей для Only Fans. Зарплата: $3000", "Only-Fans",
    "модели" + " " * 80 + "скаут", "скаут" + " " * 80 + "модели",
])
def test_anti_genre_platform_and_nearby_companion_variants(text):
    assert job_post_features(text)["anti_genre"]


@pytest.mark.parametrize("text", [
    "модели" + " " * 81 + "скаут", "скаут" + " " * 81 + "модели",
])
def test_anti_genre_companion_outside_proximity(text):
    assert not job_post_features(text)["anti_genre"]


def test_anti_genre_uses_precomputed_core_groups():
    assert catalog._is_adult_or_otc("sell USDT", set())
    assert not catalog._is_adult_or_otc("sell USDT", catalog._CORE)


def test_hyphenated_top_is_not_article():
    assert looks_like_job_post("Топ-менеджер в финтех\nЗадачи: стратегия\nЗарплата: 500 000 ₽")


def test_event_words_are_complete_forms():
    assert looks_like_job_post("Эфириум-разработчик (Solidity)\nТребования: опыт\nУсловия: удалённо")
    assert not looks_like_job_post("Вебинар: как закрывать вакансии\n\nРегистрация по ссылке")
    assert not job_post_features("Курсор для разработчика")["event_title"]


def test_ambiguous_labels_do_not_anchor_article_sentences():
    text = "Опыт показывает: кандидаты врут в резюме.\nЗадачи HR на 2026 год: автоматизация.\nЧитайте дальше"
    assert not looks_like_job_post(text)
    assert not job_post_features("Pay attention: this is an article with advice.")["groups"]
    assert looks_like_job_post("Опыт: подбор\nЗадачи: найм")


def test_classifier_calculates_prose_only_when_needed(monkeypatch):
    calls = []
    monkeypatch.setattr(catalog, "job_signal", lambda text: calls.append(text) or 2)
    assert looks_like_job_post("Ищем рекрутера\nТребования: опыт")
    assert calls == []
    assert looks_like_job_post("Зарплата: $1000")
    assert len(calls) == 1
    assert job_post_features("text")["prose_markers"] == 2
    assert len(calls) == 2


@pytest.mark.parametrize("text", [None, ""])
def test_empty_features(text):
    features = job_post_features(text)
    assert features == job_post_features("")
    assert all(not value for value in features.values())
    assert isinstance(features["groups"], set)
    assert features["prose_markers"] == 0


def test_head_at_requires_role_and_capitalized_company():
    assert not job_post_features("BTC @ 76k\n$5 fee")["head"]
    assert job_post_features("Digital Recruiter @ SomeCorp")["head"]

VACANCY_RU = (
    "Вакансия: Product Manager в финтех-стартап. Обязанности: развитие продукта. "
    "Требования: опыт работы от 3 лет. Зарплата: 250 000 ₽. Удалённо."
)
VACANCY_EN = (
    "We are hiring a Talent Acquisition Partner. Responsibilities: full-cycle hiring. "
    "Requirements: 3+ years. Full-time, remote. Competitive salary."
)


@pytest.mark.parametrize("text", [
    "😊😊😊| вакансия может быть открыта, хотя нанимать уже не планируют.\n\n"
    "Есть неприятная правда о поиске работы: открытая вакансия ещё не означает оффер. "
    "Расскажу кейс👇\nКомпания искала руководителя отдела. Вакансия была опубликована, "
    "резюме приходили, требования менялись...",
    "Почему опыт в известной компании больше не гарантирует интерес работодателя❓\n\n"
    "Кандидат отправляет резюме на вакансию, а требования...",
    "🚨 Вакансия висит 40+ дней: пора забирать у подрядчика\n\n"
    "Собственники отдают поиск агентствам, а вакансию закрыть не могут. "
    "Мы закроем вакансию быстрее...",
    "🤖 Живые HR больше не нужны? Компания готовит ИИ для 10 тыс. собеседований\n\n"
    "Агенты сами будут разбирать резюме и закрывать вакансии...",
    "Вебинар: как сократить срок закрытия вакансий\n\nРегистрация по ссылке. "
    "Расскажем про требования к резюме и зарплатные вилки. Опыт работы спикера 15 лет.",
    "5 ошибок в резюме, из-за которых вас не зовут на вакансию\n\n"
    "1. Требования не прочитаны...",
    "#резюме\n\nРаботаю в подборе 2,5 года. Опыт работы: найм, адаптация.\n"
    "Зарплата: от 100 000 ₽",
    "Ish joyi kerak:\n\n👨‍💼 Xodim: Ali\n🕑 Yosh: 24\n💰 Maosh: 5 mln so'm",
    "📢 GLOBAL FIAT OTC — WE PAY FIAT FIRST!\n\nStrictly for USDT holders.\n"
    "Contact: @someotcdesk\nRates from $1000",
    "Рынок сокращает HR.\n\nПо данным hh, число вакансий упало на треть, "
    "резюме стало больше на 17%, зарплата не растёт.",
])
def test_structural_negatives(text):
    assert not looks_like_job_post(text)


@pytest.mark.parametrize("text", [
    "🎬 Streaming 4K Premium Plan 🔥\n\n💎 Plans & Pricing\n\n"
    "📅 1 Month – $2\n📅 3 Months – $5\n\n💰 UPI\n🪙 Crypto\n🌍 Wise\n\n"
    "📩 DM to Order: @someshopbot",
    "📢 GLOBAL FIAT OTC — WE PAY FIAT FIRST!\n\n🛡 OUR CORE GUARANTEES:\n"
    "⚡️ We Pay First\n🌍 SUPPORTING 100+ COUNTRIES\n💵 USD | EUR | GBP\n"
    "💰 Higher Volume = Higher Returns",
    "Сколько нужно заработать, чтобы больше не работать: считаем в рублях 💸\n\n"
    "Вы будете удивлены: капитал 30 000 000 ₽ — это минимум.",
])
def test_spam_and_inline_duty_prose_are_not_vacancies(text):
    assert not looks_like_job_post(text)


@pytest.mark.parametrize(("text", "expected"), [
    ("📍 Place\n📍 Another", False),
    ("💰 Pay\n💵 More", False),
    ("🌍 Remote\n🗓 Schedule\n⏰ Time\n🕘 Hours", False),
    ("  📍 Place\n\t💼 Company", True),
    ("🏢 Company\n💲 Pay", True),
    ("Text 📍 Place\n💰 Pay", False),
])
def test_card_requires_distinct_key_emoji_or_key_and_money(text, expected):
    assert job_post_features(text)["card"] is expected


@pytest.mark.parametrize("text", [
    "Менеджер по подбору персонала\n\nЗадачи:\n— холодный поиск\n"
    "Требования:\n— опыт в массовом подборе\nУсловия:\n— официальное трудоустройство",
    "Digital Recruiter @ SomeCorp\n\nот 1 000 $/мес на руки\n"
    "Полная удалёнка\n\nЧто делать: вести полный цикл подбора.",
    "👩‍💼 Эксперт по информационной безопасности\n💼 КомпанияX\n📍 Санкт-Петербург\n\n"
    "Порекомендуйте экспертов в компанию! Бонус 35 000 рублей",
    "Финтех-компания (HFT фонд) в поиске\n\n🔸 HR-бизнес-партнера и\n"
    "🔸 Head of Talent Acquisition\n\nс релокацией в Дубай.",
    "Xodim kerak:\n\n🏢 Idora: Apex Print\n💰 Maosh: 5 000 000 so'm\n📍 Manzil: Toshkent",
    "Шукаємо HR-менеджера\n\nОбов'язки: підбір персоналу\nУмови: віддалено, 30 000 грн",
    "Role: Senior React UI Developer\nLocation: Columbus, OH\nWork Model: Hybrid\n"
    "Experience: 11+ Years",
    "Regional Growth Lead (APAC)\n\nA stablecoin neobank is hiring. You will own "
    "acquisition across 45 countries. Send your CV to jobs@example.com (apply).",
    "😎 Прямо сейчас компания в поиске специалистов в HR:\n\n1️⃣ Старший HR BP\n"
    "Вам предстоит управлять HR-процессами...",
    "Рекрутер\nОбязанности: подбор\nТребования: опыт\nУсловия: курсы английского",
])
def test_structural_vacancies(text):
    assert looks_like_job_post(text)


@pytest.mark.parametrize("text", [
    "🎙 Вакансия: редактор подкастов\n\nМы делаем подкасты.\n\n"
    "Что нужно делать: полный цикл производства.\nЗарплата: от 150 000 ₽",
    "Ищем редактора для подкаст-проекта\n\nЧто предстоит делать:\n"
    "— писать сценарии\nТребования:\n— опыт от 2 лет",
    "🔥Новая вакансия - мечтали работать в HR? Ваш час настал.\n\n"
    "Менеджер по оценке персонала\n\nОткликаться в телеграме @somehr_contact, резюме туда же",
])
def test_vacancy_marker_in_first_line_bypasses_title_veto(text):
    assert looks_like_job_post(text)


@pytest.mark.parametrize("phrase", [
    "новая вакансия", "new vacancy", "new position",
])
def test_new_head_phrases_are_first_line_markers(phrase):
    assert job_post_features(f"{phrase}: подкаст")["first_line_marker"]


def test_open_vacancy_prose_is_not_a_job_post():
    assert not looks_like_job_post("открытая вакансия ещё не означает оффер\nРасскажу об этом подробнее.")


@pytest.mark.parametrize(("text", "expected"), [
    ("Обязанности: подкаст", True),
    ("Вакансия: подкаст", True),
    ("Подкаст #vacancy", True),
    ("Вебинар: как сократить срок закрытия вакансий", False),
    ("Подкаст про обязанности: детали", False),
    ("Подкаст\nВакансия: редактор", False),
])
def test_first_line_marker_scope(text, expected):
    assert job_post_features(text)["first_line_marker"] is expected


def test_prose_inflections_collapse_and_original_signal_is_unchanged():
    assert job_post_features("вакансия, вакансии, вакансию")["prose_markers"] == 1
    assert job_signal("Обязанности: вести подбор. Требования: английский B2. "
                      "Полная занятость.") == 3


def test_detects_russian_vacancy():
    assert looks_like_job_post(VACANCY_RU)


def test_detects_english_vacancy():
    assert looks_like_job_post(VACANCY_EN)


def test_single_marker_is_not_enough():
    """Одиночный маркер не делает пост вакансией — иначе аналитика/новости протекают."""
    aналитика = "Средняя зарплата в IT выросла на 12% за год — данные отчёта."
    assert job_signal(aналитика) == 1       # маркер ровно один: «зарплата»
    assert not looks_like_job_post(aналитика)


def test_overlapping_phrases_count_as_one_signal():
    for phrase in ("We are hiring!", "Now hiring!", "полная занятость"):
        assert job_signal(phrase) == 1
        assert not looks_like_job_post(phrase)
    assert job_signal("We are hiring! Salary available") == 2
    assert job_signal("We are hiring! We are hiring!") == 1


@pytest.mark.parametrize(("kw", "text"), [
    ("hiring", "We are HIRING!"),
    ("hiring", "prehiring"),
    ("ta manager", "task manager"),
    ("ta manager", "TA\nmanagers"),
    ("условия работы", "Условиями работы"),
    ("условия работы", "предусловиями работы"),
    ("c++", "C++ developer"),
])
def test_job_signal_matches_filter_keyword_rule(monkeypatch, kw, text):
    monkeypatch.setattr(catalog, "JOB_MARKERS_HEAD", (kw,))
    monkeypatch.setattr(catalog, "JOB_MARKERS_BODY", ())
    assert bool(job_signal(text)) == _kw_hit(text, kw)


def test_invalid_and_fractional_sizes_do_not_reduce_score():
    base = channel_quality(job_posts=10, posts_seen=10, avg_views=None, posts_per_day=None)
    for value in (0.5, "bad", float("inf"), float("nan")):
        assert channel_quality(job_posts=10, posts_seen=10, avg_views=value,
                               posts_per_day=None) == base
    assert channel_quality(job_posts=10, posts_seen=10, avg_views=1000,
                           posts_per_day=None, subscribers="bad") > base


def test_bare_job_word_is_not_a_marker():
    """Слово 'job' само по себе маркером НЕ считается: в Telegram это сплошь названия
    токенов и проектов. Жанр несут 'job opening' / 'hiring' и структура вакансии."""
    assert job_signal("Новый job-токен уже на бирже, листинг завтра!") == 0


def test_body_markers_catch_vacancy_without_the_word():
    """Вакансия без слова «вакансия» ловится структурными маркерами тела."""
    text = "Обязанности: вести подбор. Требования: английский B2. Полная занятость."
    assert looks_like_job_post(text)


def test_job_seeker_post_is_not_a_vacancy():
    """Анти-жанр: соискатель ищет работу — это не предложение работы."""
    text = ("Ищу работу: рекрутер, опыт работы 5 лет, резюме по ссылке. "
            "Требования к позиции: удалённо.")
    assert not looks_like_job_post(text)


@pytest.mark.parametrize("hashtag", ["#rezyume", "#rezyumi", "#rezyumeDizayner"])
def test_uzbek_seeker_hashtags_are_not_vacancies(hashtag):
    assert not looks_like_job_post(f"{hashtag}\nВакансия: дизайнер, удалённо. Зарплата $1000.")


def test_recommendation_post_is_not_a_vacancy():
    """Реальный кейс из выдачи TGStat: рекомендация специалиста, а не вакансия."""
    text = ("Коллеги, хочу порекомендовать специалиста на позицию HRBP / People Partner "
            "(удалённо). Обязанности и требования обсуждаемы, зарплата по договорённости.")
    assert not looks_like_job_post(text)


def test_word_boundary_no_substring_match():
    """Класс A: матч по границе слова, не подстрокой."""
    # 'работа' внутри 'наработал' не должна считаться маркером
    assert job_signal("Наработали базу за месяц") == 0


def test_job_rate_counts_only_job_posts():
    posts = [VACANCY_RU, VACANCY_EN, "Биткоин обновил максимум", "Доброе утро!"]
    assert job_rate(posts) == 0.5


def test_job_rate_empty_is_zero():
    assert job_rate([]) == 0.0


def test_confidence_grows_with_sample():
    assert confidence(0) == 0.0
    assert confidence(1) < confidence(5) < confidence(10)
    assert confidence(10) == 1.0
    assert confidence(50) == 1.0


def test_single_post_channel_is_discounted():
    """Канал с одним постом 1/1 не должен выглядеть лучше канала с 10/10."""
    one = channel_quality(job_posts=1, posts_seen=1, avg_views=5000, posts_per_day=1.0)
    many = channel_quality(job_posts=10, posts_seen=10, avg_views=5000, posts_per_day=1.0)
    assert one < many


def test_no_job_posts_scores_zero_regardless_of_size():
    """Гейт: крупный активный канал без вакансий не лезет в каталог как источник."""
    assert channel_quality(job_posts=0, posts_seen=30, avg_views=500000,
                           posts_per_day=20.0) == 0.0


def test_quality_rewards_clean_channel_over_noisy():
    """При равном объёме вакансий чистый канал лучше зашумлённого."""
    clean = channel_quality(job_posts=20, posts_seen=20, avg_views=10000, posts_per_day=2.0)
    noisy = channel_quality(job_posts=20, posts_seen=200, avg_views=10000, posts_per_day=2.0)
    assert clean > noisy


def test_volume_outweighs_purity():
    """Ценность-за-хит, а не плотность: 44 вакансии из 117 постов полезнее, чем
    15 из 15. Реальный случай: @ustaffing проигрывал чату подработки."""
    big_noisy = channel_quality(job_posts=44, posts_seen=117, avg_views=None,
                                posts_per_day=2.0)
    small_clean = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                                  posts_per_day=2.0)
    assert big_noisy > small_clean


def test_chat_is_penalised_against_channel():
    """Чат (постит кто угодно) как источник систематически хуже канала."""
    chan = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                           posts_per_day=2.0, is_chat=False)
    chat = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                           posts_per_day=2.0, is_chat=True)
    assert chat < chan


def test_subscribers_preferred_over_views():
    """Подписчики надёжнее просмотров: при их наличии размер считается по ним."""
    by_subs = channel_quality(job_posts=10, posts_seen=20, avg_views=10,
                              posts_per_day=1.0, subscribers=50000)
    by_views = channel_quality(job_posts=10, posts_seen=20, avg_views=10,
                               posts_per_day=1.0)
    assert by_subs > by_views


def test_rate_is_clamped_when_sources_disagree():
    """Баг ревью: job_posts > posts_seen (метрики из разных источников) уводил
    genre_pts за потолок 55 и ломал шкалу 0..100."""
    inconsistent = channel_quality(job_posts=5, posts_seen=2, avg_views=None,
                                   posts_per_day=None)
    consistent = channel_quality(job_posts=5, posts_seen=5, avg_views=None,
                                 posts_per_day=None)
    assert inconsistent <= consistent
    assert inconsistent <= 100.0


def test_missing_activity_does_not_inflate_score():
    """Баг ревью: темп постинга, посчитанный по узкому окну выдачи, давал полный
    балл активности почти всем. Теперь при неизвестном темпе (None) баллы за
    активность просто не начисляются."""
    unknown = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                              posts_per_day=None)
    known = channel_quality(job_posts=15, posts_seen=15, avg_views=None,
                            posts_per_day=2.0)
    assert unknown < known


def test_tier_thresholds():
    assert catalog_tier(80.0) == "shortlist"
    assert catalog_tier(20.0) == "keep"
    assert catalog_tier(1.0) == "drop"


def test_normalize_broadcast_template():
    first = "🔥 Вакансия: рекрутер, зарплата 100 000 ₽! https://example.com/a @first"
    second = "💼 ВАКАНСИЯ — рекрутер; зарплата 250000 $ www.example.org/b @second"
    assert normalize_post(first) == normalize_post(second) == "вакансия рекрутер зарплата"
    assert normalize_post(first) != normalize_post("Вакансия: разработчик, удалённо")


def test_normalize_bare_telegram_links():
    assert normalize_post("Вакансия рекрутер t.me/first") == normalize_post(
        "Вакансия рекрутер telegram.me/second"
    ) == "вакансия рекрутер"


def test_broadcast_requires_distinct_channels():
    posts = {"a": ["Общая вакансия", "Общая вакансия", "Редкая вакансия"],
             "b": ["Общая вакансия", "Редкая вакансия"],
             "c": ["Общая вакансия", "🔥 123"]}
    assert broadcast_texts(posts) == {normalize_post("Общая вакансия")}


def test_channel_spam_share():
    broadcasts = {normalize_post("Общая вакансия")}
    assert channel_spam_share(["Общая вакансия", "ОБЩАЯ вакансия!"], broadcasts) == 1.0
    assert channel_spam_share(["Другая вакансия"], broadcasts) == 0.0
    assert channel_spam_share([], broadcasts) == 0.0


def test_tier_caps_broadcast_channels_without_changing_drop():
    assert catalog_tier(80.0, spam_share=0.5) == "keep"
    assert catalog_tier(80.0, spam_share=0.49) == "shortlist"
    assert catalog_tier(1.0, spam_share=1.0) == "drop"


def test_tier_keep_preserves_other_direction_channels():
    """Канал другого направления держим в каталоге ('keep'), а не выбрасываем:
    ровно та ошибка, из-за которой discovery потерял 212 job-каналов."""
    score = channel_quality(job_posts=3, posts_seen=20, avg_views=3000, posts_per_day=1.0)
    assert catalog_tier(score) in ("keep", "shortlist")
