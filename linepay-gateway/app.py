import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from collections import defaultdict, deque
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

import requests
from flask import Flask, jsonify, redirect, request


CHANNEL_ID = os.environ.get("LINEPAY_CHANNEL_ID", "").strip()
CHANNEL_SECRET = os.environ.get("LINEPAY_CHANNEL_SECRET", "").strip()
API_BASE = os.environ.get("LINEPAY_API_BASE", "https://api-pay.line.me").rstrip("/")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://pay-api.apricostudio.shop").rstrip("/")
FRONTEND_URL = os.environ.get(
    "FRONTEND_URL", "https://ptgaminglife.github.io/Aistudiopage/enroll.html"
)
ALLOWED_ORIGIN = "https://ptgaminglife.github.io"
DB_PATH = Path(os.environ.get("LINEPAY_DB_PATH", "/var/lib/linepay-gateway/orders.db"))
FACIALMONITOR_CHECKOUT_SECRET = os.environ.get(
    "FACIALMONITOR_CHECKOUT_SECRET", ""
).strip()
FACIALMONITOR_FULFILL_URL = os.environ.get(
    "FACIALMONITOR_FULFILL_URL",
    "https://wcemkmwrlvijxxwybrgs.supabase.co/functions/v1/payment-fulfill",
).strip()
FACIALMONITOR_PRODUCTS = {
    # 舊商品保留，讓部署前已建立但尚未完成入帳的訂單仍可重試。
    "facial-scan-single": {
        "amount": 60,
        "credits": 1,
        "name": "面舌診檢測 1 次",
    },
    "facial-scan-annual": {
        "amount": 1680,
        "credits": 12,
        "name": "年費健康管理方案・每月檢測＋專業健康管理師建議與報告",
    },
}

PLANS = {
    "earlybird": {"amount": 8800, "label": "早鳥價"},
    "regular": {"amount": 24000, "label": "單價"},
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

_requests_by_ip = defaultdict(deque)


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                transaction_id TEXT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT NOT NULL,
                plan TEXT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS facialmonitor_orders (
                order_id TEXT PRIMARY KEY,
                transaction_id TEXT UNIQUE,
                sb_user_id TEXT NOT NULL,
                line_user_id TEXT NOT NULL,
                product_code TEXT NOT NULL DEFAULT 'facial-scan-single',
                amount INTEGER NOT NULL,
                credits INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(facialmonitor_orders)")
        }
        if "product_code" not in columns:
            # SQLite 不允許 ALTER COLUMN；加欄位並給舊訂單安全的舊商品預設值。
            conn.execute(
                "ALTER TABLE facialmonitor_orders "
                "ADD COLUMN product_code TEXT NOT NULL DEFAULT 'facial-scan-single'"
            )
        conn.commit()


def db_execute(sql, params=()):
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(sql, params)
        conn.commit()


def db_one(sql, params=()):
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchone()


def signature(uri, body, nonce):
    message = CHANNEL_SECRET + uri + body + nonce
    digest = hmac.new(
        CHANNEL_SECRET.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def linepay_post(uri, payload, timeout):
    if not CHANNEL_ID or not CHANNEL_SECRET:
        raise RuntimeError("LINE Pay credentials are not configured")

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    nonce = str(uuid.uuid4())
    headers = {
        "Content-Type": "application/json",
        "X-LINE-ChannelId": CHANNEL_ID,
        "X-LINE-Authorization-Nonce": nonce,
        "X-LINE-Authorization": signature(uri, body, nonce),
    }
    response = requests.post(API_BASE + uri, data=body.encode("utf-8"), headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


def frontend_redirect(status):
    separator = "&" if "?" in FRONTEND_URL else "?"
    return redirect(FRONTEND_URL + separator + urlencode({"pay": status}), code=303)


def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",", 1)[0].strip() or request.remote_addr or "unknown"


def rate_limited(ip):
    now = time.time()
    window = _requests_by_ip[ip]
    while window and window[0] < now - 600:
        window.popleft()
    if len(window) >= 10:
        return True
    window.append(now)
    return False


def clean_text(value, max_length):
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_length]


def checkout_signature(user_id, line_user_id, expires, product_code=None):
    # 舊連結沒有商品碼，維持原簽章格式並只允許購買舊的單次商品。
    payload = f"{user_id}\n{line_user_id}\n{expires}"
    if product_code:
        payload += f"\n{product_code}"
    digest = hmac.new(
        FACIALMONITOR_CHECKOUT_SECRET.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def valid_checkout(user_id, line_user_id, expires, product_code, supplied_signature):
    if not FACIALMONITOR_CHECKOUT_SECRET or not supplied_signature:
        return False
    try:
        uuid.UUID(user_id)
        expires_int = int(expires)
    except (ValueError, TypeError):
        return False
    now = int(time.time())
    if expires_int < now or expires_int > now + 3600:
        return False
    if not line_user_id.startswith("U") or len(line_user_id) > 80:
        return False
    if product_code not in FACIALMONITOR_PRODUCTS:
        return False
    expected = checkout_signature(
        user_id,
        line_user_id,
        expires_int,
        product_code if product_code != "facial-scan-single" else None,
    )
    return hmac.compare_digest(expected, supplied_signature)


def facialmonitor_page(title, message, success=False, status=200):
    color = "#22C1C3" if success else "#D9534F"
    icon = "✓" if success else "!"
    html = f"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
body{{margin:0;background:#f4f8f8;color:#0d5c63;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}}
main{{max-width:420px;margin:14vh auto;padding:32px 24px;text-align:center}}
.icon{{width:72px;height:72px;margin:0 auto 22px;border-radius:50%;display:grid;place-items:center;background:{color};color:white;font-size:42px;font-weight:700}}
h1{{font-size:25px}}p{{font-size:17px;line-height:1.7;color:#41565f}}
.return-button{{display:block;box-sizing:border-box;margin-top:22px;width:100%;padding:15px;border-radius:12px;background:#0d5c63;color:white;font-size:17px;text-decoration:none}}
</style>
</head>
<body><main><div class="icon">{icon}</div><h1>{title}</h1><p>{message}</p>
<a class="return-button" href="https://lin.ee/uwmOjc0" target="_top">返回 LINE 官方帳號</a></main></body></html>"""
    return html, status, {"Content-Type": "text/html; charset=utf-8"}


def fulfill_facialmonitor_order(order):
    try:
        response = requests.post(
            FACIALMONITOR_FULFILL_URL,
            json={
                "orderId": order["order_id"],
                "transactionId": order["transaction_id"],
                "userId": order["sb_user_id"],
                "lineUserId": order["line_user_id"],
                "productCode": order["product_code"],
                "amount": order["amount"],
                "credits": order["credits"],
            },
            headers={
                "Content-Type": "application/json",
                "X-Checkout-Secret": FACIALMONITOR_CHECKOUT_SECRET,
            },
            timeout=30,
        )
        response.raise_for_status()
        return bool(response.json().get("ok"))
    except Exception:
        app.logger.exception(
            "Facialmonitor fulfillment failed for order %s", order["order_id"]
        )
        return False


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin")
    if origin == ALLOWED_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/health")
def health():
    return jsonify(ok=True, service="linepay-gateway")


@app.route("/api/payments/request", methods=["OPTIONS"])
def payment_options():
    return ("", 204)


@app.post("/api/payments/request")
def payment_request():
    if request.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
        return jsonify(error="不允許的網站來源"), 403
    if rate_limited(client_ip()):
        return jsonify(error="嘗試次數過多，請稍後再試"), 429

    data = request.get_json(silent=True) or {}
    plan_key = clean_text(data.get("plan"), 20)
    plan = PLANS.get(plan_key)
    name = clean_text(data.get("name"), 80)
    phone = clean_text(data.get("phone"), 30)
    email = clean_text(data.get("email"), 160)
    if not plan or not name or not phone or "@" not in email:
        return jsonify(error="報名資料不完整"), 400

    order_id = f"AI{int(time.time())}{secrets.token_hex(4)}"
    now = int(time.time())
    db_execute(
        """INSERT INTO orders
           (order_id, name, phone, email, plan, amount, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'created', ?, ?)""",
        (order_id, name, phone, email, plan_key, plan["amount"], now, now),
    )

    payload = {
        "amount": plan["amount"],
        "currency": "TWD",
        "orderId": order_id,
        "packages": [
            {
                "id": order_id,
                "amount": plan["amount"],
                "name": "Aprico AI Studio",
                "products": [
                    {
                        "name": f"AI 變現課・{plan['label']}",
                        "quantity": 1,
                        "price": plan["amount"],
                    }
                ],
            }
        ],
        "redirectUrls": {
            "confirmUrl": f"{PUBLIC_BASE_URL}/api/payments/confirm",
            "cancelUrl": f"{PUBLIC_BASE_URL}/api/payments/cancel?orderId={order_id}",
        },
    }

    try:
        result = linepay_post("/v4/payments/request", payload, timeout=45)
    except Exception:
        app.logger.exception("LINE Pay payment request failed for order %s", order_id)
        db_execute(
            "UPDATE orders SET status='request_error', updated_at=? WHERE order_id=?",
            (int(time.time()), order_id),
        )
        return jsonify(error="付款服務暫時無法使用，請稍後再試"), 502

    if result.get("returnCode") != "0000" or not result.get("info"):
        code = str(result.get("returnCode", "unknown"))
        app.logger.warning("LINE Pay rejected order %s with code %s", order_id, code)
        db_execute(
            "UPDATE orders SET status=?, updated_at=? WHERE order_id=?",
            ("rejected_" + code, int(time.time()), order_id),
        )
        return jsonify(error=f"LINE Pay 無法建立付款（代碼 {code}）"), 502

    info = result["info"]
    transaction_id = str(info.get("transactionId", ""))
    payment_urls = info.get("paymentUrl") or {}
    payment_url_web = payment_urls.get("web")
    payment_url_app = payment_urls.get("app")
    if not transaction_id or not payment_url_web:
        return jsonify(error="LINE Pay 回傳資料不完整"), 502

    db_execute(
        "UPDATE orders SET transaction_id=?, status='reserved', updated_at=? WHERE order_id=?",
        (transaction_id, int(time.time()), order_id),
    )
    return jsonify(
        paymentUrl=payment_url_web,
        paymentUrlWeb=payment_url_web,
        paymentUrlApp=payment_url_app,
    )


@app.get("/api/payments/confirm")
def payment_confirm():
    transaction_id = clean_text(request.args.get("transactionId"), 32)
    order_id = clean_text(request.args.get("orderId"), 80)
    if not transaction_id or not order_id:
        return frontend_redirect("failed")

    order = db_one("SELECT * FROM orders WHERE order_id=?", (order_id,))
    if not order or order["transaction_id"] != transaction_id:
        app.logger.warning("Invalid confirmation parameters for order %s", order_id)
        return frontend_redirect("failed")
    if order["status"] == "paid":
        return frontend_redirect("success")

    uri = f"/v4/payments/{transaction_id}/confirm"
    payload = {"amount": order["amount"], "currency": "TWD"}
    try:
        result = linepay_post(uri, payload, timeout=50)
    except Exception:
        app.logger.exception("LINE Pay confirmation failed for order %s", order_id)
        return frontend_redirect("failed")

    if result.get("returnCode") == "0000":
        db_execute(
            "UPDATE orders SET status='paid', updated_at=? WHERE order_id=?",
            (int(time.time()), order_id),
        )
        return frontend_redirect("success")

    code = str(result.get("returnCode", "unknown"))
    db_execute(
        "UPDATE orders SET status=?, updated_at=? WHERE order_id=?",
        ("confirm_error_" + code, int(time.time()), order_id),
    )
    return frontend_redirect("failed")


@app.get("/facialmonitor/start")
def facialmonitor_start():
    if rate_limited(client_ip()):
        return facialmonitor_page("請稍後再試", "操作次數過多，請稍候再重新點選「購買次數」。", status=429)

    user_id = clean_text(request.args.get("userId"), 36)
    line_user_id = clean_text(request.args.get("lineUserId"), 80)
    expires = clean_text(request.args.get("expires"), 12)
    product_code = clean_text(request.args.get("productCode"), 40)
    # 舊版 LINE 卡片沒有 productCode；舊簽章只對應 60 元／1 次。
    product_code = product_code or "facial-scan-single"
    supplied_signature = clean_text(request.args.get("signature"), 64)
    if not valid_checkout(
        user_id, line_user_id, expires, product_code, supplied_signature
    ):
        return facialmonitor_page("付款連結已失效", "請回到官方帳號，重新點選「購買次數」。", status=400)

    product = FACIALMONITOR_PRODUCTS[product_code]
    order_id = f"FM{int(time.time())}{secrets.token_hex(4)}"
    now = int(time.time())
    db_execute(
        """INSERT INTO facialmonitor_orders
           (order_id, sb_user_id, line_user_id, product_code, amount, credits,
            status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'created', ?, ?)""",
        (
            order_id, user_id, line_user_id, product_code, product["amount"],
            product["credits"], now, now,
        ),
    )

    payload = {
        "amount": product["amount"],
        "currency": "TWD",
        "orderId": order_id,
        "packages": [
            {
                "id": order_id,
                "amount": product["amount"],
                "name": "看見健康 AI",
                "products": [
                    {
                        "name": product["name"],
                        "quantity": 1,
                        "price": product["amount"],
                    }
                ],
            }
        ],
        "redirectUrls": {
            "confirmUrl": f"{PUBLIC_BASE_URL}/api/facialmonitor/payments/confirm",
            "cancelUrl": f"{PUBLIC_BASE_URL}/api/facialmonitor/payments/cancel?orderId={order_id}",
        },
    }

    try:
        result = linepay_post("/v4/payments/request", payload, timeout=45)
    except Exception:
        app.logger.exception("Facialmonitor LINE Pay request failed for %s", order_id)
        db_execute(
            "UPDATE facialmonitor_orders SET status='request_error', updated_at=? WHERE order_id=?",
            (int(time.time()), order_id),
        )
        return facialmonitor_page("暫時無法付款", "LINE Pay 服務忙碌中，請稍後再試。", status=502)

    if result.get("returnCode") != "0000" or not result.get("info"):
        code = str(result.get("returnCode", "unknown"))
        db_execute(
            "UPDATE facialmonitor_orders SET status=?, updated_at=? WHERE order_id=?",
            ("rejected_" + code, int(time.time()), order_id),
        )
        return facialmonitor_page("無法建立付款", f"LINE Pay 回覆代碼：{code}，請稍後再試。", status=502)

    info = result["info"]
    transaction_id = str(info.get("transactionId", ""))
    payment_urls = info.get("paymentUrl") or {}
    destination = payment_urls.get("app") or payment_urls.get("web")
    if not transaction_id or not destination:
        return facialmonitor_page("付款資料不完整", "請稍後重新操作。", status=502)

    db_execute(
        "UPDATE facialmonitor_orders SET transaction_id=?, status='reserved', updated_at=? WHERE order_id=?",
        (transaction_id, int(time.time()), order_id),
    )
    return redirect(destination, code=303)


@app.get("/api/facialmonitor/payments/confirm")
def facialmonitor_confirm():
    transaction_id = clean_text(request.args.get("transactionId"), 40)
    order_id = clean_text(request.args.get("orderId"), 48)
    order = db_one("SELECT * FROM facialmonitor_orders WHERE order_id=?", (order_id,))
    if not order or order["transaction_id"] != transaction_id:
        return facialmonitor_page("付款驗證失敗", "訂單資料不一致，請聯絡客服。", status=400)

    if order["status"] == "paid":
        return facialmonitor_page(
            "付款成功", f"{order['credits']} 次面舌診檢測已入帳。", success=True
        )

    if order["status"] != "paid_unfulfilled":
        uri = f"/v4/payments/{transaction_id}/confirm"
        payload = {"amount": order["amount"], "currency": "TWD"}
        try:
            result = linepay_post(uri, payload, timeout=50)
        except Exception:
            app.logger.exception("Facialmonitor confirmation failed for %s", order_id)
            return facialmonitor_page("付款確認中", "目前無法確認付款，請稍後重新開啟此頁或聯絡客服。", status=502)

        if result.get("returnCode") != "0000":
            code = str(result.get("returnCode", "unknown"))
            db_execute(
                "UPDATE facialmonitor_orders SET status=?, updated_at=? WHERE order_id=?",
                ("confirm_error_" + code, int(time.time()), order_id),
            )
            return facialmonitor_page("付款未完成", f"LINE Pay 回覆代碼：{code}。", status=502)

        db_execute(
            "UPDATE facialmonitor_orders SET status='paid_unfulfilled', updated_at=? WHERE order_id=?",
            (int(time.time()), order_id),
        )
        order = db_one("SELECT * FROM facialmonitor_orders WHERE order_id=?", (order_id,))

    if fulfill_facialmonitor_order(order):
        db_execute(
            "UPDATE facialmonitor_orders SET status='paid', updated_at=? WHERE order_id=?",
            (int(time.time()), order_id),
        )
        return facialmonitor_page(
            "付款成功",
            f"{order['credits']} 次面舌診檢測已自動入帳，可以回到 LINE 開始檢測。",
            success=True,
        )

    return facialmonitor_page(
        "付款成功，入帳處理中",
        "款項已收到，但檢測次數尚在同步。系統重試前請勿再次付款；如未入帳請聯絡客服並提供付款時間。",
        success=True,
        status=202,
    )


@app.get("/api/facialmonitor/payments/cancel")
def facialmonitor_cancel():
    order_id = clean_text(request.args.get("orderId"), 48)
    if order_id:
        db_execute(
            "UPDATE facialmonitor_orders SET status='canceled', updated_at=? "
            "WHERE order_id=? AND status NOT IN ('paid', 'paid_unfulfilled')",
            (int(time.time()), order_id),
        )
    return facialmonitor_page("已取消付款", "本次沒有扣款；需要時可回到 LINE 再次購買。")


@app.get("/api/payments/cancel")
def payment_cancel():
    order_id = clean_text(request.args.get("orderId"), 80)
    if order_id:
        db_execute(
            "UPDATE orders SET status='canceled', updated_at=? WHERE order_id=? AND status!='paid'",
            (int(time.time()), order_id),
        )
    return frontend_redirect("canceled")


init_db()
