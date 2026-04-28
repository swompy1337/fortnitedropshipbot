# Fortnite Dropship Bot

Telegram-бот, автоматизирующий **дропшиппинг Fortnite-аккаунтов** между
[lzt.market](https://lzt.market/) (Lolzteam) и [FunPay](https://funpay.com/).

В отличие от классического автобая, бот **не тратит ваши деньги авансом**.
Сначала создаётся «витрина» на FunPay из лотов с Lolz, и только когда
покупатель оплатил заказ и подтвердил его строгой фразой — бот выкупает аккаунт
на Lolz и выдаёт данные в чате FunPay. Риск зависнуть с неликвидом ≈ 0.

## Что делает бот

1. **Парсит лот Lolz по ссылке.** Тянет данные через `LOLZTEAM` API: цена,
   описание, скриншоты чекера (скины / кирки / танцы / дельтапланы),
   количество скинов / V-Bucks / уровень / регион / статус почты.
2. **Rare Skin Detection.** Сканирует список косметики и сопоставляет с
   тированной таблицей: Aerial Assault Trooper / Renegade Raider (T1),
   Ghoul Trooper / Travis Scott (T2), Black Knight / iKONIK / Wonder /
   Wildcat (T3), Galaxy / Sparkle Specialist / Floss / Honor Guard / Reaper /
   Eon … (T4). Топ-3 редкости попадают в начало заголовка FunPay; если их
   больше 2, добавляется `И ДР`.
3. **Готовит изображения.** Скачивает скриншоты чекера, при необходимости
   уменьшает их (`max_image_dimension`, по умолчанию 4000 px), конвертирует в
   JPEG/RGB и итеративно сжимает, пока не уложится в лимит FunPay (~2 МБ).
4. **Выставляет лот на FunPay.** Загружает картинки через
   `/file/addOfferImage`, формирует заголовок и описание по конфигурируемым
   шаблонам, ставит цену с глобальной наценкой (`price_markup`, по умолчанию
   +20 %), отмечает `EMAIL CHANGE AVAILABLE / UNAVAILABLE`.
5. **Автопроверка валидности.** Каждые `revalidate_interval_seconds` (по
   умолчанию 5 мин) бот ходит в Lolz и проверяет, жив ли аккаунт. Если
   произошла транзиентная ошибка (мейнтенанс, сеть) — она не учитывается.
   В остальных случаях растёт `error_count`. Лот удаляется с FunPay и
   помечается `dead`, если произошло одно из:
   - сбита отлёжка / аккаунт удалён / куплен;
   - пометка email = `invalid`;
   - подряд `>=` `max_validation_errors` (по умолчанию 3) ошибок.
6. **Авто-выдача с верификацией.** При новом оплаченном заказе бот пишет
   покупателю и просит подтвердить покупку строгой фразой
   `"ошибок нет"`. Только после этого:
   - вызывает `Market.Purchasing.fast_buy` с секретным ответом;
   - забирает `loginData` (логин/пароль почты + аккаунта);
   - отправляет данные в чат FunPay.

   Если покупатель пишет `"я ошибся"`, бот (опционально) инициирует возврат.
7. **Авто-поднятие.** Каждые `refresh_interval_seconds` (3 ч) дёргает
   `Account.raise_lots(category_id)`, чтобы Fortnite-лоты держались на первой
   странице категории.
8. **Прокси.** У Lolz и FunPay клиентов независимые `proxy` поля, чтобы не
   светить основной IP при большом количестве запросов.

## Архитектура

```
src/fdsbot/
├── __main__.py             # entrypoint, запускает все сервисы конкурентно
├── config.py               # pydantic-схема и загрузка config.yaml
├── db.py                   # SQLAlchemy async + ORM модели Lot, ProcessedOrder
├── tiers.py                # таблица rare-skin приоритетов
├── logging_setup.py
├── lolz/
│   └── client.py           # LolzClient: get_item, fast_buy, check_alive…
├── funpay/
│   ├── client.py           # FunPayClient: create_lot, delete_lot, raise_lots, listen_events
│   ├── images.py           # compress_image + upload_offer_image (/file/addOfferImage)
│   └── lot_builder.py      # рендер заголовка/описания + rare detection
├── services/
│   ├── lot_creator.py      # полный pipeline «ссылка → лот»
│   ├── validator.py        # цикл ревалидации каждые 5 мин
│   ├── refresh.py          # цикл raise_lots каждые 3 ч
│   ├── sales.py            # FunPay events → подтверждение → fast_buy → выдача
│   └── pricing.py          # apply_markup
└── tg/
    └── bot.py              # aiogram-3 диспетчер и команды /add /list /remove /stats
```

## Установка

```bash
git clone https://github.com/swompy1337/fortnitedropshipbot
cd fortnitedropshipbot
python -m venv .venv && source .venv/bin/activate
pip install -e .[dev]
```

Скопируйте конфиг и заполните токены:

```bash
cp config.example.yaml config.yaml
$EDITOR config.yaml
```

Запуск:

```bash
fdsbot
# или
python -m fdsbot
```

## Где взять токены

- **Telegram** — [@BotFather](https://t.me/BotFather) → `/newbot`.
- **Lolzteam** — `https://zelenka.guru/account/api`. Нужен скоуп на Market.
- **FunPay** — `golden_key` cookie на funpay.com (DevTools → Application →
  Cookies → `golden_key`). Туда же — `User-Agent` браузера, в котором вы
  залогинены.

## Команды Telegram

| Команда            | Что делает                                         |
|--------------------|----------------------------------------------------|
| `/start`           | Краткая справка                                    |
| `/add <url>`       | Парсит лот Lolz и публикует на FunPay              |
| `/list`            | Последние 30 активных лотов                        |
| `/remove <id>`     | Снимает лот с FunPay и из БД                       |
| `/stats`           | Сводка: активные / проданные / умершие             |

## Конфигурация шаблонов

Все плейсхолдеры в `templates.title` / `templates.description`:
`{RARE_LINE}`, `{RARE_LIST}`, `{SKINS}`, `{PICKAXES}`, `{EMOTES}`, `{GLIDERS}`,
`{LEVEL}`, `{VBUCKS}`, `{REGION}`, `{EMAIL_STATUS}`, `{COOLDOWN}`. Меняйте на
вкус.

## Тесты

```bash
pip install -e .[dev]
ruff check .
pytest
```

Юнит-тесты покрывают rare-skin detection, билдер заголовков/описаний и
расчёт цены — то есть всё, что можно проверять без живых API.
