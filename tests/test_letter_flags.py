import pytest

from core.letter_flags import Flag, detect_flags, flag_lines, flags_instruction


def codes(text, **kwargs):
    return [flag.code for flag in detect_flags(text, **kwargs)]


@pytest.mark.parametrize(("code", "positive", "negative"), [
    ("dash", "Опыт — три года", "Опыт - три года"),
    ("markdown", "**Опыт**", "Обычный текст\n- один пункт"),
    ("contrast", "Не слова, а дела", "Не только подбор персонала"),
    ("metaphor", "Это у меня в ДНК", "Закрутил болт"),
    ("company_pitch", "Разделяю ваши ценности", "Ценности команды обсудим на встрече"),
    ("template_open", "Меня зовут Анна", "Опыт в подборе. " * 20 + "Меня зовут Анна"),
    ("template_close", "Спасибо за уделённое внимание", "Спасибо за уделенное внимание. " + "Опыт в подборе. " * 20),
    ("motivation", "Я идеально подхожу", "Я подхожу к подбору внимательно"),
])
def test_rules_positive_and_negative(code, positive, negative):
    assert code in codes(positive)
    assert code not in codes(negative)


def test_mirror_consecutive_words_and_normalization():
    vacancy = "Ищем специалиста: ведёт подбор для большой команды инженеров"
    assert "mirror" in codes("Ведет подбор для большой команды инженеров", vacancy_text=vacancy)
    assert "mirror" not in codes("Ведет подбор для большой компании", vacancy_text=vacancy)
    assert "mirror" not in codes("Ведет подбор для большой команды", vacancy_text="")


def test_allowed_phrases_removed_before_every_check():
    closing = "Буду рад созвону, если мой профиль подойдёт."
    text = "БУДУ  РАД созвону, если мой профиль подойдет. Спасибо за внимание."
    assert codes(text, allowed_phrases=[closing]) == ["template_close"]
    phrase = "Меня зовут Анна — спасибо за внимание"
    assert detect_flags(phrase, vacancy_text=phrase, allowed_phrases=[phrase]) == []


def test_markdown_variants_and_boundaries():
    for text in ("__bold__", "*italic*", "# heading", "`code`", "[link](https://x.test)", "- first\n• second"):
        assert "markdown" in codes(text)
    assert "metaphor" not in codes("болит нога, а бизнес растет")
    assert "contrast" in codes("Not just hiring, but building teams")
    assert "contrast" in codes("Not hiring but building teams")


def test_clean_letter_and_empty():
    letter = "Здравствуйте!\nЗа 3 года закрыл 42 вакансии - от аналитиков до HR.\nРаботал с командой из 8 человек."
    assert detect_flags(letter) == []
    assert detect_flags("") == []
    assert detect_flags(None) == []


def test_order_dedup_and_snippet_limit():
    text = "Меня зовут Анна. — **Опыт**. Не слова, а дела. Не числа, а люди. В ДНК. Я идеально подхожу."
    flags = detect_flags(text)
    assert [f.code for f in flags] == ["dash", "markdown", "contrast", "metaphor", "template_open", "motivation"]
    assert all(len(f.snippet) <= 60 for f in flags)


def test_formatting():
    flags = [Flag("dash", "длинное тире", "—"), Flag("markdown", "markdown", "**текст**")]
    assert flag_lines(flags) == ["нейро: длинное тире («—»)", "нейро: markdown («**текст**»)"]
    assert flags_instruction(flags) == ("Перепиши письмо, убрав: длинное тире («—»); markdown («**текст**»). "
                                        "Сохрани факты, язык письма и длину; не добавляй новых фактов.")
    assert flags_instruction([]) == ""
    assert flag_lines([]) == []


@pytest.mark.parametrize('text', [
    'Не только подбор, а также обучение.', 'Не только подбор, а ещё обучение.',
    'Не подбор, а еще обучение.', 'Не только подбор, но и обучение.',
    'Not only hiring but also training.', 'Not only hiring, but also training.',
])
def test_additive_phrases_are_not_contrast(text):
    assert 'contrast' not in codes(text)


def test_single_asterisk_requires_emphasis_boundaries():
    for text in ('2 * 3 * 4', 'word*inside*word', '* leading*', '*trailing *'):
        assert 'markdown' not in codes(text)
    assert 'markdown' in codes('Это *важно* для команды')


def test_allowed_phrase_requires_whole_word_boundaries():
    assert 'metaphor' in codes('Очень passionate about hiring', allowed_phrases=['passion'])
    assert 'metaphor' not in codes('(passionate about) hiring', allowed_phrases=['passionate about'])


@pytest.mark.parametrize('marker', [
    'Узбекистане', 'азербайджанского', 'рестрикте', 'маркетологов', 'саппортов',
    'филиал', '10 человек в день', 'пулл с HH', 'ASAP',
])
def test_sample_leak_markers_and_sources(marker):
    flags = detect_flags(f'Опыт: {marker}.')
    assert flags[-1] == Flag('sample_leak', 'деталь из образца голоса', marker)
    assert 'sample_leak' not in codes(f'Опыт: {marker}.', vacancy_text=marker.lower())
    assert 'sample_leak' not in codes(f'Опыт: {marker}.', profile_text=marker.lower())


def test_sample_leak_boundaries_order_and_independent_sources():
    assert 'sample_leak' not in codes('антисаппорт филиалы xasap')
    flags = detect_flags('— Узбекистане и саппортов', vacancy_text='Узбекистан')
    assert flags[-1] == Flag('sample_leak', 'деталь из образца голоса', 'саппортов')
    assert sum(flag.code == 'sample_leak' for flag in flags) == 1
