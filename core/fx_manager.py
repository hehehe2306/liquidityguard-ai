"""Module 4: FX Margin & Cross-Currency Collateral Liquidity Manager."""

from __future__ import annotations

from typing import Dict, List, Optional

from core.broker_base import BrokerAdapter
from core.models import AssetClass, FxExposureReport, RiskVerdict


class FxLiquidityManager:
    """
    外匯保證金與跨幣別資金水位管理引擎：
    - 第 5 項修正：真實模式下若 IBKR 未回傳某幣別匯率 (ExchangeRate)，保留 fx_rate_to_usd=None 並顯示「缺匯率」；
      若未設定折減率 (Haircut) 或融資/存款利率，明確回傳 None（畫面顯示「未設定」），絕不偷偷用 5% 或 5.5% 假裝精確值。
    """

    def analyze(self, broker: BrokerAdapter) -> FxExposureReport:
        summary = broker.get_account_summary()
        positions = broker.get_positions()
        currencies = broker.get_currency_balances()

        missing_fx = [c.currency for c in currencies if c.currency != "USD" and c.fx_rate_to_usd is None and abs(c.cash_balance) > 1e-6]

        non_usd_pos = [
            c for c in currencies
            if c.currency != "USD" and c.cash_balance > 0 and c.usd_equivalent is not None
        ]
        positive_non_usd_collateral = sum((c.usd_equivalent or 0.0) for c in non_usd_pos)

        haircut_configured = all(c.collateral_haircut is not None for c in non_usd_pos)
        total_haircut_loss: Optional[float]
        if not non_usd_pos:
            total_haircut_loss = 0.0
        elif haircut_configured:
            total_haircut_loss = sum(
                (c.usd_equivalent or 0.0) - (c.effective_collateral_usd or 0.0)
                for c in non_usd_pos
            )
        else:
            total_haircut_loss = None

        usd_entry = next((c for c in currencies if c.currency == "USD"), None)
        negative_usd_loan = abs(usd_entry.cash_balance) if (usd_entry and usd_entry.cash_balance < 0) else 0.0

        active_ccy = [c for c in currencies if abs(c.cash_balance) > 1e-6 and c.usd_equivalent is not None]
        interest_configured = bool(active_ccy) and all(c.annual_interest_usd is not None for c in active_ccy)
        annual_net_interest: Optional[float] = None
        interest_drag_pct_nlv: Optional[float] = None
        if not active_ccy:
            annual_net_interest = 0.0
            interest_drag_pct_nlv = 0.0
            interest_configured = True
        elif interest_configured:
            annual_net_interest = sum((c.annual_interest_usd or 0.0) for c in active_ccy)
            if summary.net_liquidation > 0:
                interest_drag_pct_nlv = (annual_net_interest / summary.net_liquidation) * 100.0

        fx_positions = [p for p in positions if p.asset_class == AssetClass.CASH]
        fx_notional_usd = sum(p.abs_notional_usd for p in fx_positions)
        fx_effective_leverage = (fx_notional_usd / summary.net_liquidation) if summary.net_liquidation > 0 else 0.0

        # 股匯雙殺情境：美股 SPY 下跌 8%（缺 Beta 採保守上界）+ 非美抵押貨幣兌美元貶值 8%
        equity_loss_8pct = sum(
            p.market_value_usd * (-0.08 * p.beta_for(conservative=True))
            for p in positions
            if p.asset_class == AssetClass.STK
        )
        mmr_relief_8pct = sum(
            p.abs_notional_usd * (-0.08 * p.beta_for(conservative=True)) * p.maint_margin_rate
            for p in positions
            if p.asset_class == AssetClass.STK and p.quantity > 0
        )
        non_usd_fx_loss_8pct = -0.08 * sum(
            (c.effective_collateral_usd if c.effective_collateral_usd is not None else (c.usd_equivalent or 0.0))
            for c in non_usd_pos
        )

        dual_shock_nlv = summary.net_liquidation + equity_loss_8pct + non_usd_fx_loss_8pct
        dual_shock_excess = summary.excess_liquidity + equity_loss_8pct - mmr_relief_8pct + non_usd_fx_loss_8pct
        dual_shock_cushion_pct = (dual_shock_excess / dual_shock_nlv * 100.0) if dual_shock_nlv > 0 else -100.0

        recs: List[str] = []
        verdict = RiskVerdict.PASS

        if missing_fx:
            verdict = RiskVerdict.WARNING
            recs.append(
                f"【缺匯率提醒】IBKR 尚未回傳 {', '.join(missing_fx)} 的 `ExchangeRate`，系統不使用寫死匯率猜測；"
                f"該幣別等值美元暫標為「缺匯率」（可於左側『自訂參數』手動填寫匯率）。"
            )

        if non_usd_pos and not haircut_configured:
            if verdict == RiskVerdict.PASS:
                verdict = RiskVerdict.WARNING
            recs.append(
                "【折減率未設定】真實帳戶非美貨幣跨幣別抵押折減率 (Haircut) 尚未設定，可參考 IBKR 官方保證金頁面於左側『自訂參數』填寫。"
            )

        if active_ccy and not interest_configured:
            recs.append(
                "【利率未設定】尚未填寫幣別融資／存款年利率，預估年息欄位顯示「未設定」（可參考 IBKR 利率表於左側自訂）。"
            )

        if negative_usd_loan > 1_000 and positive_non_usd_collateral > 1_000:
            convertible_usd = min(negative_usd_loan, positive_non_usd_collateral)
            verdict = RiskVerdict.WARNING
            hc_text = f"扣減 **${total_haircut_loss:,.0f}** 跨幣別抵押 Haircut" if total_haircut_loss is not None else "承受跨幣別抵押 Haircut（折減率未設定）"
            int_text = (
                f"（預估淨利息收支 ${annual_net_interest:,.0f}/年）"
                if annual_net_interest is not None
                else "（年化利差未設定）"
            )
            recs.append(
                f"【跨幣別融資錯配警示】目前帳上持有等值 **${positive_non_usd_collateral:,.0f}** 非美貨幣現金，"
                f"同時背負 **-${negative_usd_loan:,.0f} USD** 美元融資負餘額，將{hc_text}並支付美元融資利息{int_text}。"
            )
            rem_to_cover = convertible_usd
            non_usd_sorted = sorted(
                non_usd_pos,
                key=lambda x: x.usd_equivalent or 0.0,
                reverse=True,
            )
            usd_borrow = usd_entry.borrow_apr if usd_entry is not None else None
            for c in non_usd_sorted:
                if rem_to_cover <= 100 or c.fx_rate_to_usd is None or c.usd_equivalent is None:
                    continue
                cover_usd = min(rem_to_cover, c.usd_equivalent * 0.98)
                sell_local = cover_usd / c.fx_rate_to_usd
                # 第 5 項：使用該幣別實際設定的 usd_borrow - c.credit_apr，任一缺漏就不顯示「預估省下」
                if usd_borrow is not None and c.credit_apr is not None and usd_borrow > c.credit_apr:
                    saved_i = cover_usd * (usd_borrow - c.credit_apr)
                    save_clause = f"，依設定利差預估每年省下約 ${saved_i:,.0f}"
                else:
                    save_clause = ""
                recs.append(
                    f"建議透過 IB FXCONV 將 **{sell_local:,.0f} {c.currency}** 換匯買入 **${cover_usd:,.0f} USD** 平帳"
                    f"（消除跨幣別錯配{save_clause}）。"
                )
                rem_to_cover -= cover_usd
        elif negative_usd_loan > 1_000:
            if summary.net_liquidation <= 0 or negative_usd_loan / summary.net_liquidation > 0.8:
                verdict = RiskVerdict.WARNING
            if annual_net_interest is not None and interest_drag_pct_nlv is not None:
                recs.append(
                    f"目前為純美元保證金借款 **-${negative_usd_loan:,.0f} USD**（依設定利率預估年化成本約 ${abs(annual_net_interest):,.0f}/年，佔淨值 {abs(interest_drag_pct_nlv):.2f}%）。"
                )
            else:
                recs.append(
                    f"目前為純美元保證金借款 **-${negative_usd_loan:,.0f} USD**（尚未設定融資年利率，可於左側自訂區填寫以估算利息拖累）。"
                )
        elif not missing_fx:
            recs.append("美元現金水位為正，無跨幣別負美元融資借款。")

        if dual_shock_excess <= 0 or dual_shock_cushion_pct < 10.0:
            verdict = RiskVerdict.REJECT
            recs.append(
                f"【股匯雙殺紅燈】若發生『美股回檔 8% + 非美貨幣貶值 8%』雙殺情境，因負美元債務剛性不變而抵押品縮水，"
                f"Cushion 將降至 **{dual_shock_cushion_pct:.1f}%**（超額流動性 ${dual_shock_excess:,.0f}）！"
            )
        elif dual_shock_cushion_pct < 15.0 and verdict == RiskVerdict.PASS:
            verdict = RiskVerdict.WARNING
            recs.append(f"股匯雙殺 (-8%/-8%) 情境下 Cushion 將降至 {dual_shock_cushion_pct:.1f}%（低於本專案自訂 15% 安全線）。")

        if fx_effective_leverage > 1.0:
            if verdict == RiskVerdict.PASS:
                verdict = RiskVerdict.WARNING
            recs.append(f"外匯保證金部位名目槓桿為 {fx_effective_leverage:.2f}x，請留意重大數據公布時之跳空滑價風險。")

        breakdown: List[Dict[str, Optional[float] | str]] = []
        for c in currencies:
            breakdown.append(
                {
                    "currency": c.currency,
                    "cash_balance": round(c.cash_balance, 2),
                    "fx_rate_to_usd": c.fx_rate_to_usd,
                    "usd_equivalent": round(c.usd_equivalent, 2) if c.usd_equivalent is not None else None,
                    "effective_collateral_usd": round(c.effective_collateral_usd, 2) if c.effective_collateral_usd is not None else None,
                    "haircut_pct": (
                        round(c.collateral_haircut * 100.0, 1)
                        if (c.currency != "USD" and c.cash_balance > 0 and c.collateral_haircut is not None)
                        else (0.0 if c.currency == "USD" or c.cash_balance <= 0 else None)
                    ),
                    "annual_interest_usd": round(c.annual_interest_usd, 2) if c.annual_interest_usd is not None else None,
                    "param_source": c.param_source,
                }
            )

        return FxExposureReport(
            total_positive_collateral_usd=round(positive_non_usd_collateral, 2),
            total_haircut_loss_usd=round(total_haircut_loss, 2) if total_haircut_loss is not None else None,
            negative_usd_loan=round(negative_usd_loan, 2),
            estimated_annual_net_interest_usd=round(annual_net_interest, 2) if annual_net_interest is not None else None,
            annual_interest_drag_pct_nlv=round(interest_drag_pct_nlv, 2) if interest_drag_pct_nlv is not None else None,
            fx_positions_notional_usd=round(fx_notional_usd, 2),
            fx_effective_leverage=round(fx_effective_leverage, 2),
            dual_shock_excess_liquidity=round(dual_shock_excess, 2),
            dual_shock_cushion_pct=round(dual_shock_cushion_pct, 2),
            verdict=verdict,
            conversion_recommendations=recs,
            currency_breakdown=breakdown,
            missing_fx_rates=missing_fx,
            haircut_configured=haircut_configured,
            interest_configured=interest_configured,
        )
