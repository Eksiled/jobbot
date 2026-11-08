"""Explicit local browser regressions: pytest tests/browser_hh_cover.py -q.

Uses installed Chrome, ephemeral profile, and intercepted fixture URLs only.
Kept separate from the browser-free CI suite. DOM follows HH observed 2026-10-28.
"""
import asyncio
import os

import pytest
from playwright.async_api import async_playwright

from part_hh import apply as hh
from part_hh.nanny import _EXTRACT_JS
from part_hh.parser import is_blocked

VACANCY = "https://hh.ru/vacancy/123"
CHAT = "https://chatik.hh.ru/chat/456?dest=iframe"
LETTER = "Approved test cover letter"


def test_structural_response_and_challenge_detection():
    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                channel=os.environ.get("JOBBOT_BROWSER_CHANNEL", "chrome"), headless=True)
            try:
                page = await browser.new_page()
                await page.set_content('''<div data-qa="negotiations-list">
                  <div data-qa="negotiations-item" role="button" class="magritte-card">
                    <span data-qa="negotiations-item-vacancy"><a href="https://hh.ru/vacancy/101">Роль</a></span>
                    <span data-qa="negotiations-tag negotiations-item-viewed">Просмотрено</span>
                    <button data-qa="open_chat">Чат</button><button data-qa="negotiations-delete">Удалить</button>
                  </div>
                  <div data-qa="negotiations-item" role="button" class="magritte-card">
                    <a href="https://hh.ru/vacancy/102">Другая роль</a>
                    <span data-qa="negotiations-tag negotiations-item-discard">Отказ</span>
                    <button data-qa="negotiations-delete">Удалить</button>
                  </div>
                  <div data-qa="vacancy-serp__vacancy"><a href="https://hh.ru/vacancy/103">Рекомендация</a>
                    <div data-qa="vacancy-serp__vacancy_snippet_requirement">Удалить устаревшие записи</div>
                    <button data-qa="vacancy-serp__vacancy_response">Откликнуться</button>
                  </div></div>''')
                items = await page.evaluate(_EXTRACT_JS)
                assert [(x['id'], x['status']) for x in items] == [('101', 'просмотрено'), ('102', 'отказ')]
                await page.set_content('''<title>Вакансия</title><h1 data-qa="vacancy-title">Роль</h1>
                    <div data-qa="vacancy-description">Доступ ограничен для отдельных разделов.</div>''')
                assert await is_blocked(page) is False
                await page.set_content('''<h1 data-qa="vacancy-title">Роль</h1>
                    <div data-qa="captcha-widget" style="display:none">widget</div>
                    <form action="/captcha" hidden></form><div id="captcha-widget">normal</div>''')
                assert await is_blocked(page) is False
                await page.set_content('<div data-qa="captcha-widget">check</div>')
                assert await is_blocked(page) is True
                await page.set_content('''<title>Вакансия</title><h1 data-qa="vacancy-title">Роль</h1>
                    <div>Описание вакансии</div><div>Подтвердите, что вы не робот</div>''')
                assert await is_blocked(page) is True
                await page.set_content('''<title>Проверка</title><form action="/captcha">
                    <h1>Подтвердите, что вы не робот</h1></form>''')
                assert await is_blocked(page) is True
            finally:
                await browser.close()
    asyncio.run(run())


def test_nanny_recommendation_apply_button_excludes_label_fallback():
    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                channel=os.environ.get("JOBBOT_BROWSER_CHANNEL", "chrome"), headless=True)
            try:
                page = await browser.new_page()
                await page.set_content('''
                  <div><a href="https://hh.ru/vacancy/201">Роль</a>
                    <button>Удалить</button><button>Откликнуться</button></div>
                  <div><a href="https://hh.ru/vacancy/202">Роль</a>
                    <button>Удалить</button><button data-qa="vacancy-serp__vacancy_response-extra">Подать заявку</button></div>
                  <div><a href="https://hh.ru/vacancy/203">Роль</a>
                    <button data-qa="negotiations-delete">Удалить</button><button>Откликнуться</button></div>''')
                assert [item['id'] for item in await page.evaluate(_EXTRACT_JS)] == ['203']
            finally:
                await browser.close()

    asyncio.run(run())


def test_nanny_badges_exclude_nested_title_and_actions():
    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                channel=os.environ.get("JOBBOT_BROWSER_CHANNEL", "chrome"), headless=True)
            try:
                page = await browser.new_page()
                await page.set_content('''<div>
                  <a href="https://hh.ru/vacancy/123"><span>Senior</span> <span>Recruiter</span></a>
                  <span>Новый статус</span><button>Удалить</button>
                </div>''')
                items = await page.evaluate(_EXTRACT_JS)
                assert len(items) == 1
                assert items[0]["badges"] == ["новый статус"]
            finally:
                await browser.close()

    asyncio.run(run())


@pytest.mark.parametrize("scenario, expected, sends", [
    ("disabled_with_button", True, 1),
    ("enabled_with_button", True, 1),
    ("enabled_without_button", True, 1),
    ("disabled_without_button", False, 0),
    ("wrong_vacancy", False, 0),
    ("ambiguous_delivery", None, 1),
    ("letter_mode_missing", False, 0),
    ("delayed_send_button", True, 1),
    ("slow_chat_load", True, 1),
])
def test_post_apply_letter_in_real_dom(monkeypatch, scenario, expected, sends):
    monkeypatch.setattr(hh, "_POSTED_LETTER_TIMEOUT_MS", 600)
    monkeypatch.setattr(hh, "_CHAT_READY_TIMEOUT_MS", 1800 if scenario == 'slow_chat_load' else 600,
                        raising=False)

    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                channel=os.environ.get("JOBBOT_BROWSER_CHANNEL", "chrome"), headless=True)
            try:
                page = await browser.new_page()
                page.set_default_timeout(1500)
                disabled = scenario.startswith("disabled")
                has_button = "without_button" not in scenario
                vacancy_id = "999" if scenario == "wrong_vacancy" else "123"
                action = '<button id="attach">Добавить сопроводительное</button>' if has_button else ''
                chat_html = f'''<!doctype html><meta charset="utf-8">
                    <a data-qa="chatik-header-vacancy-link" href="https://hh.ru/vacancy/{vacancy_id}?hhtmFrom=chat">Вакансия</a>
                    <div id="messages" data-sends="0">Отклик на вакансию. Без сопроводительного письма</div>
                    {action}
                    <p>{'Работодатель отключил переписку по данной вакансии' if disabled else ''}</p>
                    <div data-qa="chatik-message-input">
                      <div id="preview"></div>
                      <textarea placeholder="Сообщение" data-qa="text-input" {'disabled hidden' if disabled else ''}></textarea>
                      <button data-qa="chatik-send-message" aria-label="Отправить сообщение" type="button" {'disabled' if scenario == 'delayed_send_button' else ''}>➤</button>
                    </div>
                    <script>
                    const editor = document.querySelector('textarea');
                    editor.addEventListener('input', () => {{
                      if ({str(scenario == 'delayed_send_button').lower()})
                        setTimeout(() => document.querySelector('[data-qa="chatik-send-message"]').disabled = false, 200);
                    }});
                    document.querySelector('#attach')?.addEventListener('click', () => {{
                      if ({str(scenario == 'letter_mode_missing').lower()}) return;
                      document.querySelector('#preview').textContent = 'Сопроводительное письмо';
                      editor.hidden = false; editor.disabled = false;
                    }});
                    document.querySelector('[data-qa="chatik-send-message"]').onclick = () => {{
                      const messages = document.querySelector('#messages');
                      messages.dataset.sends = String(Number(messages.dataset.sends) + 1);
                      if ({str(scenario == 'ambiguous_delivery').lower()}) return;
                      messages.textContent = editor.value; editor.value = '';
                      document.querySelector('#preview').textContent = '';
                      document.querySelector('#attach')?.remove();
                    }};
                    </script>'''
                main_html = f'''<!doctype html><meta charset="utf-8">
                    <div class="vacancy-actions_magritte-vacancy-top">
                      <button data-qa="vacancy-response-link-view-topic" onclick="document.querySelector('iframe').src='{CHAT}'">Чат</button>
                    </div>
                    <button data-qa="vacancy-response-link-view-topic" onclick="document.body.dataset.wrong='true'">Чат</button>
                    <iframe style="width:600px;height:500px"></iframe>'''

                async def fixture_route(route):
                    if route.request.url == VACANCY:
                        await route.fulfill(body=main_html, content_type="text/html; charset=utf-8")
                    elif route.request.url == CHAT:
                        if scenario == 'slow_chat_load':
                            await asyncio.sleep(0.9)
                        await route.fulfill(body=chat_html, content_type="text/html; charset=utf-8")
                    else:
                        await route.abort()

                await page.route("**/*", fixture_route)
                await page.goto(VACANCY)
                result = await hh._add_letter_after_sent(page, LETTER, expected_url=VACANCY)
                assert result is expected
                assert await page.locator('body').get_attribute('data-wrong') is None
                frame = next(f for f in page.frames if f.url == CHAT)
                assert await frame.locator('#messages').get_attribute('data-sends') == str(sends)
                if sends == 0:
                    assert await frame.locator('textarea').input_value() == ''
            finally:
                await browser.close()

    asyncio.run(run())
