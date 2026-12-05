"""High-fidelity Interactive Brokers (IBKR) Mock Adapter with 3 realistic trading scenarios for live demo."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from core.broker_base import BrokerAdapter
from core.market_data import MarketDataProvider
from core.models import (
    AccountSummary,
    AssetClass,
    CurrencyBalance,
    OrderProposal,
    OrderSide,
    Position,
)


SCENARIO_DESCRIPTIONS: Dict[str, str] = {
    "scenario_a_balanced": "劇本 A【穩健跨幣別配置帳戶】：零融資借款、流動性充裕 (Cushion ~84%)，適合展示「美股動態網格規劃」與「下單守門員試算」",
    "scenario_b_high_leverage": "劇本 B【高槓桿科技股滿倉警戒帳戶】：帳面獲利但集中高 Beta 股且無停損，Cushion 逼近警戒區！適合展示「攔截追高單」與「閃崩動態減倉」",
    "scenario_c_fx_carry": "劇本 C【借美元買美股之股匯雙殺帳戶】：放台幣與日圓抵押卻借 -$92,000 負美元買美股，適合展示「外幣折價、融資利息拖累與換匯平帳」",
}


class MockIBAdapter(BrokerAdapter):
    """內建高擬真 IBKR Reg-T 保證金與多幣別清算邏輯模擬器"""

    def __init__(self, market_data: MarketDataProvider, scenario_key: str = "scenario_a_balanced") -> None:
        self.market_data = market_data
        self.scenario_key = scenario_key
        self.account_id = "DU8829401 (IBKR Paper Sim)"
        self.positions: List[Position] = []
        self.currencies: List[CurrencyBalance] = []
        self.order_history: List[Dict[str, str | float]] = []
        self.load_scenario(scenario_key)

    def load_scenario(self, scenario_key: str) -> None:
        self.scenario_key = scenario_key
        self.positions = []
        self.currencies = []

        if scenario_key == "scenario_b_high_leverage":
            # 淨值約 $108k，但持倉總市值高達 ~$310k (槓桿近 2.9x，且多為高 Beta 股、未設停損)
            self.currencies = [
                CurrencyBalance(currency="USD", cash_balance=-198_500.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=0.063, credit_apr=0.043),
                CurrencyBalance(currency="TWD", cash_balance=200_000.0, fx_rate_to_usd=0.0308, collateral_haircut=0.05, borrow_apr=0.035, credit_apr=0.012),
            ]
            self.positions = [
                self._make_pos("NVDA", 950, 126.0, stop_loss=None),     # ~$131,575, Beta 1.82, 無停損
                self._make_pos("TSLA", 320, 310.0, stop_loss=None),     # ~$107,200, Beta 2.15, 無停損
                self._make_pos("PLTR", 650, 61.0, stop_loss=None),      # ~$44,525,  Beta 2.05, 無停損
                self._make_pos("TQQQ", 340, 78.0, stop_loss=69.0),      # ~$27,880,  3x ETF (75% 保證金!)
            ]
        elif scenario_key == "scenario_c_fx_carry":
            # 典型台灣/亞洲投資人誤區：入金台幣與日圓不換匯，直接買美股產生巨額負 USD 借款，外加 USD.JPY 外匯部位
            self.currencies = [
                CurrencyBalance(currency="USD", cash_balance=-92_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=0.063, credit_apr=0.043),
                CurrencyBalance(currency="TWD", cash_balance=2_600_000.0, fx_rate_to_usd=0.0308, collateral_haircut=0.05, borrow_apr=0.035, credit_apr=0.012),
                CurrencyBalance(currency="JPY", cash_balance=7_500_000.0, fx_rate_to_usd=0.00658, collateral_haircut=0.05, borrow_apr=0.018, credit_apr=0.002),
                CurrencyBalance(currency="EUR", cash_balance=12_000.0, fx_rate_to_usd=1.058, collateral_haircut=0.03, borrow_apr=0.048, credit_apr=0.028),
            ]
            self.positions = [
                self._make_pos("NVDA", 350, 131.0, stop_loss=122.0),
                self._make_pos("AAPL", 220, 224.0, stop_loss=212.0),
                self._make_pos("MSFT", 90, 418.0, stop_loss=None),
                self._make_pos("USD.JPY", 40_000, 149.50, stop_loss=146.80),
            ]
        else:
            # 預設劇本 A：穩健跨幣別配置帳戶 (NLV ~$165k, 適度持股 + 公債緩衝)
            self.currencies = [
                CurrencyBalance(currency="USD", cash_balance=42_500.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=0.063, credit_apr=0.043),
                CurrencyBalance(currency="TWD", cash_balance=450_000.0, fx_rate_to_usd=0.0308, collateral_haircut=0.05, borrow_apr=0.035, credit_apr=0.012),
            ]
            self.positions = [
                self._make_pos("SPY", 80, 585.0, stop_loss=572.0),
                self._make_pos("NVDA", 200, 128.0, stop_loss=122.0),
                self._make_pos("AAPL", 100, 225.0, stop_loss=None),
                self._make_pos("TLT", 180, 93.8, stop_loss=89.0),
            ]

    def _make_pos(self, symbol: str, qty: float, avg_cost: float, stop_loss: Optional[float]) -> Position:
        prof = self.market_data.get_profile(symbol)
        return Position(
            symbol=prof.symbol,
            asset_class=prof.asset_class,
            currency="USD",
            quantity=qty,
            avg_cost=avg_cost,
            market_price=prof.price,
            beta=prof.beta,
            atr_14=prof.atr_14,
            adv_usd=prof.adv_usd,
            spread_bps=prof.spread_bps,
            init_margin_rate=prof.init_margin_rate,
            maint_margin_rate=prof.maint_margin_rate,
            stop_loss_price=stop_loss,
        )

    def _refresh_prices(self) -> None:
        for p in self.positions:
            prof = self.market_data.get_profile(p.symbol)
            p.market_price = prof.price
            p.atr_14 = prof.atr_14
            p.beta = prof.beta

    def get_positions(self) -> List[Position]:
        self._refresh_prices()
        return [p.model_copy(deep=True) for p in self.positions]

    def get_currency_balances(self) -> List[CurrencyBalance]:
        return [c.model_copy(deep=True) for c in self.currencies]

    def get_account_summary(self) -> AccountSummary:
        self._refresh_prices()
        return compute_account_summary_from_holdings(
            account_id=self.account_id,
            scenario_name=SCENARIO_DESCRIPTIONS.get(self.scenario_key, self.scenario_key),
            is_live_ib=False,
            positions=self.positions,
            currencies=self.currencies,
        )

    def what_if_margin_impact(self, proposal: OrderProposal) -> Optional[Tuple[float, float, float]]:
        # 使用本地統一的 Reg-T 精算邏輯
        return None

    def execute_order(self, proposal: OrderProposal) -> Dict[str, str | float]:
        self._refresh_prices()
        prof = self.market_data.get_profile(proposal.symbol)
        exec_price = proposal.limit_price if (proposal.limit_price and proposal.limit_price > 0) else prof.price
        signed_qty = proposal.quantity if proposal.side == OrderSide.BUY else -proposal.quantity

        # 更新現金（STK 買賣收付 USD；FX 現貨調整外匯部位）
        usd_bal = next((c for c in self.currencies if c.currency == "USD"), None)
        if usd_bal is None:
            usd_bal = CurrencyBalance(currency="USD", cash_balance=0.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)
            self.currencies.insert(0, usd_bal)

        if prof.asset_class == AssetClass.STK:
            usd_bal.cash_balance -= signed_qty * exec_price

        existing = next((p for p in self.positions if p.symbol == prof.symbol), None)
        if existing is None:
            new_pos = self._make_pos(prof.symbol, signed_qty, exec_price, proposal.stop_loss_price)
            self.positions.append(new_pos)
        else:
            new_qty = existing.quantity + signed_qty
            if abs(new_qty) < 1e-6:
                self.positions.remove(existing)
            else:
                if (existing.quantity > 0 and signed_qty > 0) or (existing.quantity < 0 and signed_qty < 0):
                    existing.avg_cost = (
                        (abs(existing.quantity) * existing.avg_cost + abs(signed_qty) * exec_price) / abs(new_qty)
                    )
                elif (existing.quantity > 0 > new_qty) or (existing.quantity < 0 < new_qty):
                    existing.avg_cost = exec_price
                existing.quantity = new_qty
                if proposal.stop_loss_price:
                    existing.stop_loss_price = proposal.stop_loss_price

        record: Dict[str, str | float] = {
            "status": "FILLED (Simulated IBKR Paper)",
            "symbol": prof.symbol,
            "side": proposal.side.value,
            "quantity": proposal.quantity,
            "avg_fill_price": round(exec_price, 4),
            "stop_loss_attached": proposal.stop_loss_price or 0.0,
        }
        self.order_history.append(record)
        return record

    def execute_fx_conversion(self, from_currency: str, to_currency: str, to_amount: float) -> Dict[str, str | float]:
        src = next((c for c in self.currencies if c.currency == from_currency.upper()), None)
        dst = next((c for c in self.currencies if c.currency == to_currency.upper()), None)
        if src is None or dst is None:
            return {"status": "ERROR", "message": f"找不到指定幣別帳戶 ({from_currency} -> {to_currency})"}

        # 計算買入 to_amount 單位的 to_currency 需要多少 USD 等值，加計 0.2 bps IB IDEALPRO 換匯點差
        usd_needed = to_amount * dst.fx_rate_to_usd * 1.0002
        src_units_needed = usd_needed / src.fx_rate_to_usd
        if src.cash_balance < src_units_needed:
            src_units_needed = max(0.0, src.cash_balance)
            usd_actual = src_units_needed * src.fx_rate_to_usd / 1.0002
            to_amount = usd_actual / dst.fx_rate_to_usd

        src.cash_balance -= src_units_needed
        dst.cash_balance += to_amount
        record: Dict[str, str | float] = {
            "status": "FILLED (IBKR FXCONV)",
            "from_currency": src.currency,
            "sold_amount": round(src_units_needed, 2),
            "to_currency": dst.currency,
            "bought_amount": round(to_amount, 2),
        }
        self.order_history.append(record)
        return record


def compute_account_summary_from_holdings(
    account_id: str,
    scenario_name: str,
    is_live_ib: bool,
    positions: List[Position],
    currencies: List[CurrencyBalance],
) -> AccountSummary:
    """依照盈透證券 (IBKR) Reg-T 保證金與跨幣別抵押折扣規則精算帳戶核心流動性指標"""
    total_cash_usd = sum(c.usd_equivalent for c in currencies)
    effective_cash_collateral = sum(c.effective_collateral_usd for c in currencies)

    stock_equity = sum(p.market_value_usd for p in positions if p.asset_class == AssetClass.STK)
    fx_unrealized = sum(p.unrealized_pnl_usd for p in positions if p.asset_class == AssetClass.CASH)

    net_liquidation = total_cash_usd + stock_equity + fx_unrealized
    # Equity With Loan Value 扣除跨幣別非美現金的 Haircut 折價
    haircut_deduction = total_cash_usd - effective_cash_collateral
    equity_with_loan = net_liquidation - haircut_deduction

    gross_position_value = sum(p.abs_notional_usd for p in positions)
    init_margin_req = sum(p.init_margin_req_usd for p in positions)
    maint_margin_req = sum(p.maint_margin_req_usd for p in positions)

    available_funds = equity_with_loan - init_margin_req
    excess_liquidity = equity_with_loan - maint_margin_req
    # IB Reg-T SMA (Special Memorandum Account) 近似值：隔夜 Reg-T 50% 要求與可用資金較高者
    reg_t_50_req = sum(0.50 * p.abs_notional_usd for p in positions if p.asset_class == AssetClass.STK)
    sma = equity_with_loan - max(init_margin_req, reg_t_50_req)
    buying_power = max(0.0, available_funds * 4.0) if available_funds > 0 else 0.0

    nlv_safe = max(net_liquidation, 1.0)
    cushion = excess_liquidity / nlv_safe
    effective_margin_ratio_pct = (net_liquidation / maint_margin_req * 100.0) if maint_margin_req > 0 else 999.0
    gross_leverage = gross_position_value / nlv_safe

    signed_beta_dollars = sum(p.market_value_usd * p.beta for p in positions)
    beta_weighted_leverage = abs(signed_beta_dollars) / nlv_safe

    # 計算距離強平安全邊際：當 SPY 下跌 d (0 < d < 1) 時：
    # 每檔市值損失約 V_i * beta_i * d，同時多頭維持保證金亦隨市值縮水減少 V_i * beta_i * m_i * d
    # 因此每 1% 大盤下跌對 Excess Liquidity 的淨侵蝕斜率約為 sum(V_i * beta_i * (1 - m_i))
    net_liq_erosion_per_100pct_drop = sum(
        p.market_value_usd * p.beta * (1.0 - p.maint_margin_rate)
        for p in positions
        if p.market_value_usd * p.beta > 0
    )
    if excess_liquidity <= 0:
        distance_to_liq_pct = 0.0
    elif net_liq_erosion_per_100pct_drop <= 1.0:
        distance_to_liq_pct = 99.9
    else:
        distance_to_liq_pct = min(99.9, (excess_liquidity / net_liq_erosion_per_100pct_drop) * 100.0)

    unprotected_count = sum(1 for p in positions if p.stop_loss_price is None)

    return AccountSummary(
        account_id=account_id,
        scenario_name=scenario_name,
        is_live_ib=is_live_ib,
        base_currency="USD",
        net_liquidation=round(net_liquidation, 2),
        equity_with_loan=round(equity_with_loan, 2),
        total_cash_usd=round(total_cash_usd, 2),
        gross_position_value=round(gross_position_value, 2),
        init_margin_req=round(init_margin_req, 2),
        maint_margin_req=round(maint_margin_req, 2),
        available_funds=round(available_funds, 2),
        excess_liquidity=round(excess_liquidity, 2),
        sma=round(sma, 2),
        buying_power=round(buying_power, 2),
        cushion=round(cushion, 4),
        effective_margin_ratio_pct=round(effective_margin_ratio_pct, 2),
        gross_leverage=round(gross_leverage, 2),
        beta_weighted_leverage=round(beta_weighted_leverage, 2),
        distance_to_liquidation_pct=round(distance_to_liq_pct, 2),
        unprotected_positions_count=unprotected_count,
    )
