#!/usr/bin/env python3
"""挂单定价纯函数(无网络 I/O)。

供 bot.py 编排、backtest.py 回测、test_bot.py 单元测试共用。
"""
from __future__ import annotations

import math

from lending.bfx import MAX_PERIOD_DAYS, MIN_PERIOD_DAYS, PT_PERIOD, PT_RATE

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


# 进程内上一份「真的成交过」的利率带。长跑模式下跨轮保留,成交 API 挂掉时用来定价,
# 并禁止本轮向下重挂,避免 Cloudflare 502 之类把挂单砸到订单簿最低价。
_BANDS_CACHE: dict[str, dict[int, list[float]]] = {}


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
