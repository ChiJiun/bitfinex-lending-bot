#!/usr/bin/env python3
"""Bitfinex 绿叶放贷自动挂单机器人。

每一轮(单次或在 LOOP_MINUTES 内每隔 LOOP_INTERVAL_SECONDS 重复):
  1. 读取 config.json 与 API 金钥(环境变数 BFX_API_KEY / BFX_API_SECRET)
  2. 对每个启用的币别:
     a. 抓全市场最近几小时的实际成交,分别整理出 2 天期与 7 天期的成交利率分布
     b. 已挂未成交的单:依「挂了多久」把目标价从高分位往低分位递减,偏高就撤单重挂
     c. 读取 funding 钱包可用余额;零头不足最小挂单额时,撤回最新一笔挂单并入
     d. 新资金拆成多笔,每笔在 2 天期 / 7 天期两个市场中挑目标价较高的挂出
  3. 任一币别失败以非零状态码结束,让 GitHub Actions 显示红灯

挂单天期硬性上限 MAX_PERIOD_DAYS(7 天),config 设更大也会被压回来,确保资金流动性。
设 DRY_RUN=1 只会印出将执行的动作,不会真的下单/取消。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

API_BASE = "https://api.bitfinex.com"
SCRIPT_DIR = Path(__file__).resolve().parent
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

# 挂单「出生时间」与定价市场。撤单重挂会换新 ID,靠这张表让新单继承旧单的年龄,
# 递减定价才不会每次重挂都从最高分位重来。只存在内存里,长跑模式下跨轮有效。
OFFER_BORN: dict[int, float] = {}
OFFER_MARKET: dict[int, int] = {}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()) + f" | {msg}", flush=True)


def load_dotenv(path: Path) -> None:
    """读取 .env(本机测试用),已存在的环境变数不覆盖。"""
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
        # 环境变数/Secrets 有时会混入 BOM 或空白,一律清掉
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


# ----------------------------------------------------------------------------
# 纯函数:定价、拆单、天期。没有 I/O,方便回测与测试共用。
# ----------------------------------------------------------------------------
def clamp_period(days) -> int:
    """天期硬性限制在 [MIN_PERIOD_DAYS, MAX_PERIOD_DAYS],config 设错也不会锁仓超过一周。"""
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = MIN_PERIOD_DAYS
    return max(MIN_PERIOD_DAYS, min(MAX_PERIOD_DAYS, days))


def percentile(sorted_rates: list[float], q: float) -> float:
    """已排序利率序列的第 q 分位(每笔成交一票,不以金额加权,免得单笔巨量主导)。"""
    if not sorted_rates:
        return 0.0
    q = max(0.0, min(100.0, q))
    return sorted_rates[min(len(sorted_rates) - 1, int(len(sorted_rates) * q / 100))]


def group_rates(trades: list, periods: tuple[int, ...]) -> dict[int, list[float]]:
    """把公开成交依天期分组,回传 {天期: 已排序日利率%}。"""
    out: dict[int, list[float]] = {p: [] for p in periods}
    for t in trades:
        try:
            p = int(t[PT_PERIOD])
        except (TypeError, ValueError, IndexError):
            continue
        if p in out and t[PT_RATE]:
            out[p].append(abs(float(t[PT_RATE])) * 100)
    for p in out:
        out[p].sort()
    return out


def decayed_percentile(start_q: float, floor_q: float, decay_minutes: float, age_minutes: float) -> float:
    """挂单刚送出时用 start_q 分位,随年龄线性降到 floor_q;decay_minutes<=0 表示不递减。"""
    if decay_minutes <= 0 or age_minutes <= 0:
        return start_q
    return start_q - (start_q - floor_q) * min(1.0, age_minutes / decay_minutes)


def target_rate(rates: list[float], cfg: dict, age_minutes: float, rung: int = 0) -> float:
    """某市场(已排序成交利率)上,年龄 age_minutes、第 rung 层挂单的目标日利率%。"""
    q = decayed_percentile(float(cfg.get("start_percentile", 90)),
                           float(cfg.get("floor_percentile", 40)),
                           float(cfg.get("decay_minutes", 240)), age_minutes)
    q = min(99.0, q + rung * float(cfg.get("rung_spread_percentile", 0)))
    return max(percentile(rates, q), float(cfg.get("min_daily_rate_pct", 0.0)))


def split_amount(available: float, cfg: dict) -> list[float]:
    """把可用资金等分成多笔,每笔介于 [min_offer_size, max_offer_size],金额截到分为止。

    先用「资金 ÷ 最小额」决定笔数再等分,天然不会产生低于最小额的零头单;
    金额一律无条件舍去到 0.01,总和才不会因浮点尾差超过余额被交易所拒单。
    """
    min_size = float(cfg.get("min_offer_size", 150))
    max_size = float(cfg.get("max_offer_size", 0)) or None
    steps = max(1, int(cfg.get("num_ladder_steps", 4)))
    if available < min_size:
        return []
    n = min(steps, int(available // min_size))
    if max_size:
        n = max(n, math.ceil(available / max_size))
    n = max(1, min(n, int(available // min_size)))
    chunk = math.floor(available / n * 100) / 100
    return [chunk] * n if chunk >= min_size else []


def pick_period(rate_pct: float, market: int, spike_rate_pct: float, cfg: dict) -> int:
    """天期:7 天期市场成交的就是 7 天;2 天期市场的单,只有利率高到「近一周尖峰」才锁满上限。"""
    max_days = clamp_period(cfg.get("max_period_days", MAX_PERIOD_DAYS))
    if market >= MAX_PERIOD_DAYS:
        return min(max_days, clamp_period(market))
    if spike_rate_pct > 0 and rate_pct >= spike_rate_pct:
        return max_days
    return MIN_PERIOD_DAYS


def plan_new_offers(available: float, bands: dict[int, list[float]], spike_rate_pct: float,
                    cfg: dict) -> list[tuple[float, float, int, int]]:
    """新资金的挂单计划:[(金额, 日利率%, 天期, 定价市场), ...]。

    每一笔都在有成交纪录的市场中挑「目前目标价最高」的那个。7 天期市场通常比 2 天期
    高 15~70%,但不是每个时刻都有成交;没有的时候自然退回 2 天期。
    """
    plan = []
    for rung, amount in enumerate(split_amount(available, cfg)):
        best = None
        for market, rates in bands.items():
            if not rates:
                continue
            rate = target_rate(rates, cfg, 0.0, rung)
            if best is None or rate > best[0]:
                best = (rate, market)
        if best is None:
            break
        rate, market = best
        plan.append((amount, rate, pick_period(rate, market, spike_rate_pct, cfg), market))
    return plan


# ----------------------------------------------------------------------------
# 市场资料
# ----------------------------------------------------------------------------
def market_bands(client: Bitfinex, symbol: str, cfg: dict) -> dict[int, list[float]] | None:
    """最近 band_hours 小时内、各定价市场(天期)的实际成交利率分布。

    不能用 FRR(含过去锁仓的长天期高利单,系统性高于当下成交价,挂那里不会成交),
    也不能用订单簿最低报价(等于当全市场最便宜的钱)。只有「真的成交过的价」能用。
    取不到(HTTP 5xx/逾时、空资料、格式异常)时回传 None,由呼叫端沿用进程内上一份
    成交带,并跳过本轮向下重挂;绝不再退回订单簿最佳报价。
    """
    hours = float(cfg.get("band_hours", 4))
    periods = tuple(sorted({clamp_period(p) for p in cfg.get("markets", [2, 7])}))
    start = int(time.time() * 1000 - hours * 3_600_000)
    try:
        trades = client.public(f"trades/{symbol}/hist?limit={TRADES_LIMIT}&start={start}&sort=-1")
    except Exception as exc:  # noqa: BLE001 — 公开行情失败不该中断放贷,也不该砸到订单簿
        log(f"{symbol}: 取成交纪录失败,本轮不改用订单簿 — {exc}")
        return None
    if not isinstance(trades, list):
        log(f"{symbol}: 成交纪录格式异常({type(trades).__name__}),本轮不改用订单簿")
        return None
    bands = group_rates(trades, periods)
    if not any(bands.values()):
        log(f"{symbol}: 近 {hours:g} 小时无可用成交,本轮不改用订单簿")
        return None
    return bands


# 进程内上一份「真的成交过」的利率带。长跑模式下跨轮保留,成交 API 挂掉时用来定价,
# 并禁止本轮向下重挂,避免 Cloudflare 502 之类把挂单砸到订单簿最低价。
_BANDS_CACHE: dict[str, dict[int, list[float]]] = {}
_SPIKE_CACHE: dict[str, tuple[float, float]] = {}


def choose_pricing_bands(
    fresh: dict[int, list[float]] | None,
    cached: dict[int, list[float]] | None,
) -> tuple[dict[int, list[float]], str]:
    """挑选本轮定价用的成交带。

    回传 (bands, mode):
      - fresh: 本轮成交 API 成功,可依年龄递减重挂
      - cached: 成交暂时取不到,沿用进程内上一份;本轮不重挂既有挂单
      - none: 既无新资料也无缓存;本轮不重挂、也不依行情挂新单
    刻意没有订单簿退回路径。
    """
    if fresh is not None and any(fresh.values()):
        return fresh, "fresh"
    if cached is not None and any(cached.values()):
        return {p: list(r) for p, r in cached.items()}, "cached"
    return {}, "none"


def remember_bands(symbol: str, bands: dict[int, list[float]]) -> None:
    if any(bands.values()):
        _BANDS_CACHE[symbol] = {p: list(r) for p, r in bands.items()}


def spike_rate(client: Bitfinex, symbol: str, cfg: dict) -> float:
    """「近一周尖峰」门槛:过去 spike_lookback_hours 小时 2 天期每小时收盘价的第 spike_percentile 分位。

    2 天期挂单的利率一旦到这个水位,就把天期拉到上限(默认 7 天)锁住 ——
    回测显示尖峰过后 30 天的平均利率只有尖峰时的一半,早锁早赚。每 15 分钟更新一次即可。
    """
    q = float(cfg.get("spike_percentile", 90))
    if q >= 100:
        return 0.0
    cached = _SPIKE_CACHE.get(symbol)
    if cached and time.time() - cached[0] < 900:
        return cached[1]
    hours = int(cfg.get("spike_lookback_hours", 168))
    try:
        candles = client.public(f"candles/trade:1h:{symbol}:p2/hist?limit={min(hours, 10000)}")
        closes = sorted(float(c[2]) * 100 for c in candles if c[5])
        thr = percentile(closes, q) if closes else 0.0
    except Exception as exc:  # noqa: BLE001 — 拿不到就不锁仓
        log(f"{symbol}: 取 K 线失败,本轮不启用尖峰锁仓 — {exc}")
        thr = 0.0
    _SPIKE_CACHE[symbol] = (time.time(), thr)
    return thr


def deployed_amount(client: Bitfinex, symbol: str) -> float:
    """已投入放贷的总额:生息中的部位 + 还挂在市场上未成交的单。"""
    total = 0.0
    for kind in ("credits", "loans"):
        for pos in client.auth(f"auth/r/funding/{kind}/{symbol}"):
            total += abs(float(pos[C_AMOUNT] or 0))
    for offer in client.auth(f"auth/r/funding/offers/{symbol}"):
        total += abs(float(offer[O_AMOUNT] or 0))
    return total


def funding_available(client: Bitfinex, currency: str) -> float:
    for w in client.auth("auth/r/wallets"):
        if w[W_TYPE] == "funding" and w[W_CURRENCY] == currency:
            if w[W_AVAILABLE] is None:
                raise RuntimeError(f"{currency} funding 钱包没有回传可用余额")
            return float(w[W_AVAILABLE])
    return 0.0


# ----------------------------------------------------------------------------
# 下单
# ----------------------------------------------------------------------------
def submit_offer(client: Bitfinex, symbol: str, amount: float, rate_pct: float, period: int,
                 dry_run: bool, born_ms: float | None = None, market: int = 0) -> int | None:
    period = clamp_period(period)  # 最后一道防线:绝不送出超过一周的挂单
    rate = rate_pct / 100  # API 用小数日利率
    if dry_run:
        return None
    resp = client.auth("auth/w/funding/offer/submit", {
        "type": "LIMIT",
        "symbol": symbol,
        "amount": f"{amount:.6f}",
        "rate": f"{rate:.9f}",
        "period": period,
    })
    status, text = resp[6], resp[7]
    if status != "SUCCESS":
        raise RuntimeError(f"挂单失败: {status} — {text}")
    try:
        new_id = int(resp[4][0][O_ID])
    except (TypeError, IndexError, ValueError):
        new_id = None
    if new_id is not None:
        OFFER_BORN[new_id] = born_ms if born_ms is not None else time.time() * 1000
        if market:
            OFFER_MARKET[new_id] = market
    time.sleep(0.5)  # 避开 rate limit
    return new_id


def run_currency(client: Bitfinex, currency: str, cfg: dict, dry_run: bool,
                 paused: bool = False, verbose: bool = True) -> None:
    symbol = f"f{currency}"
    now_ms = time.time() * 1000
    offers = client.auth(f"auth/r/funding/offers/{symbol}")
    live_ids = {int(o[O_ID]) for o in offers}
    for table in (OFFER_BORN, OFFER_MARKET):  # 已成交/已取消的单不必再记
        for oid in [k for k in table if k not in live_ids]:
            table.pop(oid, None)

    # 暂停:只收回未成交挂单,不挂新单
    if paused:
        for offer in offers:
            log(f"{currency}: 取消挂单 #{offer[O_ID]} — {float(offer[O_AMOUNT]):.2f} @ "
                f"{float(offer[O_RATE]) * 100:.4f}%/日,暂停中,收回未成交挂单")
            if not dry_run:
                client.auth("auth/w/funding/offer/cancel", {"id": offer[O_ID]})
        log(f"{currency}: ⏸ 挂单已暂停 — 本轮收回 {len(offers)} 笔挂单,不再挂新单。"
            f"已成交的放贷会依原本天期(最长 {MAX_PERIOD_DAYS} 天)自然到期回流")
        return

    fresh_bands = market_bands(client, symbol, cfg)
    if fresh_bands is not None:
        remember_bands(symbol, fresh_bands)
    bands, bands_mode = choose_pricing_bands(fresh_bands, _BANDS_CACHE.get(symbol))
    spike = spike_rate(client, symbol, cfg)
    if bands_mode == "cached":
        log(f"{currency}: 成交纪录暂时取不到,沿用进程内上一份成交带定价;"
            f"本轮不重挂既有挂单,等成交 API 恢复再开")
    elif bands_mode == "none":
        log(f"{currency}: 成交纪录取不到且尚无成交带缓存,"
            f"本轮跳过重挂与依行情挂新单(不退回订单簿)")
    if verbose and any(bands.values()):
        src = "即时" if bands_mode == "fresh" else "缓存"
        desc = ", ".join(
            f"{p}天 {percentile(r, 40):.4f}~{percentile(r, 90):.4f}%/日({len(r)}笔)"
            for p, r in sorted(bands.items()) if r)
        log(f"{currency}: 成交带({src}) {desc};尖峰锁仓门槛 {spike:.4f}%/日")

    # 1. 既有挂单:依年龄递减目标价,偏高就撤单重挂(新单继承年龄)
    #    成交 API 失败时不做向下重挂,避免把挂单砸到订单簿最低价。
    tol = float(cfg.get("reprice_tolerance_pct", 2.0)) / 100
    repriced: set[int] = set()
    for offer in (offers if bands_mode == "fresh" else []):
        oid = int(offer[O_ID])
        born = OFFER_BORN.setdefault(oid, float(offer[O_MTS_CREATED]))
        market = OFFER_MARKET.get(oid, MAX_PERIOD_DAYS if int(offer[O_PERIOD]) >= MAX_PERIOD_DAYS else MIN_PERIOD_DAYS)
        rates = bands.get(market) or bands.get(MIN_PERIOD_DAYS) or []
        if not rates:
            continue
        age_min = (now_ms - born) / 60_000
        target = target_rate(rates, cfg, age_min)
        rate_now = float(offer[O_RATE]) * 100
        if rate_now <= target * (1 + tol):
            continue
        amount = abs(float(offer[O_AMOUNT]))
        period = pick_period(target, market, spike, cfg)
        if amount < float(cfg.get("min_offer_size", 150)):  # 部分成交剩的零头,收回并入新资金
            log(f"{currency}: 收回 #{oid} — 剩 {amount:.2f} 不足最小额,并入可用资金重挂")
        else:
            log(f"{currency}: 重挂 #{oid} — {amount:.2f} 已挂 {age_min:.0f} 分钟,"
                f"{rate_now:.4f} → {target:.4f}%/日 (APR {target * 365:.1f}%),{period} 天")
        if not dry_run:
            client.auth("auth/w/funding/offer/cancel", {"id": oid})
            time.sleep(1)  # 等取消后的资金回到可用余额
            if amount >= float(cfg.get("min_offer_size", 150)):
                submit_offer(client, symbol, amount, target, period, dry_run, born_ms=born, market=market)
        OFFER_BORN.pop(oid, None)
        OFFER_MARKET.pop(oid, None)
        repriced.add(oid)

    # 2. 可用资金;零头不足最小额时,撤回最新一笔挂单并入(下一轮一起重挂)
    available = funding_available(client, currency) - float(cfg.get("reserve_amount", 0))
    min_size = float(cfg.get("min_offer_size", 150))
    live = [o for o in offers if int(o[O_ID]) not in repriced]
    if 0 < available < min_size and live and bool(cfg.get("consolidate_dust", True)):
        youngest = max(live, key=lambda o: OFFER_BORN.get(int(o[O_ID]), o[O_MTS_CREATED]))
        log(f"{currency}: 零头 {available:.2f} 不足最小额,撤回挂单 #{youngest[O_ID]}"
            f"({abs(float(youngest[O_AMOUNT])):.2f})并入后一起重挂")
        if not dry_run:
            client.auth("auth/w/funding/offer/cancel", {"id": youngest[O_ID]})
            time.sleep(1)  # 等取消后的资金回到可用余额
            available = funding_available(client, currency) - float(cfg.get("reserve_amount", 0))
        else:
            available += abs(float(youngest[O_AMOUNT]))
        OFFER_BORN.pop(int(youngest[O_ID]), None)
        OFFER_MARKET.pop(int(youngest[O_ID]), None)

    max_lend = float(cfg.get("max_lend_amount", 0))
    if max_lend > 0 and available >= min_size:  # 总放贷上限:已投入加上这轮要挂的不超过它
        deployed = deployed_amount(client, symbol)
        room = max(0.0, max_lend - deployed)
        if room < available:
            log(f"{currency}: 放贷上限 {max_lend:.2f},已投入 {deployed:.2f},"
                f"本轮最多再挂 {room:.2f}(其余留在钱包不动)")
            available = room
    if available < min_size:
        if verbose:
            log(f"{currency}: 可挂出资金 {available:.2f},不足最小挂单额 {min_size:.0f},本轮不挂新单"
                f"(挂单中 {len(offers)} 笔)")
        return

    # 3. 新资金:每笔在各市场中挑目标价最高者
    plan = plan_new_offers(available, bands, spike, cfg)
    log(f"{currency}: 可挂出资金 {available:.2f},拆成 {len(plan)} 笔")
    for amount, rate_pct, period, market in plan:
        log(f"{currency}: 挂单 {amount:.2f} @ {rate_pct:.4f}%/日 (APR {rate_pct * 365:.1f}%),"
            f"{period} 天(依 {market} 天期市场定价)")
        submit_offer(client, symbol, amount, rate_pct, period, dry_run, market=market)


# ----------------------------------------------------------------------------
# 主流程(单次 / 长跑)
# ----------------------------------------------------------------------------
def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=SCRIPT_DIR, check=False,
                          capture_output=True, text=True)


def _git_tree_clean() -> bool:
    status = _git("status", "--porcelain")
    return status.returncode == 0 and not (status.stdout or "").strip()


def _rebase_keep_new_dashboard_data() -> bool:
    """Rebase onto origin/master. On docs/data.json conflicts keep the commit being
    replayed (newly generated dashboard data). During rebase that version is --theirs.
    Other conflicted files keep upstream (--ours). Returns True if HEAD is clean after.
    """
    pull = _git("pull", "--rebase", "origin", "master")
    if pull.returncode == 0:
        return True
    unmerged = _git("diff", "--name-only", "--diff-filter=U")
    conflicted = [p.strip() for p in (unmerged.stdout or "").splitlines() if p.strip()]
    if not conflicted:
        _git("rebase", "--abort")
        log(f"发布仪表板 rebase 失败且无冲突档: {(pull.stderr or pull.stdout or '').strip()}")
        return False
    for path in conflicted:
        if path == "docs/data.json":
            # rebase: --theirs = 正在重放的 commit = 刚产生的 data.json
            _git("checkout", "--theirs", "--", path)
        else:
            _git("checkout", "--ours", "--", path)
        _git("add", "--", path)
    cont = subprocess.run(
        ["git", "-c", "core.editor=true", "rebase", "--continue"],
        cwd=SCRIPT_DIR, check=False, capture_output=True, text=True,
    )
    if cont.returncode != 0:
        _git("rebase", "--abort")
        log(f"发布仪表板 rebase --continue 失败: {(cont.stderr or cont.stdout or '').strip()}")
        return False
    return True


def publish_dashboard() -> None:
    """长跑模式下定期把仪表板资料发布出去(等同 workflow 的 publish + commit 步骤)。

    先在干净工作树上 rebase 到 origin/master,再产生新的 data.json 并 commit,
    避免长跑中与其他 commit 抢同一个单行 JSON 档时 push 一直失败、看板卡住。
    """
    env = dict(os.environ, BOT_EXIT="0")
    if _git_tree_clean():
        fetch = _git("fetch", "origin", "master")
        if fetch.returncode == 0:
            rebase = _git("rebase", "origin/master")
            if rebase.returncode != 0:
                _git("rebase", "--abort")
                log("发布前 rebase 失败,改以目前 HEAD 继续产生仪表板资料")
    subprocess.run([sys.executable, str(SCRIPT_DIR / "publish.py")], check=False, env=env)
    _git("add", "-A", "docs")
    if _git("diff", "--cached", "--quiet").returncode == 0:
        return
    commit = _git("commit", "-m", "chore: update dashboard data")
    if commit.returncode != 0:
        log(f"发布仪表板 commit 失败: {(commit.stderr or commit.stdout or '').strip()}")
        return
    if _git("push").returncode == 0:
        return
    if not _rebase_keep_new_dashboard_data():
        return
    push = _git("push")
    if push.returncode != 0:
        log(f"发布仪表板 push 仍失败: {(push.stderr or push.stdout or '').strip()}")


def run_once(client: Bitfinex, config: dict, dry_run: bool, verbose: bool) -> bool:
    paused_all = bool(config.get("paused"))
    if paused_all and verbose:
        log("⏸ 全域暂停(config.json 的 paused=true):只收回挂单,不挂新单")
    failed = False
    for currency, cfg in config.get("currencies", {}).items():
        if not cfg.get("enabled"):
            if verbose:
                log(f"{currency}: 未启用,跳过")
            continue
        try:
            run_currency(client, currency, cfg, dry_run, paused_all or bool(cfg.get("paused")), verbose)
        except Exception as exc:  # noqa: BLE001 — 单一币别失败不该中断其他币别
            failed = True
            log(f"{currency}: 失败 — {exc}")
    return failed


def load_config() -> dict:
    path = Path(os.environ.get("CONFIG_PATH") or SCRIPT_DIR / "config.json")
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(SCRIPT_DIR / ".env")

    key = os.environ.get("BFX_API_KEY", "")
    secret = os.environ.get("BFX_API_SECRET", "")
    dry_run = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    if not key or not secret:
        log("错误: 请设定 BFX_API_KEY / BFX_API_SECRET 环境变数")
        return 1
    if dry_run:
        log("DRY_RUN 模式:只显示动作,不会真的下单")

    client = Bitfinex(key, secret)
    config = load_config()
    loop_minutes = float(os.environ.get("LOOP_MINUTES", 0) or 0)
    interval = float(os.environ.get("LOOP_INTERVAL_SECONDS", config.get("loop_interval_seconds", 60)))
    publish_every = float(config.get("publish_every_minutes", 15)) * 60
    publish_in_loop = os.environ.get("PUBLISH_IN_LOOP", "").lower() in ("1", "true", "yes")

    if loop_minutes <= 0:
        return 1 if run_once(client, config, dry_run, verbose=True) else 0

    log(f"长跑模式:接下来 {loop_minutes:.0f} 分钟内每 {interval:.0f} 秒检查一次"
        f"(挂单天期上限 {MAX_PERIOD_DAYS} 天)")
    deadline = time.time() + loop_minutes * 60
    last_verbose = last_publish = 0.0
    failed = False
    while True:
        started = time.time()
        verbose = started - last_verbose >= publish_every
        if verbose:
            last_verbose = started
            config = load_config()  # 让长跑中改 config.json(例如 paused)也能生效
        failed = run_once(client, config, dry_run, verbose)
        if publish_in_loop and started - last_publish >= publish_every:
            last_publish = started
            try:
                publish_dashboard()
            except Exception as exc:  # noqa: BLE001 — 发布失败不该中断放贷
                log(f"发布仪表板失败 — {exc}")
        if time.time() + interval > deadline:
            break
        time.sleep(max(1.0, interval - (time.time() - started)))
    log("长跑结束" + ("(最后一轮有错误)" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
