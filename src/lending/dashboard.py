#!/usr/bin/env python3
"""本机收益仪表板:即时显示 Bitfinex 放贷成交状况与利润。

用法:
    PYTHONPATH=src python -m lending.dashboard   # 启动后自动打开 http://localhost:8899

需要 .env(或环境变量)里的 BFX_API_KEY / BFX_API_SECRET,读取权限即可。
数据直接从 Bitfinex API 取得,不经过任何第三方服务器。
"""
from __future__ import annotations

from pathlib import Path

import json
import threading
import time
import webbrowser
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from lending.bfx import Bitfinex, SCRIPT_DIR, load_dotenv
from lending.bfx import (
    O_AMOUNT, O_MTS_CREATED, O_PERIOD, O_RATE,
    W_AVAILABLE, W_BALANCE, W_CURRENCY, W_TYPE,
)

PORT = 8899

# funding credit/loan 栏位索引 (https://docs.bitfinex.com/reference/rest-auth-funding-credits)
C_AMOUNT, C_RATE, C_PERIOD, C_MTS_OPENING = 5, 11, 12, 13
# ledger 栏位索引 (https://docs.bitfinex.com/reference/rest-auth-ledgers)
L_MTS, L_AMOUNT, L_DESCRIPTION = 3, 5, 8
LEDGER_CATEGORY_FUNDING_PAYMENT = 28


def day_str(ms: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def position_row(entry: list, used: bool) -> dict:
    rate = float(entry[C_RATE] or 0)
    period = int(entry[C_PERIOD] or 0)
    opened = entry[C_MTS_OPENING] or 0
    return {
        "amount": float(entry[C_AMOUNT] or 0),
        "rate_pct": rate * 100,
        "apr_pct": rate * 36500,
        "period": period,
        "opened_ms": opened,
        "expires_ms": opened + period * 86_400_000 if opened else None,
        "used": used,
    }


def funding_payments(client: Bitfinex, currency: str) -> list:
    ledgers = client.auth(f"auth/r/ledgers/{currency}/hist",
                          {"category": LEDGER_CATEGORY_FUNDING_PAYMENT, "limit": 2500})
    if ledgers:
        return ledgers
    # 保险起见:类别筛选没结果时,改抓全部再用描述过滤
    everything = client.auth(f"auth/r/ledgers/{currency}/hist", {"limit": 2500})
    return [l for l in everything
            if l[L_DESCRIPTION] and "funding payment" in l[L_DESCRIPTION].lower()]


def summary(client: Bitfinex, currency: str) -> dict:
    symbol = f"f{currency}"

    balance = available = 0.0
    for w in client.auth("auth/r/wallets"):
        if w[W_TYPE] == "funding" and w[W_CURRENCY] == currency:
            balance = float(w[W_BALANCE] or 0)
            available = float(w[W_AVAILABLE] or 0)

    offers = [{
        "amount": float(o[O_AMOUNT] or 0),
        "rate_pct": float(o[O_RATE] or 0) * 100,
        "apr_pct": float(o[O_RATE] or 0) * 36500,
        "period": int(o[O_PERIOD] or 0),
        "created_ms": o[O_MTS_CREATED],
    } for o in client.auth(f"auth/r/funding/offers/{symbol}")]

    lent = [position_row(c, used=True) for c in client.auth(f"auth/r/funding/credits/{symbol}")]
    lent += [position_row(l, used=False) for l in client.auth(f"auth/r/funding/loans/{symbol}")]
    lent.sort(key=lambda p: p["rate_pct"], reverse=True)
    lent_total = sum(p["amount"] for p in lent)
    weighted_rate = (sum(p["rate_pct"] * p["amount"] for p in lent) / lent_total) if lent_total else 0.0

    # Bitfinex 放贷利息入账(category 28)通常已是「实领」净额。
    # 平台费一般不会再单独给一行 ledger,因此默认按公开 15% 费率反推账面毛利息与服务费,
    # 并标记 fee_estimated=true。若日后抓到真实费用行,可改 fee_mode。
    FEE_PCT = 0.15
    KEEP_PCT = 1.0 - FEE_PCT

    daily = defaultdict(float)
    for entry in funding_payments(client, currency):
        daily[day_str(entry[L_MTS])] += float(entry[L_AMOUNT] or 0)

    now = time.time() * 1000
    today = day_str(now)
    cutoff7 = day_str(now - 7 * 86_400_000)
    cutoff30 = day_str(now - 30 * 86_400_000)
    sum7 = sum(v for d, v in daily.items() if d > cutoff7)
    sum30 = sum(v for d, v in daily.items() if d > cutoff30)
    chart_days = sorted(daily)[-60:]
    window_total = sum(daily.values())
    window_days = max(len(chart_days), 1)
    # 窗口实领年化:用「实际有记录的天数」与「当前在贷本金」,避免假装 30 天
    window_apr_pct = (
        (window_total / window_days) * 365 / lent_total * 100
        if lent_total and window_total else 0.0
    )
    daily_rows = []
    for d in chart_days:
        net = float(daily[d])
        gross = net / KEEP_PCT if KEEP_PCT else net
        fee = gross - net
        daily_rows.append({
            "date": d,
            "amount": net,          # 兼容旧字段 = 实领
            "net": net,
            "gross": gross,
            "fee": fee,
            "fee_estimated": True,
        })
    gross_total = window_total / KEEP_PCT if KEEP_PCT else window_total
    fee_total = gross_total - window_total

    return {
        "currency": currency,
        "balance": balance,
        "available": available,
        "lent": {"total": lent_total, "weighted_rate_pct": weighted_rate,
                 "apr_pct": weighted_rate * 365, "items": lent},
        "offers": offers,
        "earnings": {
            "today": daily.get(today, 0.0),
            "d7": sum7,
            "d30": sum30,
            "window_total": window_total,
            "net_total": window_total,
            "gross_total": gross_total,
            "fee_total": fee_total,
            "fee_mode": "estimated_15pct",
            "fee_note": "服务费按 Bitfinex 标准 15% 平台费从实领反推(估算),非单独账本费用行",
            "window_days": len(chart_days),
            "window_apr_pct": window_apr_pct,
            "est_apr_pct": (sum30 / 30 * 365 / balance * 100) if balance else 0.0,
            "daily": daily_rows,
        },
    }


class Handler(BaseHTTPRequestHandler):
    client: Bitfinex
    currencies: list[str]

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        try:
            if url.path == "/":
                self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8")
            elif url.path == "/api/config":
                self._json(200, {"currencies": self.currencies})
            elif url.path == "/api/summary":
                ccy = parse_qs(url.query).get("ccy", [self.currencies[0]])[0]
                self._json(200, summary(self.client, ccy))
            else:
                self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": str(exc)})

    def log_message(self, *args) -> None:  # 安静模式
        pass


def _load_index_html() -> str:
    return (Path(__file__).resolve().parent / "dashboard.html").read_text(encoding="utf-8")


INDEX_HTML = _load_index_html()


def main() -> int:
    import os
    import sys

    load_dotenv(SCRIPT_DIR / ".env")
    key = os.environ.get("BFX_API_KEY", "")
    secret = os.environ.get("BFX_API_SECRET", "")
    if not key or not secret:
        print("错误: 请在 .env 或环境变量设定 BFX_API_KEY / BFX_API_SECRET")
        return 1

    config = json.loads((SCRIPT_DIR / "config.json").read_text(encoding="utf-8"))
    Handler.client = Bitfinex(key, secret)
    Handler.currencies = list(config.get("currencies", {}))

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"仪表板已启动: {url} (Ctrl+C 结束)")
    threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
