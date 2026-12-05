"""Module 1: Pre-Trade Risk Gatekeeper (evaluates account liquidity, margin cushion, market liquidity, and ATR stop-loss)."""

from __future__ import annotations

import math
from typing import List

from core.broker_base import BrokerAdapter
from core.ib_mock_adapter import compute_account_summary_from_holdings
from core.market_data import MarketDataProvider
from core.models import (
    AssetClass,
    CurrencyBalance,
    OrderProposal,
    OrderSide,
    Position,
    PreTradeCheckResult,
    RiskVerdict,
)


class PreTradeRiskGatekeeper:
    """下單前風控守門員：取代追高殺低，以超額流動性、風險係數與停損紀律裁決每一筆委託"""

    def __init__(
        self,
        min_safe_cushion_pct: float = 15.0,
        hard_min_cushion_pct: float = 10.0,
        max_single_trade_risk_pct_nlv: float = 2.0,
        max_beta_leverage: float = 2.2,
    ) -> None:
        self.min_safe_cushion_pct = min_safe_cushion_pct
        self.hard_min_cushion_pct = hard_min_cushion_pct
        self.max_single_trade_risk_pct_nlv = max_single_trade_risk_pct_nlv
        self.max_beta_leverage = max_beta_leverage

    def evaluate(
        self,
        broker: BrokerAdapter,
        market_data: MarketDataProvider,
        proposal: OrderProposal,
    ) -> PreTradeCheckResult:
        pre_summary = broker.get_account_summary()
        positions = broker.get_positions()
        currencies = broker.get_currency_balances()

        prof = market_data.get_profile(proposal.symbol)
        proposal.symbol = prof.symbol
        proposal.asset_class = prof.asset_class

        ref_price = proposal.limit_price if (proposal.limit_price and proposal.limit_price > 0) else prof.price
        signed_qty = proposal.quantity if proposal.side == OrderSide.BUY else -proposal.quantity

        if prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD."):
            order_notional_usd = abs(proposal.quantity)
        else:
            order_notional_usd = abs(proposal.quantity * ref_price)

        # 1. 評估標的市場流動性與滑價衝擊 (Market Liquidity & Participation Rate)
        adv_safe = max(prof.adv_usd, 1.0)
        adv_participation_pct = (order_notional_usd / adv_safe) * 100.0
        est_slippage_bps = prof.spread_bps * 0.5 + 35.0 * math.sqrt(order_notional_usd / adv_safe)

        if adv_participation_pct < 0.2 and prof.spread_bps <= 3.0:
            liq_grade = "A (深度極佳)"
        elif adv_participation_pct < 1.0 and prof.spread_bps <= 8.0:
            liq_grade = "B (流動性良好)"
        elif adv_participation_pct < 3.0 and prof.spread_bps <= 20.0:
            liq_grade = "C (流動性偏薄・留意滑價)"
        else:
            liq_grade = "D (流動性枯竭警告・停損易嚴重滑價)"

        # 2. 判斷此委託是否屬於「減倉降險單 (Risk-Reducing Order)」
        existing = next((p for p in positions if p.symbol == prof.symbol), None)
        existing_qty = existing.quantity if existing else 0.0
        is_reducing_position = (existing_qty > 0 and signed_qty < 0 and abs(signed_qty) <= existing_qty) or (
            existing_qty < 0 and signed_qty > 0 and abs(signed_qty) <= abs(existing_qty)
        )

        # 3. 模擬下單後持倉與保證金 (優先嘗試呼叫真實 IB whatIfOrder API，否則本地精算)
        sim_positions: List[Position] = [p.model_copy(deep=True) for p in positions]
        sim_currencies: List[CurrencyBalance] = [c.model_copy(deep=True) for c in currencies]

        usd_ccy = next((c for c in sim_currencies if c.currency == "USD"), None)
        if usd_ccy is None:
            usd_ccy = CurrencyBalance(currency="USD", cash_balance=0.0, fx_rate_to_usd=1.0, collateral_haircut=0.0)
            sim_currencies.insert(0, usd_ccy)

        if prof.asset_class == AssetClass.STK:
            usd_ccy.cash_balance -= signed_qty * ref_price

        sim_existing = next((p for p in sim_positions if p.symbol == prof.symbol), None)
        if sim_existing is None:
            sim_positions.append(
                Position(
                    symbol=prof.symbol,
                    asset_class=prof.asset_class,
                    currency="USD",
                    quantity=signed_qty,
                    avg_cost=ref_price,
                    market_price=ref_price,
                    beta=prof.beta,
                    atr_14=prof.atr_14,
                    adv_usd=prof.adv_usd,
                    spread_bps=prof.spread_bps,
                    init_margin_rate=prof.init_margin_rate,
                    maint_margin_rate=prof.maint_margin_rate,
                    stop_loss_price=proposal.stop_loss_price,
                )
            )
        else:
            new_qty = sim_existing.quantity + signed_qty
            if abs(new_qty) < 1e-6:
                sim_positions.remove(sim_existing)
            else:
                sim_existing.quantity = new_qty
                sim_existing.market_price = ref_price
                if proposal.stop_loss_price:
                    sim_existing.stop_loss_price = proposal.stop_loss_price

        post_summary = compute_account_summary_from_holdings(
            account_id=pre_summary.account_id,
            scenario_name=pre_summary.scenario_name,
            is_live_ib=pre_summary.is_live_ib,
            positions=sim_positions,
            currencies=sim_currencies,
        )

        # 若連線至真實 IB TWS，覆寫為官方 whatIfOrder 回傳之精確資產與保證金水位
        live_whatif = broker.what_if_margin_impact(proposal)
        if live_whatif is not None:
            post_elv, post_imr, post_mmr = live_whatif
            if post_elv > 0:
                post_summary.equity_with_loan = round(post_elv, 2)
                post_summary.net_liquidation = round(post_elv, 2)
            post_summary.init_margin_req = round(post_imr, 2)
            post_summary.maint_margin_req = round(post_mmr, 2)
            post_summary.available_funds = round(post_summary.equity_with_loan - post_imr, 2)
            post_summary.excess_liquidity = round(post_summary.equity_with_loan - post_mmr, 2)
            post_summary.cushion = round(post_summary.excess_liquidity / max(post_summary.net_liquidation, 1.0), 4)
            post_summary.effective_margin_ratio_pct = round(
                (post_summary.net_liquidation / post_mmr * 100.0) if post_mmr > 0 else 999.0, 2
            )
        elif pre_summary.is_live_ib:
            # 美股休市期間若 TWS whatIfOrder 未回傳預估值，以實際帳戶基準加計本次委託保證金增減量，確保前後基準完全一致
            base_est_imr = sum(p.init_margin_req_usd for p in positions)
            base_est_mmr = sum(p.maint_margin_req_usd for p in positions)
            imr_delta = post_summary.init_margin_req - base_est_imr
            mmr_delta = post_summary.maint_margin_req - base_est_mmr
            post_imr = max(0.0, pre_summary.init_margin_req + imr_delta)
            post_mmr = max(0.0, pre_summary.maint_margin_req + mmr_delta)
            post_summary.net_liquidation = pre_summary.net_liquidation
            post_summary.equity_with_loan = pre_summary.equity_with_loan
            post_summary.init_margin_req = round(post_imr, 2)
            post_summary.maint_margin_req = round(post_mmr, 2)
            post_summary.available_funds = round(pre_summary.equity_with_loan - post_imr, 2)
            post_summary.excess_liquidity = round(pre_summary.equity_with_loan - post_mmr, 2)
            post_summary.cushion = round(post_summary.excess_liquidity / max(pre_summary.net_liquidation, 1.0), 4)
            post_summary.effective_margin_ratio_pct = round(
                (pre_summary.net_liquidation / post_mmr * 100.0) if post_mmr > 0 else 999.0, 2
            )

        # 4. 計算 ATR 動態停損價與單筆最大折損率 (Risk per Trade)
        atr_mult = 2.0
        if proposal.side == OrderSide.BUY:
            default_stop = max(0.01, ref_price - atr_mult * prof.atr_14)
        else:
            default_stop = ref_price + atr_mult * prof.atr_14

        effective_stop = proposal.stop_loss_price if (proposal.stop_loss_price and proposal.stop_loss_price > 0) else default_stop
        stop_dist = abs(ref_price - effective_stop)

        if prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD."):
            stop_loss_risk_usd = proposal.quantity * (stop_dist / max(ref_price, 1e-6))
        else:
            stop_loss_risk_usd = proposal.quantity * stop_dist

        # 加計預估滑價成本
        slippage_cost_usd = order_notional_usd * (est_slippage_bps / 10_000.0)
        if not is_reducing_position:
            stop_loss_risk_usd += slippage_cost_usd
        else:
            stop_loss_risk_usd = 0.0

        nlv_safe = max(pre_summary.net_liquidation, 1.0)
        stop_loss_risk_pct_nlv = (stop_loss_risk_usd / nlv_safe) * 100.0

        # 5. 反推安全最大數量 (Max Safe Quantity)
        max_safe_qty = self._compute_max_safe_quantity(
            pre_summary=pre_summary,
            prof=prof,
            ref_price=ref_price,
            stop_dist=max(stop_dist, 0.5 * prof.atr_14),
            is_reducing=is_reducing_position,
            requested_qty=proposal.quantity,
        )

        # 6. 風控裁決邏輯 (PASS / WARNING / REJECT)
        reasons: List[str] = []
        recs: List[str] = []
        verdict = RiskVerdict.PASS

        pre_cushion_pct = pre_summary.cushion * 100.0
        post_cushion_pct = post_summary.cushion * 100.0

        if is_reducing_position:
            reasons.append(
                f"此委託屬於【減倉釋放流動性】操作：超額流動性將由 ${pre_summary.excess_liquidity:,.0f} "
                f"提升至 ${post_summary.excess_liquidity:,.0f}（Cushion {pre_cushion_pct:.1f}% -> {post_cushion_pct:.1f}%）。"
            )
            if liq_grade.startswith("D"):
                verdict = RiskVerdict.WARNING
                reasons.append(f"標的盤口流動性偏弱（佔日均量 {adv_participation_pct:.2f}%），建議使用限價單分批減倉避免滑價。")
            title = "核准放行（正向釋放保證金與流動性）" if verdict == RiskVerdict.PASS else "核准但留意盤口滑價"
        else:
            # 開新倉或加碼單：嚴格檢查 IB 強平緩衝、可用資金、風險係數槓桿、市場流動性與停損紀律
            if post_summary.available_funds < 0 or post_summary.excess_liquidity <= 0:
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【保證金不足】下單後可用資金為 ${post_summary.available_funds:,.0f}，"
                    f"超額流動性為 ${post_summary.excess_liquidity:,.0f}，IB 系統將直接拒單或立即強制平倉！"
                )
            elif post_cushion_pct < self.hard_min_cushion_pct:
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【觸及強平紅線】成交後 IB Cushion 僅剩 {post_cushion_pct:.1f}%（低於 {self.hard_min_cushion_pct:.0f}% 生死線），"
                    f"大盤只要回檔 {post_summary.distance_to_liquidation_pct:.1f}% 即觸發無寬限期強制砍倉！"
                )
            elif post_cushion_pct < self.min_safe_cushion_pct:
                verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【流動性緩衝偏低】成交後 Cushion 將降至 {post_cushion_pct:.1f}%（低於建議安全水位 {self.min_safe_cushion_pct:.0f}%）。"
                )

            if post_summary.beta_weighted_leverage > self.max_beta_leverage:
                if verdict != RiskVerdict.REJECT and post_summary.beta_weighted_leverage > self.max_beta_leverage * 1.25:
                    verdict = RiskVerdict.REJECT
                elif verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【風險係數槓桿過高】標的 Beta 高達 {prof.beta:.2f}，成交後組合 Beta 加權槓桿升至 "
                    f"{post_summary.beta_weighted_leverage:.2f}x（超過上限 {self.max_beta_leverage:.1f}x），切勿因短線漲跌動能盲目重倉！"
                )

            if stop_loss_risk_pct_nlv > self.max_single_trade_risk_pct_nlv * 1.75:
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【單筆停損折損過大】若觸發停損（${effective_stop:,.2f}），單筆損失達 ${stop_loss_risk_usd:,.0f} "
                    f"（佔帳戶淨值 {stop_loss_risk_pct_nlv:.2f}%，遠超 {self.max_single_trade_risk_pct_nlv:.1f}% 風控上限）。"
                )
            elif stop_loss_risk_pct_nlv > self.max_single_trade_risk_pct_nlv:
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【單筆風險偏高】預估停損折損佔帳戶淨值 {stop_loss_risk_pct_nlv:.2f}%（建議控制在 {self.max_single_trade_risk_pct_nlv:.1f}% 以內）。"
                )

            if proposal.stop_loss_price is None or proposal.stop_loss_price <= 0:
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append("【未附帶停損保護單】開倉未設定硬性停損價，違反實務操盤風控紀律。")
                recs.append(f"請務必掛設保護性停損單（依 2 倍 ATR 波幅建議停損價為 ${default_stop:,.2f}）。")
            elif stop_dist < 0.5 * prof.atr_14:
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【停損距離過窄】設定停損距離 (${stop_dist:,.2f}) 小於 0.5 倍日均波幅 ATR (${prof.atr_14:,.2f})，極易被盤中正常雜訊洗出場。"
                )

            if liq_grade.startswith("D"):
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【標的流動性陷阱】委託金額佔該股 20 日均量達 {adv_participation_pct:.2f}% 且買賣價差達 {prof.spread_bps:.1f} bps，"
                    f"急跌停損時將面臨嚴重流動性枯竭與滑價（預估滑價 {est_slippage_bps:.1f} bps）。"
                )
            elif liq_grade.startswith("C") and verdict == RiskVerdict.PASS:
                verdict = RiskVerdict.WARNING
                reasons.append(f"【市場流動性偏薄】預估單邊衝擊滑價約 {est_slippage_bps:.1f} bps，請改用限價單分批進場。")

            if max_safe_qty < proposal.quantity:
                recs.append(
                    f"建議將委託數量由 {proposal.quantity:,.0f} 下調至安全上限 **{max_safe_qty:,.0f}**（同時滿足 Cushion >= {self.min_safe_cushion_pct:.0f}% 與單筆風險 <= {self.max_single_trade_risk_pct_nlv:.1f}% NLV）。"
                )
            elif verdict == RiskVerdict.PASS:
                reasons.append(
                    f"通過流動性、維持率與風險係數審查：下單後 Cushion 為 {post_cushion_pct:.1f}%，"
                    f"距離強平可承受 SPY 跌幅達 {post_summary.distance_to_liquidation_pct:.1f}%。"
                )

            if verdict == RiskVerdict.PASS:
                title = "綠燈放行（符合帳戶流動性與風險預算）"
            elif verdict == RiskVerdict.WARNING:
                title = "黃燈警戒（建議縮減部位或補齊 ATR 停損單）"
            else:
                title = "紅燈攔截（嚴重威脅超額流動性或違反風控上限）"

        return PreTradeCheckResult(
            proposal=proposal,
            verdict=verdict,
            verdict_title=title,
            reference_price=round(ref_price, 4),
            order_notional_usd=round(order_notional_usd, 2),
            symbol_beta=prof.beta,
            symbol_atr_14=prof.atr_14,
            symbol_atr_pct=round((prof.atr_14 / max(ref_price, 1e-6)) * 100.0, 2),
            adv_participation_pct=round(adv_participation_pct, 4),
            estimated_slippage_bps=round(est_slippage_bps, 2),
            market_liquidity_grade=liq_grade,
            pre_excess_liquidity=pre_summary.excess_liquidity,
            post_excess_liquidity=post_summary.excess_liquidity,
            pre_available_funds=pre_summary.available_funds,
            post_available_funds=post_summary.available_funds,
            pre_cushion_pct=round(pre_cushion_pct, 2),
            post_cushion_pct=round(post_cushion_pct, 2),
            pre_effective_margin_pct=pre_summary.effective_margin_ratio_pct,
            post_effective_margin_pct=post_summary.effective_margin_ratio_pct,
            pre_gross_leverage=pre_summary.gross_leverage,
            post_gross_leverage=post_summary.gross_leverage,
            pre_beta_leverage=pre_summary.beta_weighted_leverage,
            post_beta_leverage=post_summary.beta_weighted_leverage,
            post_distance_to_liq_pct=post_summary.distance_to_liquidation_pct,
            suggested_stop_loss=round(default_stop, 4),
            stop_loss_risk_usd=round(stop_loss_risk_usd, 2),
            stop_loss_risk_pct_nlv=round(stop_loss_risk_pct_nlv, 2),
            max_safe_quantity=max_safe_qty,
            reasons=reasons,
            recommendations=recs,
        )

    def _compute_max_safe_quantity(
        self,
        pre_summary,
        prof,
        ref_price: float,
        stop_dist: float,
        is_reducing: bool,
        requested_qty: float,
    ) -> float:
        if is_reducing:
            return requested_qty

        unit_notional = 1.0 if (prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD.")) else ref_price
        if unit_notional <= 0:
            return 0.0

        # 條件 1：Cushion >= min_safe_cushion_pct
        target_min_excess = pre_summary.net_liquidation * (self.min_safe_cushion_pct / 100.0)
        spare_excess_liq = max(0.0, pre_summary.excess_liquidity - target_min_excess)
        qty_by_cushion = spare_excess_liq / max(unit_notional * prof.maint_margin_rate, 1e-6)

        # 條件 2：Available Funds >= 0
        spare_avail = max(0.0, pre_summary.available_funds)
        qty_by_init_margin = spare_avail / max(unit_notional * prof.init_margin_rate, 1e-6)

        # 條件 3：單筆停損折損 <= max_single_trade_risk_pct_nlv
        max_risk_dollars = pre_summary.net_liquidation * (self.max_single_trade_risk_pct_nlv / 100.0)
        if prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD."):
            unit_risk = stop_dist / max(ref_price, 1e-6)
        else:
            unit_risk = stop_dist
        qty_by_risk_budget = max_risk_dollars / max(unit_risk, 1e-6)

        # 條件 4：市場流動性上限 (不超過 2% ADV)
        qty_by_adv = (prof.adv_usd * 0.02) / unit_notional

        raw_max = max(0.0, min(qty_by_cushion, qty_by_init_margin, qty_by_risk_budget, qty_by_adv))
        if prof.asset_class == AssetClass.CASH:
            return float(math.floor(raw_max / 1000.0) * 1000.0)
        return float(math.floor(raw_max))
