# Facialmonitor 年費商品：Lightsail 安全部署

這份流程讓舊的 `facial-scan-single / NT$60 / 1 次` 與新的
`facial-scan-annual / NT$1,680 / 12 次（每月一次＋專業健康管理師建議與報告）` 安全並存。

## 上線順序

1. 先在 Supabase 套用商品白名單 migration，並部署新版 `payment-fulfill`。
   此版本必須同時接受 single 與 annual。
2. 合併本專案 PR，依下列指令部署 Lightsail。此時舊 LINE 卡片仍只會建立 single。
3. 最後部署新版 `line-webhook`。從這一刻起，新簽發的付款連結才會建立 annual。
4. 完成一筆不扣款的訂單建立檢查後，再開放正式購買。

商品碼已納入 HMAC 簽章。沒有 `productCode` 的舊連結只會建立 single；
annual 必須帶有由 `line-webhook` 簽發的新簽章，使用者不能自行改商品。

## 部署前檢查

登入 Lightsail 的瀏覽器 SSH 或 SSH 終端後執行：

```bash
set -euo pipefail
sudo systemctl is-active linepay-gateway
curl --fail --silent --show-error https://pay-api.apricostudio.shop/health
sudo test -f /opt/linepay-gateway/app.py
sudo test -f /etc/linepay-gateway/linepay.env
```

不要輸出或複製 `linepay.env` 的內容。

## 備份與安裝

先把 `DEPLOY_COMMIT` 換成 Aistudiopage PR 合併後 main 的完整 commit SHA：

```bash
set -euo pipefail
DEPLOY_COMMIT="請填入合併後的完整_commit_SHA"
DEPLOY_TAG="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="/opt/linepay-gateway/backups/${DEPLOY_TAG}"
STAGED_APP="/tmp/linepay-gateway-app-${DEPLOY_TAG}.py"

sudo install -d -o linepay -g linepay -m 0750 "${BACKUP_DIR}"
sudo cp --preserve=mode,ownership,timestamps /opt/linepay-gateway/app.py "${BACKUP_DIR}/app.py"

sudo -u linepay /opt/linepay-gateway/venv/bin/python -c \
  "import sqlite3; s=sqlite3.connect('/var/lib/linepay-gateway/orders.db'); d=sqlite3.connect('${BACKUP_DIR}/orders.db'); s.backup(d); d.close(); s.close()"

curl --fail --location --silent --show-error \
  "https://raw.githubusercontent.com/PTgamingLife/Aistudiopage/${DEPLOY_COMMIT}/linepay-gateway/app.py" \
  --output "${STAGED_APP}"

/opt/linepay-gateway/venv/bin/python -m py_compile "${STAGED_APP}"
grep -q 'facial-scan-annual' "${STAGED_APP}"
grep -q 'facial-scan-single' "${STAGED_APP}"
grep -q 'product_code' "${STAGED_APP}"

sudo install -o linepay -g linepay -m 0644 "${STAGED_APP}" /opt/linepay-gateway/app.py
sudo systemctl restart linepay-gateway
sudo systemctl is-active linepay-gateway
curl --fail --silent --show-error https://pay-api.apricostudio.shop/health
```

## 部署後驗證

確認資料庫欄位已自動增加，且舊資料的預設商品仍為 single：

```bash
sudo -u linepay /opt/linepay-gateway/venv/bin/python -c \
  "import sqlite3; c=sqlite3.connect('/var/lib/linepay-gateway/orders.db'); print([r[1] for r in c.execute('pragma table_info(facialmonitor_orders)')]); print(c.execute(\"select product_code,count(*) from facialmonitor_orders group by product_code\").fetchall()); c.close()"

sudo journalctl -u linepay-gateway --since '-10 minutes' --no-pager
```

預期欄位包含 `product_code`。既有訂單會顯示 `facial-scan-single`；在新版
`line-webhook` 尚未部署前，不應出現新的 annual 訂單。

## 回滾

若健康檢查失敗，只回滾程式，不回滾 SQLite 資料庫；新增欄位是向後相容的，
回滾資料庫反而可能遺失部署後建立的訂單。

```bash
set -euo pipefail
BACKUP_DIR="/opt/linepay-gateway/backups/請填入部署時的_DEPLOY_TAG"
sudo install -o linepay -g linepay -m 0644 "${BACKUP_DIR}/app.py" /opt/linepay-gateway/app.py
sudo systemctl restart linepay-gateway
sudo systemctl is-active linepay-gateway
curl --fail --silent --show-error https://pay-api.apricostudio.shop/health
```
