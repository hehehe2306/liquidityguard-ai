"""Automated unit tests verifying IBKR liquidity accounting, Pre-Trade Gatekeeper, Grid Simulator, Stress Tester, FX Manager, and Copilot."""

from agent.copilot import LiquidityGuardCopilot
from core.fx_manager import FxLiquidityManager
from core.grid_simulator import GridMarginSimulator
from core.ib_mock_adapter import MockIBAdapter
from core.market_data import MarketDataProvider
from core.models import OrderProposal, OrderSide, RiskVerdict
from core.risk_engine import PreTradeRiskGatekeeper
from core.stress_tester import PortfolioStressTester


def test_account_scenarios_and_beta_leverage() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    sum_a = broker_a.get_account_summary()
    assert sum_a.net_liquidation > 100_000
    assert sum_a.cushion > 0.30

    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    sum_b = broker_b.get_account_summary()
    # 高槓桿科技股帳戶：Beta 加權槓桿顯著高於原始槓桿，且 Cushion 低於 15% 安全線
    assert sum_b.beta_weighted_leverage > sum_b.gross_leverage
    assert sum_b.cushion < 0.15


def test_pretrade_gatekeeper_blocks_reckless_momentum_and_illiquid_stock() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    gate = PreTradeRiskGatekeeper()

    # 1. 高槓桿狀態下盲目追高買進 400 股 TSLA -> 必須被 REJECT 攔截
    reckless_buy = OrderProposal(symbol="TSLA", side=OrderSide.BUY, quantity=400)
    res_reject = gate.evaluate(broker_b, md, reckless_buy)
    assert res_reject.verdict == RiskVerdict.REJECT
    assert res_reject.max_safe_quantity < 400

    # 2. 減倉賣出 300 股 NVDA -> 屬於釋放流動性，超額流動性提升且 PASS
    reduce_sell = OrderProposal(symbol="NVDA", side=OrderSide.SELL, quantity=300)
    res_pass = gate.evaluate(broker_b, md, reduce_sell)
    assert res_pass.verdict == RiskVerdict.PASS
    assert res_pass.post_excess_liquidity > res_pass.pre_excess_liquidity

    # 3. 穩健帳戶買進巨量冷門低流動性股 ILLQ -> 佔 ADV 過高觸發流動性陷阱攔截
    broker_a = MockIBAdapter(md, "scenario_a_balanced")
    illq_buy = OrderProposal(symbol="ILLQ", side=OrderSide.BUY, quantity=3000, stop_loss_price=15.0)
    res_illq = gate.evaluate(broker_a, md, illq_buy)
    assert res_illq.verdict == RiskVerdict.REJECT
    assert res_illq.market_liquidity_grade.startswith("D")


def test_grid_simulator_detects_forced_liquidation_before_stop() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker_b = MockIBAdapter(md, "scenario_b_high_leverage")
    sim = GridMarginSimulator()

    # 在高槓桿帳戶再開大單位 TSLA 網格：必定在跌到破網停損價前先觸發 IB 強制平倉
    danger_grid = sim.simulate(broker_b, md, symbol="TSLA", grid_count=8, shares_per_grid=80)
    assert danger_grid.verdict == RiskVerdict.REJECT
    assert danger_grid.liquidated_before_stop is True

    # 在穩健帳戶使用建議安全股數開 SPY 網格：可安全通過破網測試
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
    assert fx_rep.total_haircut_loss_usd > 2_000
    assert fx_rep.verdict in (RiskVerdict.WARNING, RiskVerdict.REJECT)

    # 執行台幣換美元平帳後，因消除了跨幣別 5% Haircut，含貸款資產 (ELV) 與超額流動性應立即上升！
    broker_c.execute_fx_conversion("TWD", "USD", 50_000.0)
    after_sum = broker_c.get_account_summary()
    assert after_sum.excess_liquidity > before_sum.excess_liquidity


def test_offline_cro_copilot_end_to_end() -> None:
    md = MarketDataProvider(use_live_yfinance=False)
    broker = MockIBAdapter(md, "scenario_b_high_leverage")
    copilot = LiquidityGuardCopilot(provider="offline")

    resp = copilot.chat("NVDA 今天漲跌加速度很猛，我要追高買進 500 股 NVDA！", broker, md)
    assert "紅燈攔截" in resp.reply_markdown
    assert len(resp.tool_calls_made) >= 2
