# part_onboard/phrase_offer_flow.py — удалён (#298)

Флоу предложений сохранить правку кодовых частей письма-конструктора удалён 24.11 вместе с callback-префиксом `ophr:` и kv-ключами `phrase_offer:<id>`. Регистрация из `part_onboard` и вызовы после отправки HH/TG убраны.

Обучение на правках самого письма остаётся в `part_onboard/voice_learning_flow.py` и `core/voice_learning.py`: с #298 сравнивается весь текст, без фрагментов конструктора. Актуальная генерация описана в [core/letter_whole.py](letter_whole.md).
