#!/usr/bin/env python3
"""产生 GitHub Pages 输出目录 dashboard/:写入 data.json,并把 src/web 的前端源同步过去。

内容:
  - Bitfinex 帐户状态(与本机仪表板相同,重用 dashboard.summary)
  - bot_run.log:这一轮机器人的输出(由 workflow 产生)
  - 既有执行纪录(先读本地 dashboard/data.json,没有则从线上看板抓;保留最近 MAX_RUNS 笔)
  - config.json:让仪表板的设定页显示机器人实际在跑的参数
  - DASHBOARD_PASSWORD 的 PBKDF2 杂凑,供设定页比对密码

注意:这份档案是**明文**的,任何人打开 GitHub Pages 都看得到余额与收益。
这是刻意的选择(看板公开、只有设定区要密码)。若要改回加密,见 README。

密码杂凑用 PBKDF2-HMAC-SHA256(300k 次)+ 随机 salt。杂凑是公开的,所以
DASHBOARD_PASSWORD 必须够长够乱(默认产生 20 字符随机字符串),否则会被离线暴力破解。
而且这道检查只在浏览器端执行,挡不住懂 DevTools 的人 —— 真正的写入权限
一律来自 GitHub 登入,设定页本身不会、也不能改动 repo。

环境变数:BFX_API_KEY / BFX_API_SECRET / DASHBOARD_PASSWORD / BOT_EXIT / DRY_RUN
可选:PAGES_DATA_URL(线上看板 data.json 地址,用来接续执行纪录)
"""
from __future__ import annotations

import base64
import json
import shutil
import os
import sys
import time

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from lending.bfx import Bitfinex, SCRIPT_DIR, load_dotenv
from lending.dashboard import summary

# 本机 / Actions 产出目录(已 gitignore;由 Actions 上传为 Pages artifact,不再提交进仓库)
DASHBOARD = SCRIPT_DIR / "dashboard"
WEB_SRC = SCRIPT_DIR / "src" / "web"
DATA_PATH = DASHBOARD / "data.json"
LEGACY_ENC = DASHBOARD / "data.enc"
LOG_PATH = SCRIPT_DIR / "bot_run.log"
DEFAULT_PAGES_DATA_URL = "https://xifeng008.github.io/bitfinex-lending-bot/data.json"
PBKDF2_ITERS = 300_000
MAX_RUNS = 50
MAX_LOG_CHARS = 8000


def password_digest(password: str) -> dict:
    """给设定页比对用的密码杂凑(salt 每次发布都换新的)。"""
    salt = os.urandom(16)
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITERS)
    return {
        "salt": base64.b64encode(salt).decode(),
        "iters": PBKDF2_ITERS,
        "hash": base64.b64encode(kdf.derive(password.encode())).decode(),
    }


def sync_pages_assets() -> None:
    """把 src/web 前端源复制到 dashboard/(Pages 输出)。只同步静态页,绝不改 data.json。"""
    if not WEB_SRC.is_dir():
        return
    DASHBOARD.mkdir(exist_ok=True)
    for src in WEB_SRC.rglob("*"):
        if not src.is_file() or src.name == "data.json":
            continue
        dest = DASHBOARD / src.relative_to(WEB_SRC)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)


def load_previous_payload() -> dict:
    """读取上一版看板 payload:优先本地 dashboard/data.json,否则抓线上看板。"""
    if DATA_PATH.exists():
        try:
            return json.loads(DATA_PATH.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 — 档案损毁就改抓线上
            print(f"读不到本地执行纪录,改从线上看板抓: {exc}")
    url = os.environ.get("PAGES_DATA_URL", DEFAULT_PAGES_DATA_URL).strip()
    if not url:
        return {}
    try:
        resp = requests.get(url, timeout=30)
        if resp.ok:
            return resp.json()
        print(f"线上看板 data.json HTTP {resp.status_code},重新开始执行纪录")
    except Exception as exc:  # noqa: BLE001
        print(f"抓取线上看板失败,重新开始执行纪录: {exc}")
    return {}


def previous_runs() -> list[dict]:
    return load_previous_payload().get("runs", []) or []


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(SCRIPT_DIR / ".env")

    password = os.environ.get("DASHBOARD_PASSWORD", "").strip().lstrip("﻿")
    key = os.environ.get("BFX_API_KEY", "")
    secret = os.environ.get("BFX_API_SECRET", "")
    if not key or not secret:
        print("错误: 缺少 BFX_API_KEY / BFX_API_SECRET")
        return 1

    runs = previous_runs()
    if LOG_PATH.exists():
        runs.insert(0, {
            "ts_ms": int(time.time() * 1000),
            "ok": os.environ.get("BOT_EXIT", "0") == "0",
            "dry_run": os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes"),
            "log": LOG_PATH.read_text(encoding="utf-8-sig", errors="replace")[-MAX_LOG_CHARS:],
        })
        runs = runs[:MAX_RUNS]

    config = json.loads((SCRIPT_DIR / "config.json").read_text(encoding="utf-8"))
    client = Bitfinex(key, secret)
    currencies: dict[str, dict] = {}
    for ccy, cfg in config.get("currencies", {}).items():
        if not cfg.get("enabled"):
            continue
        try:
            currencies[ccy] = summary(client, ccy)
        except Exception as exc:  # noqa: BLE001
            currencies[ccy] = {"error": str(exc)}

    payload = {
        "generated_ms": int(time.time() * 1000),
        "currencies": currencies,
        "runs": runs,
        "config": config,
    }
    if password:
        payload["password"] = password_digest(password)
    else:
        print("警告: 未设定 DASHBOARD_PASSWORD,设定页将无法解锁")

    DASHBOARD.mkdir(exist_ok=True)
    sync_pages_assets()
    DATA_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if LEGACY_ENC.exists():  # 旧的加密档已不再使用
        LEGACY_ENC.unlink()
        print(f"已移除旧的 {LEGACY_ENC.name}")
    print(f"已写入 {DATA_PATH}(币别: {', '.join(currencies) or '无'},执行纪录 {len(runs)} 笔)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
