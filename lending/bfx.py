#!/usr/bin/env python3
"""Bitfinex REST 客户端与字段常量。

只负责签名请求与共享常量;挂单策略在 pricing.py,编排在 bot.py。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import requests

API_BASE = "https://api.bitfinex.com"
# 仓库根目录(config.json / docs / web 都在这里;本文件在 lending/ 下)
REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = REPO_ROOT  # 兼容旧名
MAX_PERIOD_DAYS = 7          # 流动性红线:任何挂单天期都不得超过一周
MIN_PERIOD_DAYS = 2          # Bitfinex 最短放贷天期
TRADES_LIMIT = 10000         # 公开成交端点单次最多回传笔数

# funding ticker 栏位索引 (https://docs.bitfinex.com/reference/rest-public-ticker)
T_FRR, T_BID, T_ASK = 0, 1, 4
# 公开 funding 成交栏位索引 (https://docs.bitfinex.com/reference/rest-public-trades)
PT_MTS, PT_AMOUNT, PT_RATE, PT_PERIOD = 1, 2, 3, 4
# funding offer 栏位索引 (https://docs.bitfinex.com/reference/rest-auth-funding-offers)
O_ID, O_MTS_CREATED, O_AMOUNT, O_RATE, O_PERIOD = 0, 2, 4, 14, 15
# wallet 栏位索引 (https://docs.bitfinex.com/reference/rest-auth-wallets)
W_TYPE, W_CURRENCY, W_BALANCE, W_AVAILABLE = 0, 1, 2, 4
# funding credit/loan 栏位索引 (https://docs.bitfinex.com/reference/rest-auth-funding-credits)
C_ID, C_AMOUNT, C_RATE, C_PERIOD, C_RENEW = 0, 5, 11, 12, 18

def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()) + f" | {msg}", flush=True)


def load_dotenv(path: Path) -> None:
    """读取 .env(本机测试用),已存在的环境变量不覆盖。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


class Bitfinex:
    def __init__(self, key: str, secret: str):
        # 环境变量/Secrets 有时会混入 BOM 或空白,一律清掉
        self.key = key.strip().lstrip("﻿")
        self.secret = secret.strip().lstrip("﻿").encode()
        self.session = requests.Session()
        self._last_nonce = 0

    def _nonce(self) -> str:
        nonce = int(time.time() * 1_000_000)
        if nonce <= self._last_nonce:
            nonce = self._last_nonce + 1
        self._last_nonce = nonce
        return str(nonce)

    def public(self, path: str):
        r = self.session.get(f"{API_BASE}/v2/{path}", timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"GET {path} -> HTTP {r.status_code}: {r.text}")
        return r.json()

    def auth(self, path: str, body: dict | None = None):
        raw = json.dumps(body or {})
        nonce = self._nonce()
        payload = f"/api/v2/{path}{nonce}{raw}"
        sig = hmac.new(self.secret, payload.encode(), hashlib.sha384).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "bfx-nonce": nonce,
            "bfx-apikey": self.key,
            "bfx-signature": sig,
        }
        r = self.session.post(f"{API_BASE}/v2/{path}", data=raw, headers=headers, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"POST {path} -> HTTP {r.status_code}: {r.text}")
        return r.json()

