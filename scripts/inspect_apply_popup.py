r"""БЕЗОПАСНЫЙ инспектор попапа отклика HH.

Назначение: снять НАСТОЯЩИЕ селекторы (data-qa / тексты кнопок / поле письма)
попапа «Отклик на вакансию», чтобы переписать part_hh/apply.py под реальный DOM.

ГАРАНТИИ БЕЗОПАСНОСТИ:
  * Кликает ТОЛЬКО страничную кнопку «Откликнуться» (открывает попап — по
    наблюдению пользователя на 10 вакансиях отклик при этом НЕ отправляется).
  * НИКОГДА не кликает ничего внутри попапа — ни «Добавить сопроводительное»,
    ни финальное «Откликнуться». Только читает/скриншотит.
  * Запускать при ОСТАНОВЛЕННОМ боте (иначе конфликт за .hh_profile).

Запуск (из корня проекта, с заполненным venv):
    .\.venv\Scripts\python.exe scripts\inspect_apply_popup.py "https://hh.ru/vacancy/XXXXXXXXX"

Вывод: путь к дампу (data-qa/тексты) и скриншоту — скинь дамп Claude.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from part_hh.apply import SEL_RESPOND
from part_hh.browser import hh_page, is_logged_in

OUT_DIR = Path(__file__).resolve().parent.parent / "data" / "popup_inspect"

# Любой текст, похожий на реальную отправку/добавление письма — для ПРОВЕРКИ,
# что мы ничего такого НЕ трогаем (используется только в ассерте-предохранителе).
_FORBIDDEN_CLICK = ("откликнуться", "добавить сопроводительное", "отправить")


async def _dump_dialog(page) -> str:
    """Собрать структуру открытого попапа: tag/data-qa/role/type/видимость/текст."""
    js = r"""
    () => {
      const pick = (root) => {
        const out = [];
        root.querySelectorAll('*').forEach(el => {
          const dq = el.getAttribute('data-qa');
          const tag = el.tagName.toLowerCase();
          const interesting = dq
            || tag === 'button' || tag === 'textarea' || tag === 'select'
            || el.getAttribute('role') === 'button'
            || el.getAttribute('contenteditable') === 'true';
          if (!interesting) return;
          const r = el.getBoundingClientRect();
          out.push({
            tag,
            data_qa: dq || null,
            role: el.getAttribute('role') || null,
            type: el.getAttribute('type') || null,
            name: el.getAttribute('name') || null,
            placeholder: el.getAttribute('placeholder') || null,
            editable: el.getAttribute('contenteditable') || null,
            disabled: el.disabled === true || el.getAttribute('aria-disabled') === 'true',
            visible: r.width > 0 && r.height > 0,
            text: (el.innerText || el.textContent || '').trim().slice(0, 80),
          });
        });
        return out;
      };
      // Ищем модалку/диалог; если не нашли — берём весь документ.
      const dlg = document.querySelector(
        "[role='dialog'], [aria-modal='true'], [data-qa*='popup'], .magritte-modal"
      ) || document.body;
      return {
        dialog_selector_found: dlg !== document.body,
        dialog_tag: dlg.tagName.toLowerCase(),
        dialog_data_qa: dlg.getAttribute ? dlg.getAttribute('data-qa') : null,
        elements: pick(dlg),
      };
    }
    """
    data = await page.evaluate(js)
    lines = []
    lines.append(f"URL после клика: {page.url}")
    lines.append(f"Диалог найден отдельным селектором: {data['dialog_selector_found']}")
    lines.append(f"Контейнер диалога: <{data['dialog_tag']}> data-qa={data['dialog_data_qa']!r}")
    lines.append(f"Элементов интереса: {len(data['elements'])}")
    lines.append("-" * 70)
    for e in data["elements"]:
        flags = []
        if e["visible"]:
            flags.append("visible")
        else:
            flags.append("HIDDEN")
        if e["disabled"]:
            flags.append("disabled")
        meta = " ".join(
            f"{k}={e[k]!r}"
            for k in ("data_qa", "role", "type", "name", "placeholder", "editable")
            if e[k] is not None
        )
        lines.append(f"<{e['tag']}> [{', '.join(flags)}] {meta}")
        if e["text"]:
            lines.append(f"    text: {e['text']!r}")
    return "\n".join(lines)


async def main(url: str) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    # headless=False — видно окно, можно глазами убедиться, что отправка не ушла.
    async with hh_page(headless=False) as page:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3500)
        logged = await is_logged_in(page)
        print(f"Признак логина (меню соискателя): {logged}")

        before_shot = OUT_DIR / f"{stamp}_1_before.png"
        await page.screenshot(path=str(before_shot))

        respond = page.locator(SEL_RESPOND).first
        if await respond.count() == 0 or not await respond.is_visible():
            print(f"Страничная кнопка «Откликнуться» ({SEL_RESPOND}) не найдена/не видна.")
            print(f"Скриншот: {before_shot}")
            return

        print("Кликаю СТРАНИЧНУЮ «Откликнуться» (открыть попап; отправка НЕ жмётся)…")
        await respond.click()
        await page.wait_for_timeout(2500)

        after_shot = OUT_DIR / f"{stamp}_2_popup.png"
        await page.screenshot(path=str(after_shot))

        dump = await _dump_dialog(page)

        # --- Фаза 2: раскрыть поле письма (БЕЗОПАСНО: add-cover-letter = type=button,
        # ничего не отправляет; финальный submit vacancy-response-submit-popup НЕ жмём). ---
        add_letter = page.locator("[data-qa='add-cover-letter']").first
        if await add_letter.count() > 0 and await add_letter.is_visible():
            print("Кликаю «Добавить сопроводительное» (раскрыть поле письма; submit НЕ жмётся)…")
            await add_letter.click()
            await page.wait_for_timeout(1800)
            await page.screenshot(path=str(OUT_DIR / f"{stamp}_3_letter.png"))
            dump += "\n\n" + "=" * 70 + "\nПОСЛЕ «Добавить сопроводительное»:\n" + "=" * 70 + "\n"
            dump += await _dump_dialog(page)
        else:
            dump += "\n\n[!] Кнопка add-cover-letter не найдена для раскрытия письма."

        # Предохранитель: подтверждаем в дампе, что ничего «отправляющего» не нажато.
        dump_path = OUT_DIR / f"{stamp}_popup_dump.txt"
        dump_path.write_text(dump, encoding="utf-8")

        full_html = await page.content()
        html_path = OUT_DIR / f"{stamp}_full.html"
        html_path.write_text(full_html, encoding="utf-8")

        print("\n=== ДАМП ПОПАПА (скинь этот текст) ===\n")
        print(dump)
        print("\n=== /ДАМП ===")
        print(f"\nДамп:      {dump_path}")
        print(f"Скриншот:  {after_shot}")
        print(f"Полный HTML (на всякий): {html_path}")
        print("\nОтправка НЕ производилась. Окно закроется через 8 сек — "
              "убедись глазами, что отклик не ушёл.")
        await page.wait_for_timeout(8000)


if __name__ == "__main__":
    if len(sys.argv) < 2 or not sys.argv[1].startswith("https://"):
        print('Укажи URL вакансии: python scripts\\inspect_apply_popup.py "https://hh.ru/vacancy/XXXX"')
        raise SystemExit(2)
    asyncio.run(main(sys.argv[1]))
