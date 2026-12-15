"""Automated unit tests verifying IBKR liquidity accounting, quote freshness gates, official margin calibration, Beta upper-bound intervals, FX missing-data rules, custom mode, and Copilot."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import pytest

from agent.copilot import LiquidityGuardCopilot
from core.broker_base import BrokerAdapter, is_paper_account_id, is_real_trading_blocked
from core.fx_manager import FxLiquidityManager
from core.grid_simulator import GridMarginSimulator
from core.ib_live_adapter import parse_ib_liquid_hours
from core.ib_mock_adapter import MockIBAdapter, compute_account_summary_from_holdings
from core.macro_context import HISTORICAL_MACRO_EVENTS, MacroContextProvider
from core.market_data import (
    MarketDataProvider,
    compute_ols_beta,
    compute_volatility_ratio_upper_bound,
    filter_completed_months,
)
from core.models import (
    AccountSummary,
    AssetClass,
    CurrencyBalance,
    OrderProposal,
    OrderSide,
    Position,
    Quote,
    RiskVerdict,
)
from core.risk_engine import (
    PreTradeRiskGatekeeper,
    check_limit_price_collar,
    evaluate_quote_gate,
)
from core.stress_tester import PortfolioStressTester


class FakeLiveBroker(BrokerAdapter):
    """不連網之假真實模式 Broker，用於精確驗證第 2、3、4、5 項與實盤鎖單規則。"""

    def __init__(
        self,
        account_id: str,
        summary: AccountSummary,
        positions: List[Position],
        currencies: List[CurrencyBalance],
        quotes: Optional[Dict[str, Optional[Quote]]] = None,
    ) -> None:
        self.account_id = account_id
        self._summary = summary
        self._positions = positions
        self._currencies = currencies
        self._quotes = quotes or {}
        self.is_connected = True

    def get_account_summary(self) -> AccountSummary:
        return self._summary.model_copy(deep=True)

    def get_positions(self) -> List[Position]:
        return [p.model_copy(deep=True) for p in self._positions]

    def get_currency_balances(self) -> List[CurrencyBalance]:
        return [c.model_copy(deep=True) for c in self._currencies]

    def get_quote(self, symbol: str) -> Optional[Quote]:
        return self._quotes.get(symbol.upper())

    def what_if_margin_impact(self, proposal: OrderProposal) -> Optional[Tuple[float, float, float]]:
        return None

    def execute_order(self, proposal: OrderProposal) -> Dict[str, str | float]:
        if is_real_trading_blocked(self.account_id, True):
            raise PermissionError("Real account trading blocked")
        return {"status": "SUBMITTED", "symbol": proposal.symbol, "side": proposal.side.value, "quantity": proposal.quantity}

    def execute_fx_conversion(self, from_currency: str, to_currency: str, to_amount: float) -> Dict[str, str | float]:
        if is_real_trading_blocked(self.account_id, True):
            raise PermissionError("Real account FX blocked")
        return {"status": "SUBMITTED", "from_currency": from_currency, "to_currency": to_currency, "bought_amount": to_amount}

    def attach_stop_loss(self, symbol: str, stop_price: float) -> Dict[str, str | float]:
        if is_real_trading_blocked(self.account_id, True):
            raise PermissionError("Real account stop-loss blocked")
        return {"status": "SUBMITTED", "order_id": 9001, "symbol": symbol.upper(), "side": "SELL", "order_type": "STP", "quantity": 100.0, "stop_price": stop_price}

    def get_open_orders(self) -> List[Dict[str, str | float | int]]:
        return []

    def cancel_order(self, order_id: int) -> Dict[str, str | int]:
        if is_real_trading_blocked(self.account_id, True):
            raise PermissionError("Real account cancel blocked")
        return {"status": "CANCELLED", "order_id": int(order_id), "symbol": "AAPL"}


# ======================================================================
# 既有 6 項核心功能回歸測試（模擬模式）
# ======================================================================
def test_account_scenarios_and_beta_leverage() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    sum_a = broker_a.get_account_summary()
    assert sum_a.net_liquidation > 100_000
    assert sum_a.cushion > 0.30

    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    sum_b = broker_b.get_account_summary()
    assert sum_b.beta_weighted_leverage > sum_b.gross_leverage
    assert sum_b.cushion < 0.15


def test_pretrade_gatekeeper_blocks_reckless_momentum_and_illiquid_stock() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    gate = PreTradeRiskGatekeeper()

    reckless_buy = OrderProposal(symbol="TSLA", side=OrderSide.BUY, quantity=400)
    res_reject = gate.evaluate(broker_b, md, reckless_buy)
    assert res_reject.verdict == RiskVerdict.REJECT
    assert res_reject.max_safe_quantity is not None and res_reject.max_safe_quantity < 400
    rec_joined = " ".join(res_reject.recommendations)
    assert "依自訂門檻" in rec_joined and "上限為" in rec_joined
    assert "建議將委託數量" not in rec_joined
    assert "**" not in rec_joined

    reduce_sell = OrderProposal(symbol="NVDA", side=OrderSide.SELL, quantity=300)
    res_pass = gate.evaluate(broker_b, md, reduce_sell)
    assert res_pass.verdict == RiskVerdict.PASS
    assert res_pass.post_excess_liquidity > res_pass.pre_excess_liquidity

    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    illq_buy = OrderProposal(symbol="ILLQ", side=OrderSide.BUY, quantity=3000, stop_loss_price=15.0)
    res_illq = gate.evaluate(broker_a, md, illq_buy)
    assert res_illq.verdict == RiskVerdict.REJECT
    assert res_illq.market_liquidity_grade.startswith("D")


def test_grid_simulator_detects_forced_liquidation_before_stop() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    sim = GridMarginSimulator()

    danger_grid = sim.simulate(broker_b, md, symbol="TSLA", grid_count=8, shares_per_grid=80)
    assert danger_grid.verdict == RiskVerdict.REJECT
    assert danger_grid.liquidated_before_stop is True

    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    probe = sim.simulate(broker_a, md, symbol="SPY", grid_count=8, shares_per_grid=50)
    safe_s = max(1.0, probe.safe_shares_per_grid)
    safe_grid = sim.simulate(broker_a, md, symbol="SPY", grid_count=8, shares_per_grid=safe_s)
    assert safe_grid.verdict in (RiskVerdict.PASS, RiskVerdict.WARNING)
    assert safe_grid.worst_case_excess_liquidity_at_stop > 0


def test_stress_tester_generates_optimal_deleveraging_plan() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    tester = PortfolioStressTester(target_min_cushion_pct=15.0)

    report = tester.run_stress_test(broker_b)
    assert report.liquidity_shortfall_usd > 0
    assert len(report.deleveraging_plan) > 0
    assert report.post_plan_cushion_pct >= 15.0


def test_fx_manager_and_fxconv_eliminates_haircut_and_negative_usd() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_c = MockIBAdapter(md, "scenario_c_fx_carry")
    fx_mgr = FxLiquidityManager()

    before_sum = broker_c.get_account_summary()
    fx_rep = fx_mgr.analyze(broker_c)
    assert fx_rep.negative_usd_loan > 80_000
    assert fx_rep.total_haircut_loss_usd is not None and fx_rep.total_haircut_loss_usd > 2_000
    assert fx_rep.verdict in (RiskVerdict.WARNING, RiskVerdict.REJECT)

    broker_c.execute_fx_conversion("TWD", "USD", 50_000.0)
    after_sum = broker_c.get_account_summary()
    assert after_sum.excess_liquidity > before_sum.excess_liquidity


def test_offline_cro_copilot_end_to_end() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker = MockIBAdapter(md, "scenario_b_high_leverage")
    copilot = LiquidityGuardCopilot(provider="offline")

    resp_order = copilot.chat("NVDA 今天漲跌加速度很猛，我要追高買進 500 股 NVDA！", broker, md)
    assert "紅燈攔截" in resp_order.reply_markdown
    assert resp_order.is_rule_engine is True
    assert len(resp_order.tool_calls_made) >= 2

    resp_grid = copilot.chat("幫我測試 TSLA 網格每格 45 股", broker, md)
    resp_stress = copilot.chat("請做全帳戶壓力測試與減倉試算", broker, md)
    broker_c = MockIBAdapter(md, "scenario_c_fx_carry")
    resp_fx = copilot.chat("檢查外匯與跨幣別負美元水位", broker_c, md)

    forbidden_preachy_phrases = [
        "切勿",
        "不能只看",
        "必須先算",
        "請留意",
        "請務必",
        "風控提醒",
        "裸奔",
        "打錯小數點",
        "建議將",
        "建議買",
        "建議賣",
    ]
    for reply in (
        resp_order.reply_markdown,
        resp_grid.reply_markdown,
        resp_stress.reply_markdown,
        resp_fx.reply_markdown,
    ):
        for phrase in forbidden_preachy_phrases:
            assert phrase not in reply, f"Found forbidden preachy/advisory phrase '{phrase}' in reply"


# ======================================================================
# 第 4 項測試：不反推單檔保證金率，壓力測試取「加法公式」與「比例公式」較大者
# ======================================================================
def test_item4_official_mmr_preserved_and_dual_formula_max() -> None:
    pos = Position(
        symbol="NVDA",
        asset_class=AssetClass.STK,
        quantity=320,
        avg_cost=100.0,
        market_price=100.0,  # notional = 32,000 -> est_mmr = 8,000 (25%)
        beta=1.5,
        beta_source="yahoo",
        atr_14=4.0,
        adv_usd=10_000_000_000,
        spread_bps=1.0,
        init_margin_rate=0.25,
        maint_margin_rate=0.25,
    )
    ccy = [CurrencyBalance(currency="USD", cash_balance=18_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)]
    base_sum = compute_account_summary_from_holdings("DUR394714", "Live", True, [pos], ccy)
    # 模擬 IBKR 官方實收 MaintMarginReq = 10,000（比單檔 25% 假設估計 8,000 多收 2,000）
    base_sum.maint_margin_req = 10_000.0
    base_sum.est_maint_margin_sum = 8_000.0
    base_sum.excess_liquidity = base_sum.equity_with_loan - 10_000.0

    fake_broker = FakeLiveBroker("DUR394714", base_sum, [pos], ccy)
    assert fake_broker.get_positions()[0].maint_margin_rate == 0.25
    assert fake_broker.get_account_summary().maint_margin_gap == 2_000.0

    tester = PortfolioStressTester()
    rep = tester.run_stress_test(fake_broker, custom_spy_shock_pct=0.0, custom_margin_hike_mult=2.0, custom_fx_shock_pct=0.0)
    # Baseline (跌 0%, 倍數 1.0)：結果精確等於 IBKR 官方值 10,000
    assert rep.scenarios[0].projected_maint_margin == 10_000.0
    # 跌 0%, 保證金倍數 2.0：加法公式 = 10,000 + (16,000 - 8,000) = 18,000；比例公式 = 10,000 * (16,000/8,000) = 20,000 -> 取較大者 20,000
    assert rep.scenarios[-1].projected_maint_margin == 20_000.0


# ======================================================================
# 第 2 項 + 實盤鎖單測試：報價類型、交易時段、60 秒時效、模擬/真實分流、限價防呆
# ======================================================================
def test_item2_quote_gate_and_real_account_lock() -> None:
    now = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)  # 美東週五 10:30 開盤中
    liq_str = "20261204:0930-20261204:1600;20261205:CLOSED"
    assert parse_ib_liquid_hours(liq_str, "US/Eastern", now) is True
    after_close = datetime(2026, 12, 4, 22, 0, tzinfo=timezone.utc)  # 美東 17:00 休市
    assert parse_ib_liquid_hours(liq_str, "US/Eastern", after_close) is False

    fresh_live_q = Quote(
        symbol="NVDA", last=140.0, bid=139.95, ask=140.05, source="ibkr",
        market_data_type=1, in_trading_hours=True, received_at=now - timedelta(seconds=59),
    )
    stale_live_q = fresh_live_q.model_copy(update={"received_at": now - timedelta(seconds=61)})
    delayed_q = fresh_live_q.model_copy(update={"market_data_type": 3})
    frozen_q = fresh_live_q.model_copy(update={"market_data_type": 2, "in_trading_hours": False})

    # Paper 帳戶 (D 開頭)：59 秒即時報價可送單；61 秒過期不可；延遲報價在開盤時允許試用並附警告；休市凍結報價不可
    assert evaluate_quote_gate(True, True, False, fresh_live_q, now)[:2] == (True, True)
    assert evaluate_quote_gate(True, True, False, stale_live_q, now)[:2] == (False, False)
    ev_d, sub_d, _, warn_d = evaluate_quote_gate(True, True, False, delayed_q, now)
    assert (ev_d, sub_d) == (True, True) and "延遲報價" in warn_d
    assert evaluate_quote_gate(True, True, False, frozen_q, now)[:2] == (False, False)

    # 真實帳戶 (U 開頭)：延遲報價一律拒絕審查；即時報價可審查但預設鎖定送單按鈕！
    assert is_paper_account_id("DUR394714") is True
    assert is_paper_account_id("U9988776") is False
    assert is_real_trading_blocked("U9988776", True) is True
    assert evaluate_quote_gate(True, False, True, delayed_q, now)[:2] == (False, False)
    assert evaluate_quote_gate(True, False, True, fresh_live_q, now)[:2] == (True, False)

    # 無報價 (last=None) -> 守門員回傳 UNAVAILABLE，不是 PASS / WARNING
    md = MarketDataProvider(data_mode="demo")
    mock_b = MockIBAdapter(md)
    empty_q = Quote(symbol="NVDA", last=None, bid=None, ask=None, source="ibkr", market_data_type=1, in_trading_hours=True, received_at=now)
    live_sum = mock_b.get_account_summary().model_copy(update={"is_live_ib": True, "account_id": "DUR394714"})
    fb = FakeLiveBroker("DUR394714", live_sum, mock_b.get_positions(), mock_b.get_currency_balances(), {"NVDA": empty_q})
    gate_res = PreTradeRiskGatekeeper().evaluate(fb, md, OrderProposal(symbol="NVDA", side=OrderSide.BUY, quantity=10), now=now)
    assert gate_res.verdict == RiskVerdict.UNAVAILABLE
    assert gate_res.submit_allowed is False

    # 限價合理性防呆：買價高於 Ask > 1% 觸發二次確認
    hit, _ = check_limit_price_collar(OrderSide.BUY, 142.0, fresh_live_q)
    assert hit is True
    hit_ok, _ = check_limit_price_collar(OrderSide.BUY, 140.5, fresh_live_q)
    assert hit_ok is False

    # 自訂／示範模式報價查詢須回傳當下 received_at，不因底稿建立超過 60 秒誤判為已逾時
    md_custom = MarketDataProvider(data_mode="custom")
    md_custom.seed_custom_from_demo()
    md_custom._custom_profiles["NVDA"].as_of = now - timedelta(seconds=300)
    q_fresh = md_custom.get_quote("NVDA")
    assert q_fresh is not None and q_fresh.age_seconds(datetime.now(timezone.utc)) < 5.0


# ======================================================================
# 第 3 項 + 自訂模式測試：OLS Beta、波動度比上界、表外 missing、區間與涵蓋率
# ======================================================================
def test_item3_beta_math_missing_interval_and_custom_mode() -> None:
    # 1. 月報酬 = 1.5 * SPY 報酬 -> OLS Beta = 1.5；少於 24 個月回傳 None
    spy_m: Dict[str, float] = {}
    stk_m: Dict[str, float] = {}
    p_s, p_a = 100.0, 50.0
    for m in range(30):
        key = f"2024-{m // 12 + 1:02d}-{m % 12 + 1:02d}"
        spy_m[key] = p_s
        stk_m[key] = p_a
        r = 0.02 if m % 2 == 0 else -0.015
        p_s *= 1.0 + r
        p_a *= 1.0 + 1.5 * r
    b_est, r2, n_m = compute_ols_beta(stk_m, spy_m, min_periods=24)
    assert b_est == pytest.approx(1.5, abs=0.01)
    assert r2 == pytest.approx(1.0, abs=0.01)
    short_m = dict(list(stk_m.items())[:20])
    assert compute_ols_beta(short_m, spy_m, min_periods=24)[0] is None

    # 2. 日線波動度比上界 σ_i / σ_SPY：至少 20 日可算出數學上界，不足 20 日回傳 None
    spy_d: Dict[str, float] = {}
    stk_d: Dict[str, float] = {}
    ps, pa = 500.0, 80.0
    for d in range(35):
        dk = f"2026-10-{d + 1:02d}"
        spy_d[dk] = ps
        stk_d[dk] = pa
        rs = 0.01 if d % 2 == 0 else -0.01
        ra = -0.025 if d % 2 == 0 else 0.025  # 波動度為 SPY 的 2.5 倍
        ps *= 1.0 + rs
        pa *= 1.0 + ra
    ub, nd = compute_volatility_ratio_upper_bound(stk_d, spy_d, min_days=20)
    assert ub == pytest.approx(2.5, abs=0.02) and nd >= 20
    assert compute_volatility_ratio_upper_bound(dict(list(stk_d.items())[:15]), spy_d, min_days=20)[0] is None

    # 3. 表外代號無任何捏造預設值；切換自訂設定後可正常評估
    md = MarketDataProvider(data_mode="demo")
    unknown_prof = md.get_profile("NEWIPO")
    assert unknown_prof.price is None
    assert unknown_prof.beta is None and unknown_prof.beta_source == "missing"
    assert unknown_prof.atr_14 is None and unknown_prof.adv_usd is None and unknown_prof.spread_bps is None

    md.set_custom_profile("NEWIPO", price=50.0, beta=1.6, atr_14=2.5, adv_usd=300_000_000, spread_bps=3.0)
    custom_prof = md.get_profile("NEWIPO")
    assert custom_prof.price == 50.0 and custom_prof.beta == 1.6 and custom_prof.data_sources["beta"] == "custom"

    # 4. 一檔有 Beta (75% 市值)、一檔缺 Beta (25% 市值 > 20%) -> 涵蓋率 75%，壓力測試回傳雙緩衝率且標示資料不足
    p_known = Position(
        symbol="SPY", asset_class=AssetClass.STK, quantity=150, avg_cost=500.0, market_price=500.0,  # $75,000
        beta=1.0, beta_source="demo", beta_conservative=1.0, atr_14=5.0, adv_usd=20e9, spread_bps=0.5,
    )
    p_miss = Position(
        symbol="IPO1", asset_class=AssetClass.STK, quantity=250, avg_cost=100.0, market_price=100.0,  # $25,000 (25%)
        beta=1.0, beta_source="missing", beta_conservative=2.6, atr_14=None, adv_usd=None, spread_bps=None,
    )
    ccy = [CurrencyBalance(currency="USD", cash_balance=-30_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)]
    s_mix = compute_account_summary_from_holdings("DU1", "Mix", False, [p_known, p_miss], ccy)
    assert s_mix.beta_coverage_pct == pytest.approx(75.0, abs=0.1)
    # Beta 槓桿只算已知 Beta 的 SPY ($75,000 * 1.0 / $70,000 = 1.07x)
    assert s_mix.beta_weighted_leverage == pytest.approx(75_000.0 / 70_000.0, abs=0.02)

    fb_mix = FakeLiveBroker("DU1", s_mix, [p_known, p_miss], ccy)
    rep_mix = PortfolioStressTester().run_stress_test(fb_mix)
    assert rep_mix.data_insufficient is True
    shock_row = rep_mix.scenarios[2]  # SPY -10%
    assert shock_row.cushion_pct_conservative is not None and shock_row.cushion_pct_neutral is not None
    assert shock_row.cushion_pct_conservative < shock_row.cushion_pct_neutral
    assert shock_row.projected_cushion_pct == shock_row.cushion_pct_conservative

    # 若缺 Beta 部位僅占 10% (<= 20%) -> data_insufficient 為 False
    p_miss_small = p_miss.model_copy(update={"quantity": 80})  # $8,000 / $83,000 = 9.6%
    s_small = compute_account_summary_from_holdings("DU1", "MixSmall", False, [p_known, p_miss_small], ccy)
    rep_small = PortfolioStressTester().run_stress_test(FakeLiveBroker("DU1", s_small, [p_known, p_miss_small], ccy))
    assert rep_small.data_insufficient is False


# ======================================================================
# 第 5 項 + 補充 A 測試：缺匯率不補預設值、未填折減率不假算 5%、負淨值不扭曲
# ======================================================================
def test_item5_missing_fx_and_haircut_not_fabricated_and_negative_nlv() -> None:
    ccy_list = [
        CurrencyBalance(currency="USD", cash_balance=-20_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=None, credit_apr=None, param_source="ibkr"),
        # TWD 沒有 ExchangeRate -> fx_rate_to_usd=None
        CurrencyBalance(currency="TWD", cash_balance=500_000.0, fx_rate_to_usd=None, collateral_haircut=None, borrow_apr=None, credit_apr=None, param_source="missing"),
        # EUR 有匯率但未設定折減率與利率 -> collateral_haircut=None
        CurrencyBalance(currency="EUR", cash_balance=10_000.0, fx_rate_to_usd=1.05, collateral_haircut=None, borrow_apr=None, credit_apr=None, param_source="ibkr"),
    ]
    assert ccy_list[1].usd_equivalent is None
    s = compute_account_summary_from_holdings("DUR394714", "LiveFX", True, [], ccy_list)
    fb = FakeLiveBroker("DUR394714", s, [], ccy_list)
    fx_rep = FxLiquidityManager().analyze(fb)

    assert "TWD" in fx_rep.missing_fx_rates
    assert fx_rep.total_haircut_loss_usd is None
    assert fx_rep.estimated_annual_net_interest_usd is None
    twd_row = next(r for r in fx_rep.currency_breakdown if r["currency"] == "TWD")
    assert twd_row["usd_equivalent"] is None

    # 補充 A：帳戶淨值為負數時，cushion 為 -1.0 (-100%)，不被 max(nlv, 1.0) 扭曲
    neg_ccy = [CurrencyBalance(currency="USD", cash_balance=-50_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)]
    neg_pos = [Position(symbol="SPY", asset_class=AssetClass.STK, quantity=50, avg_cost=600.0, market_price=500.0, beta=1.0)]  # +$25,000 -> NLV = -$25,000
    neg_sum = compute_account_summary_from_holdings("DU_NEG", "Neg", False, neg_pos, neg_ccy)
    assert neg_sum.net_liquidation == -25_000.0
    assert neg_sum.cushion == -1.0


# ======================================================================
# 折衷方案 C 測試：剔除未結束當月、不取絕對值並標示多頭簡化模型、缺 Beta 下限為 0
# ======================================================================
def test_option_c_completed_months_signed_beta_and_zero_lower_bound() -> None:
    # 1. 剔除尚未結束的當月 ('2026-12')，僅保留已完整結束的月份
    raw_months = {"2026-10": 100.0, "2026-11": 105.0, "2026-12": 108.0}
    filtered = filter_completed_months(raw_months, current_ym="2026-12")
    assert "2026-12" not in filtered
    assert set(filtered.keys()) == {"2026-10", "2026-11"}

    # 2. 不取絕對值：做空股票組合之 beta_weighted_leverage 為負數，且標示超出多頭簡化模型 (distance_to_liquidation_pct=None)
    short_pos = [
        Position(
            symbol="NVDA", asset_class=AssetClass.STK, quantity=-100, avg_cost=140.0, market_price=140.0,
            beta=1.8, beta_source="demo", beta_conservative=1.8, atr_14=5.0, adv_usd=10e9, spread_bps=1.0,
        )
    ]
    ccy = [CurrencyBalance(currency="USD", cash_balance=50_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)]
    short_sum = compute_account_summary_from_holdings("DU_SHORT", "ShortTest", False, short_pos, ccy)
    assert short_sum.beta_weighted_leverage < 0.0
    assert short_sum.beta_model_out_of_scope is True
    assert short_sum.distance_to_liquidation_pct is None

    # 3. 缺 Beta 時下限為 0.0（假設不為負，不再填入矛盾的 1.0 中性預設值），上限為樣本內參考上限
    miss_p = Position(
        symbol="NEWIPO", asset_class=AssetClass.STK, quantity=10, avg_cost=50.0, market_price=50.0,
        beta=0.0, beta_source="missing", beta_conservative=2.4,
    )
    assert miss_p.beta_for(conservative=False) == 0.0
    assert miss_p.beta_for(conservative=True) == 2.4


# ======================================================================
# 總經與歷史經濟事件傳導測試（VIX / US10Y / DXY / 2022 升息 / 2024 日圓套利）
# ======================================================================
def test_macro_context_and_historical_event_copilot() -> None:
    mp = MacroContextProvider()
    demo_snap = mp.get_snapshot("demo")
    assert demo_snap.vix is not None and demo_snap.us10y_yield_pct is not None
    assert demo_snap.data_sources["vix"] == "demo"
    assert demo_snap.ibkr_usd_margin_apr_est == round((demo_snap.fed_funds_rate_pct or 0.0) + 1.5, 2)
    assert len(demo_snap.transmission_notes) >= 3
    assert "2022_fed_hike" in HISTORICAL_MACRO_EVENTS
    assert "2024_yen_carry" in HISTORICAL_MACRO_EVENTS

    mp.set_custom_macro(vix=35.0, us10y_yield_pct=4.8, dxy_index=109.0, fed_funds_rate_pct=5.25)
    custom_snap = mp.get_snapshot("custom")
    assert custom_snap.data_sources["vix"] == "custom"
    assert "高波動" in custom_snap.regime_label

    md = MarketDataProvider(data_mode="demo")
    broker = MockIBAdapter(md, "scenario_b_high_leverage")
    copilot = LiquidityGuardCopilot(provider="offline")
    resp = copilot.chat("請分析 2022 升息與 VIX 飆升對目前帳戶的傳導影響", broker, md, macro_provider=mp)
    assert "五大總經支柱與股市價格傳導分析" in resp.reply_markdown
    assert "2022" in resp.reply_markdown
    assert any(t["tool_name"] == "get_macro_market_context" for t in resp.tool_calls_made)
    for bad in ("切勿", "不能只看", "建議買", "建議賣"):
        assert bad not in resp.reply_markdown

    # 解析紐約聯準會官方 JSON 與 FRED 官方 CSV（含前次增減差值）
    ny_r, ny_d, ny_delta = MacroContextProvider.parse_nyfed_effr_json(
        '{"refRates":[{"effectiveDate":"2026-12-07","type":"EFFR","percentRate":3.89},{"effectiveDate":"2026-12-04","type":"EFFR","percentRate":3.88}]}'
    )
    assert ny_r == 3.89 and ny_d == "2026-12-07" and ny_delta == 0.01
    fr_r, fr_d, fr_delta = MacroContextProvider.parse_fred_effr_csv(
        "observation_date,EFFR\n2026-12-05,3.88\n2026-12-06,.\n2026-12-07,3.89\n"
    )
    assert fr_r == 3.89 and fr_d == "2026-12-07" and fr_delta == 0.01

    cpi_rows = ["observation_date,CPIAUCSL"] + [f"2025-{m:02d}-01,{300.0 + m * 0.5}" for m in range(1, 13)] + ["2026-01-01,309.515", "2026-02-01,310.33"]
    cpi_yoy, cpi_dt, cpi_delta = MacroContextProvider.parse_fred_yoy_csv("\n".join(cpi_rows))
    assert cpi_yoy is not None and cpi_dt == "2026-02-01" and cpi_delta is not None

    walcl_rows = ["observation_date,WALCL"] + [f"2026-09-{i:02d},{6800000 - i * 5000}" for i in range(1, 16)]
    w_tril, w_status, w_wow = MacroContextProvider.parse_fred_walcl_csv("\n".join(walcl_rows))
    assert w_tril is not None and "縮表 QT" in w_status and w_wow == -0.005

    # 未來事件日曆與持倉標記
    mp.add_custom_calendar_event("2026-12-15", "MSFT 測試財報", category="公司財報", symbol="MSFT", expected_gap_atr_mult=4.0)
    from datetime import date as _d
    evs = mp.get_upcoming_events(held_symbols=["NVDA", "MSFT"], days_ahead=90, today=_d(2026, 12, 8))
    assert any(e.symbol == "MSFT" and e.is_held_position and e.days_until == 7 for e in evs)
    assert any(e.category == "FOMC 利率決議" for e in evs)


# ======================================================================
# 既有未設停損持倉補掛獨立停損單 (STP) 與真實帳戶鎖單測試
# ======================================================================
def test_attach_stop_loss_to_unprotected_positions_and_real_account_lock() -> None:
    md = MarketDataProvider(data_mode="demo")
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    before = broker_a.get_account_summary()
    assert before.unprotected_positions_count == 1  # AAPL 未設停損

    # 方向防呆：多頭停損價 >= 現價必須拒絕
    bad = broker_a.attach_stop_loss("AAPL", 999.0)
    assert bad["status"] == "ERROR"
    assert broker_a.get_account_summary().unprotected_positions_count == 1

    # 正常補掛 AAPL 保護性停損單 -> 未設停損數歸零
    ok = broker_a.attach_stop_loss("AAPL", 220.0)
    assert "SUBMITTED" in str(ok["status"])
    assert ok["order_type"] == "STP"
    assert ok["side"] == "SELL"
    assert broker_a.get_account_summary().unprotected_positions_count == 0

    # 真實帳戶 (U1234567) 必須鎖定補掛停損單
    ccy = [CurrencyBalance(currency="USD", cash_balance=50_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)]
    real_sum = compute_account_summary_from_holdings("U1234567", "Real", True, [], ccy)
    fb_real = FakeLiveBroker("U1234567", real_sum, [], ccy)
    with pytest.raises(PermissionError):
        fb_real.attach_stop_loss("AAPL", 220.0)


# ======================================================================
# 未成交掛單查詢、撤銷刪單與真實帳戶撤單保護測試
# ======================================================================
def test_open_orders_and_cancel_order_plus_real_account_lock() -> None:
    md = MarketDataProvider(data_mode="demo")
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    open_before = broker_a.get_open_orders()
    assert len(open_before) == 3  # SPY, NVDA, TLT 有停損單；AAPL 無

    # 撤銷其中一筆模擬停損單
    first_oid = int(open_before[0]["order_id"])
    res = broker_a.cancel_order(first_oid)
    assert "CANCELLED" in str(res["status"])
    assert len(broker_a.get_open_orders()) == 2
    assert broker_a.get_account_summary().unprotected_positions_count == 2

    # 撤銷不存在的單號必須回傳 ERROR
    err = broker_a.cancel_order(99999)
    assert err["status"] == "ERROR"

    # 真實帳戶 (U1234567) 必須鎖定撤單
    ccy = [CurrencyBalance(currency="USD", cash_balance=50_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)]
    real_sum = compute_account_summary_from_holdings("U1234567", "Real", True, [], ccy)
    fb_real = FakeLiveBroker("U1234567", real_sum, [], ccy)
    with pytest.raises(PermissionError):
        fb_real.cancel_order(1001)


# ======================================================================
# 未來財報與總經日曆：官方日期核對、示範標註、Nasdaq 即時財報解析與隔離測試
# ======================================================================
def test_calendar_official_dates_and_live_nasdaq_earnings() -> None:
    from datetime import date as _d
    from core.macro_context import DEFAULT_MACRO_CALENDAR, DEMO_EARNINGS_CALENDAR, MacroContextProvider

    # 1. 官方 FOMC 與 2027/02 BLS 日期正確性（已修正 2026-12-16 -> 2026-12-09）
    macro_dates = {e.event_date: e.title for e in DEFAULT_MACRO_CALENDAR}
    assert "2026-12-09" in macro_dates and "FOMC" in macro_dates["2026-12-09"]
    assert "2026-12-16" not in macro_dates
    assert "2027-02-05" in macro_dates and "NFP" in macro_dates["2027-02-05"]
    assert "2027-02-11" in macro_dates and "CPI" in macro_dates["2027-02-11"]

    # 2. 示範個股財報明確標註「往年慣例預估・示範」
    assert all("往年慣例預估・示範" in e.title and e.source == "demo" for e in DEMO_EARNINGS_CALENDAR)

    # 3. Nasdaq 公開財報 JSON 解析器測試（有公告日、未公告日、ETF None）
    assert (
        MacroContextProvider.parse_nasdaq_earnings_json(
            '{"data": {"announcement": "Earnings announcement* for TSLA: Jan 27, 2027"}}'
        )
        == "2027-01-27"
    )
    assert (
        MacroContextProvider.parse_nasdaq_earnings_json(
            '{"data": {"announcement": "Earnings announcement* for PLTR: Feb 1, 2027"}}'
        )
        == "2027-02-01"
    )
    assert (
        MacroContextProvider.parse_nasdaq_earnings_json(
            '{"data": {"announcement": "Earnings announcement* for NVDA: "}}'
        )
        is None
    )
    assert MacroContextProvider.parse_nasdaq_earnings_json('{"data": null}') is None

    # 4. 聯網模式 (live) 絕不混入 DEMO_EARNINGS_CALENDAR，僅顯示官方總經 + Nasdaq 回傳之持倉財報
    mp = MacroContextProvider()
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    mp._earnings_cache["TSLA"] = (today_utc, "2027-01-27")
    mp._earnings_cache["NVDA"] = (today_utc, None)  # 未公告，不得虛構
    evs_live = mp.get_upcoming_events(
        held_symbols=["TSLA", "NVDA"],
        days_ahead=90,
        today=_d(2026, 12, 9),
        data_mode="live",
    )
    assert all(e.source != "demo" for e in evs_live)
    assert any(e.symbol == "TSLA" and e.event_date == "2027-01-27" and e.source == "nasdaq" and e.is_held_position for e in evs_live)
    assert not any(e.symbol == "NVDA" for e in evs_live)
    assert any(e.event_date == "2026-12-09" and e.days_until == 0 and e.weekday_zh == "週三" for e in evs_live)

    # 5. 台北時間 (UTC+8) 換算驗證（含冬令／夏令日光節約、跨日凌晨、日本央行與盤後）
    from core.macro_context import compute_taipei_time_label

    assert "12/10 (週四) 03:00" in compute_taipei_time_label("2026-12-09", "14:00", "America/New_York")  # 冬令 EST +13h
    assert "07/16 (週四) 02:00" in compute_taipei_time_label("2026-07-15", "14:00", "America/New_York")  # 夏令 EDT +12h
    assert compute_taipei_time_label("2026-12-10", "08:30", "America/New_York") == "當日 21:30"
    assert compute_taipei_time_label("2026-12-18", "11:30-12:30", "Asia/Tokyo") == "當日約 10:30~11:30"
    assert "05:00 後" in compute_taipei_time_label("2027-01-28", "after_hours", "America/New_York")
    assert "未公布時段" in compute_taipei_time_label("2027-01-27", None, "America/New_York", "公司財報")


# ======================================================================
# 改進 ①：CSV 持倉匯入（標準 CSV 與 IBKR Activity Statement 自動偵測）
# ======================================================================
def test_csv_portfolio_import_standard_and_ibkr_statement() -> None:
    from core.ib_mock_adapter import MockIBAdapter, SAMPLE_PORTFOLIO_CSV, parse_portfolio_csv

    # 1. 標準範本 CSV 匯入
    md = MarketDataProvider(data_mode="demo")
    broker = MockIBAdapter(md, "scenario_a_balanced")
    info = broker.load_csv_portfolio(SAMPLE_PORTFOLIO_CSV)
    assert info["format"] == "標準持倉 CSV"
    assert info["positions_count"] == 3
    assert info["currencies_count"] == 2
    assert broker.scenario_key == "custom_csv"
    syms = {p.symbol for p in broker.get_positions()}
    assert syms == {"SPY", "NVDA", "AAPL"}
    assert broker.get_account_summary().unprotected_positions_count == 1  # NVDA 未設停損

    # 2. IBKR Activity Statement 格式自動偵測
    ibkr_csv = (
        "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value\n"
        "Open Positions,Data,Summary,Stocks,USD,MSFT,50,1,410.0,20500,425.0,21250\n"
        "Open Positions,Data,Summary,Stocks,USD,NVDA,100,1,120.0,12000,132.0,13200\n"
        "Open Positions,Total,,Stocks,USD,,,,,,34450\n"
        "Cash Report,Header,Currency Summary,Currency,Total\n"
        "Cash Report,Data,Ending Cash,USD,25000\n"
    )
    pos_list, cash_list, fmt = parse_portfolio_csv(ibkr_csv)
    assert fmt == "IBKR Activity Statement"
    assert len(pos_list) == 2 and {p["symbol"] for p in pos_list} == {"MSFT", "NVDA"}
    assert len(cash_list) == 1 and cash_list[0]["currency"] == "USD" and cash_list[0]["cash_balance"] == 25_000.0


# ======================================================================
# 改進 ②：未公告財報日之個股自動依前季實際財報日 +91 天推算（ETF 不虛構）
# ======================================================================
def test_historical_cycle_earnings_estimation_fallback() -> None:
    from datetime import date as _d
    from core.macro_context import MacroContextProvider

    raw_nvda = '{"data":{"earningsSurpriseTable":{"rows":[{"dateReported":"11/17/2026"},{"dateReported":"8/26/2026"}]}}}'
    last_rep = MacroContextProvider.parse_nasdaq_last_reported_json(raw_nvda)
    assert last_rep == "2026-11-17"
    est_next = MacroContextProvider.estimate_next_earnings_from_last(last_rep, ref_today=_d(2026, 12, 12))
    assert est_next == "2027-02-16"  # 11/17 + 91 天 = 2/16 (週二)

    # ETF 回傳空列表 -> None，絕不虛構財報日
    assert MacroContextProvider.parse_nasdaq_last_reported_json('{"data":{"earningsSurpriseTable":{"rows":[]}}}') is None

    # 聯網模式整合：estimated_cycle 標註非官方來源
    mp = MacroContextProvider()
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    mp._earnings_cache["NVDA"] = (today_utc, "2027-02-16", "estimated_cycle", "2026-11-17")  # type: ignore[assignment]
    evs = mp.get_upcoming_events(held_symbols=["NVDA"], days_ahead=90, today=_d(2026, 12, 12), data_mode="live")
    nvda_ev = next((e for e in evs if e.symbol == "NVDA"), None)
    assert nvda_ev is not None
    assert nvda_ev.source == "estimated_cycle"
    assert "推算・非官方" in nvda_ev.title


# ======================================================================
# 改進 ③：盤中自動巡檢警示評估、訊息格式化與推播防呆驗證
# ======================================================================
def test_intraday_alert_monitor_rules_and_formatting() -> None:
    from datetime import date as _d
    from core.alert_monitor import (
        AlertConfig,
        evaluate_account_alerts,
        format_alert_message,
        send_alert_notification,
    )
    from core.macro_context import MacroContextProvider

    md = MarketDataProvider(data_mode="demo")
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    summary = broker_b.get_account_summary()
    positions = broker_b.get_positions()
    mp = MacroContextProvider()
    evs = mp.get_upcoming_events(held_symbols=["NVDA", "TSLA"], days_ahead=14, today=_d(2026, 12, 9), data_mode="demo")

    cfg = AlertConfig(cushion_warn_pct=15.0, cushion_crit_pct=10.0, warn_unprotected_positions=True, upcoming_event_days=3)
    alerts = evaluate_account_alerts(summary, positions, evs, cfg)
    codes = {a.code for a in alerts}
    assert "CUSHION_WARN" in codes or "CUSHION_CRIT" in codes
    assert "UNPROTECTED_POS" in codes
    assert "IMMINENT_EVENT" in codes

    msg = format_alert_message(summary, alerts)
    assert "LiquidityGuard AI 盤中巡檢" in msg and "台北" in msg

    # 未設定管道或無效網址時安全回傳 False，不拋例外
    ok_none, _ = send_alert_notification(AlertConfig(channel="none"), msg, force_test=True)
    assert ok_none is False
    ok_bad, _ = send_alert_notification(AlertConfig(channel="webhook", webhook_url="not-a-url"), msg, force_test=True)
    assert ok_bad is False

    # 開盤時段閘門驗證（RTH 正規盤、23/5 夜盤與週末休市靜音）
    from core.alert_monitor import is_us_market_open

    # 美東 2026-12-10 (週四) 10:00 EST = 15:00 UTC -> 正規盤開盤中
    thu_open = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
    assert is_us_market_open(thu_open, "rth")[0] is True
    # 美東 2026-12-12 (週六) 10:00 EST = 15:00 UTC -> 週末休市
    sat_closed = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
    assert is_us_market_open(sat_closed, "rth")[0] is False
    assert is_us_market_open(sat_closed, "23x5")[0] is False
    # 美東 2026-12-13 (週日) 21:30 EST = 2026-12-14 02:30 UTC -> 23/5 夜盤開盤、但非正規盤
    sun_night = datetime(2026, 12, 14, 2, 30, tzinfo=timezone.utc)
    assert is_us_market_open(sun_night, "rth")[0] is False
    assert is_us_market_open(sun_night, "23x5")[0] is True
    # 美東 2026-12-14 (週一) 20:30 EST = 2026-12-15 01:30 UTC -> 23/5 每日維護休市 1 小時
    mon_maint = datetime(2026, 12, 15, 1, 30, tzinfo=timezone.utc)
    assert is_us_market_open(mon_maint, "23x5")[0] is False
    # 休市時自動推播必須被擋下（即使 URL 有效）
    ok_closed, reason_closed = send_alert_notification(
        AlertConfig(channel="webhook", webhook_url="https://example.com/hook", market_hours_only=True, session_mode="rth"),
        msg,
        force_test=False,
        now_utc=sat_closed,
    )
    assert ok_closed is False and "暫停" in reason_closed


# ======================================================================
# 經濟面 → 帳戶強平瀑布拆解恆等式驗證（基準 + 股市 + 匯率 + 保證金變動 == 壓力後剩餘）
# ======================================================================
def test_stress_waterfall_accounting_identity() -> None:
    md = MarketDataProvider(data_mode="demo")
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    tester = PortfolioStressTester(target_min_cushion_pct=15.0)
    rep = tester.run_stress_test(
        broker_b,
        custom_spy_shock_pct=-25.0,
        custom_margin_hike_mult=1.4,
        custom_fx_shock_pct=12.0,
    )
    wf = rep.scenarios[-1]
    reconstructed = (
        wf.baseline_excess_liquidity
        + wf.projected_portfolio_pnl_usd
        + wf.projected_fx_impact_usd
        + wf.margin_change_impact_usd
    )
    assert reconstructed == pytest.approx(wf.projected_excess_liquidity, abs=0.1)
    assert wf.projected_portfolio_pnl_usd < 0
    assert wf.projected_fx_impact_usd < 0
    assert wf.projected_excess_liquidity < 0  # 高槓桿劇本 B 在 2022 升息情境下跌破 $0 強平線


# ======================================================================
# 實測 P0 守門員回歸測試：否定句、停損方向填反、賣超轉放空與統一融資利率
# ======================================================================
def test_p0_gatekeeper_negation_inverted_stop_and_oversell_guards() -> None:
    md = MarketDataProvider(data_mode="demo")
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    copilot = LiquidityGuardCopilot(provider="offline")
    gate = PreTradeRiskGatekeeper()

    # 1. 否定句絕不能變成買單，且不得擅自捏造 150 股排入待核准
    neg_res = copilot.chat("我不想買 NVDA，只想知道目前槓桿多少", broker_a, md)
    assert neg_res.staged_orders == []
    assert "槓桿" in neg_res.reply_markdown

    # 1b. 未填股數的買賣詢問不得捏造預設 150 股排單
    no_qty_res = copilot.chat("我想買 NVDA", broker_a, md)
    assert no_qty_res.staged_orders == []
    assert "請提供明確委託數量" in no_qty_res.reply_markdown

    # 2. 停損價方向填反（買進限價 138.50、停損 150.0）必須紅燈攔截且禁止送單
    inv_res = gate.evaluate(
        broker_a,
        md,
        OrderProposal(symbol="NVDA", side=OrderSide.BUY, quantity=50, limit_price=138.5, stop_loss_price=150.0),
    )
    assert inv_res.verdict == RiskVerdict.REJECT
    assert inv_res.submit_allowed is False
    assert inv_res.max_safe_quantity == 0.0
    assert any("停損方向錯誤" in r for r in inv_res.reasons)

    # 3. 賣超持股（持有 100 股 AAPL 卻賣 500 股 -> 誤轉放空 400 股）必須紅燈攔截，安全上限壓回 100 股，且對話不得排入 500 股
    over_res = gate.evaluate(
        broker_a,
        md,
        OrderProposal(symbol="AAPL", side=OrderSide.SELL, quantity=500),
    )
    assert over_res.verdict == RiskVerdict.REJECT
    assert over_res.submit_allowed is False
    assert over_res.max_safe_quantity == 100.0
    assert any("賣超持股" in r for r in over_res.reasons)

    over_chat = copilot.chat("賣出 500 股 AAPL", broker_a, md)
    assert over_chat.staged_orders == []

    # 4. 示範帳本美元融資利率統一為 5.39%（與總經頁 EFFR 3.89% + 1.50% 一致）
    usd_c = next(c for c in broker_a.get_currency_balances() if c.currency == "USD")
    assert usd_c.borrow_apr == pytest.approx(0.0539, abs=1e-4)


# ======================================================================
# 實測第二輪 6 項邊界條件回歸測試：
# 1. 價量並存不誤抓價格為股數  2. 總經+下單優先走守門員  3. IBKR 主從停損單 parentId
# 4. 零持股賣出攔截放空        5. 彈性否定句不漏網        6. 正反問句不誤判為否定
# ======================================================================
def test_p0_round2_six_edge_cases() -> None:
    md = MarketDataProvider(data_mode="demo")
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    copilot = LiquidityGuardCopilot(provider="offline")
    gate = PreTradeRiskGatekeeper()

    # 1. 「NVDA 現價 138，我想買進 20 股」必須解析為 20 股（不可誤抓 138 股），且對話僅產出草稿不自動排單
    price_qty_res = copilot.chat("NVDA 現價 138，我想買進 20 股", broker_a, md)
    assert "BUY 20 NVDA" in price_qty_res.reply_markdown
    assert "BUY 138 NVDA" not in price_qty_res.reply_markdown
    assert price_qty_res.staged_orders == []
    assert len(price_qty_res.draft_orders) == 1
    assert price_qty_res.draft_orders[0].quantity == 20.0

    # 2. 「CPI 公布前買進 30 股 TSLA」必須進入下單前守門員試算（並附帶總經跳空提示），不可只回總經分析
    cpi_order_res = copilot.chat("CPI 公布前買進 30 股 TSLA", broker_a, md)
    assert "下單前風控守門員試算" in cpi_order_res.reply_markdown
    assert "BUY 30 TSLA" in cpi_order_res.reply_markdown
    assert "總經／事件跳空風險補充" in cpi_order_res.reply_markdown
    assert any("evaluate_pretrade_order" in str(tc) for tc in cpi_order_res.tool_calls_made)

    # 3. LiveIBAdapter 主從停損單 (Bracket Order) 必須設定 parent.transmit=False、child.parentId=parent.orderId、child.transmit=True
    from core.ib_live_adapter import LiveIBAdapter
    from core.models import OrderType

    live = LiveIBAdapter(md)
    prop_with_stop = OrderProposal(
        symbol="NVDA",
        side=OrderSide.BUY,
        quantity=20,
        order_type=OrderType.LMT,
        limit_price=135.0,
        stop_loss_price=125.0,
    )
    parent_ord, stop_ord = live._build_bracket_orders(prop_with_stop, parent_order_id=9001)
    assert parent_ord.orderId == 9001
    assert parent_ord.transmit is False
    assert stop_ord is not None
    assert stop_ord.parentId == 9001
    assert stop_ord.transmit is True
    assert stop_ord.action == "SELL"
    assert stop_ord.auxPrice == pytest.approx(125.0)

    # 4. 沒有持股也能賣出（「賣出 50 股 TSLA」，Scenario A 持有 0 股 TSLA）必須紅燈攔截且不得排單
    naked_short_res = gate.evaluate(
        broker_a,
        md,
        OrderProposal(symbol="TSLA", side=OrderSide.SELL, quantity=50),
    )
    assert naked_short_res.verdict == RiskVerdict.REJECT
    assert naked_short_res.submit_allowed is False
    assert naked_short_res.max_safe_quantity == 0.0
    assert any("無持股放空攔截" in r for r in naked_short_res.reasons)

    naked_short_chat = copilot.chat("賣出 50 股 TSLA", broker_a, md)
    assert naked_short_chat.staged_orders == []
    assert "無持股放空攔截" in naked_short_chat.reply_markdown

    # 5. 彈性否定句（「我沒有打算買進 10 股 AAPL」）不得產生買單或草稿
    flex_neg_res = copilot.chat("我沒有打算買進 10 股 AAPL", broker_a, md)
    assert flex_neg_res.staged_orders == []
    assert flex_neg_res.draft_orders == []
    assert "下單前風控守門員試算" not in flex_neg_res.reply_markdown

    # 6. 正反問句（「你覺得要不要買 100 股 NVDA？」）不可因含有「不要買」而誤判為否定句，應正確審查 NVDA
    ask_res = copilot.chat("你覺得要不要買 100 股 NVDA？", broker_a, md)
    assert "下單前風控守門員試算" in ask_res.reply_markdown
    assert "BUY 100 NVDA" in ask_res.reply_markdown


# ======================================================================
# 架構級雙重防線回歸測試：
# 1. 聊天僅試算、列「我理解的是」、不自動排入待核准
# 2. 賣壓不當賣出、持有200再買20抓20、不太想買屬否定
# 3. 累計待核准重複賣出攔截 + 核准送出前終極複檢 (verify_order_before_execution)
# ======================================================================
def test_architectural_guards_dry_run_chat_and_final_execution_gate() -> None:
    from core.risk_engine import verify_order_before_execution

    md = MarketDataProvider(data_mode="demo")
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    copilot = LiquidityGuardCopilot(provider="offline")

    # 1. 「賣壓很大，我想買進 20 股 NVDA」必須辨識為 BUY 20 NVDA（不可被「賣壓」誤判為 SELL）
    r_sell_pressure = copilot.chat("賣壓很大，我想買進 20 股 NVDA", broker_a, md)
    assert "我理解的是：`買進 (BUY)` ／ `NVDA` ／ `20 股`" in r_sell_pressure.reply_markdown
    assert r_sell_pressure.staged_orders == []
    assert len(r_sell_pressure.draft_orders) == 1
    assert r_sell_pressure.draft_orders[0].side == OrderSide.BUY
    assert r_sell_pressure.draft_orders[0].quantity == 20.0

    # 2. 「我持有 200 股 NVDA，想再買進 20 股」必須解析為 BUY 20 NVDA（不可誤抓持有數 200）
    r_hold_add = copilot.chat("我持有 200 股 NVDA，想再買進 20 股", broker_a, md)
    assert "我理解的是：`買進 (BUY)` ／ `NVDA` ／ `20 股`" in r_hold_add.reply_markdown
    assert r_hold_add.staged_orders == []
    assert len(r_hold_add.draft_orders) == 1
    assert r_hold_add.draft_orders[0].quantity == 20.0

    # 3. 「我不太想買 10 股 TSLA」必須判為否定句，不得產出買單草稿
    r_reluctant = copilot.chat("我不太想買 10 股 TSLA", broker_a, md)
    assert r_reluctant.staged_orders == []
    assert r_reluctant.draft_orders == []
    assert "下單前風控守門員試算" not in r_reluctant.reply_markdown

    # 4. 重複輸入「賣出 100 股 AAPL」（帳戶僅持有 100 股 AAPL）：
    #    第一張草稿通過試算並由人工加入待核准後，第二張再試算必須計入待核准委託而紅燈攔截
    r_sell_1 = copilot.chat("賣出 100 股 AAPL", broker_a, md, pending_orders=[])
    assert len(r_sell_1.draft_orders) == 1
    first_order = r_sell_1.draft_orders[0]

    r_sell_2 = copilot.chat("賣出 100 股 AAPL", broker_a, md, pending_orders=[first_order])
    assert r_sell_2.draft_orders == []
    assert "累計賣超" in r_sell_2.reply_markdown

    # 5. 送出前終極複檢：即使兩張 SELL 100 AAPL 同時存在於待核准佇列，
    #    送出第一張（不計第二張）或第二張在第一張成交後再核准，都絕不可能繞過放空攔截
    dup_order = first_order.model_copy(deep=True)
    ok_dup, msg_dup, _ = verify_order_before_execution(broker_a, md, dup_order, pending_orders=[first_order])
    assert ok_dup is False
    assert "累計賣超" in msg_dup

    # 執行第一張賣出 100 股 AAPL（持倉歸零）
    ok_first, _, _ = verify_order_before_execution(broker_a, md, first_order, pending_orders=[])
    assert ok_first is True
    broker_a.execute_order(first_order)

    # 再按核准送出第二張賣出 100 股 AAPL -> 必須以最新持倉 (0 股) 重跑風控並紅燈攔截！
    ok_second, msg_second, _ = verify_order_before_execution(broker_a, md, dup_order, pending_orders=[])
    assert ok_second is False
    assert "無持股放空攔截" in msg_second


# ======================================================================
# 第三輪 QA 深度回歸測試（11 項：限價不改市價、買單不充持股、券商掛單計入、
# CSV 幣別／現價保留／Average Cost 警告、無代號反問、未來再賣不誤判、多標的拆分、英文否定）
# ======================================================================
def test_round3_math_csv_broker_open_orders_and_chat_guards() -> None:
    md = MarketDataProvider(data_mode="demo")
    gate = PreTradeRiskGatekeeper()
    copilot = LiquidityGuardCopilot(provider="offline")

    # 1. 限價絕不可改寫既有持倉市價：劇本 B 買 10 股 NVDA，限價 160 必須比限價 138.5 更耗流動性（不可反而變安全）
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    res_138 = gate.evaluate(broker_b, md, OrderProposal(symbol="NVDA", side=OrderSide.BUY, quantity=10, limit_price=138.5))
    res_160 = gate.evaluate(broker_b, md, OrderProposal(symbol="NVDA", side=OrderSide.BUY, quantity=10, limit_price=160.0))
    assert res_160.post_excess_liquidity < res_138.post_excess_liquidity

    # 2. 未成交的買單絕不可當成可賣持股：持有 0 股 TSLA 且待核准有 BUY 50 TSLA，賣出 50 股 TSLA 仍必須紅燈攔截
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    pending_buy_tsla = OrderProposal(symbol="TSLA", side=OrderSide.BUY, quantity=50, limit_price=250.0)
    res_sell_tsla = gate.evaluate(
        broker_a,
        md,
        OrderProposal(symbol="TSLA", side=OrderSide.SELL, quantity=50),
        pending_orders=[pending_buy_tsla],
    )
    assert res_sell_tsla.verdict == RiskVerdict.REJECT
    assert res_sell_tsla.submit_allowed is False
    assert any("無持股放空攔截" in r for r in res_sell_tsla.reasons)

    # 3. 券商端已送出但未成交之主動賣單 (LMT) 必須計入審查，連續賣出 AAPL 100 股應紅燈攔截
    class BrokerWithWorkingSell(MockIBAdapter):
        def get_open_orders(self) -> List[Dict[str, Any]]:
            return [
                {
                    "order_id": 7777,
                    "symbol": "AAPL",
                    "side": "SELL",
                    "order_type": "LMT",
                    "quantity": 100.0,
                    "price": 230.0,
                    "status": "Submitted",
                }
            ]

    broker_open = BrokerWithWorkingSell(md, "scenario_a_balanced")
    res_open_dup = gate.evaluate(broker_open, md, OrderProposal(symbol="AAPL", side=OrderSide.SELL, quantity=100))
    assert res_open_dup.verdict == RiskVerdict.REJECT
    assert any("累計賣超" in r for r in res_open_dup.reasons)

    # 4 & 5 & 6. CSV 匯入：日股 JPY 折算美元（不被算成 $250,000）、保留 CSV 現價（SPY 595 不變 602）、識別 Average Cost 與缺成本警告
    csv_jpy_and_spy = (
        "Symbol,Quantity,Average Cost,Market Price,Currency\n"
        "SPY,10,585.0,595.0,USD\n"
        "7203,100,2400.0,2500.0,JPY\n"
    )
    broker_csv = MockIBAdapter(md, "scenario_a_balanced")
    imp = broker_csv.load_csv_portfolio(csv_jpy_and_spy)
    pos_map = {p.symbol: p for p in broker_csv.get_positions()}
    assert pos_map["SPY"].market_price == pytest.approx(595.0, abs=0.01)
    assert pos_map["SPY"].avg_cost == pytest.approx(585.0, abs=0.01)
    # 100 股 × ¥2,500 × 0.00658 ≈ $1,645 USD（絕非 $250,000）
    assert pos_map["7203"].market_value_usd < 5_000.0
    assert any("JPY" in w for w in imp["warnings"])

    csv_no_cost = "symbol,quantity,market_price,currency\nAAPL,10,220.0,USD\n"
    imp_no_cost = broker_csv.load_csv_portfolio(csv_no_cost)
    assert any("未讀到成本欄位" in w for w in imp_no_cost["warnings"])

    # 7. 無英文代號（如「買進 20 股微軟」或「買進 10 股」）不得猜成 NVDA，必須反問且不產草稿
    r_no_sym_1 = copilot.chat("買進 20 股微軟", broker_a, md)
    assert r_no_sym_1.draft_orders == [] and "英文代號" in r_no_sym_1.reply_markdown
    r_no_sym_2 = copilot.chat("買進 10 股", broker_a, md)
    assert r_no_sym_2.draft_orders == [] and "英文代號" in r_no_sym_2.reply_markdown

    # 8. 「想買 20 股 NVDA，之後漲了再賣」必須辨識為 BUY 20 NVDA（不可被「再賣」當成 SELL）
    r_future_sell = copilot.chat("想買 20 股 NVDA，之後漲了再賣", broker_a, md)
    assert len(r_future_sell.draft_orders) == 1
    assert r_future_sell.draft_orders[0].side == OrderSide.BUY
    assert r_future_sell.draft_orders[0].quantity == 20.0

    # 9. 「賣掉 50 股 NVDA 換成買進 10 股 AAPL」屬多標的混合指令，不可錯配成買 10 股 NVDA
    r_multi = copilot.chat("賣掉 50 股 NVDA 換成買進 10 股 AAPL", broker_a, md)
    assert r_multi.draft_orders == []
    assert "多檔標的" in r_multi.reply_markdown

    # 10. 「don't buy 20 NVDA」英文否定句不可產生買進草稿
    r_en_neg = copilot.chat("don't buy 20 NVDA", broker_a, md)
    assert r_en_neg.draft_orders == []
    assert r_en_neg.staged_orders == []


# ======================================================================
# 第四輪 QA 回歸測試：
# 1. 未成交賣單絕不提前釋放保證金（單向保守原則）
# 2. 「漲了／跌了／等…賣／買」3 句退步修復（且不破壞「之後漲了再賣」）
# 3. TWS 賣光持股時既有停損單未連動提醒 + 部分成交單只扣 remaining_quantity
# 4. CSV IBKR 選擇權 Multiplier=100 ($1,200 而非 $12) + 成本現價皆缺不虛增損益
# 5. 減碼=賣出、買進 -20 股攔截、0.5 股不變 0 股、BRK.B 不被切成 BRK
# ======================================================================
def test_round4_conservative_pending_sells_tws_csv_and_chat_regressions() -> None:
    md = MarketDataProvider(data_mode="demo")
    gate = PreTradeRiskGatekeeper()
    copilot = LiquidityGuardCopilot(provider="offline")

    # 1. 核心保守原則：劇本 B 買進 50 股 AAPL，即使佇列中有三張大額未成交賣單，也絕不可提前算成已釋放保證金！
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    base_buy = gate.evaluate(broker_b, md, OrderProposal(symbol="AAPL", side=OrderSide.BUY, quantity=50))
    assert base_buy.verdict == RiskVerdict.REJECT

    three_unfilled_sells = [
        OrderProposal(symbol="NVDA", side=OrderSide.SELL, quantity=600, limit_price=140.0),
        OrderProposal(symbol="TSLA", side=OrderSide.SELL, quantity=200, limit_price=350.0),
        OrderProposal(symbol="PLTR", side=OrderSide.SELL, quantity=400, limit_price=70.0),
    ]
    with_sells_buy = gate.evaluate(
        broker_b,
        md,
        OrderProposal(symbol="AAPL", side=OrderSide.BUY, quantity=50),
        pending_orders=three_unfilled_sells,
    )
    assert with_sells_buy.verdict == RiskVerdict.REJECT
    assert with_sells_buy.post_cushion_pct == pytest.approx(base_buy.post_cushion_pct, abs=0.01)

    # 反之，未成交買單必須扣減可用流動性（讓結果更保守）
    unfilled_buy = [OrderProposal(symbol="MSFT", side=OrderSide.BUY, quantity=20, limit_price=430.0)]
    with_buys = gate.evaluate(
        broker_b,
        md,
        OrderProposal(symbol="AAPL", side=OrderSide.BUY, quantity=50),
        pending_orders=unfilled_buy,
    )
    assert with_buys.post_excess_liquidity < base_buy.post_excess_liquidity

    # 2. 聊天句型退步修復驗證
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    r_up_sell = copilot.chat("NVDA 漲了很多想賣 50 股", broker_a, md)
    assert len(r_up_sell.draft_orders) == 1
    assert r_up_sell.draft_orders[0].side == OrderSide.SELL and r_up_sell.draft_orders[0].quantity == 50.0

    r_wait_buy = copilot.chat("等一下想買 20 股 NVDA", broker_a, md)
    assert len(r_wait_buy.draft_orders) == 1
    assert r_wait_buy.draft_orders[0].side == OrderSide.BUY and r_wait_buy.draft_orders[0].quantity == 20.0

    r_drop_sell = copilot.chat("跌了先賣 50 股 NVDA，再買", broker_a, md)
    assert len(r_drop_sell.draft_orders) == 1
    assert r_drop_sell.draft_orders[0].side == OrderSide.SELL and r_drop_sell.draft_orders[0].quantity == 50.0

    r_still_ok = copilot.chat("想買 20 股 NVDA，之後漲了再賣", broker_a, md)
    assert len(r_still_ok.draft_orders) == 1
    assert r_still_ok.draft_orders[0].side == OrderSide.BUY and r_still_ok.draft_orders[0].quantity == 20.0

    # 3a. 賣光持股（Scenario A 持有 200 股 NVDA 且掛有 200 股 STP 停損單）必須出現黃燈與未連動停損提醒
    res_close_with_stp = gate.evaluate(broker_a, md, OrderProposal(symbol="NVDA", side=OrderSide.SELL, quantity=200))
    assert res_close_with_stp.verdict == RiskVerdict.WARNING
    assert any("既有停損掛單未連動提醒" in r for r in res_close_with_stp.reasons)

    # 3b. 部分成交掛單（總股數 100、已成交 60、剩餘未成交 remaining_quantity=40）：持有 100 股 AAPL 時再賣 60 股應放行，賣 61 股才攔截
    class BrokerPartialFill(MockIBAdapter):
        def get_open_orders(self) -> List[Dict[str, Any]]:
            return [
                {
                    "order_id": 8801,
                    "symbol": "AAPL",
                    "side": "SELL",
                    "order_type": "LMT",
                    "quantity": 40.0,
                    "remaining_quantity": 40.0,
                    "total_quantity": 100.0,
                    "filled_quantity": 60.0,
                    "price": 230.0,
                    "status": "Submitted",
                }
            ]

    broker_pf = BrokerPartialFill(md, "scenario_a_balanced")
    res_pf_60 = gate.evaluate(broker_pf, md, OrderProposal(symbol="AAPL", side=OrderSide.SELL, quantity=60))
    assert res_pf_60.verdict != RiskVerdict.REJECT
    res_pf_61 = gate.evaluate(broker_pf, md, OrderProposal(symbol="AAPL", side=OrderSide.SELL, quantity=61))
    assert res_pf_61.verdict == RiskVerdict.REJECT

    # 4a. IBKR Activity Statement 選擇權 Multiplier=100：2 口 × $6 應算成 $1,200（絕非 $12）
    ibkr_opt_csv = (
        "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value\n"
        "Open Positions,Data,Summary,Equity and Index Options,USD,AAPL 20DEC26 230 C,2,100,5.50,1100,6.00,1200\n"
    )
    broker_opt = MockIBAdapter(md, "scenario_a_balanced")
    imp_opt = broker_opt.load_csv_portfolio(ibkr_opt_csv)
    opt_pos = broker_opt.get_positions()[0]
    assert opt_pos.market_value_usd == pytest.approx(1200.0, abs=0.01)
    assert opt_pos.unrealized_pnl_usd == pytest.approx(100.0, abs=0.01)
    assert any("Multiplier = 100" in w for w in imp_opt["warnings"])

    # 4b. CSV 成本與現價都沒填時，未實現損益必須為 $0（絕不可成本=0 虛增獲利），且警告精準說明
    csv_both_missing = "symbol,quantity\nAAPL,10\nUNKNOWNXYZ,10\n"
    broker_bm = MockIBAdapter(md, "scenario_a_balanced")
    imp_bm = broker_bm.load_csv_portfolio(csv_both_missing)
    bm_map = {p.symbol: p for p in broker_bm.get_positions()}
    assert bm_map["AAPL"].unrealized_pnl_usd == pytest.approx(0.0, abs=0.01)
    assert bm_map["UNKNOWNXYZ"].unrealized_pnl_usd == pytest.approx(0.0, abs=0.01)
    assert any("未填寫成本與現價" in w for w in imp_bm["warnings"])

    # 5. 四項小問題：減碼、買進 -20 股、0.5 股顯示、BRK.B 代號完整保留
    r_trim = copilot.chat("減碼 30 股 AAPL", broker_a, md)
    assert len(r_trim.draft_orders) == 1 and r_trim.draft_orders[0].side == OrderSide.SELL and r_trim.draft_orders[0].quantity == 30.0

    r_neg_qty = copilot.chat("買進 -20 股 NVDA", broker_a, md)
    assert r_neg_qty.draft_orders == [] and "不得為負數" in r_neg_qty.reply_markdown

    r_frac = copilot.chat("買進 0.5 股 NVDA", broker_a, md)
    assert "0.5 股" in r_frac.reply_markdown
    assert "`0 股`" not in r_frac.reply_markdown
    assert len(r_frac.draft_orders) == 1 and r_frac.draft_orders[0].quantity == pytest.approx(0.5)

    md.set_custom_profile("BRK.B", price=455.0, beta=0.88, atr_14=5.2, adv_usd=1_500_000_000, spread_bps=1.5)
    r_brkb = copilot.chat("買進 10 股 BRK.B", broker_a, md)
    assert "`BRK.B`" in r_brkb.reply_markdown
    assert len(r_brkb.draft_orders) == 1 and r_brkb.draft_orders[0].symbol == "BRK.B"


def test_major_ai_earnings_in_calendar() -> None:
    """大型 AI 公司財報（NVDA/MSFT/GOOGL/META/AMZN/AMD/TSM/AVGO）無論是否持倉，皆應顯示於日曆（示範與聯網模式）。"""
    from datetime import date as _d
    from core.macro_context import MAJOR_AI_EARNINGS_SYMBOLS, MacroContextProvider

    mp = MacroContextProvider()
    # 1. 示範模式：即使完全未持有這些 AI 股，90 天內日曆仍涵蓋全部 8 檔大型 AI 指標股
    evs_demo = mp.get_upcoming_events(held_symbols=["AAPL"], days_ahead=90, today=_d(2026, 12, 15), data_mode="demo")
    demo_syms = {e.symbol for e in evs_demo if e.category == "公司財報"}
    for sym in MAJOR_AI_EARNINGS_SYMBOLS:
        assert sym in demo_syms, f"示範日曆缺少大型 AI 指標股 {sym}"
    # 非持倉 AI 股不可誤標為持倉
    msft_demo = next(e for e in evs_demo if e.symbol == "MSFT")
    assert not msft_demo.is_held_position

    # 2. 聯網模式：即使只持有 AAPL，亦會透過快取/Nasdaq 納入大型 AI 指標股（不混入 demo）
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for sym in MAJOR_AI_EARNINGS_SYMBOLS:
        mp._earnings_cache[sym] = (today_utc, None)  # 先預設無資料避免對外打網
    mp._earnings_cache["MSFT"] = (today_utc, "2027-01-27")
    mp._earnings_cache["NVDA"] = (today_utc, "2027-02-24", "estimated_cycle", "2026-11-25")  # type: ignore[assignment]
    mp._earnings_cache["AAPL"] = (today_utc, "2027-01-29")
    evs_live = mp.get_upcoming_events(held_symbols=["AAPL"], days_ahead=90, today=_d(2026, 12, 15), data_mode="live")
    assert all(e.source != "demo" for e in evs_live)
    assert any(e.symbol == "MSFT" and e.source == "nasdaq" and not e.is_held_position for e in evs_live)
    assert any(e.symbol == "NVDA" and e.source == "estimated_cycle" and not e.is_held_position for e in evs_live)
    assert any(e.symbol == "AAPL" and e.is_held_position for e in evs_live)

    # 3. 國際高峰會與川習會（示範與聯網皆應呈現）
    for ev_list in (evs_demo, evs_live):
        summits = [e for e in ev_list if e.category == "國際高峰會"]
        assert any("川習會" in e.title and e.event_date == "2026-12-15" for e in summits)
        assert any("達沃斯" in e.title and e.event_date == "2027-01-18" for e in summits)
        assert any("慕尼黑安全會議" in e.title and e.event_date == "2027-02-12" for e in summits)
