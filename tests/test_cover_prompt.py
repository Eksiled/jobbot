from core.text_gen import AXES_RULE, COVER_PROMPT, cover_style_warning, pick_rule


def test_removed_profile_notice_is_not_exported():
    import core.config as config

    assert not hasattr(config, 'PROFILE_' + 'MISSING_NOTICE')


def test_workplace_rule_in_both_rendered_prompts():
    from core.text_gen import _STYLE_RULES, OUTREACH_PROMPT

    rule = ("Одно утверждение = одно место работы: каждый факт привязывай к той компании/проекту, "
            "где он был (блоки «Опыт» и «Достижения» профиля); не склеивай в одной фразе опыт "
            "разных компаний и не переноси тип бизнеса или продукт одной компании на другую.")
    for template in (COVER_PROMPT, OUTREACH_PROMPT):
        rendered = template.format(style=_STYLE_RULES, profile="Profile", vacancy_text="Vacancy", manner="", grade_rule="", relocation_rule="", salary_rule="", doubts="", cv_instruction="", language_rule="", pick_rule="", facts_rule="")
        assert rule in rendered


def test_cover_prompt_constraints():
    assert 'не X, а Y' in COVER_PROMPT
    assert '~70 слов' in COVER_PROMPT and '140 слов' not in COVER_PROMPT and 'ровно на 3' not in COVER_PROMPT
    assert '{pick_rule}' in COVER_PROMPT and AXES_RULE[True] in pick_rule('story', russian=True)
    assert 'пустой строкой между ними' in COVER_PROMPT
    assert 'короткий призыв к действию (1 строка)' in COVER_PROMPT
    assert 'Не добавляй никаких контактов (телефон, email, Telegram, ссылки, @-упоминания)' in COVER_PROMPT
    assert 'отдельной строкой-подписью' not in COVER_PROMPT
    assert '@username или t.me/' not in COVER_PROMPT
    assert '{language_rule}' in COVER_PROMPT
    assert 'не придумывай опыт' in COVER_PROMPT
    assert 'Не упоминай отсутствующий опыт' in COVER_PROMPT
    assert 'Имя адресата не выдумывай' in COVER_PROMPT
    assert '{manner}' in COVER_PROMPT and '{closing}' not in COVER_PROMPT


def test_cover_prompt_relocation_rule_has_no_extra_blank_line():
    from core.text_gen import RELOCATION_ASK_RULE

    for rule in ('', RELOCATION_ASK_RULE.format(city='Белград')):
        rendered = COVER_PROMPT.format(style='', profile='', vacancy_text='', manner='',
                                       grade_rule='grade\n', relocation_rule=rule, salary_rule='', language_rule='', pick_rule='')
        assert 'grade\n\n' not in rendered
        assert '\n\n- Не добавляй в конце предложений' not in rendered

def test_cover_style_warning():
    assert cover_style_warning('Не просто подбор, а построение команды.')
    assert cover_style_warning('У меня нет опыта в этой сфере.')
    assert not cover_style_warning('Я подбирал специалистов для международных команд.')

def test_cover_style_warning_english():
    for text in ("Not just a recruiter, but a builder.",
                 "I have no experience in iGaming.", "I will catch up quickly.",
                 "I don't have experience.", "I do not have any experience.",
                 "I haven't have experience.", "I have not have any experience.",
                 "I will ramp up."):
        assert cover_style_warning(text)
    assert not cover_style_warning('I built hiring from scratch for remote teams.')
    assert not cover_style_warning('A catch upskilling program has notable benefits.')
