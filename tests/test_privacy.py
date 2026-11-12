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


def test_cv_masks_unlabelled_handles_outside_header_without_assigning_them():
    masked, contacts = mask_all_contacts(('Experience\n' * 15) + 'References: @some_recruiter')
    assert masked.endswith('References: [TELEGRAM]')
    assert contacts == {}


def test_reload_refreshes_contacts(monkeypatch):
    from core import config

    old = SimpleNamespace(contacts={'email': 'old@example.com'})
    new = SimpleNamespace(contacts={'email': 'new@example.com'})
    app = SimpleNamespace(root='root', cfg=SimpleNamespace(resumes=[]), profile=old, profiles={})
    generator = SimpleNamespace(set_private_values=Mock())
    monkeypatch.setattr(config, 'is_single_mode', lambda root: False)
    monkeypatch.setattr(config, 'load_profiles', lambda root, resumes: {'new': new})
    assert config.reload_profiles(app, generator)
    assert generator.set_private_values.call_args.args[0] == ['old@example.com', 'new@example.com']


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


def test_telegram_header_fallback_and_labeled_precedence():
    _, contacts = mask_all_contacts('Email: a@example.com\n@first_user\nTelegram: @chosen_user')
    assert contacts['telegram'] == '@chosen_user'
    _, contacts = mask_all_contacts('a@example.com\n@first_user')
    assert contacts['telegram'] == '@first_user'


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
    built = SimpleNamespace(set_private_values=Mock())
    monkeypatch.setattr(text_gen, 'TextGen', lambda **kwargs: built)
    cfg = SimpleNamespace(provider='ollama', generation='g', relevance='r', ollama_host='host')
    profile = SimpleNamespace(contacts={'email': 'owner@example.com'})
    assert text_gen.build_textgen(cfg, SimpleNamespace(), profiles=[profile]) is built
    built.set_private_values.assert_called_once_with(['owner@example.com'])
