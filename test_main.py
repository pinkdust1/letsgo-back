"""Тесты API. Запуск:  pip install httpx  &&  python -m unittest -v   (или pytest)"""
import os
import tempfile
import time
import unittest
from unittest import mock

# Тестовое окружение — до импорта main
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["DEMO_MODE"] = "1"
os.environ["ADMIN_PASSWORD"] = "secret"

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

client = TestClient(main.app)

ORDER = {
    "mode": "fixed", "tariff": "prime",
    "pickup_address": "пр. Абая 123", "pickup_lat": 43.2389, "pickup_lng": 76.8897,
    "dropoff_address": "ТРЦ Mega Alma-Ata", "dropoff_lat": 43.2015, "dropoff_lng": 76.8921,
    "distance_m": 4800, "duration_s": 700,
}
PDF = ("id.pdf", b"%PDF-1.4\n" + b"0" * 32, "application/pdf")
PNG = lambda name: (name, b"\x89PNG\r\n\x1a\n" + b"0" * 32, "image/png")  # noqa: E731


def reset_db():
    with main.tx() as c:
        for table in ("orders", "user_promos", "driver_docs", "drivers", "tokens", "login_codes", "users"):
            c.execute(f"DELETE FROM {table}")
        c.execute("DELETE FROM settings")
        c.execute("DELETE FROM tariffs WHERE code NOT IN ('prime', 'elite', 'grand')")
        c.execute("UPDATE tariffs SET is_active=1")
    main.ADMIN_TOKENS.clear()


def login(phone, name="Аня", role="user"):
    client.post("/api/auth/request-code", json={"phone": phone})
    r = client.post("/api/auth/verify-code", json={"phone": phone, "code": "123456", "first_name": name, "role": role})
    assert r.status_code in (200, 201), r.json()
    return {"Authorization": "Token " + r.json()["token"]}, r.json()["user"]


def approve_driver(user_id):
    with main.tx() as c:
        main.ensure_driver_row(c, user_id)
        c.execute("UPDATE drivers SET status='approved', is_online=1, car_brand='Toyota', car_model='Camry', "
                  "car_color='белый', plate_number='123ABC01' WHERE user_id=?", (user_id,))


def make_driver(phone="+77772223344"):
    h, u = login(phone, "Ерлан", "driver")
    approve_driver(u["id"])
    return h, u


def admin_headers():
    r = client.post("/admin/api/login", json={"password": "secret"})
    return {"X-Admin-Token": r.json()["token"]}


class Base(unittest.TestCase):
    def setUp(self):
        reset_db()


class PricingTests(Base):
    def test_phone(self):
        for raw in ["7771234567", "+7 777 123 45 67", "8 777 123 45 67", "(777) 123-45-67"]:
            self.assertEqual(main.normalize_phone(raw), "+77771234567", raw)
        for raw in ["", "12345", "6771234567", "+1 202 555 0100", None]:
            self.assertIsNone(main.normalize_phone(raw), raw)

    def test_matches_app_formula(self):
        """4.8 км / 12 мин — как в макете приложения: 2 400 ₸, рекомендуем 2 000 ₸, диапазон 1 500–2 800 ₸."""
        with main.tx(False) as c:
            fare = main.get_fare(c)
            q = main.build_quote(4800, 720, fare)
            prices = {t["code"]: main.tariff_price(q, t) for t in main.many(c, "SELECT * FROM tariffs")}
        self.assertEqual((q["fixed_price"], q["minutes"]), (2400, 12))
        self.assertEqual((q["recommended"], q["offer_min"], q["offer_max"]), (2000, 1500, 2800))
        self.assertEqual(prices, {"prime": 2400, "elite": 3200, "grand": 4100})

    def test_minimum_fare(self):
        with main.tx(False) as c:
            self.assertEqual(main.build_quote(100, 10, main.get_fare(c))["fixed_price"], 1000)

    def test_quote_and_config_endpoints(self):
        h, _ = login("+77771234567")
        r = client.post("/api/quote", json={"distance_m": 4800, "duration_s": 720}, headers=h)
        self.assertEqual([t["price"] for t in r.json()["tariffs"]], [2400, 3200, 4100])
        self.assertEqual(r.json()["offer"], {"recommended": 2000, "min": 1500, "max": 2800, "step": 100})
        r = client.get("/api/config")
        self.assertEqual([t["code"] for t in r.json()["tariffs"]], ["prime", "elite", "grand"])


class AuthTests(Base):
    def test_register_then_login(self):
        self.assertEqual(client.post("/api/auth/request-code", json={"phone": "7771234567"}).status_code, 200)
        r = client.post("/api/auth/verify-code", json={"phone": "7771234567", "code": "123456"})
        self.assertEqual((r.status_code, r.json()["error"]), (400, "name_required"))  # код не сгорел

        r = client.post("/api/auth/verify-code", json={"phone": "7771234567", "code": "123456", "first_name": "Никита"})
        self.assertEqual(r.status_code, 201)
        self.assertTrue(r.json()["is_new"])
        self.assertEqual(r.json()["user"]["phone"], "+77771234567")
        token = r.json()["token"]

        client.post("/api/auth/request-code", json={"phone": "+7 777 123 45 67"})
        r = client.post("/api/auth/verify-code", json={"phone": "7771234567", "code": "123456"})
        self.assertEqual((r.status_code, r.json()["is_new"]), (200, False))

        h = {"Authorization": f"Token {token}"}
        self.assertEqual(client.get("/api/me", headers=h).json()["first_name"], "Никита")
        self.assertEqual(client.patch("/api/me", json={"first_name": "Н"}, headers=h).status_code, 400)
        self.assertEqual(client.patch("/api/me", json={"last_name": "Дроздов"}, headers=h).json()["last_name"], "Дроздов")

        self.assertEqual(client.post("/api/auth/logout", headers=h).status_code, 204)
        self.assertEqual(client.get("/api/me", headers=h).status_code, 401)

    def test_wrong_code_and_attempt_limit(self):
        client.post("/api/auth/request-code", json={"phone": "7771234567"})
        body = {"phone": "7771234567", "code": "000000", "first_name": "Аня"}
        with mock.patch.object(main, "OTP_MAX_ATTEMPTS", 3):
            for _ in range(3):
                self.assertEqual(client.post("/api/auth/verify-code", json=body).json()["error"], "invalid_code")
            # даже верный код после 3 неудач не принимается — счётчик попыток сохраняется
            r = client.post("/api/auth/verify-code", json={**body, "code": "123456"})
            self.assertEqual(r.status_code, 400)
        with main.tx(False) as c:
            self.assertIsNone(main.one(c, "SELECT id FROM users"))

    def test_resend_cooldown(self):
        with mock.patch.object(main, "OTP_COOLDOWN_S", 60):
            self.assertEqual(client.post("/api/auth/request-code", json={"phone": "7771234567"}).status_code, 200)
            r = client.post("/api/auth/request-code", json={"phone": "7771234567"})
            self.assertEqual((r.status_code, r.json()["error"]), (429, "too_many_requests"))

    def test_demo_code_rejected_when_demo_mode_off(self):
        with mock.patch.object(main, "DEMO_MODE", False), mock.patch.object(main, "send_sms") as sms, \
                mock.patch.object(main.secrets, "randbelow", return_value=654321):
            client.post("/api/auth/request-code", json={"phone": "7771234567"})
        sms.assert_called_once()
        body = {"phone": "7771234567", "first_name": "Аня"}
        self.assertEqual(client.post("/api/auth/verify-code", json={**body, "code": "123456"}).status_code, 400)
        self.assertEqual(client.post("/api/auth/verify-code", json={**body, "code": "654321"}).status_code, 201)

    def test_blocked_user_cannot_login(self):
        _, u = login("+77771234567")
        client.post(f"/admin/api/users/{u['id']}/block", json={"blocked": True}, headers=admin_headers())
        client.post("/api/auth/request-code", json={"phone": "7771234567"})
        r = client.post("/api/auth/verify-code", json={"phone": "7771234567", "code": "123456"})
        self.assertEqual((r.status_code, r.json()["error"]), (403, "account_blocked"))


class DriverDocsTests(Base):
    def test_documents_flow_with_admin_review(self):
        h, u = login("+77772223344", "Ерлан", "driver")
        r = client.get("/api/driver/profile", headers=h)
        self.assertEqual((r.json()["status"], r.json()["can_accept_orders"]), ("not_uploaded", False))
        self.assertEqual(client.post("/api/driver/online", json={"online": True}, headers=h).status_code, 403)

        r = client.put("/api/driver/documents/id_card", data={"mode": "pdf"}, files={"pdf": PDF}, headers=h)
        self.assertEqual((r.status_code, r.json()["status"]), (200, "not_uploaded"))  # прав ещё нет
        r = client.put("/api/driver/documents/license", data={"mode": "photos"},
                       files={"front": PNG("f.png"), "back": PNG("b.png")}, headers=h)
        self.assertEqual((r.status_code, r.json()["status"]), (200, "on_review"))

        adm = admin_headers()
        self.assertEqual(client.get("/admin/api/stats", headers=adm).json()["docs_pending"], 1)
        detail = client.get(f"/admin/api/drivers/{u['id']}", headers=adm).json()
        self.assertEqual(len(detail["documents"]), 2)
        doc = detail["documents"][0]
        self.assertEqual(client.get(f"/admin/api/docs/{doc['id']}/{doc['files'][0]}", headers=adm).status_code, 200)
        self.assertEqual(client.get(f"/admin/api/docs/{doc['id']}/{doc['files'][0]}").status_code, 401)  # без входа нельзя

        # Один документ отклонён -> водитель отклонён, причина видна в приложении
        r = client.post(f"/admin/api/docs/{doc['id']}/review", json={"status": "rejected", "comment": "Нечитаемо"}, headers=adm)
        self.assertEqual(r.json()["driver_status"], "rejected")
        p = client.get("/api/driver/profile", headers=h).json()
        self.assertEqual((p["status"], p["rejection_reason"]), ("rejected", "Нечитаемо"))

        # Загружает заново -> снова на проверке -> подтверждаем целиком
        client.put(f"/api/driver/documents/{doc['doc_type']}", data={"mode": "pdf"}, files={"pdf": PDF}, headers=h)
        self.assertEqual(client.get("/api/driver/profile", headers=h).json()["status"], "on_review")
        r = client.post(f"/admin/api/drivers/{u['id']}/approve", headers=adm)
        self.assertEqual(r.json()["driver_status"], "approved")
        self.assertTrue(client.get("/api/driver/profile", headers=h).json()["can_accept_orders"])
        self.assertEqual(client.post("/api/driver/online", json={"online": True}, headers=h).status_code, 200)

        # Повторная загрузка документа снимает водителя с линии
        client.put("/api/driver/documents/id_card", data={"mode": "pdf"}, files={"pdf": PDF}, headers=h)
        p = client.get("/api/driver/profile", headers=h).json()
        self.assertEqual((p["status"], p["is_online"]), ("on_review", False))

    def test_rejects_bad_files(self):
        h, _ = login("+77772223344", "Ерлан", "driver")
        fake = client.put("/api/driver/documents/id_card", data={"mode": "pdf"},
                          files={"pdf": ("id.pdf", b"not a pdf", "application/pdf")}, headers=h)
        self.assertEqual(fake.status_code, 400)
        exe = client.put("/api/driver/documents/id_card", data={"mode": "pdf"},
                         files={"pdf": ("evil.exe", b"MZ", "application/octet-stream")}, headers=h)
        self.assertEqual(exe.status_code, 400)
        self.assertEqual(client.put("/api/driver/documents/passport", data={"mode": "pdf"},
                                    files={"pdf": PDF}, headers=h).status_code, 404)
        with mock.patch.object(main, "MAX_UPLOAD", 16):
            big = client.put("/api/driver/documents/id_card", data={"mode": "pdf"}, files={"pdf": PDF}, headers=h)
        self.assertEqual(big.json()["error"], "file_too_large")

    def test_passenger_is_not_a_driver_until_becomes_one(self):
        h, _ = login("+77771234567")
        self.assertEqual(client.get("/api/driver/profile", headers=h).status_code, 403)
        r = client.post("/api/me/become-driver", headers=h)
        self.assertEqual(r.json()["role"], "driver")
        self.assertEqual(client.get("/api/driver/profile", headers=h).json()["status"], "not_uploaded")


class PassengerOrderTests(Base):
    def setUp(self):
        super().setUp()
        self.h, self.user = login("+77771234567")

    def post(self, body=None, **extra):
        return client.post("/api/orders", json={**(body or ORDER), **extra}, headers=self.h)

    def test_price_is_computed_on_server(self):
        r = self.post(tariff="elite", price=1)
        self.assertEqual(r.status_code, 201, r.json())
        o = r.json()
        self.assertEqual((o["price"], o["status"], o["tariff"]["code"]), (3200, "searching", "elite"))
        self.assertEqual(o["pickup"]["address"], "пр. Абая 123")
        self.assertIsNotNone(o["searching_for_s"])

    def test_fixed_requires_tariff(self):
        body = {k: v for k, v in ORDER.items() if k != "tariff"}
        self.assertEqual(self.post(body).status_code, 400)

    def test_only_one_active_order(self):
        self.assertEqual(self.post().status_code, 201)
        r = self.post()
        self.assertEqual((r.status_code, r.json()["error"]), (409, "active_order_exists"))

    def test_offer_price_bounds(self):
        offer = {k: v for k, v in ORDER.items() if k != "tariff"}
        offer["mode"] = "offer"
        self.assertEqual(self.post(offer, price=1000).status_code, 400)
        self.assertEqual(self.post(offer, price=3000).status_code, 400)
        self.assertEqual(self.post(offer).status_code, 400)  # цена обязательна
        r = self.post(offer, price=1800)
        self.assertEqual(r.status_code, 201, r.json())
        self.assertEqual((r.json()["price"], r.json()["recommended_price"]), (1800, 2000))

    def test_change_tariff_or_price_while_searching(self):
        oid = self.post().json()["id"]
        r = client.patch(f"/api/orders/{oid}", json={"tariff": "grand"}, headers=self.h)
        self.assertEqual((r.status_code, r.json()["price"]), (200, 4100))
        self.assertEqual(client.patch(f"/api/orders/{oid}", json={"price": 2000}, headers=self.h).status_code, 400)
        client.post(f"/api/orders/{oid}/cancel", headers=self.h)

        offer = {k: v for k, v in ORDER.items() if k != "tariff"}
        offer["mode"] = "offer"
        oid = self.post(offer, price=2000).json()["id"]
        r = client.patch(f"/api/orders/{oid}", json={"price": 2300}, headers=self.h)
        self.assertEqual((r.status_code, r.json()["price"]), (200, 2300))
        self.assertEqual(client.patch(f"/api/orders/{oid}", json={"price": 9000}, headers=self.h).status_code, 400)
        self.assertEqual(client.patch(f"/api/orders/{oid}", json={}, headers=self.h).status_code, 400)

    def test_cancel_and_new_order(self):
        oid = self.post().json()["id"]
        r = client.post(f"/api/orders/{oid}/cancel", json={"reason": "передумал"}, headers=self.h)
        self.assertEqual((r.json()["status"], r.json()["cancelled_by"]), ("cancelled", "passenger"))
        self.assertEqual(client.post(f"/api/orders/{oid}/cancel", headers=self.h).status_code, 409)
        self.assertEqual(self.post().status_code, 201)

    def test_current_order_and_history(self):
        self.assertEqual(client.get("/api/orders/current", headers=self.h).status_code, 204)
        oid = self.post().json()["id"]
        self.assertEqual(client.get("/api/orders/current", headers=self.h).json()["id"], oid)
        client.post(f"/api/orders/{oid}/cancel", headers=self.h)
        self.post()
        self.assertEqual(len(client.get("/api/orders", headers=self.h).json()), 2)
        self.assertEqual(len(client.get("/api/orders", params={"active": 1}, headers=self.h).json()), 1)

    def test_search_expires(self):
        oid = self.post().json()["id"]
        with main.tx() as c:
            c.execute("UPDATE orders SET search_started_at=? WHERE id=?", (int(time.time()) - 3600, oid))
        self.assertEqual(client.get(f"/api/orders/{oid}", headers=self.h).json()["status"], "expired")
        self.assertEqual(self.post().status_code, 201)  # просроченный поиск не блокирует новый заказ

    def test_other_users_order_is_hidden(self):
        oid = self.post().json()["id"]
        other, _ = login("+77779998877", "Борис")
        self.assertEqual(client.get(f"/api/orders/{oid}", headers=other).status_code, 404)
        self.assertEqual(client.get("/api/orders", headers=other).json(), [])

    def test_requires_auth(self):
        self.assertEqual(client.get("/api/orders").status_code, 401)


class TripFlowTests(Base):
    def setUp(self):
        super().setUp()
        self.ph, self.passenger = login("+77771234567")
        self.dh, self.driver = make_driver()

    def order(self, **extra):
        r = client.post("/api/orders", json={**ORDER, **extra}, headers=self.ph)
        self.assertEqual(r.status_code, 201, r.json())
        return r.json()["id"]

    def act(self, oid, action, headers=None):
        return client.post(f"/api/driver/orders/{oid}/{action}", headers=headers or self.dh)

    def test_full_trip(self):
        oid = self.order()
        r = client.get("/api/driver/orders/available", headers=self.dh)
        self.assertEqual([o["id"] for o in r.json()], [oid])
        self.assertNotIn("passenger_phone", r.json()[0])  # телефон скрыт до принятия

        r = self.act(oid, "accept")
        self.assertEqual((r.status_code, r.json()["status"], r.json()["passenger"]["name"]), (200, "accepted", "Аня"))
        o = client.get(f"/api/orders/{oid}", headers=self.ph).json()  # опрос пассажира
        self.assertEqual((o["status"], o["driver"]["plate_number"]), ("accepted", "123ABC01"))

        client.post("/api/driver/location", json={"lat": 43.25, "lng": 76.9}, headers=self.dh)
        self.assertEqual(client.get(f"/api/orders/{oid}", headers=self.ph).json()["driver"]["location"],
                         {"lat": 43.25, "lng": 76.9})

        self.assertEqual(self.act(oid, "complete").status_code, 409)  # нельзя перескочить через статус
        for action, expected in [("arrived", "arrived"), ("start", "in_progress"), ("complete", "completed")]:
            r = self.act(oid, action)
            self.assertEqual((r.status_code, r.json()["status"]), (200, expected), r.json())

        self.assertEqual(client.post(f"/api/orders/{oid}/cancel", headers=self.ph).status_code, 409)
        self.assertEqual(client.post(f"/api/orders/{oid}/rate", json={"rating": 5}, headers=self.ph).status_code, 200)
        self.assertEqual(client.post(f"/api/orders/{oid}/rate", json={"rating": 4}, headers=self.ph).status_code, 409)

        p = client.get("/api/driver/profile", headers=self.dh).json()
        self.assertEqual((p["rating"], p["completed_orders"]), (5.0, 1))
        self.assertEqual(len(client.get("/api/driver/orders", headers=self.dh).json()), 1)
        self.assertEqual(client.get("/api/driver/orders/current", headers=self.dh).status_code, 204)

    def test_only_one_driver_gets_the_order(self):
        oid = self.order()
        dh2, _ = make_driver("+77775556677")
        self.assertEqual(self.act(oid, "accept").status_code, 200)
        r = self.act(oid, "accept", dh2)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "order_unavailable"))

    def test_driver_cancel_returns_order_to_search(self):
        oid = self.order()
        self.act(oid, "accept")
        self.assertEqual(self.act(oid, "cancel").json()["status"], "searching")
        self.assertEqual(len(client.get("/api/driver/orders/available", headers=self.dh).json()), 1)

    def test_unapproved_or_offline_driver_cannot_accept(self):
        oid = self.order()
        h, _ = login("+77775556677", "Серик", "driver")  # документы не загружены
        self.assertEqual(self.act(oid, "accept", h).status_code, 403)
        self.assertEqual(client.get("/api/driver/orders/available", headers=h).status_code, 403)
        client.post("/api/driver/online", json={"online": False}, headers=self.dh)
        r = self.act(oid, "accept")
        self.assertEqual((r.status_code, r.json()["error"]), (403, "offline"))

    def test_passenger_is_not_a_driver_and_unknown_action(self):
        self.assertEqual(client.get("/api/driver/orders/available", headers=self.ph).status_code, 403)
        oid = self.order()
        self.assertEqual(self.act(oid, "explode").status_code, 404)


class PromoTests(Base):
    def setUp(self):
        super().setUp()
        with main.tx() as c:
            c.execute("DELETE FROM promos")
            c.execute("INSERT INTO promos (code, description, discount_percent) VALUES ('LETSGO10','10%',10)")
            c.execute("INSERT INTO promos (code, description, discount_amount, first_ride_only) "
                      "VALUES ('WELCOME','500 ₸',500,1)")
        self.h, _ = login("+77771234567")

    def test_activate_and_list(self):
        r = client.post("/api/promos/activate", json={"code": " letsgo10 "}, headers=self.h)
        self.assertEqual((r.status_code, r.json()["code"]), (201, "LETSGO10"))
        self.assertEqual(client.post("/api/promos/activate", json={"code": "LETSGO10"}, headers=self.h).status_code, 409)
        self.assertEqual(client.post("/api/promos/activate", json={"code": "NOPE"}, headers=self.h).status_code, 404)
        self.assertEqual([p["code"] for p in client.get("/api/promos", headers=self.h).json()], ["LETSGO10"])

    def test_discount_and_consumption(self):
        dh, _ = make_driver()
        client.post("/api/promos/activate", json={"code": "LETSGO10"}, headers=self.h)

        r = client.post("/api/orders", json={**ORDER, "promo_code": "WELCOME"}, headers=self.h)  # не активирован
        self.assertEqual((r.status_code, r.json()["error"]), (400, "invalid_promo"))

        r = client.post("/api/orders", json={**ORDER, "promo_code": "LETSGO10"}, headers=self.h)
        self.assertEqual(r.status_code, 201, r.json())
        self.assertEqual((r.json()["price"], r.json()["discount"], r.json()["final_price"]), (2400, 240, 2160))
        oid = r.json()["id"]
        for step in ("accept", "arrived", "start", "complete"):
            self.assertEqual(client.post(f"/api/driver/orders/{oid}/{step}", headers=dh).status_code, 200)
        self.assertEqual(client.get("/api/promos", headers=self.h).json(), [])  # промокод использован

    def test_first_ride_only(self):
        dh, _ = make_driver()
        client.post("/api/promos/activate", json={"code": "WELCOME"}, headers=self.h)
        r = client.post("/api/orders", json={**ORDER, "promo_code": "WELCOME"}, headers=self.h)
        self.assertEqual(r.json()["discount"], 500)
        oid = r.json()["id"]
        for step in ("accept", "arrived", "start", "complete"):
            client.post(f"/api/driver/orders/{oid}/{step}", headers=dh)
        # Вторая поездка: промокод уже использован
        client.post("/api/promos/activate", json={"code": "LETSGO10"}, headers=self.h)
        r = client.post("/api/orders", json={**ORDER, "promo_code": "WELCOME"}, headers=self.h)
        self.assertEqual(r.json()["error"], "invalid_promo")


class AdminTests(Base):
    def test_login(self):
        self.assertEqual(client.post("/admin/api/login", json={"password": "wrong"}).status_code, 401)
        self.assertEqual(client.get("/admin/api/stats").status_code, 401)
        self.assertEqual(client.get("/admin/api/stats", headers={"X-Admin-Token": "bad"}).status_code, 401)
        self.assertEqual(client.get("/admin/api/stats", headers=admin_headers()).status_code, 200)

    def test_stats_orders_and_cancel(self):
        adm = admin_headers()
        ph, _ = login("+77771234567")
        dh, _ = make_driver()
        oid = client.post("/api/orders", json=ORDER, headers=ph).json()["id"]
        s = client.get("/admin/api/stats", headers=adm).json()
        self.assertEqual((s["searching"], s["orders_today"], s["drivers_online"], s["users_total"]), (1, 1, 1, 2))

        items = client.get("/admin/api/orders", params={"status": "active", "q": "Абая"}, headers=adm).json()
        self.assertEqual((items["total"], items["items"][0]["id"], items["items"][0]["passenger_phone"]),
                         (1, oid, "+77771234567"))
        self.assertEqual(client.post(f"/admin/api/orders/{oid}/cancel", headers=adm).status_code, 200)
        self.assertEqual(client.post(f"/admin/api/orders/{oid}/cancel", headers=adm).status_code, 409)
        self.assertEqual(client.get(f"/api/orders/{oid}", headers=ph).json()["cancelled_by"], "admin")

    def test_block_user_kills_session(self):
        adm = admin_headers()
        h, u = login("+77771234567")
        client.post(f"/admin/api/users/{u['id']}/block", json={"blocked": True}, headers=adm)
        self.assertEqual(client.get("/api/me", headers=h).status_code, 401)
        users = client.get("/admin/api/users", params={"q": "7771234567"}, headers=adm).json()
        self.assertFalse(users[0]["is_active"])
        client.post(f"/admin/api/users/{u['id']}/block", json={"blocked": False}, headers=adm)
        client.post("/api/auth/request-code", json={"phone": "7771234567"})
        self.assertEqual(client.post("/api/auth/verify-code", json={"phone": "7771234567", "code": "123456"}).status_code, 200)

    def test_pricing_changes_apply_immediately(self):
        adm = admin_headers()
        h, _ = login("+77771234567")
        r = client.put("/admin/api/pricing/fare", json={"per_km": 400, "base_fare": 600}, headers=adm)
        self.assertEqual((r.status_code, r.json()["per_km"], r.json()["base_fare"]), (200, 400.0, 600.0))
        q = client.post("/api/quote", json={"distance_m": 4800, "duration_s": 720}, headers=h).json()
        self.assertEqual(q["fixed_price"], 3000)  # 600 + 400*4.8 + 40*12 = 3000
        self.assertEqual(client.put("/admin/api/pricing/fare", json={"round_step": 0}, headers=adm).status_code, 400)
        self.assertEqual(client.put("/admin/api/pricing/fare", json={"per_km": "abc"}, headers=adm).status_code, 400)

        client.put("/admin/api/tariffs/business", json={"title": "Business", "multiplier": 2.0, "seats": 4,
                                                        "sort_order": 4}, headers=adm)
        q = client.post("/api/quote", json={"distance_m": 4800, "duration_s": 720}, headers=h).json()
        self.assertEqual([t["code"] for t in q["tariffs"]], ["prime", "elite", "grand", "business"])
        self.assertEqual(q["tariffs"][-1]["price"], 6000)
        client.put("/admin/api/tariffs/business", json={"title": "Business", "multiplier": 2.0, "is_active": False},
                   headers=adm)
        q = client.post("/api/quote", json={"distance_m": 4800, "duration_s": 720}, headers=h).json()
        self.assertEqual(len(q["tariffs"]), 3)
        self.assertEqual(client.put("/admin/api/tariffs/BAD CODE", json={"title": "x"}, headers=adm).status_code, 400)

    def test_promo_crud(self):
        adm = admin_headers()
        r = client.put("/admin/api/promos/summer20", json={"description": "Лето", "discount_percent": 20,
                                                          "valid_until": "2099-12-31"}, headers=adm)
        self.assertEqual(r.status_code, 200)
        promos = client.get("/admin/api/promos", headers=adm).json()
        self.assertIn("SUMMER20", [p["code"] for p in promos])
        h, _ = login("+77771234567")
        self.assertEqual(client.post("/api/promos/activate", json={"code": "summer20"}, headers=h).status_code, 201)
        self.assertEqual(client.put("/admin/api/promos/X1", json={"description": "нет скидки"}, headers=adm).status_code, 400)
        client.post("/admin/api/promos/SUMMER20/toggle", headers=adm)  # выключили
        self.assertEqual(client.post("/api/promos/activate", json={"code": "summer20"}, headers=login("+77779990000")[0]).status_code, 404)
        client.delete("/admin/api/promos/SUMMER20", headers=adm)
        self.assertNotIn("SUMMER20", [p["code"] for p in client.get("/admin/api/promos", headers=adm).json()])

    def test_driver_list_puts_pending_first(self):
        adm = admin_headers()
        make_driver("+77772223344")
        h, _ = login("+77775556677", "Серик", "driver")
        client.put("/api/driver/documents/id_card", data={"mode": "pdf"}, files={"pdf": PDF}, headers=h)
        client.put("/api/driver/documents/license", data={"mode": "pdf"}, files={"pdf": PDF}, headers=h)
        drivers = client.get("/admin/api/drivers", headers=adm).json()
        self.assertEqual([d["status"] for d in drivers], ["on_review", "approved"])
        only = client.get("/admin/api/drivers", params={"status": "approved"}, headers=adm).json()
        self.assertEqual(len(only), 1)


if __name__ == "__main__":
    unittest.main()
