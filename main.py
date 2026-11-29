"""
Let's Go Taxi — бэкенд в одном файле: FastAPI + SQLite (без ORM и лишних зависимостей).
Админ-панель — index.html рядом с этим файлом, открывается на /admin.

Запуск:   DEMO_MODE=1 uvicorn main:app --host 0.0.0.0 --port 8000
Документация API (Swagger): http://localhost:8000/docs
"""
import asyncio
import hmac
import hashlib
import json
import math
import os
import queue
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

# ============================================================
# Настройки (переменные окружения)
# ============================================================
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "taxi.db"
AVATAR_DIR = DATA_DIR / "avatars"  # публичные (отдаются на /media/...)
DOCS_DIR = DATA_DIR / "docs"       # приватные: удостоверения и права, только через админку
for _d in (DATA_DIR, AVATAR_DIR, DOCS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def env_bool(name, default=False):
    return os.environ.get(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


# Демо-режим: код входа всегда DEMO_CODE (как «Демо-код» в приложении), SMS не нужны.
# НА ПРОДЕ ВЫКЛЮЧИТЬ (DEMO_MODE=0) и подключить SMS в send_sms().
DEMO_MODE = env_bool("DEMO_MODE", False)
DEMO_CODE = os.environ.get("DEMO_CODE", "123456")
OTP_TTL_S = int(os.environ.get("OTP_TTL_S", 300))
OTP_COOLDOWN_S = int(os.environ.get("OTP_COOLDOWN_S", 0 if DEMO_MODE else 60))
OTP_MAX_PER_HOUR = int(os.environ.get("OTP_MAX_PER_HOUR", 5))
OTP_MAX_ATTEMPTS = int(os.environ.get("OTP_MAX_ATTEMPTS", 5))

# Открытый код хранится в login_codes.code_plain, чтобы админ видел его на вкладке «Коды входа».
# На проде с настоящими SMS можно выключить: STORE_PLAIN_CODES=0. Открытый вид стирается через CODE_PLAIN_KEEP_S.
STORE_PLAIN_CODES = env_bool("STORE_PLAIN_CODES", True)
CODE_PLAIN_KEEP_S = int(os.environ.get("CODE_PLAIN_KEEP_S", 24 * 3600))

# Водители: «пульс», радиусы, фоновая задача
DRIVER_STALE_S = int(os.environ.get("DRIVER_STALE_S", 150))         # нет координат дольше -> снимаем с линии
ORDER_STALE_S = int(os.environ.get("ORDER_STALE_S", 180))           # у принявшего нет координат -> заказ в поиск
LOCATION_FRESH_S = int(os.environ.get("LOCATION_FRESH_S", 120))     # «свежие» координаты (available / accept / arrived)
AVAILABLE_RADIUS_KM = float(os.environ.get("AVAILABLE_RADIUS_KM", 7))
ARRIVE_RADIUS_M = int(os.environ.get("ARRIVE_RADIUS_M", 300))       # «Я на месте»
COMPLETE_RADIUS_M = int(os.environ.get("COMPLETE_RADIUS_M", 1500))  # «Завершить» (мягче)
MAINT_INTERVAL_S = int(os.environ.get("MAINT_INTERVAL_S", 15))      # период фоновой задачи
CLASS_ALLOW_LOWER = env_bool("CLASS_ALLOW_LOWER", False)            # 1: водитель Elite может брать и Prime
PUSH_NEARBY_MAX = int(os.environ.get("PUSH_NEARBY_MAX", 20))        # скольким водителям рядом слать push о новом заказе
# Проверка расстояния/времени, присланных клиентом
DISTANCE_TOLERANCE = float(os.environ.get("DISTANCE_TOLERANCE", 0.03))
MAX_DETOUR = float(os.environ.get("MAX_DETOUR", 6))
MAX_SPEED_MS = float(os.environ.get("MAX_SPEED_MS", 36))            # 130 км/ч

# Тестовый номер для модераторов Google Play (поле «App access»): для него код всегда REVIEW_CODE, SMS не шлётся.
# Задаётся двумя переменными окружения: REVIEW_PHONE=+77000000000 REVIEW_CODE=123456 (6 цифр).
# Для остальных номеров ничего не меняется. После проверки уберите переменные и перезапустите сервис.
REVIEW_PHONE_RAW = os.environ.get("REVIEW_PHONE", "").strip()
REVIEW_CODE = os.environ.get("REVIEW_CODE", "").strip()

MAX_UPLOAD = 10 * 1024 * 1024  # «до 10 МБ», как в приложении
TZ_OFFSET_H = int(os.environ.get("TZ_OFFSET_HOURS", 5))  # Алматы: UTC+5 (для «сегодня» в статистике)

# Пароль админ-панели. Если не задан — генерируется при каждом запуске и печатается в консоль.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD") or ""
if not ADMIN_PASSWORD:
    ADMIN_PASSWORD = secrets.token_urlsafe(9)
    print(f"\n  [admin] ADMIN_PASSWORD не задан. Пароль на этот запуск: {ADMIN_PASSWORD}\n")
if DEMO_MODE:
    print(f"  [auth] DEMO_MODE=1: код входа всегда {DEMO_CODE}. Не используйте на проде!\n")

# Секрет для хеширования кодов (хранится в файле, чтобы переживать перезапуск)
_secret_file = DATA_DIR / "secret.key"
if not _secret_file.exists():
    _secret_file.write_text(secrets.token_hex(32))
SECRET = os.environ.get("SECRET_KEY") or _secret_file.read_text().strip()

# Параметры цены по умолчанию. Дальше правятся в админке (вкладка «Цены и тарифы»).
# Формулы те же, что quoteFor() в приложении (OrderFlow.kt / AppConfig.kt).
FARE_DEFAULTS = {
    "base_fare": 500.0,            # посадка, ₸
    "per_km": 300.0,               # за километр
    "per_minute": 40.0,            # за минуту
    "min_fare": 1000,              # минимальная цена
    "round_step": 100,             # шаг округления
    "offer_recommended_ratio": 0.83,  # «своя цена»: рекомендуемая — доля от фиксированной
    "offer_min_ratio": 0.62,
    "offer_max_ratio": 1.17,
    "offer_price_step": 100,       # шаг кнопок «− / +»
    "search_hint_after_s": 30,     # подсказка «повысьте цену»
    "search_timeout_s": 600,       # поиск водителя не дольше 10 минут
    "commission_percent": 0.0,     # комиссия сервиса с поездки, % (0 — без комиссии)
    "promo_covered_by_service": 1,  # 1: скидку по промокоду оплачивает сервис (водитель получает с полной цены);
                                    # 0: скидка вычитается из заработка водителя
    "currency": "₸",
}
DEFAULT_TARIFFS = [
    ("prime", "Prime", "Комфортный седан на каждый день. До 4 пассажиров.", 4, 1.0, 1),
    ("elite", "Elite", "Бизнес-класс: новые авто, больше комфорта и тишины. До 4 пассажиров.", 4, 1.35, 2),
    ("grand", "Grand", "Просторный салон для компании и багажа. До 6 пассажиров.", 6, 1.7, 3),
]

DOC_TYPES = ("id_card", "license")
ACTIVE = ("searching", "accepted", "arrived", "in_progress")
ACTIVE_SQL = "('searching','accepted','arrived','in_progress')"
IN_WORK_SQL = "('accepted','arrived','in_progress')"

# ============================================================
# База данных
# ============================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  phone TEXT NOT NULL UNIQUE,
  first_name TEXT NOT NULL,
  last_name TEXT NOT NULL DEFAULT '',
  avatar TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'user',
  is_active INTEGER NOT NULL DEFAULT 1,
  rating_sum INTEGER NOT NULL DEFAULT 0,
  rating_count INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS login_codes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  phone TEXT NOT NULL,
  code_hash TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  consumed INTEGER NOT NULL DEFAULT 0,
  code_plain TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_codes_phone ON login_codes(phone, created_at);
CREATE TABLE IF NOT EXISTS tokens (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS drivers (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'not_uploaded',
  rejection_reason TEXT NOT NULL DEFAULT '',
  car_brand TEXT NOT NULL DEFAULT '',
  car_model TEXT NOT NULL DEFAULT '',
  car_color TEXT NOT NULL DEFAULT '',
  plate_number TEXT NOT NULL DEFAULT '',
  is_online INTEGER NOT NULL DEFAULT 0,
  lat REAL, lng REAL, location_at INTEGER,
  rating_sum INTEGER NOT NULL DEFAULT 0,
  rating_count INTEGER NOT NULL DEFAULT 0,
  completed_orders INTEGER NOT NULL DEFAULT 0,
  online_at INTEGER,
  car_class TEXT NOT NULL DEFAULT '',
  seats INTEGER NOT NULL DEFAULT 0,
  declines_count INTEGER NOT NULL DEFAULT 0,
  timeouts_count INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS driver_docs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  doc_type TEXT NOT NULL,
  mode TEXT NOT NULL,
  pdf TEXT, front TEXT, back TEXT,
  status TEXT NOT NULL DEFAULT 'on_review',
  comment TEXT NOT NULL DEFAULT '',
  uploaded_at INTEGER NOT NULL,
  reviewed_at INTEGER,
  UNIQUE (user_id, doc_type)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tariffs (
  code TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  seats INTEGER NOT NULL DEFAULT 4,
  multiplier REAL NOT NULL DEFAULT 1.0,
  is_active INTEGER NOT NULL DEFAULT 1,
  sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS promos (
  code TEXT PRIMARY KEY,
  description TEXT NOT NULL DEFAULT '',
  discount_percent INTEGER NOT NULL DEFAULT 0,
  discount_amount INTEGER NOT NULL DEFAULT 0,
  first_ride_only INTEGER NOT NULL DEFAULT 0,
  is_active INTEGER NOT NULL DEFAULT 1,
  valid_until INTEGER,
  max_uses INTEGER
);
CREATE TABLE IF NOT EXISTS user_promos (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  code TEXT NOT NULL REFERENCES promos(code) ON DELETE CASCADE,
  activated_at INTEGER NOT NULL,
  used_at INTEGER,
  PRIMARY KEY (user_id, code)
);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  passenger_id INTEGER NOT NULL REFERENCES users(id),
  driver_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  mode TEXT NOT NULL,
  tariff_code TEXT NOT NULL,
  pickup_address TEXT NOT NULL DEFAULT '',
  pickup_lat REAL NOT NULL, pickup_lng REAL NOT NULL,
  dropoff_address TEXT NOT NULL DEFAULT '',
  dropoff_lat REAL NOT NULL, dropoff_lng REAL NOT NULL,
  distance_m INTEGER NOT NULL,
  duration_s INTEGER NOT NULL,
  fixed_price INTEGER NOT NULL,
  recommended_price INTEGER NOT NULL,
  price INTEGER NOT NULL,
  promo_code TEXT,
  discount INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'searching',
  cancelled_by TEXT NOT NULL DEFAULT '',
  cancel_reason TEXT NOT NULL DEFAULT '',
  rating INTEGER,
  rating_comment TEXT NOT NULL DEFAULT '',
  passenger_rating INTEGER,
  passenger_rating_comment TEXT NOT NULL DEFAULT '',
  commission INTEGER NOT NULL DEFAULT 0,
  driver_earning INTEGER,
  search_started_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  accepted_at INTEGER, arrived_at INTEGER, started_at INTEGER, completed_at INTEGER, cancelled_at INTEGER
);
CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(status, search_started_at);
CREATE INDEX IF NOT EXISTS ix_orders_passenger ON orders(passenger_id, id);
-- У пассажира не может быть двух активных заказов, у водителя — двух заказов в работе (гарантия на уровне БД)
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_passenger ON orders(passenger_id)
  WHERE status IN ('searching','accepted','arrived','in_progress');
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_driver ON orders(driver_id)
  WHERE status IN ('accepted','arrived','in_progress');
CREATE INDEX IF NOT EXISTS ix_orders_driver ON orders(driver_id, status);
-- Заказы, которые водитель не должен видеть снова: skip (смахнул), cancel (отказался после принятия), timeout (пропал)
CREATE TABLE IF NOT EXISTS order_declines (
  order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  driver_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  reason TEXT NOT NULL DEFAULT 'skip',
  created_at INTEGER NOT NULL,
  PRIMARY KEY (order_id, driver_id)
);
CREATE INDEX IF NOT EXISTS ix_declines_driver ON order_declines(driver_id);
CREATE TABLE IF NOT EXISTS device_tokens (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  platform TEXT NOT NULL DEFAULT 'android',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tokens_user ON device_tokens(user_id);
"""

# Колонки, добавленные после первой версии схемы: для уже существующей базы (CREATE TABLE IF NOT EXISTS их не добавит)
MIGRATIONS = [
    ("users", "rating_sum", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "rating_count", "INTEGER NOT NULL DEFAULT 0"),
    ("login_codes", "code_plain", "TEXT NOT NULL DEFAULT ''"),
    ("login_codes", "kind", "TEXT NOT NULL DEFAULT ''"),
    ("drivers", "online_at", "INTEGER"),
    ("drivers", "car_class", "TEXT NOT NULL DEFAULT ''"),
    ("drivers", "seats", "INTEGER NOT NULL DEFAULT 0"),
    ("drivers", "declines_count", "INTEGER NOT NULL DEFAULT 0"),
    ("drivers", "timeouts_count", "INTEGER NOT NULL DEFAULT 0"),
    ("orders", "passenger_rating", "INTEGER"),
    ("orders", "passenger_rating_comment", "TEXT NOT NULL DEFAULT ''"),
    ("orders", "commission", "INTEGER NOT NULL DEFAULT 0"),
    ("orders", "driver_earning", "INTEGER"),
]


@contextmanager
def tx(write=True):
    """Транзакция. При исключении (в том числе HTTPException) всё откатывается."""
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def one(c, sql, *params):
    r = c.execute(sql, params).fetchone()
    return dict(r) if r else None


def many(c, sql, *params):
    return [dict(r) for r in c.execute(sql, params).fetchall()]


def init_db():
    conn = sqlite3.connect(DB_PATH, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    for table, col, ddl in MIGRATIONS:
        if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    conn.close()
    with tx() as c:
        if not one(c, "SELECT code FROM tariffs LIMIT 1"):
            c.executemany(
                "INSERT INTO tariffs (code, title, description, seats, multiplier, sort_order) VALUES (?,?,?,?,?,?)",
                DEFAULT_TARIFFS,
            )
        if DEMO_MODE and not one(c, "SELECT code FROM promos LIMIT 1"):
            # Демо-промокоды из приложения
            c.execute("INSERT INTO promos (code, description, discount_percent) VALUES ('LETSGO10','Скидка 10% на поездку',10)")
            c.execute(
                "INSERT INTO promos (code, description, discount_amount, first_ride_only) "
                "VALUES ('WELCOME','Скидка 500 ₸ на первую поездку',500,1)"
            )


init_db()

# ============================================================
# Общие помощники
# ============================================================
def now():
    return int(time.time())


def iso(ts):
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def err(status, code, detail):
    """Ошибка в едином формате: {"error": "<код>", "detail": "<текст для пользователя>"}."""
    return HTTPException(status_code=status, detail={"error": code, "detail": detail})


def normalize_phone(raw):
    """Приводит номер к +7XXXXXXXXXX или возвращает None.
    Приложение шлёт 10 цифр без кода страны (isValidPhone в Kotlin), но принимаем и «+7 777…», и «8 777…»."""
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 10 and d[0] == "7":
        d = "7" + d
    elif len(d) == 11 and d[0] in "78" and d[1] == "7":
        d = "7" + d[1:]
    else:
        return None
    return "+" + d


REVIEW_PHONE = normalize_phone(REVIEW_PHONE_RAW) if (REVIEW_PHONE_RAW and re.fullmatch(r"\d{6}", REVIEW_CODE)) else None
if REVIEW_PHONE:
    print(f"  [auth] Тестовый номер для проверки Google Play: {REVIEW_PHONE} (код фиксированный). После проверки отключите!\n")

# Два постоянных тестовых аккаунта для модераторов Google Play: номер вводится как 10 цифр, код всегда TEST_CODE,
# SMS не отправляется. Аккаунты создаются сами (при старте и при входе). Выключить: TEST_ACCOUNTS=0.
TEST_CODE = "123456"
TEST_ACCOUNTS = {  # телефон -> (роль, имя, фамилия)
    "+77000000001": ("user", "Тест", "Пассажир"),    # вводится как 7000000001
    "+77000000002": ("driver", "Тест", "Водитель"),  # вводится как 7000000002
} if env_bool("TEST_ACCOUNTS", True) else {}
if TEST_ACCOUNTS:
    print(f"  [auth] Тестовые аккаунты Google Play включены: {', '.join(TEST_ACCOUNTS)} (код {TEST_CODE}). "
          "Отключить: TEST_ACCOUNTS=0\n")


def fixed_code(phone):
    """Фиксированный код для тестовых номеров (без SMS) или None."""
    if phone in TEST_ACCOUNTS:
        return TEST_CODE
    if REVIEW_PHONE and phone == REVIEW_PHONE:
        return REVIEW_CODE
    return None


def need_phone(raw):
    phone = normalize_phone(raw)
    if not phone:
        raise err(400, "invalid_phone", "Введите номер в формате +7 XXX XXX XX XX")
    return phone


def hash_code(phone, code):
    return hmac.new(SECRET.encode(), f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def send_sms(phone, text):
    """Подключите здесь SMS-провайдера (SMS.kz, Mobizon, Twilio…). Пока код просто печатается в консоль."""
    print(f"[SMS -> {phone}] {text}")


def haversine_km(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


# ---------- файлы ----------
def _signature_ok(ext, head):
    if ext == ".pdf":
        return head.startswith(b"%PDF")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    return False


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def read_upload(f, allowed):
    """Читает загруженный файл, проверяя расширение, размер и сигнатуру. Возвращает (bytes, ext)."""
    ext = Path(f.filename or "").suffix.lower()
    if ext not in allowed:
        raise err(400, "bad_file", "Недопустимый формат файла")
    data = f.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise err(400, "file_too_large", "Файл больше 10 МБ")
    if not _signature_ok(ext, data[:12]):
        raise err(400, "bad_file", "Содержимое файла не соответствует его формату")
    return data, ext


def save_file(folder, data, ext):
    name = uuid.uuid4().hex + ext
    (folder / name).write_bytes(data)
    return name


def remove_file(folder, name):
    if name:
        try:
            (folder / name).unlink()
        except OSError:
            pass


# ============================================================
# Цена
# ============================================================
def get_fare(c):
    fare = dict(FARE_DEFAULTS)
    for r in c.execute("SELECT key, value FROM settings").fetchall():
        k = r["key"]
        if k in fare:
            try:
                fare[k] = type(FARE_DEFAULTS[k])(r["value"])
            except ValueError:
                pass
    return fare


def round_price(value, step):
    """Округление «половина вверх», как roundToInt в Kotlin (у Python round — банковское)."""
    step = max(1, int(step))
    return int(math.floor(value / step + 0.5)) * step


def build_quote(distance_m, duration_s, fare):
    km = distance_m / 1000.0
    minutes = max(1, math.ceil(duration_s / 60.0))
    raw = fare["base_fare"] + fare["per_km"] * km + fare["per_minute"] * minutes
    step = fare["round_step"]
    fixed = max(fare["min_fare"], round_price(raw, step))
    return {
        "distance_km": round(km, 2),
        "minutes": minutes,
        "fixed_price": fixed,
        "recommended": round_price(fixed * fare["offer_recommended_ratio"], step),
        "offer_min": round_price(fixed * fare["offer_min_ratio"], step),
        "offer_max": round_price(fixed * fare["offer_max_ratio"], step),
        "round_step": step,
    }


def tariff_price(quote, tariff):
    return round_price(quote["fixed_price"] * tariff["multiplier"], quote["round_step"])


def quote_payload(c, quote, fare):
    return {
        "distance_km": quote["distance_km"],
        "minutes": quote["minutes"],
        "fixed_price": quote["fixed_price"],
        "currency": fare["currency"],
        "tariffs": [
            {"code": t["code"], "title": t["title"], "description": t["description"],
             "seats": t["seats"], "price": tariff_price(quote, t)}
            for t in many(c, "SELECT * FROM tariffs WHERE is_active=1 ORDER BY sort_order, rowid")
        ],
        "offer": {
            "recommended": quote["recommended"], "min": quote["offer_min"],
            "max": quote["offer_max"], "step": fare["offer_price_step"],
        },
    }


# ============================================================
# Модели запросов
# ============================================================
class PhoneIn(BaseModel):
    phone: str


class VerifyIn(BaseModel):
    phone: str
    code: str
    first_name: str = ""   # только для новых пользователей
    last_name: str = ""
    role: str = "user"     # user | driver


class MeIn(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None


class CarIn(BaseModel):
    car_brand: Optional[str] = Field(None, max_length=64)
    car_model: Optional[str] = Field(None, max_length=64)
    car_color: Optional[str] = Field(None, max_length=32)
    plate_number: Optional[str] = Field(None, max_length=16)


class OnlineIn(BaseModel):
    online: bool


class LocationIn(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class QuoteIn(BaseModel):
    distance_m: int = Field(..., ge=100, le=500000)
    duration_s: int = Field(..., ge=10, le=86400)


class OrderIn(BaseModel):
    mode: str                          # fixed | offer
    tariff: Optional[str] = None       # код тарифа, обязателен для fixed
    price: Optional[int] = Field(None, ge=1)  # цена, обязательна для offer
    pickup_address: str = Field("", max_length=255)
    pickup_lat: float = Field(..., ge=-90, le=90)
    pickup_lng: float = Field(..., ge=-180, le=180)
    dropoff_address: str = Field("", max_length=255)
    dropoff_lat: float = Field(..., ge=-90, le=90)
    dropoff_lng: float = Field(..., ge=-180, le=180)
    distance_m: int = Field(..., ge=100, le=500000)
    duration_s: int = Field(..., ge=10, le=86400)
    promo_code: Optional[str] = Field(None, max_length=32)


class OrderPatchIn(BaseModel):
    tariff: Optional[str] = None
    price: Optional[int] = Field(None, ge=1)


class CancelIn(BaseModel):
    reason: str = Field("", max_length=255)


class RateIn(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    comment: str = Field("", max_length=255)


class PromoIn(BaseModel):
    code: str = Field(..., max_length=32)


# ============================================================
# Приложение и обработка ошибок
# ============================================================
async def maintenance_loop():
    """Фоновая задача: закрывает просроченные заказы, снимает «мёртвых» водителей с линии и т.д."""
    while True:
        try:
            await asyncio.to_thread(run_maintenance)
        except Exception as e:  # задача не должна умирать из-за одной ошибки
            print(f"[maintenance] ошибка: {e!r}")
        await asyncio.sleep(MAINT_INTERVAL_S)


@asynccontextmanager
async def lifespan(_app):
    push_init()
    if PUSH_ENABLED:
        push_start()
    task = asyncio.create_task(maintenance_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Let's Go Taxi", version="1.1", lifespan=lifespan)
app.mount("/media", StaticFiles(directory=str(AVATAR_DIR)), name="media")


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    body = exc.detail if isinstance(exc.detail, dict) else {"error": "http_error", "detail": str(exc.detail)}
    return JSONResponse(body, status_code=exc.status_code, headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    parts = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", ()) if x not in ("body", "query", "path", "header"))
        parts.append(f"{loc}: {e.get('msg')}" if loc else str(e.get("msg")))
    return JSONResponse({"error": "validation_error", "detail": "; ".join(parts)}, status_code=422)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/")
def root():
    return RedirectResponse("/admin")


WEB_DIR = BASE_DIR / "web"  # сюда кладутся privacy.html и delete-account.html (нужны для Google Play)


def web_page(name):
    p = WEB_DIR / name
    if not p.is_file():
        raise err(404, "not_found", "Страница не найдена")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=300"})


@app.get("/privacy", include_in_schema=False)
@app.get("/privacy.html", include_in_schema=False)
def privacy_page():
    return web_page("privacy.html")


@app.get("/delete-account", include_in_schema=False)
@app.get("/delete-account.html", include_in_schema=False)
def delete_account_page():
    return web_page("delete-account.html")


@app.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(BASE_DIR / "index.html", headers={"Cache-Control": "no-store"})


# ============================================================
# Авторизация пользователей (токен в заголовке: Authorization: Token <token>)
# ============================================================
def auth_user(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.startswith("Token "):
        raise err(401, "unauthorized", "Требуется вход")
    token = authorization[6:].strip()
    with tx(False) as c:
        u = one(c, "SELECT u.* FROM tokens t JOIN users u ON u.id = t.user_id WHERE t.token=?", token)
    if not u or not u["is_active"]:
        raise err(401, "unauthorized", "Сессия недействительна. Войдите снова")
    return u


def driver_user(user=Depends(auth_user)):
    if user["role"] != "driver":
        raise err(403, "not_driver", "Доступно только водителям")
    return user


def driver_out(c, user_id):
    d = one(c, "SELECT * FROM drivers WHERE user_id=?", user_id)
    if not d:
        return None
    docs = many(
        c, "SELECT doc_type, mode, status, comment, uploaded_at FROM driver_docs WHERE user_id=? ORDER BY id", user_id
    )
    for x in docs:
        x["uploaded_at"] = iso(x["uploaded_at"])
    return {
        "status": d["status"],
        "rejection_reason": d["rejection_reason"],
        "can_accept_orders": d["status"] == "approved",  # canAcceptOrders(role, status) в приложении
        "car_brand": d["car_brand"], "car_model": d["car_model"],
        "car_color": d["car_color"], "plate_number": d["plate_number"],
        "is_online": bool(d["is_online"]),
        "rating": round(d["rating_sum"] / d["rating_count"], 2) if d["rating_count"] else None,
        "completed_orders": d["completed_orders"],
        "car_class": driver_class(c, d), "seats": d["seats"],  # назначает админ
        "declines_count": d["declines_count"],
        "documents": docs,
    }


def user_out(c, u):
    return {
        "id": u["id"], "phone": u["phone"], "first_name": u["first_name"], "last_name": u["last_name"],
        "avatar": f"/media/{u['avatar']}" if u["avatar"] else None,  # относительный путь: добавьте адрес сервера
        "role": u["role"], "created_at": iso(u["created_at"]),
        "driver": driver_out(c, u["id"]) if u["role"] == "driver" else None,
    }


def ensure_driver_row(c, user_id):
    c.execute("INSERT OR IGNORE INTO drivers (user_id, created_at) VALUES (?, ?)", (user_id, now()))


def ensure_test_account(c, phone):
    """Создаёт тестовый аккаунт, если его нет (водитель сразу подтверждён, с машиной). Возвращает строку users."""
    role, first, last = TEST_ACCOUNTS[phone]
    u = one(c, "SELECT * FROM users WHERE phone=?", phone)
    if not u:
        cur = c.execute("INSERT INTO users (phone, first_name, last_name, role, created_at) VALUES (?,?,?,?,?)",
                        (phone, first, last, role, now()))
        u = one(c, "SELECT * FROM users WHERE id=?", cur.lastrowid)
    if u["role"] == "driver":
        ensure_driver_row(c, u["id"])
        c.execute(
            "UPDATE drivers SET status='approved', car_brand=COALESCE(NULLIF(car_brand,''),'Toyota'), "
            "car_model=COALESCE(NULLIF(car_model,''),'Camry'), car_color=COALESCE(NULLIF(car_color,''),'Белый'), "
            "plate_number=COALESCE(NULLIF(plate_number,''),'000TST01') WHERE user_id=?", (u["id"],))
    return u


def is_test_phone(phone):
    return phone in TEST_ACCOUNTS


if TEST_ACCOUNTS:
    with tx() as _c:
        for _phone in TEST_ACCOUNTS:
            ensure_test_account(_c, _phone)


# ---------- вход по коду ----------

@app.post("/api/auth/request-code")
def request_code(body: PhoneIn):
    """Отправить код. Один вход и для регистрации, и для логина."""
    phone = need_phone(body.phone)
    t = now()
    fixed = fixed_code(phone)
    is_review = fixed is not None
    with tx() as c:
        last = one(c, "SELECT created_at FROM login_codes WHERE phone=? ORDER BY id DESC LIMIT 1", phone)
        if last and not is_review and t - last["created_at"] < OTP_COOLDOWN_S:
            wait = OTP_COOLDOWN_S - (t - last["created_at"])
            raise HTTPException(429, {"error": "too_many_requests", "detail": f"Повторить можно через {wait} с",
                                      "retry_after": wait})
        recent = c.execute(
            "SELECT COUNT(*) FROM login_codes WHERE phone=? AND created_at>?", (phone, t - 3600)
        ).fetchone()[0]
        if recent >= OTP_MAX_PER_HOUR and not is_review:
            raise err(429, "too_many_requests", "Слишком много запросов кода. Попробуйте позже")
        if is_review:
            code = fixed
        elif DEMO_MODE:
            code = DEMO_CODE
        else:
            code = f"{secrets.randbelow(10 ** 6):06d}"
        # kind: регистрация (номера ещё нет в users) или вход; plain — открытый код для вкладки «Коды входа»
        kind = "login" if one(c, "SELECT 1 AS x FROM users WHERE phone=?", phone) else "register"
        c.execute(
            "INSERT INTO login_codes (phone, code_hash, created_at, expires_at, code_plain, kind) VALUES (?,?,?,?,?,?)",
            (phone, hash_code(phone, code), t, t + OTP_TTL_S, code if STORE_PLAIN_CODES else "", kind),
        )
    if not DEMO_MODE and not is_review:
        send_sms(phone, f"Let's Go Taxi: код {code}. Никому его не сообщайте.")
    return {"sent": True, "resend_in": OTP_COOLDOWN_S, "expires_in": OTP_TTL_S}


@app.post("/api/auth/verify-code")
def verify_code(body: VerifyIn):
    """Проверить код. Новому пользователю нужно передать first_name (форма регистрации в приложении):
    без имени вернётся 400 name_required, а код при этом не сгорает."""
    phone = need_phone(body.phone)
    code = body.code.strip()
    if not re.fullmatch(r"\d{6}", code):
        raise err(400, "invalid_code", "Код состоит из 6 цифр")
    t = now()
    problem, result, created = None, None, False
    # Тестовые номера: верный фиксированный код подходит всегда (даже без request-code, без лимита попыток)
    fixed = fixed_code(phone)
    bypass = bool(fixed) and hmac.compare_digest(fixed, code)
    with tx() as c:
        rec = one(
            c, "SELECT * FROM login_codes WHERE phone=? AND consumed=0 AND expires_at>? ORDER BY id DESC LIMIT 1",
            phone, t,
        )
        if not bypass and (not rec or rec["attempts"] >= OTP_MAX_ATTEMPTS):
            problem = (400, "invalid_code", "Неверный или просроченный код")
        else:
            ok = True
            if not bypass:
                c.execute("UPDATE login_codes SET attempts = attempts + 1 WHERE id=?", (rec["id"],))
                ok = hmac.compare_digest(rec["code_hash"], hash_code(phone, code))
            if not ok:
                problem = (400, "invalid_code", "Неверный или просроченный код")
            else:
                user = one(c, "SELECT * FROM users WHERE phone=?", phone)
                if user is None and phone in TEST_ACCOUNTS:
                    user = ensure_test_account(c, phone)  # тестовый аккаунт без регистрации (имя не нужно)
                elif user is None:
                    first = body.first_name.strip()
                    if len(first) < 2:  # isValidName в приложении
                        problem = (400, "name_required", "Для регистрации укажите имя")
                    else:
                        role = body.role if body.role in ("user", "driver") else "user"
                        cur = c.execute(
                            "INSERT INTO users (phone, first_name, last_name, role, created_at) VALUES (?,?,?,?,?)",
                            (phone, first[:64], body.last_name.strip()[:64], role, t),
                        )
                        if role == "driver":
                            ensure_driver_row(c, cur.lastrowid)
                        user = one(c, "SELECT * FROM users WHERE id=?", cur.lastrowid)
                        created = True
                elif not user["is_active"]:
                    problem = (403, "account_blocked", "Аккаунт заблокирован. Обратитесь в поддержку")
                if not problem:
                    if rec:
                        c.execute("UPDATE login_codes SET consumed=1 WHERE id=?", (rec["id"],))
                    token = secrets.token_urlsafe(32)
                    c.execute("INSERT INTO tokens (token, user_id, created_at) VALUES (?,?,?)", (token, user["id"], t))
                    result = {"token": token, "is_new": created, "user": user_out(c, user)}
    # Ошибку бросаем уже после коммита: счётчик попыток должен сохраниться
    if problem:
        raise err(*problem)
    return JSONResponse(result, status_code=201 if created else 200)


@app.post("/api/auth/logout")
def logout(authorization: Optional[str] = Header(None), user=Depends(auth_user)):
    with tx() as c:
        c.execute("DELETE FROM tokens WHERE token=?", (authorization[6:].strip(),))
    return Response(status_code=204)


# ============================================================
# Профиль
# ============================================================
@app.get("/api/me")
def me(user=Depends(auth_user)):
    with tx(False) as c:
        return user_out(c, user)


@app.patch("/api/me")
def update_me(body: MeIn, user=Depends(auth_user)):
    with tx() as c:
        if body.first_name is not None:
            first = body.first_name.strip()
            if len(first) < 2:
                raise err(400, "validation_error", "Имя должно быть не короче 2 символов")
            c.execute("UPDATE users SET first_name=? WHERE id=?", (first[:64], user["id"]))
        if body.last_name is not None:
            c.execute("UPDATE users SET last_name=? WHERE id=?", (body.last_name.strip()[:64], user["id"]))
        return user_out(c, one(c, "SELECT * FROM users WHERE id=?", user["id"]))


@app.put("/api/me/avatar")
def set_avatar(avatar: UploadFile = File(...), user=Depends(auth_user)):
    """multipart, поле avatar: JPG / PNG / WEBP до 10 МБ."""
    data, ext = read_upload(avatar, IMAGE_EXTS)
    name = save_file(AVATAR_DIR, data, ext)
    with tx() as c:
        remove_file(AVATAR_DIR, user["avatar"])
        c.execute("UPDATE users SET avatar=? WHERE id=?", (name, user["id"]))
        return user_out(c, one(c, "SELECT * FROM users WHERE id=?", user["id"]))


@app.delete("/api/me/avatar")
def delete_avatar(user=Depends(auth_user)):
    with tx() as c:
        remove_file(AVATAR_DIR, user["avatar"])
        c.execute("UPDATE users SET avatar='' WHERE id=?", (user["id"],))
        return user_out(c, one(c, "SELECT * FROM users WHERE id=?", user["id"]))


def erase_user(c, user_id):
    """Удаляет персональные данные пользователя (требование Google Play и закона о персональных данных).
    Сама строка users остаётся, но обезличенная и заблокированная: на неё ссылаются заказы (история поездок
    нужна для учёта и защиты от мошенничества). Телефон освобождается: тот же номер можно зарегистрировать заново.
    Возвращает (файл аватара, список файлов документов): их удаляют после коммита."""
    expire_stale(c, get_fare(c))
    if one(c, f"SELECT id FROM orders WHERE passenger_id=? AND status IN {ACTIVE_SQL}", user_id) or one(
        c, f"SELECT id FROM orders WHERE driver_id=? AND status IN {IN_WORK_SQL}", user_id
    ):
        raise err(409, "active_order_exists", "Сначала завершите или отмените текущий заказ")
    u = one(c, "SELECT * FROM users WHERE id=?", user_id)
    doc_files = [
        f for r in many(c, "SELECT pdf, front, back FROM driver_docs WHERE user_id=?", user_id)
        for f in (r["pdf"], r["front"], r["back"]) if f
    ]
    c.execute("DELETE FROM tokens WHERE user_id=?", (user_id,))
    c.execute("DELETE FROM device_tokens WHERE user_id=?", (user_id,))
    c.execute("DELETE FROM order_declines WHERE driver_id=?", (user_id,))
    c.execute("DELETE FROM driver_docs WHERE user_id=?", (user_id,))
    c.execute("DELETE FROM user_promos WHERE user_id=?", (user_id,))
    c.execute("DELETE FROM drivers WHERE user_id=?", (user_id,))
    c.execute("DELETE FROM login_codes WHERE phone=?", (u["phone"],))
    c.execute(
        "UPDATE users SET phone=?, first_name='Удалённый аккаунт', last_name='', avatar='', is_active=0 WHERE id=?",
        (f"deleted-{user_id}", user_id),
    )
    return u["avatar"], doc_files


def drop_files(avatar, doc_files):
    remove_file(AVATAR_DIR, avatar)
    for name in doc_files:
        remove_file(DOCS_DIR, name)


@app.delete("/api/me")
def delete_me(user=Depends(auth_user)):
    """Удалить свой аккаунт и связанные данные (кнопка «Удалить аккаунт» в профиле)."""
    with tx() as c:
        avatar, doc_files = erase_user(c, user["id"])
    drop_files(avatar, doc_files)
    return Response(status_code=204)


class DeleteWithCodeIn(BaseModel):
    phone: str
    code: str


@app.post("/api/auth/delete-account")
def delete_account_with_code(body: DeleteWithCodeIn):
    """Удаление аккаунта через сайт (страница /delete-account.html), когда приложения уже нет на телефоне.
    Подтверждение — тот же код из SMS: сначала POST /api/auth/request-code, затем этот метод."""
    phone = need_phone(body.phone)
    code = body.code.strip()
    if not re.fullmatch(r"\d{6}", code):
        raise err(400, "invalid_code", "Код состоит из 6 цифр")
    t = now()
    problem, files = None, (None, [])
    with tx() as c:
        rec = one(
            c, "SELECT * FROM login_codes WHERE phone=? AND consumed=0 AND expires_at>? ORDER BY id DESC LIMIT 1",
            phone, t,
        )
        if not rec or rec["attempts"] >= OTP_MAX_ATTEMPTS:
            problem = (400, "invalid_code", "Неверный или просроченный код")
        else:
            c.execute("UPDATE login_codes SET attempts = attempts + 1 WHERE id=?", (rec["id"],))
            if not hmac.compare_digest(rec["code_hash"], hash_code(phone, code)):
                problem = (400, "invalid_code", "Неверный или просроченный код")
            else:
                user = one(c, "SELECT * FROM users WHERE phone=?", phone)
                if user is None:
                    problem = (404, "not_found", "Аккаунт с таким номером не найден")
                else:
                    try:
                        files = erase_user(c, user["id"])
                    except HTTPException as e:  # например, есть активный заказ: попытка сохраняется, код ещё жив
                        d = e.detail if isinstance(e.detail, dict) else {"error": "error", "detail": str(e.detail)}
                        problem = (e.status_code, d["error"], d["detail"])
    if problem:
        raise err(*problem)
    drop_files(*files)
    return Response(status_code=204)


@app.post("/api/me/become-driver")
def become_driver(user=Depends(auth_user)):
    """Кнопка «Стать водителем»: роль -> driver."""
    with tx() as c:
        c.execute("UPDATE users SET role='driver' WHERE id=?", (user["id"],))
        ensure_driver_row(c, user["id"])
        return user_out(c, one(c, "SELECT * FROM users WHERE id=?", user["id"]))


# ============================================================
# Водитель: профиль, документы, линия, координаты
# ============================================================
@app.get("/api/driver/profile")
def driver_profile(user=Depends(driver_user)):
    with tx(False) as c:
        return driver_out(c, user["id"])


@app.patch("/api/driver/profile")
def update_driver_profile(body: CarIn, user=Depends(driver_user)):
    with tx() as c:
        ensure_driver_row(c, user["id"])
        for field in ("car_brand", "car_model", "car_color", "plate_number"):
            value = getattr(body, field)
            if value is not None:
                c.execute(f"UPDATE drivers SET {field}=? WHERE user_id=?", (value.strip(), user["id"]))
        return driver_out(c, user["id"])


def refresh_driver_status(c, user_id):
    """Статус водителя выводится из статусов документов (как DocStatus в приложении + rejected)."""
    u = one(c, "SELECT phone FROM users WHERE id=?", user_id)
    if u and u["phone"] in TEST_ACCOUNTS and TEST_ACCOUNTS[u["phone"]][0] == "driver":
        return "approved"  # тестовый водитель для Google Play остаётся подтверждённым без документов
    by = {d["doc_type"]: d["status"] for d in many(c, "SELECT doc_type, status FROM driver_docs WHERE user_id=?", user_id)}
    if "rejected" in by.values():
        st = "rejected"
    elif all(t in by for t in DOC_TYPES):
        st = "approved" if all(s == "approved" for s in by.values()) else "on_review"
    else:
        st = "not_uploaded"
    c.execute(
        "UPDATE drivers SET status=?, "
        "is_online = CASE WHEN ?='approved' THEN is_online ELSE 0 END, "
        "rejection_reason = CASE WHEN ?='rejected' THEN rejection_reason ELSE '' END "
        "WHERE user_id=?",
        (st, st, st, user_id),
    )
    return st


@app.put("/api/driver/documents/{doc_type}")
def upload_document(
    doc_type: str,
    mode: str = Form(...),
    pdf: Optional[UploadFile] = File(None),
    front: Optional[UploadFile] = File(None),
    back: Optional[UploadFile] = File(None),
    user=Depends(driver_user),
):
    """multipart: mode=pdf + pdf, либо mode=photos + front + back (DocMode в приложении).
    doc_type: id_card | license. Повторная загрузка заменяет документ и снова отправляет его на проверку."""
    if doc_type not in DOC_TYPES:
        raise err(404, "not_found", "Неизвестный тип документа")
    if mode == "pdf":
        if pdf is None:
            raise err(400, "validation_error", "Загрузите PDF-файл (поле pdf)")
        files = {"pdf": read_upload(pdf, {".pdf"})}
    elif mode == "photos":
        if front is None or back is None:
            raise err(400, "validation_error", "Нужны обе стороны документа: front и back")
        files = {"front": read_upload(front, IMAGE_EXTS), "back": read_upload(back, IMAGE_EXTS)}
    else:
        raise err(400, "validation_error", "mode: pdf или photos")

    saved = {k: save_file(DOCS_DIR, data, ext) for k, (data, ext) in files.items()}
    with tx() as c:
        ensure_driver_row(c, user["id"])
        old = one(c, "SELECT * FROM driver_docs WHERE user_id=? AND doc_type=?", user["id"], doc_type)
        if old:
            for k in ("pdf", "front", "back"):
                remove_file(DOCS_DIR, old[k])
            c.execute("DELETE FROM driver_docs WHERE id=?", (old["id"],))
        c.execute(
            "INSERT INTO driver_docs (user_id, doc_type, mode, pdf, front, back, uploaded_at) VALUES (?,?,?,?,?,?,?)",
            (user["id"], doc_type, mode, saved.get("pdf"), saved.get("front"), saved.get("back"), now()),
        )
        refresh_driver_status(c, user["id"])
        return driver_out(c, user["id"])



@app.post("/api/driver/online")
def driver_online(body: OnlineIn, user=Depends(driver_user)):
    """Выйти на линию можно только после подтверждения документов."""
    with tx() as c:
        d = one(c, "SELECT status FROM drivers WHERE user_id=?", user["id"])
        if body.online and (not d or d["status"] != "approved"):
            raise err(403, "not_approved", "Документы ещё не подтверждены")
        c.execute("UPDATE drivers SET is_online=?, online_at=? WHERE user_id=?",
                  (1 if body.online else 0, now(), user["id"]))
    return {"online": body.online}


@app.post("/api/driver/location")
def driver_location(body: LocationIn, user=Depends(driver_user)):
    """Координаты водителя — он же «пульс»: нет координат дольше DRIVER_STALE_S — сервер сам снимет с линии.
    Ответ 204; заголовок X-Driver-Online (1/0) говорит, на линии ли ещё водитель."""
    with tx() as c:
        ensure_driver_row(c, user["id"])
        c.execute("UPDATE drivers SET lat=?, lng=?, location_at=? WHERE user_id=?",
                  (body.lat, body.lng, now(), user["id"]))
        on = c.execute("SELECT is_online FROM drivers WHERE user_id=?", (user["id"],)).fetchone()[0]
    return Response(status_code=204, headers={"X-Driver-Online": str(on)})


# ---------- токены устройств для push (FCM) ----------
class DeviceIn(BaseModel):
    token: str = Field(..., min_length=10, max_length=4096)
    platform: str = Field("android", max_length=16)


@app.post("/api/devices")
def register_device(body: DeviceIn, user=Depends(auth_user)):
    """Зарегистрировать FCM-токен устройства (после входа и при обновлении токена).
    Токен уникален: если на телефоне зашёл другой пользователь, токен переходит к нему."""
    t = now()
    with tx() as c:
        c.execute(
            "INSERT INTO device_tokens (token, user_id, platform, created_at, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(token) DO UPDATE SET user_id=excluded.user_id, platform=excluded.platform, updated_at=excluded.updated_at",
            (body.token.strip(), user["id"], body.platform.strip() or "android", t, t))
    return Response(status_code=204)


@app.post("/api/devices/unregister")
def unregister_device(body: DeviceIn, user=Depends(auth_user)):
    """Удалить токен (вызывайте при выходе из аккаунта)."""
    with tx() as c:
        c.execute("DELETE FROM device_tokens WHERE token=? AND user_id=?", (body.token.strip(), user["id"]))
    return Response(status_code=204)


# ============================================================
# Цены и тарифы
# ============================================================
@app.get("/api/config")
def public_config():
    with tx(False) as c:
        fare = get_fare(c)
        tariffs = many(c, "SELECT code, title, description, seats, multiplier FROM tariffs "
                          "WHERE is_active=1 ORDER BY sort_order, rowid")
    return {"currency": fare["currency"], "tariffs": tariffs, "offer_price_step": fare["offer_price_step"],
            "search_hint_after_s": fare["search_hint_after_s"], "search_timeout_s": fare["search_timeout_s"]}


@app.post("/api/quote")
def quote(body: QuoteIn, user=Depends(auth_user)):
    """Цены по всем тарифам и границы «Своей цены» для готового маршрута."""
    with tx(False) as c:
        fare = get_fare(c)
        return quote_payload(c, build_quote(body.distance_m, body.duration_s, fare), fare)


# ============================================================
# Промокоды
# ============================================================
def resolve_promo(c, user_id, code, price):
    """Промокод должен существовать, быть активирован пользователем и подходить. Возвращает (код, скидка)."""
    code = code.strip().upper()
    promo = one(c, "SELECT * FROM promos WHERE code=?", code)
    act = one(c, "SELECT * FROM user_promos WHERE user_id=? AND code=? AND used_at IS NULL", user_id, code)
    ok = promo and act and promo["is_active"] and (promo["valid_until"] is None or promo["valid_until"] > now())
    if not ok:
        raise err(400, "invalid_promo", "Промокод недействителен или не активирован")
    if promo["first_ride_only"] and one(
        c, "SELECT id FROM orders WHERE passenger_id=? AND status='completed' LIMIT 1", user_id
    ):
        raise err(400, "invalid_promo", "Промокод действует только на первую поездку")
    discount = price * promo["discount_percent"] // 100 + promo["discount_amount"]
    return code, max(0, min(price, discount))


@app.get("/api/promos")
def my_promos(user=Depends(auth_user)):
    """Активированные и ещё не использованные промокоды."""
    with tx(False) as c:
        rows = many(
            c,
            "SELECT p.code, p.description, up.activated_at FROM user_promos up JOIN promos p ON p.code = up.code "
            "WHERE up.user_id=? AND up.used_at IS NULL ORDER BY up.activated_at DESC", user["id"],
        )
    for r in rows:
        r["activated_at"] = iso(r["activated_at"])
    return rows


@app.post("/api/promos/activate")
def activate_promo(body: PromoIn, user=Depends(auth_user)):
    code = body.code.strip().upper()
    with tx() as c:
        promo = one(c, "SELECT * FROM promos WHERE code=?", code)
        if not promo or not promo["is_active"] or (promo["valid_until"] and promo["valid_until"] <= now()):
            raise err(404, "promo_not_found", "Такого промокода нет или он больше не действует")
        if promo["max_uses"] is not None:
            used = c.execute("SELECT COUNT(*) FROM user_promos WHERE code=?", (code,)).fetchone()[0]
            if used >= promo["max_uses"]:
                raise err(409, "promo_exhausted", "Лимит активаций промокода исчерпан")
        if one(c, "SELECT 1 AS x FROM user_promos WHERE user_id=? AND code=?", user["id"], code):
            raise err(409, "already_activated", "Вы уже активировали этот промокод")
        t = now()
        c.execute("INSERT INTO user_promos (user_id, code, activated_at) VALUES (?,?,?)", (user["id"], code, t))
    return JSONResponse({"code": code, "description": promo["description"], "activated_at": iso(t)}, status_code=201)


# ============================================================
# Заказы: общие функции
# ============================================================
def expire_stale(c, fare):
    """Поиск, не нашедший водителя за search_timeout_s, закрываем (статус expired). Возвращает закрытые заказы.
    Вызывается из фоновой задачи и из ЗАПИСЫВАЮЩИХ эндпоинтов; в опросах (available / get_order / current) не нужна."""
    t = now()
    rows = many(c, "SELECT id, passenger_id FROM orders WHERE status='searching' AND search_started_at < ?",
                t - fare["search_timeout_s"])
    if rows:
        c.execute(
            "UPDATE orders SET status='expired', cancelled_by='system', cancelled_at=?, updated_at=? "
            "WHERE status='searching' AND search_started_at < ?",
            (t, t, t - fare["search_timeout_s"]),
        )
    return rows


# ---------- «пульс» водителей и зависшие заказы ----------
def release_stuck_orders(c):
    """Принятый (accepted / arrived) заказ, у водителя которого нет координат дольше ORDER_STALE_S,
    возвращаем в поиск (как при cancel). Водитель снимается с линии, ему записывается timeout."""
    t = now()
    rows = many(
        c,
        "SELECT o.id, o.passenger_id, o.driver_id FROM orders o JOIN drivers d ON d.user_id = o.driver_id "
        "WHERE o.status IN ('accepted','arrived') AND "
        "MAX(COALESCE(d.location_at,0), COALESCE(o.accepted_at,0), COALESCE(o.arrived_at,0)) < ?",
        t - ORDER_STALE_S,
    )
    for o in rows:
        c.execute("UPDATE orders SET driver_id=NULL, status='searching', accepted_at=NULL, arrived_at=NULL, "
                  "search_started_at=?, updated_at=? WHERE id=?", (t, t, o["id"]))
        c.execute("INSERT OR IGNORE INTO order_declines (order_id, driver_id, reason, created_at) VALUES (?,?,'timeout',?)",
                  (o["id"], o["driver_id"], t))
        c.execute("UPDATE drivers SET is_online=0, timeouts_count = timeouts_count + 1 WHERE user_id=?", (o["driver_id"],))
    return rows


def drop_stale_drivers(c):
    """Водитель на линии, но координат нет дольше DRIVER_STALE_S (закрыл приложение / пропал интернет) -> офлайн.
    Тех, у кого есть заказ в работе, не трогаем: ими занимается release_stuck_orders."""
    cur = c.execute(
        "UPDATE drivers SET is_online=0 WHERE is_online=1 "
        "AND MAX(COALESCE(location_at,0), COALESCE(online_at,0)) < ? "
        f"AND user_id NOT IN (SELECT driver_id FROM orders WHERE driver_id IS NOT NULL AND status IN {IN_WORK_SQL})",
        (now() - DRIVER_STALE_S,),
    )
    return cur.rowcount


def purge_codes(c):
    """Открытый вид кода стираем через CODE_PLAIN_KEEP_S, сами записи — через 7 суток."""
    t = now()
    c.execute("UPDATE login_codes SET code_plain='' WHERE code_plain!='' AND created_at < ?", (t - CODE_PLAIN_KEEP_S,))
    c.execute("DELETE FROM login_codes WHERE created_at < ?", (t - 7 * 86400,))


_last_purge = [0.0]


def run_maintenance():
    """Один проход фоновой задачи (раз в MAINT_INTERVAL_S). Идемпотентна: безопасно, если запущена в нескольких процессах."""
    notes = []
    with tx() as c:
        fare = get_fare(c)
        expired = expire_stale(c, fare)
        for o in expired:
            notes.append(note(o["passenger_id"], "Водитель не найден",
                              "Поиск завершён. Попробуйте оформить заказ ещё раз", o["id"], "order_expired"))
        released = release_stuck_orders(c)
        for o in released:
            notes.append(note(o["passenger_id"], "Водитель не отвечает", "Ищем другого водителя", o["id"], "order_searching"))
            notes.append(note(o["driver_id"], "Заказ снят", "Нет связи с вашим устройством: заказ возвращён в поиск",
                              o["id"], "order_released"))
            notes += notify_new_order(c, one(c, "SELECT * FROM orders WHERE id=?", o["id"]))
        offline = drop_stale_drivers(c)
        if time.time() - _last_purge[0] > 600:
            purge_codes(c)
            _last_purge[0] = time.time()
    push_notes(notes)
    return {"expired": len(expired), "released": len(released), "offline": offline}


# ---------- отбор заказов для водителя ----------
def fresh_dist_m(d, lat, lng, t=None):
    """Расстояние (м) от водителя до точки по СВЕЖИМ координатам или None, если координат нет / они устарели."""
    t = t or now()
    if not d or d.get("lat") is None or d.get("lng") is None or d.get("location_at") is None:
        return None
    if t - d["location_at"] > LOCATION_FRESH_S:
        return None
    return haversine_km(d["lat"], d["lng"], lat, lng) * 1000


def default_class(c):
    """Класс по умолчанию (водителю админ ещё не назначил): самый младший активный тариф."""
    r = one(c, "SELECT code FROM tariffs WHERE is_active=1 ORDER BY sort_order, rowid LIMIT 1")
    return r["code"] if r else ""


def driver_class(c, d):
    return (d.get("car_class") or "").strip() or default_class(c)


def tariff_sort_map(c):
    return {r["code"]: r["sort_order"] for r in many(c, "SELECT code, sort_order FROM tariffs")}


def order_fits_driver(o, tariff_seats, d, cls, sorts, test=False):
    """Подходит ли заказ водителю по классу авто и числу мест.
    «Своя цена» (offer): пассажир тариф не выбирал, поэтому заказ виден водителям любого класса.
    Тестовые аккаунты Google Play (test=True) классом не ограничиваем: модератор должен увидеть любой тариф."""
    if test or o["mode"] == "offer":
        return True
    if o["tariff_code"] != cls:
        if not (CLASS_ALLOW_LOWER and sorts.get(o["tariff_code"], 10 ** 9) <= sorts.get(cls, -1)):
            return False
    if d.get("seats") and tariff_seats and d["seats"] < tariff_seats:
        return False
    return True


def nearby_driver_ids(c, o):
    """Водители, которым подходит новый заказ (на линии, свежие координаты, радиус, класс, не отказывались и не заняты),
    ближайшие первыми, не больше PUSH_NEARBY_MAX."""
    t = now()
    pp = one(c, "SELECT phone FROM users WHERE id=?", o["passenger_id"])
    test = bool(pp) and is_test_phone(pp["phone"])
    tf = one(c, "SELECT seats FROM tariffs WHERE code=?", o["tariff_code"]) or {}
    rows = many(
        c,
        "SELECT d.*, u.phone AS phone FROM drivers d JOIN users u ON u.id = d.user_id "
        "WHERE d.status='approved' AND d.is_online=1 AND u.is_active=1 AND d.user_id != ? AND d.location_at >= ? "
        "AND NOT EXISTS (SELECT 1 FROM order_declines od WHERE od.order_id = ? AND od.driver_id = d.user_id) "
        f"AND d.user_id NOT IN (SELECT driver_id FROM orders WHERE driver_id IS NOT NULL AND status IN {IN_WORK_SQL})",
        o["passenger_id"], t - LOCATION_FRESH_S, o["id"],
    )
    sorts, default = tariff_sort_map(c), default_class(c)
    found = []
    for d in rows:
        if is_test_phone(d["phone"]) != test:
            continue
        if not order_fits_driver(o, tf.get("seats"), d, d["car_class"] or default, sorts, test):
            continue
        dist = haversine_km(d["lat"], d["lng"], o["pickup_lat"], o["pickup_lng"])
        if dist > AVAILABLE_RADIUS_KM and not test:
            continue
        found.append((dist, d["user_id"]))
    found.sort()
    return [uid for _, uid in found[:PUSH_NEARBY_MAX]]


# ---------- push-уведомления (FCM HTTP v1) ----------
# Нужен ключ сервисного аккаунта Firebase: FIREBASE_CREDENTIALS=/путь/к/key.json (или сам JSON в переменной)
# и пакеты: pip install google-auth requests. Без ключа push просто выключены, остальное работает.
FIREBASE_CREDENTIALS = os.environ.get("FIREBASE_CREDENTIALS", "").strip()
PUSH_ENABLED = False
_fcm = {"project": "", "creds": None}
_push_q = queue.Queue(maxsize=2000)
_push_thread = [None]

PUSH_STATUS_TEXT = {
    "arrived": ("Водитель на месте", "Выходите — водитель вас ждёт"),
    "start": ("Поехали", "Поездка началась"),
    "complete": ("Поездка завершена", "Спасибо, что выбрали нас! Оцените поездку"),
}


def note(user_ids, title, body, order_id, kind):
    """Одно уведомление: (кому, заголовок, текст, data для приложения)."""
    ids = list(user_ids) if isinstance(user_ids, (list, tuple, set)) else [user_ids]
    return ids, title, body, {"type": kind, "order_id": order_id}


def notify_new_order(c, o):
    ids = nearby_driver_ids(c, o)
    if not ids:
        return []
    cur = get_fare(c)["currency"]
    where = o["pickup_address"] or "Новый заказ рядом"
    return [note(ids, "Новый заказ рядом", f"{where} · {o['price']} {cur}", o["id"], "new_order")]


def push_init():
    global PUSH_ENABLED
    if not FIREBASE_CREDENTIALS:
        print("  [push] FIREBASE_CREDENTIALS не задан: push-уведомления выключены\n")
        return
    try:
        from google.oauth2 import service_account
        raw = FIREBASE_CREDENTIALS if FIREBASE_CREDENTIALS.startswith("{") else Path(FIREBASE_CREDENTIALS).read_text()
        info = json.loads(raw)
        _fcm["creds"] = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
        _fcm["project"] = info["project_id"]
        PUSH_ENABLED = True
        print(f"  [push] FCM включён (проект {_fcm['project']})\n")
    except Exception as e:
        print(f"  [push] не удалось включить FCM: {e!r}. Нужны пакеты google-auth и requests и корректный ключ\n")


def _fcm_access_token():
    creds = _fcm["creds"]
    if not creds.valid:
        from google.auth.transport.requests import Request as GoogleRequest
        creds.refresh(GoogleRequest())
    return creds.token


def _fcm_send(token, title, body, data):
    """Отправляет одно сообщение. False — токен мёртв (его надо удалить), True — иначе."""
    msg = {"message": {"token": token, "notification": {"title": title, "body": body},
                       "data": {k: str(v) for k, v in data.items()}, "android": {"priority": "HIGH"}}}
    req = urllib.request.Request(
        f"https://fcm.googleapis.com/v1/projects/{_fcm['project']}/messages:send",
        data=json.dumps(msg).encode(), method="POST",
        headers={"Authorization": "Bearer " + _fcm_access_token(), "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "ignore")
        if e.code == 404 or "UNREGISTERED" in text:
            return False
        print(f"[push] FCM {e.code}: {text[:200]}")
        return True


def deliver_push(user_ids, title, body, data):
    with tx(False) as c:
        marks = ",".join("?" * len(user_ids))
        tokens = [r["token"] for r in c.execute(f"SELECT token FROM device_tokens WHERE user_id IN ({marks})", user_ids)]
    dead = []
    for tok in tokens:
        try:
            if not _fcm_send(tok, title, body, data):
                dead.append(tok)
        except Exception as e:
            print(f"[push] ошибка отправки: {e!r}")
    if dead:
        with tx() as c:
            c.executemany("DELETE FROM device_tokens WHERE token=?", [(t,) for t in dead])


def _push_worker():
    while True:
        job = _push_q.get()
        try:
            deliver_push(*job)
        except Exception as e:
            print(f"[push] ошибка: {e!r}")


def push_start():
    if _push_thread[0] is None:
        _push_thread[0] = threading.Thread(target=_push_worker, name="push", daemon=True)
        _push_thread[0].start()


def push_notes(notes):
    """Ставит уведомления в очередь. Вызывать ПОСЛЕ коммита транзакции; сеть тут не трогается (отправляет поток)."""
    if not PUSH_ENABLED:
        return
    for ids, title, body, data in notes:
        if ids:
            try:
                _push_q.put_nowait((ids, title, body, data))
            except queue.Full:
                print("[push] очередь переполнена, уведомление пропущено")


# ---------- заработок ----------
def calc_earning(price, discount, fare):
    """(комиссия, заработок водителя). База — цена заказа; если promo_covered_by_service=0, то цена за вычетом скидки."""
    base = price if fare["promo_covered_by_service"] else max(0, price - discount)
    commission = round_price(base * fare["commission_percent"] / 100.0, 1)
    return commission, max(0, base - commission)


def week_start():
    """Начало текущей недели (понедельник 00:00 по местному времени) в UTC-секундах."""
    off = TZ_OFFSET_H * 3600
    local_day = (now() + off) // 86400
    monday = local_day - (local_day + 3) % 7  # 1 января 1970 — четверг
    return monday * 86400 - off


def order_out(c, o, fare):
    """Заказ в JSON: единый формат для пассажира и водителя."""
    t = now()
    tariff = one(c, "SELECT code, title, seats FROM tariffs WHERE code=?", o["tariff_code"]) or {
        "code": o["tariff_code"], "title": o["tariff_code"], "seats": None}
    searching = o["status"] == "searching"
    out = {
        "id": o["id"], "status": o["status"], "mode": o["mode"], "tariff": tariff,
        "pickup": {"address": o["pickup_address"], "lat": o["pickup_lat"], "lng": o["pickup_lng"]},
        "dropoff": {"address": o["dropoff_address"], "lat": o["dropoff_lat"], "lng": o["dropoff_lng"]},
        "distance_m": o["distance_m"], "duration_s": o["duration_s"],
        "price": o["price"], "discount": o["discount"], "final_price": max(0, o["price"] - o["discount"]),
        "promo_code": o["promo_code"], "recommended_price": o["recommended_price"],
        "driver": None,
        # Сколько идёт поиск — приложение подхватывает таймер после перезапуска
        "searching_for_s": (t - o["search_started_at"]) if searching else None,
        "expires_in_s": max(0, fare["search_timeout_s"] - (t - o["search_started_at"])) if searching else None,
        "cancelled_by": o["cancelled_by"], "cancel_reason": o["cancel_reason"], "rating": o["rating"],
        "created_at": iso(o["created_at"]), "accepted_at": iso(o["accepted_at"]), "arrived_at": iso(o["arrived_at"]),
        "started_at": iso(o["started_at"]), "completed_at": iso(o["completed_at"]),
        "cancelled_at": iso(o["cancelled_at"]),
    }
    if o["driver_id"] and o["status"] in ("accepted", "arrived", "in_progress", "completed"):
        d = one(
            c, "SELECT u.id, u.first_name, u.phone, u.avatar, d.* FROM users u LEFT JOIN drivers d ON d.user_id = u.id "
               "WHERE u.id=?", o["driver_id"],
        )
        if d:
            drv = {
                "id": d["id"], "name": d["first_name"], "phone": d["phone"],
                "avatar": f"/media/{d['avatar']}" if d["avatar"] else None,
                "car": f"{d['car_brand'] or ''} {d['car_model'] or ''}".strip(),
                "car_color": d["car_color"], "plate_number": d["plate_number"],
                "rating": round(d["rating_sum"] / d["rating_count"], 2) if d["rating_count"] else None,
            }
            if o["status"] != "completed" and d["lat"] is not None:
                drv["location"] = {"lat": d["lat"], "lng": d["lng"]}
            out["driver"] = drv
    return out



def get_own_order(c, user_id, oid, fare=None):
    """Заказ пассажира. В базу ничего не пишет: просроченные заказы закрывает фоновая задача run_maintenance."""
    o = one(c, "SELECT * FROM orders WHERE id=? AND passenger_id=?", oid, user_id)
    if not o:
        raise err(404, "not_found", "Заказ не найден")
    return o


# ============================================================
# Заказы пассажира
# ============================================================

def check_route(body):
    """distance_m / duration_s приходят от клиента — проверяем по двум точкам.
    Расстояние не может быть короче прямой (с небольшим допуском на привязку к дороге) и неправдоподобно длинным;
    время не может быть меньше, чем при скорости MAX_SPEED_MS. Если отдалённо ниже прямой — поднимаем до прямой."""
    straight_m = haversine_km(body.pickup_lat, body.pickup_lng, body.dropoff_lat, body.dropoff_lng) * 1000
    lo = max(0.0, straight_m * (1 - DISTANCE_TOLERANCE) - 50)
    hi = straight_m * MAX_DETOUR + 3000
    if body.distance_m < lo:
        raise err(400, "invalid_distance", "Расстояние маршрута меньше, чем по прямой между точками")
    if body.distance_m > hi:
        raise err(400, "invalid_distance", "Расстояние маршрута выглядит неправдоподобно")
    distance_m = max(body.distance_m, int(math.ceil(straight_m)))
    duration_s = max(body.duration_s, int(math.ceil(distance_m / MAX_SPEED_MS)))
    return distance_m, duration_s


@app.post("/api/orders")
def create_order(body: OrderIn, user=Depends(auth_user)):
    """Создать заказ и начать поиск водителя. Цену всегда считает сервер: для mode=fixed присланная цена
    игнорируется, для mode=offer проверяется на допустимый диапазон. Расстояние и время проверяются по точкам."""
    distance_m, duration_s = check_route(body)
    notes = []
    with tx() as c:
        fare = get_fare(c)
        expire_stale(c, fare)
        if one(c, f"SELECT id FROM orders WHERE passenger_id=? AND status IN {ACTIVE_SQL}", user["id"]):
            raise err(409, "active_order_exists", "У вас уже есть активный заказ")

        q = build_quote(distance_m, duration_s, fare)
        if body.mode == "fixed":
            if not body.tariff:
                raise err(400, "validation_error", "Выберите тариф")
            tariff = one(c, "SELECT * FROM tariffs WHERE code=? AND is_active=1", body.tariff)
            if not tariff:
                raise err(400, "tariff_not_found", "Тариф не найден")
            price = tariff_price(q, tariff)
        elif body.mode == "offer":
            # В приложении при «Своей цене» тариф не выбирается — берём первый активный
            tariff = one(c, "SELECT * FROM tariffs WHERE is_active=1 ORDER BY sort_order, rowid LIMIT 1")
            if not tariff:
                raise err(400, "tariff_not_found", "Тарифы не настроены")
            if body.price is None:
                raise err(400, "validation_error", "Укажите цену")
            if not q["offer_min"] <= body.price <= q["offer_max"]:
                raise err(400, "price_out_of_range", f"Цена должна быть от {q['offer_min']} до {q['offer_max']}")
            price = body.price
        else:
            raise err(400, "validation_error", "mode: fixed или offer")

        promo_code, discount = None, 0
        if body.promo_code and body.promo_code.strip():
            promo_code, discount = resolve_promo(c, user["id"], body.promo_code, price)

        t = now()
        try:
            cur = c.execute(
                "INSERT INTO orders (passenger_id, mode, tariff_code, pickup_address, pickup_lat, pickup_lng, "
                "dropoff_address, dropoff_lat, dropoff_lng, distance_m, duration_s, fixed_price, recommended_price, "
                "price, promo_code, discount, search_started_at, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (user["id"], body.mode, tariff["code"], body.pickup_address, body.pickup_lat, body.pickup_lng,
                 body.dropoff_address, body.dropoff_lat, body.dropoff_lng, distance_m, duration_s,
                 tariff_price(q, tariff), q["recommended"], price, promo_code, discount, t, t, t),
            )
        except sqlite3.IntegrityError:
            raise err(409, "active_order_exists", "У вас уже есть активный заказ")
        order = one(c, "SELECT * FROM orders WHERE id=?", cur.lastrowid)
        notes += notify_new_order(c, order)
        result = order_out(c, order, fare)
    push_notes(notes)
    return JSONResponse(result, status_code=201)



@app.get("/api/orders")
def my_orders(
    active: int = Query(0), limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0),
    user=Depends(auth_user),
):
    """История заказов, новые первыми. ?active=1 — только активные. Только чтение."""
    with tx(False) as c:
        fare = get_fare(c)
        sql = "SELECT * FROM orders WHERE passenger_id=?"
        if active:
            sql += f" AND status IN {ACTIVE_SQL}"
        rows = many(c, sql + " ORDER BY id DESC LIMIT ? OFFSET ?", user["id"], limit, offset)
        return [order_out(c, o, fare) for o in rows]



@app.get("/api/orders/current")
def current_order(user=Depends(auth_user)):
    """Активный заказ (чтобы восстановить экран поиска после перезапуска приложения) или 204. Только чтение."""
    with tx(False) as c:
        fare = get_fare(c)
        o = one(c, f"SELECT * FROM orders WHERE passenger_id=? AND status IN {ACTIVE_SQL} ORDER BY id DESC LIMIT 1",
                user["id"])
        if not o:
            return Response(status_code=204)
        return order_out(c, o, fare)



@app.get("/api/orders/{oid}")
def get_order(oid: int, user=Depends(auth_user)):
    """Статус заказа. Приложение опрашивает этот адрес раз в 2–3 секунды. Только чтение (tx(False))."""
    with tx(False) as c:
        fare = get_fare(c)
        return order_out(c, get_own_order(c, user["id"], oid, fare), fare)


@app.patch("/api/orders/{oid}")
def patch_order(oid: int, body: OrderPatchIn, user=Depends(auth_user)):
    """Во время поиска: {"tariff": "grand"} (фикс. цена) или {"price": 2300} (своя цена)."""
    if body.tariff is None and body.price is None:
        raise err(400, "validation_error", "Передайте tariff или price")
    with tx() as c:
        fare = get_fare(c)
        expire_stale(c, fare)
        o = get_own_order(c, user["id"], oid, fare)
        if o["status"] != "searching":
            raise err(409, "not_searching", "Изменить условия можно только во время поиска")
        q = build_quote(o["distance_m"], o["duration_s"], fare)
        tariff_code = o["tariff_code"]
        if o["mode"] == "fixed":
            if body.price is not None:
                raise err(400, "invalid_field", "При фиксированной цене можно изменить только тариф")
            if body.tariff:
                if not one(c, "SELECT code FROM tariffs WHERE code=? AND is_active=1", body.tariff):
                    raise err(400, "tariff_not_found", "Тариф не найден")
                tariff_code = body.tariff
            tariff = one(c, "SELECT * FROM tariffs WHERE code=?", tariff_code)
            price = tariff_price(q, tariff)
        else:
            if body.price is None:
                raise err(400, "invalid_field", "Укажите новую цену")
            if not q["offer_min"] <= body.price <= q["offer_max"]:
                raise err(400, "price_out_of_range", f"Цена должна быть от {q['offer_min']} до {q['offer_max']}")
            tariff = one(c, "SELECT * FROM tariffs WHERE code=?", tariff_code)
            price = body.price
        discount = 0
        if o["promo_code"]:
            p = one(c, "SELECT * FROM promos WHERE code=?", o["promo_code"])
            if p:
                discount = max(0, min(price, price * p["discount_percent"] // 100 + p["discount_amount"]))
        c.execute(
            "UPDATE orders SET tariff_code=?, price=?, fixed_price=?, recommended_price=?, discount=?, updated_at=? "
            "WHERE id=?",
            (tariff_code, price, tariff_price(q, tariff), q["recommended"], discount, now(), oid),
        )
        return order_out(c, one(c, "SELECT * FROM orders WHERE id=?", oid), fare)



@app.post("/api/orders/{oid}/cancel")
def cancel_order(oid: int, body: Optional[CancelIn] = None, user=Depends(auth_user)):
    """«Отменить поиск» / отмена заказа (пока поездка не началась)."""
    notes = []
    with tx() as c:
        fare = get_fare(c)
        o = get_own_order(c, user["id"], oid, fare)
        if o["status"] not in ("searching", "accepted", "arrived"):
            raise err(409, "cannot_cancel", "Заказ нельзя отменить на этом этапе")
        t = now()
        c.execute(
            "UPDATE orders SET status='cancelled', cancelled_by='passenger', cancel_reason=?, cancelled_at=?, "
            "updated_at=? WHERE id=?",
            ((body.reason if body else "")[:255], t, t, oid),
        )
        if o["driver_id"]:
            notes.append(note(o["driver_id"], "Заказ отменён", "Пассажир отменил заказ", oid, "order_cancelled"))
        result = order_out(c, one(c, "SELECT * FROM orders WHERE id=?", oid), fare)
    push_notes(notes)
    return result


@app.post("/api/orders/{oid}/rate")
def rate_order(oid: int, body: RateIn, user=Depends(auth_user)):
    """Оценка водителя после поездки (1–5)."""
    with tx() as c:
        fare = get_fare(c)
        o = get_own_order(c, user["id"], oid, fare)
        if o["status"] != "completed" or not o["driver_id"]:
            raise err(409, "cannot_rate", "Оценить можно только завершённую поездку")
        if o["rating"] is not None:
            raise err(409, "already_rated", "Вы уже оценили эту поездку")
        c.execute("UPDATE orders SET rating=?, rating_comment=?, updated_at=? WHERE id=?",
                  (body.rating, body.comment[:255], now(), oid))
        c.execute("UPDATE drivers SET rating_sum = rating_sum + ?, rating_count = rating_count + 1 WHERE user_id=?",
                  (body.rating, o["driver_id"]))
        return order_out(c, one(c, "SELECT * FROM orders WHERE id=?", oid), fare)


# ============================================================
# Заказы водителя
# ============================================================

def passenger_block(c, o):
    p = one(c, "SELECT id, first_name, phone, rating_sum, rating_count FROM users WHERE id=?", o["passenger_id"])
    return {"id": p["id"], "name": p["first_name"], "phone": p["phone"],
            "rating": round(p["rating_sum"] / p["rating_count"], 2) if p["rating_count"] else None,
            "order_rating": o["passenger_rating"]}



@app.get("/api/driver/orders/available")
def available_orders(user=Depends(driver_user)):
    """Заказы, которые сейчас ищут водителя, для ЭТОГО водителя: свежие координаты, радиус AVAILABLE_RADIUS_KM,
    его класс авто, без заказов, от которых он отказался. Ближайшие первыми. Ничего не пишет в базу."""
    with tx(False) as c:
        fare = get_fare(c)
        d = one(c, "SELECT * FROM drivers WHERE user_id=?", user["id"])
        if not d or d["status"] != "approved":
            raise err(403, "not_approved", "Документы ещё не подтверждены")
        t = now()
        test = is_test_phone(user["phone"])
        if not test and fresh_dist_m(d, 0, 0, t) is None:
            # Нет свежих координат — заказов не показываем (приложение может подсказать «включите GPS»)
            return JSONResponse([], headers={"X-Location-Stale": "1"})
        cls, sorts = driver_class(c, d), tariff_sort_map(c)
        # Тестовый водитель видит только заказы тестовых пассажиров, реальные водители — только реальных
        test_ph = tuple(TEST_ACCOUNTS)
        rows = many(
            c,
            "SELECT o.*, u.first_name AS passenger_name, tf.seats AS tariff_seats FROM orders o "
            "JOIN users u ON u.id = o.passenger_id LEFT JOIN tariffs tf ON tf.code = o.tariff_code "
            f"WHERE o.status='searching' AND o.search_started_at >= ? AND o.passenger_id != ? "
            f"AND (u.phone IN ({','.join('?' * len(test_ph))})) = ? "
            "AND NOT EXISTS (SELECT 1 FROM order_declines od WHERE od.order_id = o.id AND od.driver_id = ?) "
            "ORDER BY o.search_started_at DESC LIMIT 200",
            t - fare["search_timeout_s"], user["id"], *test_ph, 1 if test else 0, user["id"],
        )
        out = []
        for o in rows:
            if not order_fits_driver(o, o["tariff_seats"], d, cls, sorts, test):
                continue
            dist = None
            if d["lat"] is not None:
                dist = haversine_km(d["lat"], d["lng"], o["pickup_lat"], o["pickup_lng"])
                if not test and dist > AVAILABLE_RADIUS_KM:
                    continue
                dist = round(dist, 2)
            out.append({
                "id": o["id"], "mode": o["mode"], "tariff": o["tariff_code"], "passenger_name": o["passenger_name"],
                "pickup": {"address": o["pickup_address"], "lat": o["pickup_lat"], "lng": o["pickup_lng"]},
                "dropoff": {"address": o["dropoff_address"], "lat": o["dropoff_lat"], "lng": o["dropoff_lng"]},
                "distance_m": o["distance_m"], "duration_s": o["duration_s"], "price": o["price"],
                "distance_to_pickup_km": dist, "search_started_at": iso(o["search_started_at"]),
            })
        if d["lat"] is not None:
            out.sort(key=lambda x: x["distance_to_pickup_km"])
        return out[:50]


@app.get("/api/driver/orders/current")
def driver_current_order(user=Depends(driver_user)):
    with tx(False) as c:
        fare = get_fare(c)
        o = one(c, f"SELECT * FROM orders WHERE driver_id=? AND status IN {IN_WORK_SQL} ORDER BY id DESC LIMIT 1",
                user["id"])
        if not o:
            return Response(status_code=204)
        return {**order_out(c, o, fare), "passenger": passenger_block(c, o)}


@app.get("/api/driver/orders")
def driver_history(limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0), user=Depends(driver_user)):
    with tx(False) as c:
        fare = get_fare(c)
        rows = many(c, "SELECT * FROM orders WHERE driver_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                    user["id"], limit, offset)
        return [{**order_out(c, o, fare), "passenger": passenger_block(c, o)} for o in rows]



@app.get("/api/driver/earnings")
def driver_earnings(user=Depends(driver_user)):
    """Заработок водителя: сегодня / текущая неделя (с понедельника) / всего + число поездок.
    Сумма за поездку считается при завершении и сохраняется в заказе (commission, driver_earning):
    смена комиссии в админке не переписывает историю. Для старых заказов без снимка считается по текущим настройкам."""
    with tx(False) as c:
        fare = get_fare(c)
        rows = many(c, "SELECT price, discount, commission, driver_earning, completed_at FROM orders "
                       "WHERE driver_id=? AND status='completed'", user["id"])
    today, week = day_start(), week_start()
    res = {k: {"earnings": 0, "commission": 0, "trips": 0} for k in ("today", "week", "total")}
    for o in rows:
        if o["driver_earning"] is None:
            comm, earn = calc_earning(o["price"], o["discount"], fare)
        else:
            comm, earn = o["commission"], o["driver_earning"]
        buckets = ["total"]
        if o["completed_at"] and o["completed_at"] >= week:
            buckets.append("week")
        if o["completed_at"] and o["completed_at"] >= today:
            buckets.append("today")
        for b in buckets:
            res[b]["earnings"] += earn
            res[b]["commission"] += comm
            res[b]["trips"] += 1
    return {"currency": fare["currency"], **res, "trips": res["total"]["trips"],
            "commission_percent": fare["commission_percent"],
            "promo_covered_by_service": bool(fare["promo_covered_by_service"])}


# Эти два маршрута объявлены ДО общего /orders/{oid}/{action}, иначе тот перехватит их
@app.post("/api/driver/orders/{oid}/decline")
def driver_decline(oid: int, user=Depends(driver_user)):
    """Водитель смахнул заказ из списка: он больше не вернётся к нему (order_declines, reason=skip).
    Штрафного счётчика нет — он только у отказа уже ПРИНЯТОГО заказа (cancel)."""
    with tx() as c:
        o = one(c, "SELECT id, status FROM orders WHERE id=?", oid)
        if not o:
            raise err(404, "not_found", "Заказ не найден")
        if o["status"] == "searching":
            c.execute("INSERT OR IGNORE INTO order_declines (order_id, driver_id, reason, created_at) "
                      "VALUES (?,?,'skip',?)", (oid, user["id"], now()))
    return Response(status_code=204)


@app.post("/api/driver/orders/{oid}/rate")
def driver_rate_passenger(oid: int, body: RateIn, user=Depends(driver_user)):
    """Оценка пассажира водителем после завершённой поездки (1–5)."""
    with tx() as c:
        fare = get_fare(c)
        o = one(c, "SELECT * FROM orders WHERE id=? AND driver_id=?", oid, user["id"])
        if not o:
            raise err(404, "not_found", "Заказ не найден")
        if o["status"] != "completed":
            raise err(409, "cannot_rate", "Оценить можно только завершённую поездку")
        if o["passenger_rating"] is not None:
            raise err(409, "already_rated", "Вы уже оценили эту поездку")
        c.execute("UPDATE orders SET passenger_rating=?, passenger_rating_comment=?, updated_at=? WHERE id=?",
                  (body.rating, body.comment[:255], now(), oid))
        c.execute("UPDATE users SET rating_sum = rating_sum + ?, rating_count = rating_count + 1 WHERE id=?",
                  (body.rating, o["passenger_id"]))
        o = one(c, "SELECT * FROM orders WHERE id=?", oid)
        return {**order_out(c, o, fare), "passenger": passenger_block(c, o)}


_NEXT = {  # действие -> (из статуса, в статус, колонка с временем)
    "arrived": ("accepted", "arrived", "arrived_at"),
    "start": ("arrived", "in_progress", "started_at"),
    "complete": ("in_progress", "completed", "completed_at"),
}


def too_far(detail, dist):
    return HTTPException(409, {"error": "too_far", "detail": detail, "distance_m": int(dist)})


@app.post("/api/driver/orders/{oid}/{action}")
def driver_action(oid: int, action: str, user=Depends(driver_user)):
    """accept -> arrived («на месте») -> start («поехали») -> complete; cancel — отказаться до начала поездки."""
    if action not in ("accept", "arrived", "start", "complete", "cancel"):
        raise err(404, "not_found", "Неизвестное действие")
    notes = []
    with tx() as c:
        fare = get_fare(c)
        t = now()
        test = is_test_phone(user["phone"])  # тестовые аккаунты Google Play не проверяем по геолокации

        if action == "accept":
            d = one(c, "SELECT * FROM drivers WHERE user_id=?", user["id"])
            if not d or d["status"] != "approved":
                raise err(403, "not_approved", "Документы ещё не подтверждены")
            if not d["is_online"]:
                raise err(403, "offline", "Выйдите на линию, чтобы принимать заказы")
            expire_stale(c, fare)
            o = one(c, "SELECT * FROM orders WHERE id=? AND status='searching'", oid)
            if not o:
                raise err(409, "order_unavailable", "Заказ уже недоступен")
            if o["passenger_id"] == user["id"]:
                raise err(400, "own_order", "Нельзя принять собственный заказ")
            pp = one(c, "SELECT phone FROM users WHERE id=?", o["passenger_id"])
            if is_test_phone(pp["phone"]) != test:
                raise err(409, "order_unavailable", "Заказ уже недоступен")
            if one(c, "SELECT 1 AS x FROM order_declines WHERE order_id=? AND driver_id=?", oid, user["id"]):
                raise err(409, "order_unavailable", "Вы отказались от этого заказа")
            tf = one(c, "SELECT seats FROM tariffs WHERE code=?", o["tariff_code"])
            if not order_fits_driver(o, tf["seats"] if tf else None, d, driver_class(c, d), tariff_sort_map(c), test):
                raise err(403, "wrong_class", "Этот заказ не для вашего класса автомобиля")
            if not test:
                dist = fresh_dist_m(d, o["pickup_lat"], o["pickup_lng"], t)
                if dist is None:
                    raise err(409, "no_location", "Не удаётся определить ваше местоположение. Проверьте GPS и интернет")
                if dist > AVAILABLE_RADIUS_KM * 1000:
                    raise err(409, "too_far_from_pickup", "Заказ слишком далеко от вас")
            try:
                c.execute("UPDATE orders SET driver_id=?, status='accepted', accepted_at=?, updated_at=? WHERE id=?",
                          (user["id"], t, t, oid))
            except sqlite3.IntegrityError:
                raise err(409, "driver_busy", "Сначала завершите текущий заказ")
            car = f"{d['car_brand']} {d['car_model']}".strip()
            notes.append(note(o["passenger_id"], "Водитель найден",
                              f"{car} {d['plate_number']}".strip() or "Водитель едет к вам", oid, "order_accepted"))
        else:
            o = one(c, "SELECT * FROM orders WHERE id=? AND driver_id=?", oid, user["id"])
            if not o:
                raise err(404, "not_found", "Заказ не найден")
            if action == "cancel":
                if o["status"] not in ("accepted", "arrived"):
                    raise err(409, "cannot_cancel", "Отказаться можно, пока поездка не началась")
                # Заказ возвращается в поиск, но этому водителю больше не показывается (order_declines)
                c.execute(
                    "UPDATE orders SET driver_id=NULL, status='searching', accepted_at=NULL, arrived_at=NULL, "
                    "search_started_at=?, updated_at=? WHERE id=?", (t, t, oid))
                c.execute("INSERT OR IGNORE INTO order_declines (order_id, driver_id, reason, created_at) "
                          "VALUES (?,?,'cancel',?)", (oid, user["id"], t))
                c.execute("UPDATE drivers SET declines_count = declines_count + 1 WHERE user_id=?", (user["id"],))
                notes.append(note(o["passenger_id"], "Водитель отказался от заказа", "Ищем другого водителя",
                                  oid, "order_searching"))
                notes += notify_new_order(c, one(c, "SELECT * FROM orders WHERE id=?", oid))
            else:
                src, dst, stamp = _NEXT[action]
                if o["status"] != src:
                    raise err(409, "invalid_state", f"Нельзя выполнить действие в статусе «{o['status']}»")
                if not test and action in ("arrived", "complete"):
                    d = one(c, "SELECT lat, lng, location_at FROM drivers WHERE user_id=?", user["id"])
                    if action == "arrived":  # строго: нужны свежие координаты и ≤ ARRIVE_RADIUS_M до точки посадки
                        dist = fresh_dist_m(d, o["pickup_lat"], o["pickup_lng"], t)
                        if dist is None:
                            raise err(409, "no_location", "Не удаётся определить ваше местоположение. Проверьте GPS и интернет")
                        if dist > ARRIVE_RADIUS_M:
                            raise too_far(f"Вы слишком далеко от точки посадки (≈{round(dist)} м). Подъедьте ближе", dist)
                    else:  # мягко: без свежих координат разрешаем, но слишком далеко от точки высадки — нет
                        dist = fresh_dist_m(d, o["dropoff_lat"], o["dropoff_lng"], t)
                        if dist is not None and dist > COMPLETE_RADIUS_M:
                            raise too_far(f"Вы слишком далеко от точки высадки (≈{round(dist)} м)", dist)
                c.execute(f"UPDATE orders SET status=?, {stamp}=?, updated_at=? WHERE id=?", (dst, t, t, oid))
                if dst == "completed":
                    comm, earn = calc_earning(o["price"], o["discount"], fare)
                    c.execute("UPDATE orders SET commission=?, driver_earning=? WHERE id=?", (comm, earn, oid))
                    c.execute("UPDATE drivers SET completed_orders = completed_orders + 1 WHERE user_id=?", (user["id"],))
                    if o["promo_code"]:  # промокод «сгорает» после поездки
                        c.execute("UPDATE user_promos SET used_at=? WHERE user_id=? AND code=? AND used_at IS NULL",
                                  (t, o["passenger_id"], o["promo_code"]))
                title, text = PUSH_STATUS_TEXT[action]
                notes.append(note(o["passenger_id"], title, text, oid, "order_" + dst))
        o = one(c, "SELECT * FROM orders WHERE id=?", oid)
        result = {**order_out(c, o, fare), "passenger": passenger_block(c, o)}
    push_notes(notes)
    return result


# ============================================================
# АДМИН-ПАНЕЛЬ: API (страница — index.html на /admin)
# ============================================================
ADMIN_TOKENS = {}   # token -> время истечения
ADMIN_FAILS = {}    # ip -> [время неудачных попыток]
ADMIN_SESSION_S = 12 * 3600


class AdminLoginIn(BaseModel):
    password: str


@app.post("/admin/api/login", include_in_schema=False)
def admin_login(body: AdminLoginIn, request: Request):
    ip = request.client.host if request.client else "?"
    t = time.time()
    fails = [x for x in ADMIN_FAILS.get(ip, []) if t - x < 600]
    if len(fails) >= 10:
        raise err(429, "too_many_requests", "Слишком много попыток. Подождите 10 минут")
    if not hmac.compare_digest(body.password.encode(), ADMIN_PASSWORD.encode()):
        ADMIN_FAILS[ip] = fails + [t]
        raise err(401, "bad_password", "Неверный пароль")
    ADMIN_FAILS.pop(ip, None)
    for k in [k for k, exp in ADMIN_TOKENS.items() if exp < t]:
        ADMIN_TOKENS.pop(k, None)
    token = secrets.token_urlsafe(32)
    ADMIN_TOKENS[token] = t + ADMIN_SESSION_S
    return {"token": token}


def admin_auth(x_admin_token: Optional[str] = Header(None)):
    exp = ADMIN_TOKENS.get(x_admin_token or "")
    if not exp or exp < time.time():
        raise err(401, "unauthorized", "Войдите в админ-панель")


def day_start():
    off = TZ_OFFSET_H * 3600
    return ((now() + off) // 86400) * 86400 - off


@app.get("/admin/api/stats", include_in_schema=False)
def admin_stats(_=Depends(admin_auth)):
    s = day_start()
    with tx(False) as c:
        def n(sql, *p):
            return c.execute(sql, p).fetchone()[0]
        return {
            "searching": n("SELECT COUNT(*) FROM orders WHERE status='searching'"),
            "in_work": n(f"SELECT COUNT(*) FROM orders WHERE status IN {IN_WORK_SQL}"),
            "orders_today": n("SELECT COUNT(*) FROM orders WHERE created_at>=?", s),
            "completed_today": n("SELECT COUNT(*) FROM orders WHERE status='completed' AND completed_at>=?", s),
            "cancelled_today": n("SELECT COUNT(*) FROM orders WHERE status IN ('cancelled','expired') AND created_at>=?", s),
            "revenue_today": n("SELECT COALESCE(SUM(price - discount),0) FROM orders "
                               "WHERE status='completed' AND completed_at>=?", s),
            "drivers_online": n("SELECT COUNT(*) FROM drivers WHERE is_online=1"),
            "docs_pending": n("SELECT COUNT(*) FROM drivers WHERE status='on_review'"),
            "users_today": n("SELECT COUNT(*) FROM users WHERE created_at>=?", s),
            "users_total": n("SELECT COUNT(*) FROM users"),
            "codes_active": n("SELECT COUNT(*) FROM login_codes WHERE consumed=0 AND expires_at>? AND attempts<?",
                              now(), OTP_MAX_ATTEMPTS),
            "currency": get_fare(c)["currency"],
        }


# ---------- коды входа и регистрации ----------
@app.get("/admin/api/codes", include_in_schema=False)
def admin_codes(q: str = "", limit: int = Query(100, ge=1, le=300), _=Depends(admin_auth)):
    """Отправленные коды (новые первыми). Открытый код виден, пока не стёрт (CODE_PLAIN_KEEP_S) и если STORE_PLAIN_CODES=1."""
    t = now()
    flt = re.sub(r"[^\d+]", "", q)
    sql, params = "SELECT * FROM login_codes", []
    if flt:
        sql += " WHERE phone LIKE ?"
        params.append(f"%{flt}%")
    with tx(False) as c:
        rows = many(c, sql + " ORDER BY id DESC LIMIT ?", *params, limit)
    out = []
    for r in rows:
        if r["consumed"]:
            st = "used"
        elif r["expires_at"] <= t:
            st = "expired"
        elif r["attempts"] >= OTP_MAX_ATTEMPTS:
            st = "locked"
        else:
            st = "active"
        out.append({
            "id": r["id"], "phone": r["phone"], "code": r["code_plain"] or None, "kind": r["kind"],
            "status": st, "attempts": r["attempts"], "created_at": iso(r["created_at"]),
            "expires_at": iso(r["expires_at"]), "fixed": DEMO_MODE or fixed_code(r["phone"]) is not None,
        })
    return out


# ---------- заказы ----------
@app.get("/admin/api/orders", include_in_schema=False)
def admin_orders(status: str = "", q: str = "", limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 _=Depends(admin_auth)):
    where, params = [], []
    if status == "active":
        where.append(f"o.status IN {ACTIVE_SQL}")
    elif status:
        where.append("o.status=?")
        params.append(status)
    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(p.phone LIKE ? OR p.first_name LIKE ? OR d.phone LIKE ? OR o.pickup_address LIKE ? "
                     "OR o.dropoff_address LIKE ? OR CAST(o.id AS TEXT)=?)")
        params += [like, like, like, like, like, q.strip()]
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    with tx(False) as c:
        total = c.execute(f"SELECT COUNT(*) FROM orders o JOIN users p ON p.id=o.passenger_id "
                          f"LEFT JOIN users d ON d.id=o.driver_id {sql_where}", params).fetchone()[0]
        rows = many(
            c,
            f"SELECT o.*, p.first_name AS p_name, p.last_name AS p_last, p.phone AS p_phone, "
            f"d.first_name AS d_name, d.phone AS d_phone FROM orders o JOIN users p ON p.id=o.passenger_id "
            f"LEFT JOIN users d ON d.id=o.driver_id {sql_where} ORDER BY o.id DESC LIMIT ? OFFSET ?",
            *params, limit, offset,
        )
    items = []
    for o in rows:
        items.append({
            "id": o["id"], "status": o["status"], "mode": o["mode"], "tariff": o["tariff_code"],
            "passenger": f"{o['p_name']} {o['p_last']}".strip(), "passenger_phone": o["p_phone"],
            "driver": o["d_name"], "driver_phone": o["d_phone"],
            "pickup": o["pickup_address"] or f"{o['pickup_lat']:.4f}, {o['pickup_lng']:.4f}",
            "dropoff": o["dropoff_address"] or f"{o['dropoff_lat']:.4f}, {o['dropoff_lng']:.4f}",
            "distance_km": round(o["distance_m"] / 1000, 1), "minutes": math.ceil(o["duration_s"] / 60),
            "price": o["price"], "discount": o["discount"], "final_price": max(0, o["price"] - o["discount"]),
            "promo_code": o["promo_code"], "rating": o["rating"], "cancelled_by": o["cancelled_by"],
            "created_at": iso(o["created_at"]),
            "map_url": "https://www.openstreetmap.org/directions?engine=fossgis_osrm_car&route="
                       f"{o['pickup_lat']}%2C{o['pickup_lng']}%3B{o['dropoff_lat']}%2C{o['dropoff_lng']}",
        })
    return {"total": total, "items": items}



@app.post("/admin/api/orders/{oid}/cancel", include_in_schema=False)
def admin_cancel_order(oid: int, _=Depends(admin_auth)):
    t = now()
    notes = []
    with tx() as c:
        o = one(c, "SELECT * FROM orders WHERE id=?", oid)
        if not o:
            raise err(404, "not_found", "Заказ не найден")
        if o["status"] not in ACTIVE:
            raise err(409, "cannot_cancel", "Заказ уже завершён или отменён")
        c.execute("UPDATE orders SET status='cancelled', cancelled_by='admin', cancelled_at=?, updated_at=? WHERE id=?",
                  (t, t, oid))
        notes.append(note(o["passenger_id"], "Заказ отменён", "Заказ отменён администратором", oid, "order_cancelled"))
        if o["driver_id"]:
            notes.append(note(o["driver_id"], "Заказ отменён", "Заказ отменён администратором", oid, "order_cancelled"))
    push_notes(notes)
    return {"ok": True}


# ---------- пользователи ----------
@app.get("/admin/api/users", include_in_schema=False)
def admin_users(q: str = "", role: str = "", limit: int = Query(100, ge=1, le=300), _=Depends(admin_auth)):
    where, params = [], []
    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(u.phone LIKE ? OR u.first_name LIKE ? OR u.last_name LIKE ?)")
        params += [like, like, like]
    if role in ("user", "driver"):
        where.append("u.role=?")
        params.append(role)
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    with tx(False) as c:
        rows = many(
            c,
            f"SELECT u.*, d.status AS driver_status, (SELECT COUNT(*) FROM orders o WHERE o.passenger_id=u.id) AS orders "
            f"FROM users u LEFT JOIN drivers d ON d.user_id=u.id {sql_where} ORDER BY u.id DESC LIMIT ?",
            *params, limit,
        )
    return [{
        "id": u["id"], "phone": u["phone"], "name": f"{u['first_name']} {u['last_name']}".strip(),
        "role": u["role"], "driver_status": u["driver_status"], "orders": u["orders"],
        "is_active": bool(u["is_active"]), "created_at": iso(u["created_at"]),
        "is_test": u["phone"] in TEST_ACCOUNTS,
    } for u in rows]


class AdminUserIn(BaseModel):
    phone: str
    first_name: str = Field(..., max_length=64)
    last_name: str = Field("", max_length=64)
    role: str = "user"                 # user | driver
    car_brand: str = Field("", max_length=64)
    car_model: str = Field("", max_length=64)
    car_color: str = Field("", max_length=32)
    plate_number: str = Field("", max_length=16)
    approved: bool = False             # только для водителя: сразу подтвердить (без документов)
    car_class: str = Field("", max_length=32)   # код тарифа водителя (prime / elite / grand)
    seats: int = Field(0, ge=0, le=20)


@app.post("/admin/api/users", include_in_schema=False)
def admin_create_user(body: AdminUserIn, _=Depends(admin_auth)):
    """Создать аккаунт вручную. Человек потом входит обычным способом: номер + код из SMS (имя спрашивать не будут)."""
    phone = need_phone(body.phone)
    first = body.first_name.strip()
    if len(first) < 2:
        raise err(400, "validation_error", "Имя должно быть не короче 2 символов")
    if body.role not in ("user", "driver"):
        raise err(400, "validation_error", "role: user или driver")
    with tx() as c:
        if one(c, "SELECT id FROM users WHERE phone=?", phone):
            raise err(409, "phone_exists", "Аккаунт с таким номером уже существует")
        cur = c.execute("INSERT INTO users (phone, first_name, last_name, role, created_at) VALUES (?,?,?,?,?)",
                        (phone, first, body.last_name.strip(), body.role, now()))
        uid = cur.lastrowid
        if body.role == "driver":
            ensure_driver_row(c, uid)
            cls = body.car_class.strip()
            if cls and not one(c, "SELECT code FROM tariffs WHERE code=?", cls):
                raise err(400, "tariff_not_found", "Такого тарифа нет")
            c.execute(
                "UPDATE drivers SET car_brand=?, car_model=?, car_color=?, plate_number=?, status=?, car_class=?, seats=? "
                "WHERE user_id=?",
                (body.car_brand.strip(), body.car_model.strip(), body.car_color.strip(), body.plate_number.strip(),
                 "approved" if body.approved else "not_uploaded", cls, body.seats, uid))
    return JSONResponse({"id": uid, "phone": phone}, status_code=201)


class BlockIn(BaseModel):
    blocked: bool


@app.post("/admin/api/users/{uid}/block", include_in_schema=False)
def admin_block_user(uid: int, body: BlockIn, _=Depends(admin_auth)):
    with tx() as c:
        if not one(c, "SELECT id FROM users WHERE id=?", uid):
            raise err(404, "not_found", "Пользователь не найден")
        c.execute("UPDATE users SET is_active=? WHERE id=?", (0 if body.blocked else 1, uid))
        if body.blocked:
            c.execute("DELETE FROM tokens WHERE user_id=?", (uid,))
            c.execute("UPDATE drivers SET is_online=0 WHERE user_id=?", (uid,))
    return {"ok": True}


# ---------- водители и документы ----------
@app.get("/admin/api/drivers", include_in_schema=False)
def admin_drivers(status: str = "", _=Depends(admin_auth)):
    sql = ("SELECT d.*, u.first_name, u.last_name, u.phone, u.is_active FROM drivers d "
           "JOIN users u ON u.id = d.user_id")
    params = []
    if status:
        sql += " WHERE d.status=?"
        params.append(status)
    with tx(False) as c:
        rows = many(c, sql + " ORDER BY CASE d.status WHEN 'on_review' THEN 0 ELSE 1 END, d.created_at DESC", *params)
    return [{
        "user_id": d["user_id"], "name": f"{d['first_name']} {d['last_name']}".strip(), "phone": d["phone"],
        "status": d["status"], "is_online": bool(d["is_online"]), "is_active": bool(d["is_active"]),
        "car": f"{d['car_brand']} {d['car_model']} {d['car_color']}".strip(), "plate_number": d["plate_number"],
        "rating": round(d["rating_sum"] / d["rating_count"], 2) if d["rating_count"] else None,
        "completed_orders": d["completed_orders"], "created_at": iso(d["created_at"]),
        "car_class": d["car_class"], "seats": d["seats"], "declines_count": d["declines_count"],
        "timeouts_count": d["timeouts_count"], "location_at": iso(d["location_at"]),
    } for d in rows]


@app.get("/admin/api/drivers/{uid}", include_in_schema=False)
def admin_driver(uid: int, _=Depends(admin_auth)):
    with tx(False) as c:
        d = one(c, "SELECT d.*, u.first_name, u.last_name, u.phone FROM drivers d JOIN users u ON u.id=d.user_id "
                   "WHERE d.user_id=?", uid)
        if not d:
            raise err(404, "not_found", "Водитель не найден")
        docs = many(c, "SELECT * FROM driver_docs WHERE user_id=? ORDER BY id", uid)
        tariffs = many(c, "SELECT code, title FROM tariffs ORDER BY sort_order, rowid")
    return {
        "user_id": uid, "name": f"{d['first_name']} {d['last_name']}".strip(), "phone": d["phone"],
        "status": d["status"], "rejection_reason": d["rejection_reason"],
        "car": f"{d['car_brand']} {d['car_model']} {d['car_color']}".strip(), "plate_number": d["plate_number"],
        "car_class": d["car_class"], "seats": d["seats"], "tariffs": tariffs,
        "declines_count": d["declines_count"], "timeouts_count": d["timeouts_count"],
        "documents": [{
            "id": x["id"], "doc_type": x["doc_type"], "mode": x["mode"], "status": x["status"],
            "comment": x["comment"], "uploaded_at": iso(x["uploaded_at"]),
            "files": [k for k in ("pdf", "front", "back") if x[k]],
        } for x in docs],
    }


class DriverCarAdminIn(BaseModel):
    car_class: str = Field("", max_length=32)   # код тарифа (prime / elite / grand) или пусто = младший тариф
    seats: int = Field(0, ge=0, le=20)          # 0 = не ограничивать по местам


@app.put("/admin/api/drivers/{uid}/car", include_in_schema=False)
def admin_set_driver_car(uid: int, body: DriverCarAdminIn, _=Depends(admin_auth)):
    """Класс авто и число мест назначает админ (водитель сам не выбирает, иначе все выберут Grand)."""
    code = body.car_class.strip()
    with tx() as c:
        if not one(c, "SELECT user_id FROM drivers WHERE user_id=?", uid):
            raise err(404, "not_found", "Водитель не найден")
        if code and not one(c, "SELECT code FROM tariffs WHERE code=?", code):
            raise err(400, "tariff_not_found", "Такого тарифа нет")
        c.execute("UPDATE drivers SET car_class=?, seats=? WHERE user_id=?", (code, body.seats, uid))
    return {"ok": True}


class ReviewIn(BaseModel):
    status: str                    # approved | rejected
    comment: str = Field("", max_length=500)


@app.post("/admin/api/docs/{doc_id}/review", include_in_schema=False)
def admin_review_doc(doc_id: int, body: ReviewIn, _=Depends(admin_auth)):
    if body.status not in ("approved", "rejected"):
        raise err(400, "validation_error", "status: approved или rejected")
    with tx() as c:
        d = one(c, "SELECT user_id FROM driver_docs WHERE id=?", doc_id)
        if not d:
            raise err(404, "not_found", "Документ не найден")
        c.execute("UPDATE driver_docs SET status=?, comment=?, reviewed_at=? WHERE id=?",
                  (body.status, body.comment.strip(), now(), doc_id))
        if body.status == "rejected":
            c.execute("UPDATE drivers SET rejection_reason=? WHERE user_id=?",
                      (body.comment.strip() or "Документы не прошли проверку", d["user_id"]))
        st = refresh_driver_status(c, d["user_id"])
    return {"driver_status": st}


@app.post("/admin/api/drivers/{uid}/approve", include_in_schema=False)
def admin_approve_driver(uid: int, _=Depends(admin_auth)):
    with tx() as c:
        have = {x["doc_type"] for x in many(c, "SELECT doc_type FROM driver_docs WHERE user_id=?", uid)}
        if not set(DOC_TYPES).issubset(have):
            raise err(409, "docs_missing", "Водитель загрузил не все документы")
        c.execute("UPDATE driver_docs SET status='approved', comment='', reviewed_at=? WHERE user_id=?", (now(), uid))
        st = refresh_driver_status(c, uid)
    return {"driver_status": st}


@app.post("/admin/api/drivers/{uid}/reject", include_in_schema=False)
def admin_reject_driver(uid: int, body: CancelIn, _=Depends(admin_auth)):
    reason = body.reason.strip() or "Документы не прошли проверку"
    with tx() as c:
        if not one(c, "SELECT user_id FROM drivers WHERE user_id=?", uid):
            raise err(404, "not_found", "Водитель не найден")
        c.execute("UPDATE driver_docs SET status='rejected', comment=?, reviewed_at=? WHERE user_id=?",
                  (reason, now(), uid))
        c.execute("UPDATE drivers SET rejection_reason=? WHERE user_id=?", (reason, uid))
        st = refresh_driver_status(c, uid)
    return {"driver_status": st}


@app.get("/admin/api/docs/{doc_id}/{field}", include_in_schema=False)
def admin_doc_file(doc_id: int, field: str, _=Depends(admin_auth)):
    """Файл документа. Лежит вне публичной папки и открывается только после входа в админку."""
    if field not in ("pdf", "front", "back"):
        raise err(404, "not_found", "Файл не найден")
    with tx(False) as c:
        d = one(c, f"SELECT {field} AS f FROM driver_docs WHERE id=?", doc_id)
    if not d or not d["f"]:
        raise err(404, "not_found", "Файл не найден")
    path = (DOCS_DIR / d["f"]).resolve()
    if DOCS_DIR.resolve() not in path.parents or not path.exists():
        raise err(404, "not_found", "Файл не найден")
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


# ---------- цены и тарифы ----------
@app.get("/admin/api/pricing", include_in_schema=False)
def admin_pricing(_=Depends(admin_auth)):
    with tx(False) as c:
        return {"fare": get_fare(c), "defaults": FARE_DEFAULTS,
                "tariffs": many(c, "SELECT * FROM tariffs ORDER BY sort_order, rowid")}


@app.put("/admin/api/pricing/fare", include_in_schema=False)
def admin_save_fare(body: dict, _=Depends(admin_auth)):
    clean = {}
    for k, default in FARE_DEFAULTS.items():
        if k not in body:
            continue
        try:
            v = type(default)(body[k])
        except (TypeError, ValueError):
            raise err(400, "validation_error", f"Поле {k}: неверное значение")
        if isinstance(v, (int, float)) and v < 0:
            raise err(400, "validation_error", f"Поле {k}: не может быть отрицательным")
        if k == "round_step" and v < 1:
            raise err(400, "validation_error", "Шаг округления не может быть меньше 1")
        if k.endswith("_ratio") and v <= 0:
            raise err(400, "validation_error", f"Поле {k}: должно быть больше 0")
        if k == "commission_percent" and v > 100:
            raise err(400, "validation_error", "Комиссия не может быть больше 100%")
        if k == "promo_covered_by_service":
            v = 1 if v else 0
        if k == "currency":
            v = v.strip()[:4] or default
        clean[k] = v
    with tx() as c:
        for k, v in clean.items():
            c.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (k, str(v)))
        return get_fare(c)


class TariffIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=32)
    description: str = Field("", max_length=255)
    seats: int = Field(4, ge=1, le=20)
    multiplier: float = Field(1.0, gt=0, le=20)
    is_active: bool = True
    sort_order: int = 0


@app.put("/admin/api/tariffs/{code}", include_in_schema=False)
def admin_save_tariff(code: str, body: TariffIn, _=Depends(admin_auth)):
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", code):
        raise err(400, "validation_error", "Код тарифа: латиница, цифры, - и _")
    with tx() as c:
        c.execute(
            "INSERT INTO tariffs (code, title, description, seats, multiplier, is_active, sort_order) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET title=excluded.title, description=excluded.description, "
            "seats=excluded.seats, multiplier=excluded.multiplier, is_active=excluded.is_active, "
            "sort_order=excluded.sort_order",
            (code, body.title.strip(), body.description.strip(), body.seats, body.multiplier,
             1 if body.is_active else 0, body.sort_order),
        )
    return {"ok": True}


# ---------- промокоды ----------
@app.get("/admin/api/promos", include_in_schema=False)
def admin_promos(_=Depends(admin_auth)):
    with tx(False) as c:
        rows = many(c, "SELECT p.*, (SELECT COUNT(*) FROM user_promos up WHERE up.code=p.code) AS activations "
                       "FROM promos p ORDER BY p.rowid DESC")
    for r in rows:
        r["valid_until"] = iso(r["valid_until"])
    return rows


class PromoSaveIn(BaseModel):
    description: str = Field("", max_length=255)
    discount_percent: int = Field(0, ge=0, le=100)
    discount_amount: int = Field(0, ge=0)
    first_ride_only: bool = False
    is_active: bool = True
    valid_until: Optional[str] = None   # YYYY-MM-DD, включительно
    max_uses: Optional[int] = Field(None, ge=1)


@app.put("/admin/api/promos/{code}", include_in_schema=False)
def admin_save_promo(code: str, body: PromoSaveIn, _=Depends(admin_auth)):
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{2,32}", code):
        raise err(400, "validation_error", "Код: латиница, цифры, - и _ (2–32 символа)")
    if not body.discount_percent and not body.discount_amount:
        raise err(400, "validation_error", "Укажите скидку в процентах и/или в тенге")
    until = None
    if body.valid_until:
        try:
            until = int(time.mktime(time.strptime(body.valid_until, "%Y-%m-%d"))) + 86400 - 1
        except ValueError:
            raise err(400, "validation_error", "Дата в формате ГГГГ-ММ-ДД")
    with tx() as c:
        c.execute(
            "INSERT INTO promos (code, description, discount_percent, discount_amount, first_ride_only, is_active, "
            "valid_until, max_uses) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
            "description=excluded.description, discount_percent=excluded.discount_percent, "
            "discount_amount=excluded.discount_amount, first_ride_only=excluded.first_ride_only, "
            "is_active=excluded.is_active, valid_until=excluded.valid_until, max_uses=excluded.max_uses",
            (code, body.description.strip(), body.discount_percent, body.discount_amount,
             1 if body.first_ride_only else 0, 1 if body.is_active else 0, until, body.max_uses),
        )
    return {"ok": True}


@app.post("/admin/api/promos/{code}/toggle", include_in_schema=False)
def admin_toggle_promo(code: str, _=Depends(admin_auth)):
    with tx() as c:
        c.execute("UPDATE promos SET is_active = 1 - is_active WHERE code=?", (code.strip().upper(),))
    return {"ok": True}


@app.delete("/admin/api/promos/{code}", include_in_schema=False)
def admin_delete_promo(code: str, _=Depends(admin_auth)):
    with tx() as c:
        c.execute("DELETE FROM promos WHERE code=?", (code.strip().upper(),))
    return {"ok": True}
