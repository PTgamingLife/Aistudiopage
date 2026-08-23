import importlib.util
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


APP_PATH = Path(__file__).parents[1] / "linepay-gateway" / "app.py"


class FacialmonitorProductTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.tempdir.name) / "orders.db"

        # 模擬正式環境升級前的資料表：沒有 product_code。
        with closing(sqlite3.connect(cls.db_path)) as conn:
            conn.execute(
                """CREATE TABLE facialmonitor_orders (
                    order_id TEXT PRIMARY KEY,
                    transaction_id TEXT UNIQUE,
                    sb_user_id TEXT NOT NULL,
                    line_user_id TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    credits INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )"""
            )
            conn.execute(
                """INSERT INTO facialmonitor_orders
                   VALUES ('FMlegacy000001', 'tx-old', ?, 'Uold', 60, 1,
                           'paid_unfulfilled', 1, 1)""",
                ("00000000-0000-4000-8000-000000000001",),
            )
            conn.commit()

        os.environ["LINEPAY_DB_PATH"] = str(cls.db_path)
        os.environ["FACIALMONITOR_CHECKOUT_SECRET"] = "test-checkout-secret"
        spec = importlib.util.spec_from_file_location("linepay_gateway_app", APP_PATH)
        cls.gateway = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gateway)
        cls.client = cls.gateway.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.tempdir.cleanup()

    def test_old_orders_are_migrated_as_single_product(self):
        order = self.gateway.db_one(
            "SELECT * FROM facialmonitor_orders WHERE order_id='FMlegacy000001'"
        )
        self.assertEqual(order["product_code"], "facial-scan-single")
        self.assertEqual(order["amount"], 60)
        self.assertEqual(order["credits"], 1)

    def test_new_checkout_is_fixed_to_annual_product(self):
        user_id = "00000000-0000-4000-8000-000000000002"
        line_user_id = "Uannual"
        expires = int(time.time()) + 300
        product_code = "facial-scan-annual"
        signature = self.gateway.checkout_signature(
            user_id, line_user_id, expires, product_code
        )
        captured = {}

        def fake_linepay_post(uri, payload, timeout):
            captured.update(payload)
            return {
                "returnCode": "0000",
                "info": {
                    "transactionId": "tx-annual",
                    "paymentUrl": {"web": "https://example.test/pay"},
                },
            }

        with patch.object(self.gateway, "linepay_post", side_effect=fake_linepay_post):
            response = self.client.get(
                "/facialmonitor/start",
                query_string={
                    "userId": user_id,
                    "lineUserId": line_user_id,
                    "expires": str(expires),
                    "productCode": product_code,
                    "signature": signature,
                },
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(captured["amount"], 1680)
        self.assertEqual(captured["packages"][0]["amount"], 1680)
        self.assertEqual(captured["packages"][0]["products"][0]["price"], 1680)
        order = self.gateway.db_one(
            "SELECT * FROM facialmonitor_orders WHERE transaction_id='tx-annual'"
        )
        self.assertEqual(order["product_code"], "facial-scan-annual")
        self.assertEqual(order["amount"], 1680)
        self.assertEqual(order["credits"], 12)

    def test_product_code_cannot_be_changed_after_signing(self):
        user_id = "00000000-0000-4000-8000-000000000003"
        line_user_id = "Utampered"
        expires = int(time.time()) + 300
        legacy_signature = self.gateway.checkout_signature(
            user_id, line_user_id, expires
        )

        response = self.client.get(
            "/facialmonitor/start",
            query_string={
                "userId": user_id,
                "lineUserId": line_user_id,
                "expires": str(expires),
                "productCode": "facial-scan-annual",
                "signature": legacy_signature,
            },
        )

        self.assertEqual(response.status_code, 400)
        order = self.gateway.db_one(
            "SELECT * FROM facialmonitor_orders WHERE line_user_id=?",
            (line_user_id,),
        )
        self.assertIsNone(order)

    def test_fulfillment_uses_product_stored_on_order(self):
        order = self.gateway.db_one(
            "SELECT * FROM facialmonitor_orders WHERE order_id='FMlegacy000001'"
        )

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"ok": True}

        with patch.object(self.gateway.requests, "post", return_value=Response()) as post:
            self.assertTrue(self.gateway.fulfill_facialmonitor_order(order))

        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["productCode"], "facial-scan-single")
        self.assertEqual(payload["amount"], 60)
        self.assertEqual(payload["credits"], 1)


if __name__ == "__main__":
    unittest.main()
