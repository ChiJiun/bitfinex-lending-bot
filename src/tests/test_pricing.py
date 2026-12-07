"""lending.pricing 纯函数单元测试:定价、拆单、天期上限。执行:python -m pytest -q"""
from lending.pricing import (
    _BANDS_CACHE,
    choose_pricing_bands,
    clamp_period,
    decayed_percentile,
    group_rates,
    percentile,
    pick_period,
    plan_new_offers,
    remember_bands,
    split_amount,
    target_rate,
)

CFG = {
    "min_offer_size": 150, "max_offer_size": 5000, "num_ladder_steps": 4,
    "min_daily_rate_pct": 0.01, "start_percentile": 70, "floor_percentile": 40,
    "decay_minutes": 90, "max_period_days": 7, "reprice_tolerance_pct": 0.5,
    "rung_spread_percentile": 8, "fast_fill_share": 0.5,
}


def test_period_never_exceeds_one_week():
    assert clamp_period(120) == 7
    assert clamp_period(30) == 7
    assert clamp_period(7) == 7
    assert clamp_period(1) == 2
    assert clamp_period("abc") == 2
    cfg = dict(CFG, max_period_days=120)  # 设定档乱设也压回 7
    assert pick_period(0.05, market=120, spike_rate_pct=0.03, cfg=cfg) == 7
    assert pick_period(0.05, market=2, spike_rate_pct=0.03, cfg=cfg) == 7


def test_pick_period_spike_lock_only_when_rate_hits_threshold():
    assert pick_period(0.02, market=2, spike_rate_pct=0.03, cfg=CFG) == 2
    assert pick_period(0.03, market=2, spike_rate_pct=0.03, cfg=CFG) == 7
    assert pick_period(0.02, market=7, spike_rate_pct=0.03, cfg=CFG) == 7
    assert pick_period(0.09, market=2, spike_rate_pct=0.0, cfg=CFG) == 2  # 无门槛就不锁
    assert pick_period(0.09, market=2, spike_rate_pct=0.03, cfg=dict(CFG, max_period_days=5)) == 5


def test_percentile_and_grouping():
    trades = [[1, 0, 100, 0.0002, 2], [2, 0, 100, 0.0001, 2], [3, 0, 100, 0.0003, 7],
              [4, 0, 100, 0.0004, 120], [5, 0, 100, None, 2]]
    bands = group_rates(trades, (2, 7))
    assert bands[2] == [0.01, 0.02] and bands[7] == [0.03]
    assert 120 not in bands
    assert percentile([], 50) == 0.0
    r = [0.01, 0.02, 0.03, 0.04, 0.05]
    assert percentile(r, 0) == 0.01 and percentile(r, 100) == 0.05 and percentile(r, 40) == 0.03


def test_decay_from_start_to_floor():
    assert decayed_percentile(90, 40, 240, 0) == 90
    assert decayed_percentile(90, 40, 240, 120) == 65
    assert decayed_percentile(90, 40, 240, 1000) == 40
    assert decayed_percentile(90, 40, 0, 1000) == 90  # 不递减


def test_target_rate_respects_floor_and_rungs():
    rates = sorted(0.01 + i * 0.001 for i in range(100))  # 0.010 .. 0.109
    assert abs(target_rate(rates, CFG, 0) - 0.08) < 1e-9        # 第 70 分位
    assert abs(target_rate(rates, CFG, 90) - 0.05) < 1e-9       # 衰减到第 40 分位
    assert target_rate([0.001], CFG, 0) == 0.01                 # 地板
    # 向下阶梯:后续 rung 分位更低、利率更低,更好成交
    assert target_rate(rates, CFG, 0, rung=1) < target_rate(rates, CFG, 0, rung=0)
    assert abs(target_rate(rates, CFG, 0, rung=1) - 0.072) < 1e-9  # 62 分位
    assert abs(target_rate(rates, CFG, 0, rung=2) - 0.064) < 1e-9  # 54 分位
    assert abs(target_rate(rates, CFG, 0, rung=3) - 0.056) < 1e-9  # 46 分位
    # 夹在 floor_percentile,不会低于地板分位
    assert abs(target_rate(rates, CFG, 0, rung=10) - 0.05) < 1e-9  # 夹到 40
    # 负的 spread 当作 0(不拉开)
    cfg0 = dict(CFG, rung_spread_percentile=-5)
    assert target_rate(rates, cfg0, 0, rung=3) == target_rate(rates, cfg0, 0, rung=0)


def test_split_amount_never_exceeds_available_and_no_dust():
    assert split_amount(100, CFG) == []
    assert split_amount(160, CFG) == [160.0]
    assert split_amount(437.6, CFG) == [218.8, 218.8]
    parts = split_amount(623.0, CFG)
    assert len(parts) == 4 and all(p >= 150 for p in parts) and sum(parts) <= 623.0
    parts = split_amount(437.5999999, CFG)                      # 浮点尾差
    assert sum(parts) <= 437.5999999
    parts = split_amount(25000, CFG)
    assert len(parts) == 5 and max(parts) <= 5000
    parts = split_amount(120000, CFG)
    assert len(parts) == 24


def test_plan_picks_better_market_and_falls_back():
    bands = {2: [0.01, 0.012, 0.014, 0.016, 0.018], 7: [0.02, 0.022, 0.024, 0.026, 0.028]}
    # share=0: 旧行为,每笔都挑目标价最高的市场(7 天)
    cfg = dict(CFG, fast_fill_share=0, rung_spread_percentile=0)
    plan = plan_new_offers(623, bands, spike_rate_pct=0.05, cfg=cfg)
    assert len(plan) == 4 and all(market == 7 and period == 7 for _, _, period, market in plan)
    assert all(rate >= 0.026 - 1e-9 for _, rate, _, _ in plan)  # 第 70 分位
    plan = plan_new_offers(623, {2: bands[2], 7: []}, spike_rate_pct=0.05, cfg=cfg)
    assert all(market == 2 and period == 2 for _, _, period, market in plan)
    plan = plan_new_offers(623, {2: bands[2], 7: []}, spike_rate_pct=0.015, cfg=cfg)
    assert all(period == 7 for _, _, period, _ in plan)              # 尖峰锁仓(仍不超过一周)
    assert plan_new_offers(623, {2: [], 7: []}, 0, cfg) == []
    assert plan_new_offers(100, bands, 0, cfg) == []


def test_plan_splits_fast_fill_share_across_markets():
    bands = {2: [0.01, 0.012, 0.014, 0.016, 0.018], 7: [0.02, 0.022, 0.024, 0.026, 0.028]}
    # 默认 share=0.5:前一半金额走 2 天,其余走更高利率的 7 天
    plan = plan_new_offers(623, bands, spike_rate_pct=0.05, cfg=CFG)
    assert len(plan) == 4
    markets = [m for _, _, _, m in plan]
    assert markets[:2] == [2, 2] and markets[2:] == [7, 7]
    assert all(period == 2 for _, _, period, market in plan if market == 2)
    assert all(period == 7 for _, _, period, market in plan if market == 7)
    # 2 天期用自己的成交带定价,利率应低于同 rung 的 7 天期
    assert plan[0][1] < plan[2][1]

    # share=1:全部走短天期
    plan = plan_new_offers(623, bands, 0.05, dict(CFG, fast_fill_share=1))
    assert all(market == 2 for _, _, _, market in plan)

    # 只有一个市场有成交时,不受 share 影响
    plan = plan_new_offers(623, {2: [], 7: bands[7]}, 0.05, CFG)
    assert all(market == 7 for _, _, _, market in plan)
    plan = plan_new_offers(623, {2: bands[2], 7: []}, 0.05, CFG)
    assert all(market == 2 for _, _, _, market in plan)


def test_choose_pricing_bands_never_falls_back_to_empty_book_path():
    fresh = {2: [0.0339, 0.0366, 0.0381], 7: [0.0339, 0.0366, 0.0381]}
    cached = {2: [0.0340, 0.0360], 7: [0.0350, 0.0370]}
    bands, mode = choose_pricing_bands(fresh, cached)
    assert mode == "fresh" and bands[7][-1] == 0.0381
    bands, mode = choose_pricing_bands(None, cached)
    assert mode == "cached" and bands == cached and bands is not cached  # copy
    bands, mode = choose_pricing_bands({2: [], 7: []}, cached)
    assert mode == "cached" and bands[2] == [0.0340, 0.0360]
    bands, mode = choose_pricing_bands(None, None)
    assert mode == "none" and bands == {}
    bands, mode = choose_pricing_bands({2: [], 7: []}, {2: [], 7: []})
    assert mode == "none" and bands == {}


def test_remember_bands_keeps_last_good_snapshot():
    _BANDS_CACHE.clear()
    remember_bands("fUST", {2: [], 7: []})
    assert "fUST" not in _BANDS_CACHE
    remember_bands("fUST", {2: [0.03], 7: [0.0366]})
    assert _BANDS_CACHE["fUST"][7] == [0.0366]
    remember_bands("fUST", {2: [0.031], 7: [0.037]})
    assert _BANDS_CACHE["fUST"][7] == [0.037]
    # empty refresh must not wipe the last good snapshot
    remember_bands("fUST", {2: [], 7: []})
    assert _BANDS_CACHE["fUST"][7] == [0.037]
