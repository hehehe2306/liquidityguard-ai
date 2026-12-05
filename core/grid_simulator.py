"""Module 2: US Stock Dynamic Grid + Stop-Loss Worst-Case Margin & Liquidity Simulator."""

from __future__ import annotations

import math
from typing import List, Optional

from core.broker_base import BrokerAdapter
from core.market_data import MarketDataProvider
from core.models import GridLevelRow, GridSimulationResult, RiskVerdict


class GridMarginSimulator:
    """
    美股動態網格 + 破網停損壓力測試引擎：
    逐格模擬股價跌穿網格下界（買單全數成交滿倉）並觸及破網硬停損價時，
    『累積未實現虧損侵蝕淨值 + 滿倉維持保證金增加』是否會在觸及破網停損價前先讓超額流動性跌破零。
    """

    def __init__(
        self,
        min_safe_cushion_at_stop_pct: float = 15.0,
        max_grid_stop_loss_pct_nlv: float = 6.0,
    ) -> None:
        self.min_safe_cushion_at_stop_pct = min_safe_cushion_at_stop_pct
        self.max_grid_stop_loss_pct_nlv = max_grid_stop_loss_pct_nlv

    def simulate(
        self,
        broker: BrokerAdapter,
        market_data: MarketDataProvider,
        symbol: str,
        grid_count: int = 8,
        shares_per_grid: float = 25.0,
        lower_price: Optional[float] = None,
        upper_price: Optional[float] = None,
        stop_loss_price: Optional[float] = None,
    ) -> GridSimulationResult:
        summary = broker.get_account_summary()
        positions = broker.get_positions()
        prof = market_data.get_profile(symbol)
        quote = broker.get_quote(prof.symbol)

        cur_price = quote.reference_price if (quote is not None and quote.reference_price is not None) else prof.price
        atr = prof.atr_14

        if cur_price is None or cur_price <= 0:
            return self._unavailable_grid(
                symbol=prof.symbol,
                beta=prof.beta,
                grid_count=grid_count,
                shares_per_grid=shares_per_grid,
                note=f"標的 {prof.symbol} 無有效報價，無法規劃網格區間（請確認報價來源或在自訂參數中設定價格）。",
            )

        need_atr = (lower_price is None or lower_price <= 0) or (upper_price is None) or (stop_loss_price is None or stop_loss_price <= 0)
        if need_atr and (atr is None or atr <= 0):
            return self._unavailable_grid(
                symbol=prof.symbol,
                beta=prof.beta,
                grid_count=grid_count,
                shares_per_grid=shares_per_grid,
                cur_price=cur_price,
                note=f"標的 {prof.symbol} 缺少 ATR(14) 資料，無法自動規劃網格上下界；請勾選『手動自訂上下界與破網停損價』或於自訂參數填寫 ATR。",
            )

        atr_val = atr if (atr is not None and atr > 0) else 0.0
        if lower_price is None or lower_price <= 0:
            lower_price = round(max(1.0, cur_price - 3.5 * atr_val), 2)
        if upper_price is None or upper_price <= lower_price:
            upper_price = round(cur_price + 2.5 * atr_val, 2)
        if stop_loss_price is None or stop_loss_price <= 0 or stop_loss_price >= lower_price:
            stop_loss_price = round(max(0.5, lower_price - (1.25 * atr_val if atr_val > 0 else lower_price * 0.05)), 2)

        grid_count = max(2, min(int(grid_count), 40))
        grid_step = (upper_price - lower_price) / grid_count
        grid_step_pct = (grid_step / cur_price) * 100.0

        all_grid_prices = [upper_price - i * grid_step for i in range(1, grid_count + 1)]
        buy_levels = sorted([p for p in all_grid_prices if p <= cur_price + 1e-6], reverse=True)
        if not buy_levels:
            buy_levels = [lower_price]

        existing_same_pos = [p for p in positions if p.symbol == prof.symbol]
        other_positions = [p for p in positions if p.symbol != prof.symbol]

        levels_output: List[GridLevelRow] = []
        filled_lots: List[float] = []
        first_liq_price: Optional[float] = None
        eff_sym_beta = prof.beta if prof.beta is not None else (prof.beta_conservative or 1.0)

        def _eval_at_price(idx: int, target_p: float, current_fills: List[float]) -> GridLevelRow:
            nonlocal first_liq_price
            cum_shares = len(current_fills) * shares_per_grid
            cum_invested = sum(current_fills) * shares_per_grid
            grid_unrl_pnl = sum((target_p - entry_p) * shares_per_grid for entry_p in current_fills)

            same_pos_pnl = sum(p.quantity * (target_p - p.market_price) for p in existing_same_pos)
            same_pos_mmr_delta = sum(
                abs(p.quantity) * (target_p - p.market_price) * p.maint_margin_rate for p in existing_same_pos
            )

            stock_drop_ratio = min(0.0, (target_p - cur_price) / max(cur_price, 1e-6))
            est_spy_drop = (stock_drop_ratio / max(eff_sym_beta, 0.8)) * 0.40
            other_pnl = sum(p.market_value_usd * p.beta_for(conservative=True) * est_spy_drop for p in other_positions)
            other_mmr_delta = sum(
                p.abs_notional_usd * p.beta_for(conservative=True) * est_spy_drop * p.maint_margin_rate
                for p in other_positions
            )

            new_grid_mmr = cum_shares * target_p * prof.maint_margin_rate

            proj_nlv = summary.net_liquidation + grid_unrl_pnl + same_pos_pnl + other_pnl
            proj_elv = summary.equity_with_loan + grid_unrl_pnl + same_pos_pnl + other_pnl
            proj_mmr = max(0.0, summary.maint_margin_req + same_pos_mmr_delta + other_mmr_delta + new_grid_mmr)
            proj_excess = proj_elv - proj_mmr
            proj_cushion_pct = (proj_excess / proj_nlv) * 100.0 if proj_nlv > 0 else -100.0
            proj_margin_ratio = (
                (proj_elv / proj_mmr * 100.0)
                if (proj_mmr > 0 and proj_elv > 0)
                else (0.0 if proj_mmr > 0 else 999.0)
            )
            is_liq = proj_excess <= 0 or proj_nlv <= 0

            if is_liq and first_liq_price is None:
                first_liq_price = round(target_p, 2)

            return GridLevelRow(
                level_index=idx,
                trigger_price=round(target_p, 2),
                cumulative_shares=round(cum_shares, 2),
                cumulative_invested_usd=round(cum_invested, 2),
                grid_unrealized_pnl_usd=round(grid_unrl_pnl, 2),
                projected_nlv=round(proj_nlv, 2),
                projected_maint_margin=round(proj_mmr, 2),
                projected_excess_liquidity=round(proj_excess, 2),
                projected_cushion_pct=round(proj_cushion_pct, 2),
                projected_margin_ratio_pct=round(proj_margin_ratio, 2),
                is_liquidated=is_liq,
            )

        for idx, lvl_p in enumerate(buy_levels, start=1):
            filled_lots.append(lvl_p)
            levels_output.append(_eval_at_price(idx, lvl_p, filled_lots))

        stop_row = _eval_at_price(len(buy_levels) + 1, stop_loss_price, filled_lots)
        levels_output.append(stop_row)

        lower_row = levels_output[-2] if len(levels_output) >= 2 else stop_row
        liquidated_before_stop = any(r.is_liquidated for r in levels_output[:-1])
        total_loss_at_stop_usd = abs(min(0.0, stop_row.grid_unrealized_pnl_usd))
        total_loss_at_stop_pct_nlv = (
            (total_loss_at_stop_usd / summary.net_liquidation) * 100.0 if summary.net_liquidation > 0 else 100.0
        )

        num_buy_grids = max(len(buy_levels), 1)
        avg_fill_p = sum(buy_levels) / num_buy_grids
        loss_per_1share_per_grid = num_buy_grids * max(0.0, avg_fill_p - stop_loss_price)
        mmr_per_1share_per_grid = num_buy_grids * stop_loss_price * prof.maint_margin_rate
        excess_drain_per_1share_grid = loss_per_1share_per_grid + mmr_per_1share_per_grid

        base_zero_grid_excess = (
            stop_row.projected_excess_liquidity + shares_per_grid * excess_drain_per_1share_grid
        )
        target_min_excess = max(0.0, summary.net_liquidation * (self.min_safe_cushion_at_stop_pct / 100.0))
        spare_excess = max(0.0, base_zero_grid_excess - target_min_excess)

        safe_by_cushion = spare_excess / max(excess_drain_per_1share_grid, 1e-6)
        max_grid_loss_dollars = max(0.0, summary.net_liquidation * (self.max_grid_stop_loss_pct_nlv / 100.0))
        safe_by_drawdown = max_grid_loss_dollars / max(loss_per_1share_per_grid, 1e-6)
        safe_shares = float(math.floor(max(0.0, min(safe_by_cushion, safe_by_drawdown))))

        est_profit_per_grid = max(0.0, shares_per_grid * grid_step - 2.0)

        notes: List[str] = []
        if liquidated_before_stop or stop_row.is_liquidated:
            verdict = RiskVerdict.REJECT
            liq_p_text = f"${first_liq_price:,.2f}" if first_liq_price else f"${stop_loss_price:,.2f}"
            notes.append(
                f"【致命網格破網風險】當 {prof.symbol} 跌至 {liq_p_text} 時，帳戶超額流動性將跌破零觸發 IBKR 自動平倉！"
                f"代表撐不到設定的破網停損價 (${stop_loss_price:,.2f}) 就會先在下跌途中被系統減倉！"
            )
        elif (
            stop_row.projected_cushion_pct < self.min_safe_cushion_at_stop_pct
            or total_loss_at_stop_pct_nlv > self.max_grid_stop_loss_pct_nlv
        ):
            verdict = RiskVerdict.WARNING
            notes.append(
                f"【網格滿倉壓力偏高】若跌至破網停損價 ${stop_loss_price:,.2f}，Cushion 將降至 "
                f"{stop_row.projected_cushion_pct:.1f}%，網格總停損金額達 ${total_loss_at_stop_usd:,.0f} "
                f"（佔總淨值 {total_loss_at_stop_pct_nlv:.2f}%）。"
            )
        else:
            verdict = RiskVerdict.PASS
            notes.append(
                f"【通過滿倉破網壓力測試】即使下方 {num_buy_grids} 格全數買滿並跌至停損價 ${stop_loss_price:,.2f}，"
                f"帳戶超額流動性仍保有 ${stop_row.projected_excess_liquidity:,.0f}（Cushion {stop_row.projected_cushion_pct:.1f}%），"
                f"網格最大回撤控制在淨值的 {total_loss_at_stop_pct_nlv:.2f}%。"
            )

        if atr_val > 0 and grid_step < 0.35 * atr_val:
            if verdict == RiskVerdict.PASS:
                verdict = RiskVerdict.WARNING
            notes.append(
                f"【網格間距偏密提醒】單格間距 (${grid_step:,.2f}) 小於 0.35 倍日均 ATR (${atr_val:,.2f})，"
                f"單邊急跌時易於同一日連續買入多格、加速消耗保證金緩衝。"
            )

        if safe_shares < shares_per_grid:
            notes.append(
                f"依自訂門檻（破網停損時 Cushion >= {self.min_safe_cushion_at_stop_pct:.0f}% 且回撤 <= {self.max_grid_stop_loss_pct_nlv:.1f}% NLV），"
                f"每格股數上限為 {safe_shares:,.0f} 股（目前輸入為 {shares_per_grid:,.0f} 股）。"
            )

        return GridSimulationResult(
            symbol=prof.symbol,
            current_price=cur_price,
            atr_14=atr_val,
            beta=prof.beta,
            upper_price=round(upper_price, 2),
            lower_price=round(lower_price, 2),
            stop_loss_price=round(stop_loss_price, 2),
            grid_count=grid_count,
            shares_per_grid=shares_per_grid,
            grid_step_usd=round(grid_step, 2),
            grid_step_pct=round(grid_step_pct, 2),
            est_profit_per_grid_usd=round(est_profit_per_grid, 2),
            total_max_shares=round(num_buy_grids * shares_per_grid, 2),
            total_capital_required_usd=round(lower_row.cumulative_invested_usd, 2),
            worst_case_excess_liquidity_at_lower=lower_row.projected_excess_liquidity,
            worst_case_excess_liquidity_at_stop=stop_row.projected_excess_liquidity,
            worst_case_cushion_at_stop_pct=stop_row.projected_cushion_pct,
            total_loss_at_stop_usd=round(total_loss_at_stop_usd, 2),
            total_loss_at_stop_pct_nlv=round(total_loss_at_stop_pct_nlv, 2),
            liquidated_before_stop=liquidated_before_stop,
            first_liquidation_price=first_liq_price,
            safe_shares_per_grid=safe_shares,
            verdict=verdict,
            notes=notes,
            levels=levels_output,
        )

    def _unavailable_grid(
        self,
        symbol: str,
        beta: Optional[float],
        grid_count: int,
        shares_per_grid: float,
        note: str,
        cur_price: float = 0.0,
    ) -> GridSimulationResult:
        return GridSimulationResult(
            symbol=symbol,
            current_price=cur_price,
            atr_14=0.0,
            beta=beta,
            upper_price=0.0,
            lower_price=0.0,
            stop_loss_price=0.0,
            grid_count=grid_count,
            shares_per_grid=shares_per_grid,
            grid_step_usd=0.0,
            grid_step_pct=0.0,
            est_profit_per_grid_usd=0.0,
            total_max_shares=0.0,
            total_capital_required_usd=0.0,
            worst_case_excess_liquidity_at_lower=0.0,
            worst_case_excess_liquidity_at_stop=0.0,
            worst_case_cushion_at_stop_pct=0.0,
            total_loss_at_stop_usd=0.0,
            total_loss_at_stop_pct_nlv=0.0,
            liquidated_before_stop=False,
            first_liquidation_price=None,
            safe_shares_per_grid=0.0,
            verdict=RiskVerdict.UNAVAILABLE,
            notes=[note],
            levels=[],
        )
