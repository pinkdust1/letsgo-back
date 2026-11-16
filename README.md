# Let's Go Taxi — бэкенд

Два файла и всё:

* **`main.py`** — весь API (FastAPI + SQLite, база создаётся сама в папке `data/`);
* **`index.html`** — админ-панель (открывается на `/admin`, без сборки и зависимостей).

## Запуск

```bash
pip install -r requirements.txt
DEMO_MODE=1 ADMIN_PASSWORD=мой-пароль uvicorn main:app --host 0.0.0.0 --port 8000
```

(Windows PowerShell: `$env:DEMO_MODE=1; $env:ADMIN_PASSWORD="мой-пароль"; uvicorn main:app --host 0.0.0.0 --port 8000`)

* Админ-панель: <http://localhost:8000/admin>. Если `ADMIN_PASSWORD` не задан, пароль генерируется и печатается в консоль.
* Swagger со всеми методами API: <http://localhost:8000/docs>.
* Из эмулятора Android сервер доступен по адресу `http://10.0.2.2:8000/api/`.
* Запускайте **одним процессом** (без `--workers N`): сессии админки хранятся в памяти.

`DEMO_MODE=1` — код входа всегда `123456` (как «Демо-код» в приложении), SMS не нужны, создаются демо-промокоды `LETSGO10` и `WELCOME`.
**На проде `DEMO_MODE` не включайте** — иначе в любой аккаунт можно войти с кодом 123456. Без демо-режима код печатается в консоль;
для настоящих SMS допишите отправку в функции `send_sms()` (`main.py`).

Остальные переменные (все необязательные): `DATA_DIR` (где хранить базу и файлы), `TZ_OFFSET_HOURS` (по умолчанию 5 — Алматы, для «сегодня» в статистике), `OTP_*` (лимиты кодов).

## Что внутри

**Админ-панель** (6 вкладок, обновляется каждые 5 секунд):
Обзор (сводка: ищут водителя, заказы и выручка за сегодня, водители на линии) · Заказы (фильтры, поиск, карта маршрута, отмена) ·
Водители (проверка документов: просмотр файлов, подтвердить/отклонить с комментарием) · Пользователи (блокировка) ·
Цены и тарифы (ставки, границы «Своей цены», Prime/Elite/Grand, живой пример расчёта) · Промокоды.

**API для приложения** (`Authorization: Token <token>`, ошибки всегда `{"error": "<код>", "detail": "<текст>"}`):

| Метод и путь | Что делает |
|---|---|
| `POST /api/auth/request-code` `{phone}` | отправить код (формат любой: `7771234567`, `+7 777…`, `8 777…`) |
| `POST /api/auth/verify-code` `{phone, code, first_name?, last_name?, role?}` | войти; новому пользователю нужно имя (иначе `400 name_required`, код не сгорает) → `{token, is_new, user}` |
| `GET/PATCH /api/me`, `PUT/DELETE /api/me/avatar`, `POST /api/me/become-driver`, `POST /api/auth/logout` | профиль |
| `GET/PATCH /api/driver/profile` | статус документов, авто (`car_brand`, `car_model`, `car_color`, `plate_number`) |
| `PUT /api/driver/documents/{id_card\|license}` | multipart: `mode=pdf`+`pdf` или `mode=photos`+`front`+`back`, до 10 МБ |
| `POST /api/driver/online` `{online}`, `POST /api/driver/location` `{lat,lng}` | линия и координаты |
| `GET /api/config`, `POST /api/quote` `{distance_m, duration_s}` | тарифы и цены для готового маршрута |
| `POST /api/orders` | создать заказ и начать поиск (`mode: fixed` + `tariff`, либо `offer` + `price`; `promo_code?`) |
| `GET /api/orders`, `GET /api/orders/current`, `GET /api/orders/{id}` | история, активный заказ (или 204), статус — опрашивайте раз в 2–3 с |
| `PATCH /api/orders/{id}` `{tariff}` или `{price}` | сменить тариф/цену во время поиска |
| `POST /api/orders/{id}/cancel`, `POST /api/orders/{id}/rate` | отмена, оценка водителя |
| `GET /api/driver/orders/available`, `GET /api/driver/orders/current`, `GET /api/driver/orders` | заказы водителя |
| `POST /api/driver/orders/{id}/{accept\|arrived\|start\|complete\|cancel}` | цепочка заказа у водителя |
| `GET /api/promos`, `POST /api/promos/activate` `{code}` | промокоды пользователя |

Пример тела `POST /api/orders` (`distance_m` и `duration_s` — из ответа OSRM, который приложение уже получает):

```json
{"mode": "fixed", "tariff": "prime",
 "pickup_address": "пр. Абая 123", "pickup_lat": 43.2389, "pickup_lng": 76.8897,
 "dropoff_address": "ТРЦ Mega Alma-Ata", "dropoff_lat": 43.2015, "dropoff_lng": 76.8921,
 "distance_m": 4800, "duration_s": 700}
```

Цену всегда считает сервер по тем же формулам, что `quoteFor()` в приложении (4,8 км / 12 мин → 2 400 ₸, рекомендуем 2 000 ₸, диапазон 1 500–2 800 ₸).
Статусы заказа: `searching → accepted → arrived → in_progress → completed`, а также `cancelled` и `expired` (водитель не найден за 10 минут).
Статус водителя: `not_uploaded → on_review → approved / rejected` — выводится из документов; в приложении это `DocStatus` плюс новый `rejected`.
У пассажира не может быть двух активных заказов — это гарантирует индекс в базе, а не только проверка в коде.

## Безопасность

* Документы водителей лежат в `data/docs/` **вне публичной папки** и открываются только из админки (после входа по паролю).
* Коды входа хранятся только в виде хеша, живут 5 минут, 5 попыток, не чаще 5 кодов в час на номер.
* Всё, что пользователь вводит, экранируется в админ-панели; тип загружаемых файлов проверяется по содержимому.
* На проде: HTTPS (через nginx/Caddy), `DEMO_MODE` выключен, свой `ADMIN_PASSWORD`, бэкап папки `data/`.

## Тесты

```bash
pip install httpx
python -m unittest -v
```

36 тестов: вход и лимиты кодов, документы водителей и их проверка, цены, весь путь заказа от поиска до оценки, промокоды, админка.
