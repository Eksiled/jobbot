import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

from core.onboard import extract_from_cv
from core.privacy import mask_all_contacts, mask_private, private_values
from core.text_gen import TextGen


def test_private_values_and_variants():
    values = private_values([SimpleNamespace(contacts={
        'email': 'Owner@Example.com', 'phone': '+7 999 123-45-67',
        'telegram': '@ivan', 'linkedin': 'https://www.linkedin.com/in/ivan',
        'website': '', 'github': None,
    })])
    text = ('owner@example.COM. +79991234567 8 (999) 123-45-67 7-999-123-45-67 '
            '@ivan t.me/ivan https://t.me/ivan ivan ivanov '
            'linkedin.com/in/ivan https://www.linkedin.com/in/ivan')
    masked, count = mask_private(text, values)
    assert count == 9
    assert 'ivan ivanov' in masked
    assert masked.count('[EMAIL]') == 1
    assert masked.count('[PHONE]') == 3
    assert masked.count('[TELEGRAM]') == 3
    assert masked.count('[LINK]') == 2
    assert mask_private(text, []) == (text, 0)


def test_cloud_guard_and_local_fallback(caplog):
    cloud = object.__new__(TextGen)
    local = object.__new__(TextGen)
    cloud.provider, cloud.fallback = 'deepseek', local
    local.provider, local.fallback = 'ollama', None
    cloud._call_deepseek = Mock(return_value='ok')
    local._call_ollama = Mock(return_value='ok')
    cloud.set_private_values(['owner@example.com'])
    assert local.private_values == ['owner@example.com']
    prompt = 'Owner: OWNER@example.com; recruiter: hr@company.com'
    with caplog.at_level(logging.WARNING):
        cloud._call('model', prompt, 100)
    sent = cloud._call_deepseek.call_args.args[1]
    assert sent == 'Owner: [EMAIL]; recruiter: hr@company.com'
    assert 'Masked 1' in caplog.text and 'owner@example.com' not in caplog.text.lower()
    local._call('model', prompt, 100)
    assert local._call_ollama.call_args.args[1] == prompt


def test_cv_contacts_masked_and_extracted():
    cv = ('Email: owner@example.com Phone: +1 (234) 567-8901 '
          'Telegram: @owner_user LinkedIn: https://linkedin.com/in/owner '
          'GitHub: github.com/owner Website: https://owner.dev')
    gen = SimpleNamespace(relevance_model='model', _call=Mock(return_value=json.dumps({
        'contacts': {'email': 'hallucinated@example.com'},
    })))
    result = extract_from_cv(cv, gen)
    prompt = gen._call.call_args.args[1]
    for value in ('owner@example.com', '+1 (234) 567-8901', '@owner_user',
                  'linkedin.com/in/owner', 'github.com/owner', 'owner.dev'):
        assert value not in prompt
    assert result['contacts'] == {
        'email': 'owner@example.com', 'phone': '+1 (234) 567-8901',
        'telegram': '@owner_user', 'linkedin': 'https://linkedin.com/in/owner',
        'github': 'github.com/owner', 'website': 'https://owner.dev',
    }


def test_cv_extracts_unlabelled_handle_outside_header():
    masked, contacts = mask_all_contacts(('Experience\n' * 29) + 'References: @some_recruiter')
    assert masked.endswith('References: [TELEGRAM]')
    assert contacts == {'telegram': '@some_recruiter'}


def test_reload_refreshes_contacts(monkeypatch):
    from core import config

    old = SimpleNamespace(contacts={'email': 'old@example.com'})
    new = SimpleNamespace(contacts={'email': 'new@example.com'})
    app = SimpleNamespace(root='root', cfg=SimpleNamespace(resumes=[]), profile=old, profiles={})
    generator = object.__new__(TextGen)
    generator.fallback = None
    generator.set_private_values([])
    monkeypatch.setattr(config, 'is_single_mode', lambda root: False)
    monkeypatch.setattr(config, 'load_profiles', lambda root, resumes: {'new': new})
    assert config.reload_profiles(app, generator)
    assert generator.private_values == ['old@example.com', 'new@example.com']


def test_single_profile_reload_deduplicates_contacts(monkeypatch):
    from core import config

    profile = SimpleNamespace(contacts={'telegram': '@owner'})
    app = SimpleNamespace(root='root', profile=profile)
    generator = object.__new__(TextGen)
    fallback = object.__new__(TextGen)
    generator.fallback, fallback.fallback = fallback, None
    first = private_values([profile])[0]
    generator.set_private_values([first])
    monkeypatch.setattr(config, 'is_single_mode', lambda root: True)

    assert config.reload_profiles(app, generator)
    assert config.reload_profiles(app, generator)
    assert generator.private_values == ['@owner']
    assert generator.private_values[0] is first
    assert generator.private_values[0].kind == 'telegram'
    assert fallback.private_values == generator.private_values


def test_cv_preserves_companies_technology_and_metrics():
    cv = ('HR at Kaspi.kz, Ozon.ru, Yandex.Market, Avito.ru; Node.js\n'
          'Revenue 1 500 000 000 руб; users 10 000 000\n'
          '2019 - 2023; 2015-2019, 2019-2023\n'
          'Portfolio: work.example\nPhone: 555-1234')
    masked, contacts = mask_all_contacts(cv)
    for fragment in ('Kaspi.kz', 'Ozon.ru', 'Yandex.Market', 'Avito.ru', 'Node.js',
                     '1 500 000 000', '10 000 000', '2019 - 2023', '2015-2019'):
        assert fragment in masked
    assert contacts == {'website': 'work.example', 'phone': '555-1234'}


def test_phone_national_part_and_url_boundaries():
    values = private_values([SimpleNamespace(contacts={'phone': '+7 999 123-45-67',
                                                        'website': 'example.com'})])
    masked, count = mask_private('8 (999) 123 45 67; 999-123-45-67; +44 999 123 45 67; '
                                 'example.com example.com.evil.org example.company', values)
    assert count == 4
    assert 'example.com.evil.org example.company' in masked


def test_telegram_fallback_and_labeled_precedence():
    _, contacts = mask_all_contacts('Email: a@example.com\n@first_user\n' +
                                    'Experience\n' * 29 + 'Telegram: @chosen_user')
    assert contacts['telegram'] == '@chosen_user'
    _, contacts = mask_all_contacts('a@example.com\n@first_user')
    assert contacts['telegram'] == '@first_user'
    _, contacts = mask_all_contacts('user@example.com\n@joinchat\n@first_user\n@second_user')
    assert contacts == {'email': 'user@example.com', 'telegram': '@first_user'}
    _, contacts = mask_all_contacts('@first_user\nhttps://t.me/chosen_user')
    assert contacts['telegram'] == '@chosen_user'


def test_uninitialized_generator_and_reload_fake(monkeypatch):
    from core import config
    gen = object.__new__(TextGen)
    gen.provider = 'deepseek'
    gen._call_deepseek = Mock(return_value='ok')
    assert gen._call('model', 'hello', 10) == 'ok'
    gen.set_private_values(['test@example.com'])
    app = SimpleNamespace(root='root', profile=SimpleNamespace(contacts={}), profiles={},
                          cfg=SimpleNamespace(resumes=[]))
    monkeypatch.setattr(config, 'is_single_mode', lambda root: True)
    assert config.reload_profiles(app, object())


def test_factory_initializes_guard(monkeypatch):
    from core import text_gen
    built = SimpleNamespace(refresh_private_values=Mock())
    monkeypatch.setattr(text_gen, 'TextGen', lambda **kwargs: built)
    from core.config import ModelsCfg
    cfg = ModelsCfg(provider='ollama', generation='g', relevance='r', ollama_host='host')
    profile = SimpleNamespace(contacts={'email': 'owner@example.com'})
    assert text_gen.build_textgen(cfg, SimpleNamespace(), profiles=[profile]) is built
    built.refresh_private_values.assert_called_once_with([profile])


def test_apply_contacts_survive_multi_profile_reload(monkeypatch):
    from core import config
    gen = object.__new__(TextGen)
    gen.fallback = None
    gen.set_private_values([])
    gen.refresh_private_values([SimpleNamespace(contacts={'email': 'apply@example.com'})])
    profile = SimpleNamespace(contacts={'email': 'current@example.com'})
    app = SimpleNamespace(root='root', cfg=SimpleNamespace(resumes=[]), profile=profile)
    monkeypatch.setattr(config, 'is_single_mode', lambda root: False)
    monkeypatch.setattr(config, 'load_profiles', lambda *args: {'current': profile})
    assert config.reload_profiles(app, gen)
    assert mask_private('apply@example.com current@example.com', gen.private_values)[1] == 2


def test_patterns_are_cached_by_value_and_kind():
    from core.privacy import _compiled_patterns
    _compiled_patterns.cache_clear()
    values = private_values([SimpleNamespace(contacts={'email': 'x@example.com'})])
    mask_private('x@example.com', values)
    mask_private('x@example.com', values)
    assert _compiled_patterns.cache_info().hits == 1
    changed = private_values([SimpleNamespace(contacts={'email': 'y@example.com'})])
    assert mask_private('x@example.com y@example.com', changed) == ('x@example.com [EMAIL]', 1)
    different_kind = private_values([SimpleNamespace(contacts={'website': 'y@example.com'})])
    assert mask_private('y@example.com', different_kind) == ('[LINK]', 1)


def test_plus_metrics_are_not_phones():
    for value in ('+12 000 000 ₽', '+1 200 000 users', '+15%', '+12 000 000 000 ₽'):
        assert mask_all_contacts(value) == (value, {})
    for value in ('+374 91 123456', '+1 (415) 555-2671', '+7 999 123-45-67'):
        assert mask_all_contacts(value) == ('[PHONE]', {'phone': value})


def test_url_punctuation_and_balanced_parentheses():
    assert mask_all_contacts('(linkedin.com/in/ivan),') == ('([LINK]),', {'linkedin': 'linkedin.com/in/ivan'})
    assert mask_all_contacts('(https://example.com/wiki/Foo_(bar)).') == (
        '([LINK]).', {'website': 'https://example.com/wiki/Foo_(bar)'})


def test_labeled_social_handles_and_header_domains():
    for line, kind, value in [
        ('LinkedIn: ivan-petrov', 'linkedin', 'https://www.linkedin.com/in/ivan-petrov'),
        ('LinkedIn: linkedin.com/in/ivan', 'linkedin', 'linkedin.com/in/ivan'),
        ('GitHub: ivanp', 'github', 'https://github.com/ivanp'),
        ('GitHub — ivanp', 'github', 'https://github.com/ivanp'),
    ]:
        masked, contacts = mask_all_contacts(line)
        assert masked.endswith('[LINK]') and contacts == {kind: value}
    for domain in ('ivanpetrov.dev', 'ivan-petrov.com'):
        masked, contacts = mask_all_contacts('me@example.com | ' + domain)
        assert masked == '[EMAIL] | [LINK]' and contacts['website'] == domain
    text = ('Experience\n' * 15) + 'Kaspi.kz Node.js Ozon.ru'
    assert mask_all_contacts(text) == (text, {})


def test_labeled_social_urls_are_masked_whole():
    for line, kind, value in (
        ('LinkedIn: https://linkedin.com/in/ivan', 'linkedin', 'https://linkedin.com/in/ivan'),
        ('GitHub: https://github.com/ivanp', 'github', 'https://github.com/ivanp'),
        ('LinkedIn: www.linkedin.com/in/ivan', 'linkedin', 'www.linkedin.com/in/ivan'),
        ('LinkedIn — linkedin.com/in/ivan', 'linkedin', 'linkedin.com/in/ivan'),
    ):
        masked, contacts = mask_all_contacts(line)
        assert masked == line[:line.index(value)] + '[LINK]'
        assert contacts == {kind: value}


def test_broken_profile_does_not_block_cloud_guard_refresh(caplog):
    class BrokenProfile:
        @property
        def contacts(self):
            raise ValueError('secret should not be logged')

    from core.privacy import refresh_private_values
    generator = object.__new__(TextGen)
    generator.provider, generator.fallback = 'deepseek', None
    generator._call_deepseek = Mock(return_value='ok')
    generator.set_private_values(['old@example.com'])
    profiles = [SimpleNamespace(contacts={'email': 'first@example.com'}), BrokenProfile(),
                SimpleNamespace(contacts={'email': 'last@example.com'})]
    with caplog.at_level(logging.WARNING):
        refresh_private_values(generator, profiles)
        generator._call('model', 'old@example.com first@example.com last@example.com', 10)
    assert generator._call_deepseek.call_args.args[1] == '[EMAIL] [EMAIL] [EMAIL]'
    assert 'Could not read profile contacts' in caplog.text
    assert 'secret should not be logged' not in caplog.text


def test_phones_followed_by_prose_are_masked():
    for phone, suffix in (('+1 415 555 2671', ' available on WhatsApp'),
                          ('+7 999 123-45-67', ' доб. 123'),
                          ('+374 91 123456', ' (WhatsApp)')):
        masked, contacts = mask_all_contacts(phone + suffix)
        assert masked == '[PHONE]' + suffix
        assert contacts == {'phone': phone}


def test_long_plus_metrics_with_units_are_not_phones():
    for unit in ('₽', 'руб', 'р.', '$', '€', '£', '%', 'k', 'K', 'm', 'M',
                 'млн', 'млрд', 'тыс', 'users', 'пользователей', 'клиентов',
                 'subscribers', 'подписчиков'):
        value = '+1 200 000 000 ' + unit
        assert mask_all_contacts(value) == (value, {})


def test_header_bare_domain_requires_contact_only_line():
    text = 'me@example.com | Recruiter at Kaspi.kz | Node.js'
    assert mask_all_contacts(text) == ('[EMAIL] | Recruiter at Kaspi.kz | Node.js',
                                       {'email': 'me@example.com'})
    text = 'me@example.com | ivanpetrov.dev | +7 999 123-45-67'
    assert mask_all_contacts(text) == ('[EMAIL] | [LINK] | [PHONE]',
                                       {'email': 'me@example.com', 'phone': '+7 999 123-45-67',
                                        'website': 'ivanpetrov.dev'})
