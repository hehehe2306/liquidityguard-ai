"""Module 4: FX Margin & Cross-Currency Collateral Liquidity Manager."""

from __future__ import annotations

from typing import Dict, List

from core.broker_base import BrokerAdapter
from core.models import AssetClass, FxExposureReport, RiskVerdict


class FxLiquidityManager:
    """
    外匯保證金與跨幣別資金水位管理引擎：
    監控 IBKR 多幣別帳本常見陷阱——『帳上放 TWD/JPY/EUR 不換匯、直接買美股產生巨額負美元融資借款 (Negative USD Cash)』，
    精算跨幣別抵押折扣 (Haircut)、融資利差年化拖累，以及股匯雙殺對維持率的交叉侵蝕。
    """

    def analyze(self, broker: BrokerAdapter) -> FxExposureReport:
        summary = broker.get_account_summary()
        positions = broker.get_positions()
        currencies = broker.get_currency_balances()

        positive_non_usd_collateral = sum(
            c.usd_equivalent for c in currencies if c.currency != "USD" and c.cash_balance > 0
        )
        total_haircut_loss = sum(
            c.usd_equivalent - c.effective_collateral_usd
            for c in currencies
            if c.currency != "USD" and c.cash_balance > 0
        )

        usd_entry = next((c for c in currencies if c.currency == "USD"), None)
        negative_usd_loan = abs(usd_entry.cash_balance) if (usd_entry and usd_entry.cash_balance < 0) else 0.0

        annual_net_interest = sum(c.annual_interest_usd for c in currencies)
        nlv_safe = max(summary.net_liquidation, 1.0)
        interest_drag_pct_nlv = (annual_net_interest / nlv_safe) * 100.0

        fx_positions = [p for p in positions if p.asset_class == AssetClass.CASH]
        fx_notional_usd = sum(p.abs_notional_usd for p in fx_positions)
        fx_effective_leverage = fx_notional_usd / nlv_safe

        # 模擬「股匯雙殺情境」：全球避險潮下美股 SPY 下跌 8%，同時非美抵押貨幣兌美元貶值 8%
        equity_loss_8pct = sum(
            p.market_value_usd * (-0.08 * p.beta) for p in positions if p.asset_class == AssetClass.STK
        )
        mmr_relief_8pct = sum(
            p.abs_notional_usd * (-0.08 * p.beta) * p.maint_margin_rate
            for p in positions
            if p.asset_class == AssetClass.STK and p.quantity > 0
        )
        non_usd_fx_loss_8pct = -0.08 * sum(
            c.effective_collateral_usd for c in currencies if c.currency != "USD" and c.cash_balance > 0
        )

        dual_shock_nlv = max(1.0, summary.net_liquidation + equity_loss_8pct + non_usd_fx_loss_8pct)
        dual_shock_excess = summary.excess_liquidity + equity_loss_8pct - mmr_relief_8pct + non_usd_fx_loss_8pct
        dual_shock_cushion_pct = (dual_shock_excess / dual_shock_nlv) * 100.0

        recs: List[str] = []
        verdict = RiskVerdict.PASS

        if negative_usd_loan > 1_000 and positive_non_usd_collateral > 1_000:
            convertible_usd = min(negative_usd_loan, positive_non_usd_collateral)
            est_annual_saved = convertible_usd * 0.055  # 省下約 5.5% 跨幣別利差
            verdict = RiskVerdict.WARNING
            recs.append(
                f"【跨幣別虛胖槓桿警示】目前帳上持有等值 **${positive_non_usd_collateral:,.0f}** 非美貨幣現金，"
                f"同時卻背負 **-${negative_usd_loan:,.0f} USD** 美元融資負餘額！這不僅白白被扣減 **${total_haircut_loss:,.0f}** "
                f"跨幣別抵押 Haircut，每年還需多付高昂美元融資利差（預估淨利息收支 ${annual_net_interest:,.0f}/年）。"
            )
            # 依各非美幣別餘額從大到小給出具體換匯平帳數字
            rem_to_cover = convertible_usd
            non_usd_sorted = sorted(
                [c for c in currencies if c.currency != "USD" and c.cash_balance > 0],
                key=lambda x: x.usd_equivalent,
                reverse=True,
            )
            for c in non_usd_sorted:
                if rem_to_cover <= 100:
                    break
                cover_usd = min(rem_to_cover, c.usd_equivalent * 0.98)
                sell_local = cover_usd / c.fx_rate_to_usd
                recs.append(
                    f"建議透過 IB FXCONV 將 **{sell_local:,.0f} {c.currency}** 換匯買入 **${cover_usd:,.0f} USD** 平帳，"
                    f"可立即釋放 Haircut 折價並省下融資利息（全部平帳每年約省 ${est_annual_saved:,.0f}）。"
                )
                rem_to_cover -= cover_usd
        elif negative_usd_loan > 1_000:
            if negative_usd_loan / nlv_safe > 0.8:
                verdict = RiskVerdict.WARNING
            recs.append(
                f"目前為純美元保證金借款 **-${negative_usd_loan:,.0f} USD**（年化融資成本約 ${abs(annual_net_interest):,.0f}/年，佔淨值 {abs(interest_drag_pct_nlv):.2f}%），"
                f"請確保投資組合預期報酬率與股息足以覆蓋 IB 融資利率。"
            )
        else:
            recs.append("美元現金水位為正，無跨幣別負美元融資利息拖累，資金結構健康。")

        if dual_shock_excess <= 0 or dual_shock_cushion_pct < 10.0:
            verdict = RiskVerdict.REJECT
            recs.append(
                f"【股匯雙殺紅燈】若發生『美股回檔 8% + 非美貨幣貶值 8%』雙殺情境，因負美元債務剛性不變而抵押品雙雙縮水，"
                f"Cushion 將驟降至 **{dual_shock_cushion_pct:.1f}%**（超額流動性 ${dual_shock_excess:,.0f}）！"
            )
        elif dual_shock_cushion_pct < 15.0 and verdict == RiskVerdict.PASS:
            verdict = RiskVerdict.WARNING
            recs.append(f"股匯雙殺 (-8%/-8%) 情境下 Cushion 將降至 {dual_shock_cushion_pct:.1f}%，建議提前換匯降低外幣錯配。")

        if fx_effective_leverage > 1.0:
            if verdict == RiskVerdict.PASS:
                verdict = RiskVerdict.WARNING
            recs.append(f"外匯保證金部位名目槓桿為 {fx_effective_leverage:.2f}x，請留意央行利率決議前後之跳空滑價風險。")

        breakdown: List[Dict[str, float | str]] = []
        for c in currencies:
            breakdown.append(
                {
                    "currency": c.currency,
                    "cash_balance": round(c.cash_balance, 2),
                    "fx_rate_to_usd": c.fx_rate_to_usd,
                    "usd_equivalent": round(c.usd_equivalent, 2),
                    "effective_collateral_usd": round(c.effective_collateral_usd, 2),
                    "haircut_pct": round(c.collateral_haircut * 100.0, 1) if c.currency != "USD" and c.cash_balance > 0 else 0.0,
                    "annual_interest_usd": round(c.annual_interest_usd, 2),
                }
            )

        return FxExposureReport(
            total_positive_collateral_usd=round(positive_non_usd_collateral, 2),
            total_haircut_loss_usd=round(total_haircut_loss, 2),
            negative_usd_loan=round(negative_usd_loan, 2),
            estimated_annual_net_interest_usd=round(annual_net_interest, 2),
            annual_interest_drag_pct_nlv=round(interest_drag_pct_nlv, 2),
            fx_positions_notional_usd=round(fx_notional_usd, 2),
            fx_effective_leverage=round(fx_effective_leverage, 2),
            dual_shock_excess_liquidity=round(dual_shock_excess, 2),
            dual_shock_cushion_pct=round(dual_shock_cushion_pct, 2),
            verdict=verdict,
            conversion_recommendations=recs,
            currency_breakdown=breakdown,
        )
