"""Module 3: Portfolio Stress Tester & Optimal De-leveraging Engine."""

from __future__ import annotations

import math
from typing import List, Optional, Tuple

from core.broker_base import BrokerAdapter
from core.models import (
    AssetClass,
    DeleveragingAction,
    Position,
    RiskVerdict,
    StressScenarioRow,
    StressTestReport,
)


DEFAULT_STRESS_MATRIX: List[Tuple[str, float, float, float]] = [
    ("0. 目前基準盤況 (Baseline)", 0.0, 1.00, 0.0),
    ("1. 溫和回檔 (SPY -5% / 匯率 -2%)", -5.0, 1.00, 2.0),
    ("2. 中度修正 + 波動升溫 (SPY -10% / 保證金 x1.15 / 匯率 -4%)", -10.0, 1.15, 4.0),
    ("3. 恐慌閃崩 + 保證金緊縮 (SPY -15% / 保證金 x1.35 / 匯率 -6%)", -15.0, 1.35, 6.0),
    ("4. 黑天鵝流動性風暴 (SPY -25% / 保證金 x1.75 / 匯率 -10%)", -25.0, 1.75, 10.0),
    ("5. 史詩級金融海嘯 (SPY -40% / 保證金 x2.50 / 匯率 -15%)", -40.0, 2.50, 15.0),
]


class PortfolioStressTester:
    """
    持倉壓力測試與最佳化減倉建議引擎：
    模擬『大盤下跌 (依各股 Beta 放大) + VIX 飆升導致 IB 臨時調高維持保證金率 + 非美抵押貨幣貶值 + 模擬融資擴倉倍數』，
    同時評估「IB 強制斷頭風險 (Excess Liquidity <= 0)」與「帳戶總淨值回撤幅度 (NLV Drawdown)」，
    並依「流動性釋放效率分數」產出最佳減倉排序。
    """

    def __init__(self, target_min_cushion_pct: float = 15.0) -> None:
        self.target_min_cushion_pct = target_min_cushion_pct

    def run_stress_test(
        self,
        broker: BrokerAdapter,
        custom_spy_shock_pct: Optional[float] = None,
        custom_margin_hike_mult: Optional[float] = None,
        custom_fx_shock_pct: Optional[float] = None,
        position_scale: float = 1.0,
    ) -> StressTestReport:
        summary = broker.get_account_summary()
        raw_positions = broker.get_positions()
        currencies = broker.get_currency_balances()

        scale = max(0.1, float(position_scale))
        positions: List[Position] = []
        for rp in raw_positions:
            cp = rp.model_copy(deep=True)
            cp.quantity = cp.quantity * scale
            positions.append(cp)

        matrix = list(DEFAULT_STRESS_MATRIX)
        if custom_spy_shock_pct is not None:
            mh = custom_margin_hike_mult if custom_margin_hike_mult is not None else 1.30
            fx_s = custom_fx_shock_pct if custom_fx_shock_pct is not None else 5.0
            scale_tag = f" / 擴倉 {scale:.1f}x" if abs(scale - 1.0) > 1e-3 else ""
            matrix.append(
                (
                    f"🎯 自訂極端測試 (SPY {custom_spy_shock_pct:+.0f}% / 保證金 x{mh:.2f} / 匯率 -{fx_s:.0f}%{scale_tag})",
                    custom_spy_shock_pct,
                    mh,
                    fx_s,
                )
            )

        rows: List[StressScenarioRow] = []
        for label, spy_pct, margin_mult, fx_app_pct in matrix:
            row = self._eval_single_scenario(summary, positions, currencies, label, spy_pct, margin_mult, fx_app_pct)
            rows.append(row)

        target_row = rows[-1] if custom_spy_shock_pct is not None else rows[2]

        target_min_excess = max(target_row.projected_nlv, 1.0) * (self.target_min_cushion_pct / 100.0)
        shortfall = max(0.0, target_min_excess - target_row.projected_excess_liquidity)

        plan, post_excess, post_cushion = self._build_deleveraging_plan(
            positions=positions,
            target_row=target_row,
            shortfall_usd=shortfall,
        )

        notes: List[str] = []
        eff_gross_lev = (sum(p.abs_notional_usd for p in positions) / max(summary.net_liquidation, 1.0))

        liquidated_rows = [r for r in rows if r.projected_excess_liquidity <= 0]
        if liquidated_rows:
            first_liq = liquidated_rows[0]
            notes.append(
                f"🚨 **【強制斷頭警報】** 在「{first_liq.scenario_label}」情境下，超額流動性跌破零（**${first_liq.projected_excess_liquidity:,.0f}**），"
                f"將立即觸發 IBKR 盤中演算法無寬限期市價砍倉！"
            )
        elif eff_gross_lev <= 1.0:
            notes.append(
                f"💡 **【為何不會觸發 IB 強制斷頭？】** 目前測試倉位總槓桿僅 **{eff_gross_lev:.2f}x（<= 1.0x，屬純現股無融資借款、帳上保有充裕正現金）**；"
                f"即使股市暴跌或保證金率調到 100%，最多僅造成**帳面淨值回撤**而不會欠券商錢！👉 **想在目前帳號測試斷頭與自動減倉清單，請將上方第 4 個滑桿『模擬融資擴倉倍數』拉至 `4.0x` 以上，或於左側切換『劇本 B（高槓桿帳戶）』！**"
            )
        else:
            notes.append(
                f"目前測試槓桿為 **{eff_gross_lev:.2f}x**，在預設情境下超額流動性尚維持正值，但若繼續拉大跌幅或保證金倍數即可能跌破安全線。"
            )

        if shortfall > 0 and plan:
            total_sell = sum(a.sell_notional_usd for a in plan)
            notes.append(
                f"🛠️ 針對「{target_row.scenario_label}」，距離 {self.target_min_cushion_pct:.0f}% 安全緩衝之流動性缺口為 **${shortfall:,.0f}**。"
                f"系統已依【保證金釋放率 × Beta 降險貢獻 ÷ 滑價成本】排出最佳減倉清單（合計減碼 ${total_sell:,.0f}），"
                f"執行後壓力下 Cushion 將拉回 **{post_cushion:.1f}%**。"
            )
        else:
            nlv_dd_pct = abs(min(0.0, target_row.projected_nlv - summary.net_liquidation)) / max(summary.net_liquidation, 1.0) * 100.0
            notes.append(
                f"在「{target_row.scenario_label}」下，預測淨值回撤幅度為 **-{nlv_dd_pct:.1f}%**，壓力後 Cushion 為 **{target_row.projected_cushion_pct:.1f}%** "
                f"（高於強平警戒線 {self.target_min_cushion_pct:.0f}%，無強制斷頭缺口）。"
            )

        return StressTestReport(
            target_min_cushion_pct=self.target_min_cushion_pct,
            scenarios=rows,
            target_scenario_evaluated=target_row.scenario_label,
            liquidity_shortfall_usd=round(shortfall, 2),
            deleveraging_plan=plan,
            post_plan_excess_liquidity=round(post_excess, 2),
            post_plan_cushion_pct=round(post_cushion, 2),
            summary_notes=notes,
        )

    def _eval_single_scenario(
        self,
        summary,
        positions: List[Position],
        currencies,
        label: str,
        spy_shock_pct: float,
        margin_mult: float,
        fx_usd_appreciation_pct: float,
    ) -> StressScenarioRow:
        spy_ret = spy_shock_pct / 100.0
        fx_drop = fx_usd_appreciation_pct / 100.0

        portfolio_pnl = 0.0
        stressed_mmr = 0.0

        for p in positions:
            pos_ret = max(-0.98, spy_ret * p.beta)
            pnl_i = p.market_value_usd * pos_ret
            portfolio_pnl += pnl_i

            stressed_notional = max(0.0, p.abs_notional_usd * (1.0 + (pos_ret if p.quantity >= 0 else -pos_ret)))
            stressed_rate = min(1.0, p.maint_margin_rate * margin_mult)
            stressed_mmr += stressed_notional * stressed_rate

        fx_impact = sum(
            -abs(c.effective_collateral_usd) * fx_drop
            for c in currencies
            if c.currency != "USD" and c.cash_balance > 0
        )

        proj_nlv = summary.net_liquidation + portfolio_pnl + fx_impact
        proj_elv = summary.equity_with_loan + portfolio_pnl + fx_impact
        proj_excess = proj_elv - stressed_mmr
        proj_cushion_pct = (proj_excess / max(proj_nlv, 1.0)) * 100.0 if proj_nlv > 0 else -100.0
        proj_margin_ratio = (proj_nlv / stressed_mmr * 100.0) if (stressed_mmr > 0 and proj_nlv > 0) else (0.0 if proj_nlv <= 0 else 999.0)

        nlv_dd_pct = abs(min(0.0, proj_nlv - summary.net_liquidation)) / max(summary.net_liquidation, 1.0) * 100.0

        # 雙維度狀態判定：1. 保證金強平生死線 (Cushion / Excess Liq)  2. 總淨值大幅回撤警戒 (NLV Drawdown)
        if proj_excess <= 0 or proj_nlv <= 0:
            status = RiskVerdict.REJECT
            detail = "🔴 觸發 IB 強制砍倉 (斷頭)"
        elif proj_cushion_pct < 10.0:
            status = RiskVerdict.REJECT
            detail = f"🔴 強平紅線高危 (Cushion {proj_cushion_pct:.1f}%)"
        elif proj_cushion_pct < self.target_min_cushion_pct:
            status = RiskVerdict.WARNING
            detail = f"🟡 保證金警戒 (Cushion {proj_cushion_pct:.1f}%)"
        elif nlv_dd_pct >= 25.0:
            status = RiskVerdict.WARNING
            detail = f"🟠 淨值重創 -{nlv_dd_pct:.0f}% (現股免強平)"
        elif nlv_dd_pct >= 12.0:
            status = RiskVerdict.WARNING
            detail = f"🟡 淨值回撤 -{nlv_dd_pct:.0f}% (免強平)"
        else:
            status = RiskVerdict.PASS
            detail = "🟢 安全充裕"

        return StressScenarioRow(
            scenario_label=label,
            spy_shock_pct=spy_shock_pct,
            margin_hike_multiplier=margin_mult,
            fx_usd_appreciation_pct=fx_usd_appreciation_pct,
            projected_portfolio_pnl_usd=round(portfolio_pnl, 2),
            projected_fx_impact_usd=round(fx_impact, 2),
            projected_nlv=round(proj_nlv, 2),
            projected_maint_margin=round(stressed_mmr, 2),
            projected_excess_liquidity=round(proj_excess, 2),
            projected_cushion_pct=round(proj_cushion_pct, 2),
            projected_margin_ratio_pct=round(proj_margin_ratio, 2),
            status=status,
            status_detail=detail,
        )

    def _build_deleveraging_plan(
        self,
        positions: List[Position],
        target_row: StressScenarioRow,
        shortfall_usd: float,
    ) -> Tuple[List[DeleveragingAction], float, float]:
        if shortfall_usd <= 0 or not positions:
            return [], target_row.projected_excess_liquidity, target_row.projected_cushion_pct

        spy_ret = target_row.spy_shock_pct / 100.0
        margin_mult = target_row.margin_hike_multiplier

        scored_candidates = []
        for p in positions:
            if p.abs_notional_usd <= 0:
                continue
            pos_ret = max(-0.98, spy_ret * p.beta)
            avoided_loss_per_dollar = max(0.0, -pos_ret) if p.quantity > 0 else max(0.0, pos_ret)
            stressed_rate = min(1.0, p.maint_margin_rate * margin_mult)
            stressed_notional_ratio = max(0.0, 1.0 + (pos_ret if p.quantity >= 0 else -pos_ret))
            stressed_mmr_saved_per_dollar = stressed_notional_ratio * stressed_rate

            stress_excess_gain_per_dollar = avoided_loss_per_dollar + stressed_mmr_saved_per_dollar

            no_stop_penalty_bonus = 12.0 if p.stop_loss_price is None else 0.0
            slippage_penalty = min(25.0, p.spread_bps * 0.6)
            score = stress_excess_gain_per_dollar * 100.0 + no_stop_penalty_bonus - slippage_penalty
            scored_candidates.append((score, stress_excess_gain_per_dollar, p))

        scored_candidates.sort(key=lambda x: x[0], reverse=True)

        remaining_shortfall = shortfall_usd
        actions: List[DeleveragingAction] = []
        total_gained_in_stress = 0.0

        for rank, (score, gain_per_dollar, p) in enumerate(scored_candidates, start=1):
            if remaining_shortfall <= 1.0:
                break
            if gain_per_dollar <= 0.01:
                continue

            needed_notional = remaining_shortfall / gain_per_dollar
            sell_notional = min(p.abs_notional_usd, needed_notional)
            unit_val = 1.0 if (p.asset_class == AssetClass.CASH and p.symbol.startswith("USD.")) else p.market_price
            raw_qty = sell_notional / max(unit_val, 1e-6)
            if p.asset_class == AssetClass.CASH:
                sell_qty = min(abs(p.quantity), max(1000.0, math.ceil(raw_qty / 1000.0) * 1000.0))
            else:
                sell_qty = min(abs(p.quantity), float(max(1, math.ceil(raw_qty))))

            actual_notional = sell_qty * unit_val
            immediate_mmr_released = actual_notional * p.maint_margin_rate
            stress_excess_gained = actual_notional * gain_per_dollar
            beta_reduced = actual_notional * abs(p.beta)

            reasons_tag = []
            if p.maint_margin_rate >= 0.35:
                reasons_tag.append(f"高保證金佔用 ({p.maint_margin_rate*100:.0f}%)")
            if p.beta >= 1.6:
                reasons_tag.append(f"高 Beta 波動 ({p.beta:.2f})")
            if p.stop_loss_price is None:
                reasons_tag.append("未設停損裸奔")
            if p.spread_bps <= 3.0:
                reasons_tag.append(f"高流動性低滑價 ({p.spread_bps:.1f} bps)")

            actions.append(
                DeleveragingAction(
                    priority_rank=rank,
                    symbol=p.symbol,
                    current_qty=round(p.quantity, 2),
                    suggested_sell_qty=sell_qty,
                    sell_notional_usd=round(actual_notional, 2),
                    margin_released_usd=round(immediate_mmr_released, 2),
                    excess_liquidity_gained_usd=round(stress_excess_gained, 2),
                    beta_exposure_reduced_usd=round(beta_reduced, 2),
                    liquidity_release_score=round(score, 1),
                    reason="、".join(reasons_tag) if reasons_tag else "釋放維持保證金緩衝",
                )
            )
            remaining_shortfall -= stress_excess_gained
            total_gained_in_stress += stress_excess_gained

        post_excess = target_row.projected_excess_liquidity + total_gained_in_stress
        post_cushion = (post_excess / max(target_row.projected_nlv, 1.0)) * 100.0
        return actions, post_excess, post_cushion
