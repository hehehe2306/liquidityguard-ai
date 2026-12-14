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

_VERDICT_SEVERITY = {
    RiskVerdict.PASS: 0,
    RiskVerdict.WARNING: 1,
    RiskVerdict.UNAVAILABLE: 2,
    RiskVerdict.REJECT: 3,
}


class PortfolioStressTester:
    """
    持倉壓力測試與最佳化減倉建議引擎：
    - 第 4 項修正：壓力後維持保證金同時計算「加法基準（官方值 + 估計變化量）」與「比例基準（官方值 × 估計比例）」，取較大者，
      並將同一校正係數套用至減倉清單，確保跌 0%、倍數 1 時精確等於 IBKR 官方值，且保證金調升時不低估集中度加收。
    - 第 3 項修正：遇缺歷史 Beta 之股票持倉時，分別以下限 0.0（假設不為負，不塞 1.0 預設值）與「樣本內參考上限 σ_i/σ_SPY」（不足時採自訂保守假設）跑兩次給出區間，
      下單守門與減倉排序以較差端警示；若未涵蓋市值占比 > 20%，明確標示「資料不足，結果僅供參考」。
    """

    def __init__(
        self,
        target_min_cushion_pct: float = 15.0,
        max_uncovered_beta_pct: float = 20.0,
    ) -> None:
        self.target_min_cushion_pct = target_min_cushion_pct
        self.max_uncovered_beta_pct = max_uncovered_beta_pct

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

        stk_positions = [p for p in positions if p.asset_class == AssetClass.STK]
        total_stk_notional = sum(p.abs_notional_usd for p in stk_positions)
        uncovered_stk = [p for p in stk_positions if not p.has_beta]
        missing_syms = [p.symbol for p in uncovered_stk]
        uncovered_pct = (
            (sum(p.abs_notional_usd for p in uncovered_stk) / total_stk_notional * 100.0)
            if total_stk_notional > 0
            else 0.0
        )
        data_insufficient = uncovered_pct > self.max_uncovered_beta_pct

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
            row = self._eval_scenario_with_interval(
                summary=summary,
                positions=positions,
                currencies=currencies,
                label=label,
                spy_shock_pct=spy_pct,
                margin_mult=margin_mult,
                fx_usd_appreciation_pct=fx_app_pct,
                scale=scale,
                has_missing_beta=bool(missing_syms),
            )
            rows.append(row)

        target_row = rows[-1] if custom_spy_shock_pct is not None else rows[2]

        target_min_excess = (
            target_row.projected_nlv * (self.target_min_cushion_pct / 100.0)
            if target_row.projected_nlv > 0
            else 0.0
        )
        shortfall = max(0.0, target_min_excess - target_row.projected_excess_liquidity)

        plan, post_excess, post_cushion = self._build_deleveraging_plan(
            summary=summary,
            positions=positions,
            target_row=target_row,
            shortfall_usd=shortfall,
            scale=scale,
        )

        notes: List[str] = []
        if data_insufficient:
            notes.append(
                f"⚠️ **【資料不足，結果僅供參考】** 目前有 **{len(missing_syms)} 檔（{', '.join(missing_syms)}）、占股票市值 {uncovered_pct:.1f}%** "
                f"缺少滿 24 個月歷史 Beta（超過 {self.max_uncovered_beta_pct:.0f}% 門檻）。系統已改用「下限 0.0（假設不為負）vs. 樣本內參考上限」區間估算並以較差端警示。"
            )
        elif missing_syms:
            notes.append(
                f"ℹ️ 持倉中有 **{len(missing_syms)} 檔（{', '.join(missing_syms)}，占股票市值 {uncovered_pct:.1f}%）** 缺滿 24 個月歷史 Beta，"
                f"表格緩衝率以「下限 0.0 ～ 樣本內參考上限」區間呈現，燈號與減倉排序依較差端警示。"
            )

        if summary.maint_margin_gap is not None and abs(summary.maint_margin_gap) > 10.0:
            gap_pct = (
                (summary.maint_margin_gap / summary.est_maint_margin_sum * 100.0)
                if (summary.est_maint_margin_sum and summary.est_maint_margin_sum > 0)
                else 0.0
            )
            notes.append(
                f"📌 **官方 vs. 假設保證金校準**：IBKR 官方維持保證金 `${summary.maint_margin_req:,.0f}` vs. 單檔假設比率加總 `${summary.est_maint_margin_sum or 0:,.0f}` "
                f"（差距 `${summary.maint_margin_gap:+,.0f}` / `{gap_pct:+.1f}%`）。壓力測試取「加法基準」與「比例基準」較大者，不反推竄改單檔比率。"
            )

        eff_gross_lev = (
            sum(p.abs_notional_usd for p in positions) / summary.net_liquidation
            if summary.net_liquidation > 0
            else 99.9
        )

        liquidated_rows = [r for r in rows if r.projected_excess_liquidity <= 0 or r.projected_nlv <= 0]
        if liquidated_rows:
            first_liq = liquidated_rows[0]
            notes.append(
                f"🔴 **【低於超額流動性零線】** 在「{first_liq.scenario_label}」情境下，預估超額流動性為 **${first_liq.projected_excess_liquidity:,.0f}**（低於零；"
                f"依 IBKR 規則可啟動盤中自動平倉，不提供傳統數日追繳寬限期）。"
            )
        elif eff_gross_lev <= 1.0:
            notes.append(
                f"ℹ️ **【現股無融資說明】** 目前測試倉位總槓桿為 **{eff_gross_lev:.2f}x（<= 1.0x，屬現股無融資借款、帳上保有正現金）**；"
                f"股市下跌時僅反映帳面淨值回撤，超額流動性維持正值。若需模擬融資擴倉情境，可調整上方第 4 個滑桿『模擬融資擴倉倍數』（如 `4.0x`），或切換『劇本 B（高槓桿帳戶）』。"
            )
        else:
            notes.append(
                f"目前測試槓桿為 **{eff_gross_lev:.2f}x**，在設定情境下預估超額流動性維持正值。"
            )

        if shortfall > 0 and plan:
            total_sell = sum(a.sell_notional_usd for a in plan)
            notes.append(
                f"🛠️ 針對「{target_row.scenario_label}」，距離自訂緩衝門檻 {self.target_min_cushion_pct:.0f}% 之流動性缺口為 **${shortfall:,.0f}**。"
                f"依自訂公式【保證金釋放率 × Beta 降險貢獻 ÷ 滑價成本】試算減碼合計 ${total_sell:,.0f} 後，"
                f"壓力下預估 Cushion 為 **{post_cushion:.1f}%**。"
            )
        else:
            nlv_dd_pct = (
                abs(min(0.0, target_row.projected_nlv - summary.net_liquidation)) / summary.net_liquidation * 100.0
                if summary.net_liquidation > 0
                else 100.0
            )
            notes.append(
                f"在「{target_row.scenario_label}」下，預測淨值回撤幅度為 **-{nlv_dd_pct:.1f}%**，壓力後 Cushion 為 **{target_row.projected_cushion_pct:.1f}%** "
                f"（高於本專案自訂警戒線 {self.target_min_cushion_pct:.0f}%，無強制減倉缺口）。"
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
            beta_missing_symbols=missing_syms,
            beta_uncovered_pct=round(uncovered_pct, 1),
            data_insufficient=data_insufficient,
        )

    def _eval_scenario_with_interval(
        self,
        summary,
        positions: List[Position],
        currencies,
        label: str,
        spy_shock_pct: float,
        margin_mult: float,
        fx_usd_appreciation_pct: float,
        scale: float,
        has_missing_beta: bool,
    ) -> StressScenarioRow:
        row_neutral = self._eval_single_scenario(
            summary=summary,
            positions=positions,
            currencies=currencies,
            label=label,
            spy_shock_pct=spy_shock_pct,
            margin_mult=margin_mult,
            fx_usd_appreciation_pct=fx_usd_appreciation_pct,
            scale=scale,
            conservative_beta=False,
        )
        if not has_missing_beta:
            row_neutral.cushion_pct_neutral = row_neutral.projected_cushion_pct
            row_neutral.cushion_pct_conservative = row_neutral.projected_cushion_pct
            return row_neutral

        row_cons = self._eval_single_scenario(
            summary=summary,
            positions=positions,
            currencies=currencies,
            label=label,
            spy_shock_pct=spy_shock_pct,
            margin_mult=margin_mult,
            fx_usd_appreciation_pct=fx_usd_appreciation_pct,
            scale=scale,
            conservative_beta=True,
        )
        # 比較兩次結果，取較差（超額流動性較低或燈號較嚴重）作為主判定，並保留雙端區間
        worse = (
            row_cons
            if (
                _VERDICT_SEVERITY[row_cons.status] > _VERDICT_SEVERITY[row_neutral.status]
                or row_cons.projected_excess_liquidity <= row_neutral.projected_excess_liquidity
            )
            else row_neutral
        )
        worse.cushion_pct_neutral = row_neutral.projected_cushion_pct
        worse.cushion_pct_conservative = row_cons.projected_cushion_pct
        return worse

    def _eval_single_scenario(
        self,
        summary,
        positions: List[Position],
        currencies,
        label: str,
        spy_shock_pct: float,
        margin_mult: float,
        fx_usd_appreciation_pct: float,
        scale: float = 1.0,
        conservative_beta: bool = False,
    ) -> StressScenarioRow:
        spy_ret = spy_shock_pct / 100.0
        fx_drop = fx_usd_appreciation_pct / 100.0

        base_est_mmr = sum(p.abs_notional_usd * p.maint_margin_rate for p in positions)
        portfolio_pnl = 0.0
        stress_est_mmr = 0.0

        for p in positions:
            if p.asset_class == AssetClass.CASH:
                # 外匯部位走匯率衝擊，不套股票 SPY Beta
                pos_ret = -fx_drop if not p.symbol.startswith("USD.") else fx_drop
            else:
                b_eff = p.beta_for(conservative=conservative_beta)
                pos_ret = max(-0.98, spy_ret * b_eff)

            pnl_i = p.market_value_usd * pos_ret
            portfolio_pnl += pnl_i

            stressed_notional = max(0.0, p.abs_notional_usd * (1.0 + (pos_ret if p.quantity >= 0 else -pos_ret)))
            stressed_rate = min(1.0, p.maint_margin_rate * margin_mult)
            stress_est_mmr += stressed_notional * stressed_rate

        # 第 4 項（經核准改進版）：同時計算「加法公式」與「比例公式」，取兩者較大者
        official_base_mmr = (summary.maint_margin_req * scale) if summary.maint_margin_req > 0 else base_est_mmr
        mmr_additive = max(0.0, official_base_mmr + (stress_est_mmr - base_est_mmr))
        mmr_proportional = (
            official_base_mmr * (stress_est_mmr / base_est_mmr)
            if base_est_mmr > 1e-6
            else official_base_mmr
        )
        stressed_mmr = max(mmr_additive, mmr_proportional)
        calib_factor = (stressed_mmr / stress_est_mmr) if stress_est_mmr > 1e-6 else 1.0

        fx_impact = sum(
            -abs(c.effective_collateral_usd if c.effective_collateral_usd is not None else (c.usd_equivalent or 0.0)) * fx_drop
            for c in currencies
            if c.currency != "USD" and c.cash_balance > 0 and c.usd_equivalent is not None
        )

        proj_nlv = summary.net_liquidation + portfolio_pnl + fx_impact
        proj_elv = summary.equity_with_loan + portfolio_pnl + fx_impact
        proj_excess = proj_elv - stressed_mmr
        proj_cushion_pct = (proj_excess / proj_nlv) * 100.0 if proj_nlv > 0 else -100.0

        # 補充 C：維持率統一採 ELV ÷ MMR
        if stressed_mmr <= 0:
            proj_margin_ratio = 999.0 if proj_elv > 0 else 0.0
        elif proj_elv <= 0:
            proj_margin_ratio = 0.0
        else:
            proj_margin_ratio = (proj_elv / stressed_mmr) * 100.0

        nlv_dd_pct = (
            abs(min(0.0, proj_nlv - summary.net_liquidation)) / summary.net_liquidation * 100.0
            if summary.net_liquidation > 0
            else 100.0
        )

        if proj_excess <= 0 or proj_nlv <= 0:
            status = RiskVerdict.REJECT
            detail = "🔴 觸發 IB 自動強平 (Excess <= 0)"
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

        base_el = summary.equity_with_loan - official_base_mmr
        margin_change_impact = -(stressed_mmr - official_base_mmr)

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
            margin_calibration_factor=round(calib_factor, 6),
            baseline_excess_liquidity=round(base_el, 2),
            margin_change_impact_usd=round(margin_change_impact, 2),
        )

    def _build_deleveraging_plan(
        self,
        summary,
        positions: List[Position],
        target_row: StressScenarioRow,
        shortfall_usd: float,
        scale: float = 1.0,
    ) -> Tuple[List[DeleveragingAction], float, float]:
        if shortfall_usd <= 0 or not positions:
            return [], target_row.projected_excess_liquidity, target_row.projected_cushion_pct

        spy_ret = target_row.spy_shock_pct / 100.0
        margin_mult = target_row.margin_hike_multiplier
        fx_drop = target_row.fx_usd_appreciation_pct / 100.0
        calib_factor = target_row.margin_calibration_factor

        base_est_mmr = sum(p.abs_notional_usd * p.maint_margin_rate for p in positions)
        official_base_mmr = (summary.maint_margin_req * scale) if summary.maint_margin_req > 0 else base_est_mmr
        base_calib_factor = (official_base_mmr / base_est_mmr) if base_est_mmr > 1e-6 else 1.0

        scored_candidates = []
        for p in positions:
            if p.abs_notional_usd <= 0:
                continue
            if p.asset_class == AssetClass.CASH:
                pos_ret = -fx_drop if not p.symbol.startswith("USD.") else fx_drop
            else:
                pos_ret = max(-0.98, spy_ret * p.beta_for(conservative=True))

            avoided_loss_per_dollar = max(0.0, -pos_ret) if p.quantity > 0 else max(0.0, pos_ret)
            stressed_rate = min(1.0, p.maint_margin_rate * margin_mult)
            stressed_notional_ratio = max(0.0, 1.0 + (pos_ret if p.quantity >= 0 else -pos_ret))
            # 第 4 項改進：乘上與壓力測試相同的官方保證金校正係數，使減倉前後緩衝率精確一致
            stressed_mmr_saved_per_dollar = stressed_notional_ratio * stressed_rate * calib_factor

            stress_excess_gain_per_dollar = avoided_loss_per_dollar + stressed_mmr_saved_per_dollar

            no_stop_penalty_bonus = 12.0 if p.stop_loss_price is None else 0.0
            sp_bps = p.spread_bps if p.spread_bps is not None else 8.0
            slippage_penalty = min(25.0, sp_bps * 0.6)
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
            if unit_val <= 0:
                continue
            raw_qty = sell_notional / unit_val
            if p.asset_class == AssetClass.CASH:
                sell_qty = min(abs(p.quantity), max(1000.0, math.ceil(raw_qty / 1000.0) * 1000.0))
            else:
                sell_qty = min(abs(p.quantity), float(max(1, math.ceil(raw_qty))))

            actual_notional = sell_qty * unit_val
            immediate_mmr_released = actual_notional * p.maint_margin_rate * base_calib_factor
            stress_excess_gained = actual_notional * gain_per_dollar
            b_eff = p.beta_for(conservative=True)
            beta_reduced = actual_notional * abs(b_eff)

            reasons_tag = []
            if p.maint_margin_rate >= 0.35:
                reasons_tag.append(f"高保證金假設率 ({p.maint_margin_rate*100:.0f}%)")
            if b_eff >= 1.6:
                tag_suffix = " (樣本內參考上限)" if not p.has_beta else ""
                reasons_tag.append(f"高 Beta 波動 ({b_eff:.2f}{tag_suffix})")
            if p.stop_loss_price is None:
                reasons_tag.append("未附帶停損價")
            if p.spread_bps is not None and p.spread_bps <= 3.0:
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
        post_cushion = (post_excess / target_row.projected_nlv) * 100.0 if target_row.projected_nlv > 0 else -100.0
        return actions, post_excess, post_cushion
