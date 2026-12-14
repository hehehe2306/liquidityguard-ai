"""Module 1: Pre-Trade Risk Gatekeeper (evaluates quote freshness, account liquidity, margin cushion, market liquidity, and ATR stop-loss)."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import List, Optional, Tuple

from core.broker_base import BrokerAdapter
from core.ib_mock_adapter import compute_account_summary_from_holdings
from core.market_data import MarketDataProvider
from core.models import (
    AssetClass,
    CurrencyBalance,
    OrderProposal,
    OrderSide,
    OrderType,
    Position,
    PreTradeCheckResult,
    Quote,
    RiskVerdict,
)


def evaluate_quote_gate(
    is_live_ib: bool,
    is_paper_account: bool,
    real_trading_blocked: bool,
    quote: Optional[Quote],
    now: Optional[datetime] = None,
    max_age_seconds: float = 60.0,
) -> Tuple[bool, bool, str, str]:
    """
    報價新鮮度與帳戶類型閘門（第 2 項核准規則）：
    回傳 (can_evaluate, can_submit, block_reason, warning_note)

    1. 模擬帳本 (not is_live_ib)：有報價即可審查與模擬成交，明確標示模擬來源；無報價則無法審查。
    2. 真實串接 IBKR (is_live_ib)：
       - 無報價、超過 60 秒未更新、休市時段 (liquidHours=False) 或凍結報價 (Type 2 / 4) -> 一律停用審查與送單 (UNAVAILABLE)。
       - 實盤帳戶 (非 D 開頭)：必須同時滿足「Type 1 即時報價 + 交易時段內 + 雙邊 Bid/Ask 齊全 + 60 秒內」，
         且預設鎖定送單按鈕（除非環境變數明確開啟 ALLOW_REAL_TRADING=true）。
       - 模擬帳戶 (D 開頭 Paper，如 DUR394714)：除 Type 1 即時報價外，允許在開盤時段使用 Type 3 延遲報價試算與測試下單，
         但強制附加「延遲報價・限模擬帳戶」警示與限價合理性檢查。
    """
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    if not is_live_ib:
        if quote is None or quote.reference_price is None or quote.reference_price <= 0:
            return False, False, "無報價資料（表外代號或尚未設定自訂價格）", ""
        return True, True, "", f"模擬帳本報價（來源：{quote.type_label}）"

    if quote is None or quote.reference_price is None or quote.reference_price <= 0:
        return False, False, "無 IBKR 報價，無法審查或送單", ""

    age = quote.age_seconds(now_utc)
    if age > max_age_seconds:
        return False, False, f"報價已 {age:.0f} 秒未更新（超過 {max_age_seconds:.0f} 秒時效上限）", ""

    if quote.in_trading_hours is False or quote.market_data_type in (2, 4):
        return False, False, f"目前休市中（{quote.type_label}），風控審查與送單已停用", ""

    if not is_paper_account:
        # 真實資金帳戶：嚴格四條件同時成立
        if quote.market_data_type != 1:
            return False, False, f"真實帳戶必須使用 IBKR 即時報價 (Type 1)，目前為 {quote.type_label}", ""
        if quote.bid is None or quote.ask is None:
            return False, False, "真實帳戶缺少雙邊買賣報價 (Bid/Ask)，停用審查與送單", ""
        if quote.in_trading_hours is not True:
            return False, False, "無法確認標的處於正常交易時段 (liquidHours)，真實帳戶停用審查與送單", ""
        if real_trading_blocked:
            return True, False, "偵測到非 D 開頭之真實帳戶，已自動鎖定送單按鈕（唯讀風控保護）", ""
        return True, True, "", ""

    # D 開頭 IBKR Paper 模擬帳戶
    if quote.market_data_type == 1:
        warn = "即時報價缺少雙邊 Bid/Ask 欄位" if (quote.bid is None or quote.ask is None) else ""
        return True, True, "", warn
    if quote.market_data_type == 3:
        return (
            True,
            True,
            "",
            "延遲報價（僅開放模擬帳戶試算；真實帳戶不啟用）",
        )
    return False, False, f"無法辨識 IBKR 報價類型 ({quote.market_data_type})，停用審查與送單", ""


def check_limit_price_collar(
    side: OrderSide,
    limit_price: Optional[float],
    quote: Optional[Quote],
    collar_pct: float = 0.01,
) -> Tuple[bool, str]:
    """
    限價合理性防呆檢查（必做）：
    買單限價高於 Ask（無 Ask 時取參考價）超過 1%，或賣單限價低於 Bid（無 Bid 時取參考價）超過 1% 時，
    標示需要二次勾選確認，以核對限價與小數點輸入。
    """
    if limit_price is None or limit_price <= 0 or quote is None:
        return False, ""

    if side == OrderSide.BUY:
        bench = quote.ask if (quote.ask is not None and quote.ask > 0) else quote.reference_price
        if bench and bench > 0 and limit_price > bench * (1.0 + collar_pct):
            dev_pct = (limit_price / bench - 1.0) * 100.0
            return (
                True,
                f"買進限價 (${limit_price:,.4f}) 高於賣方參考價 (${bench:,.4f}) 達 +{dev_pct:.2f}%（超過 {collar_pct*100:.1f}% 自訂防呆門檻）。",
            )
    else:
        bench = quote.bid if (quote.bid is not None and quote.bid > 0) else quote.reference_price
        if bench and bench > 0 and limit_price < bench * (1.0 - collar_pct):
            dev_pct = (1.0 - limit_price / bench) * 100.0
            return (
                True,
                f"賣出限價 (${limit_price:,.4f}) 低於買方參考價 (${bench:,.4f}) 達 -{dev_pct:.2f}%（超過 {collar_pct*100:.1f}% 自訂防呆門檻）。",
            )
    return False, ""


class PreTradeRiskGatekeeper:
    """下單前風控守門員：不納入短線價格漲跌加速度，依報價時效、超額流動性、風險係數與停損距離檢核委託單"""

    def __init__(
        self,
        min_safe_cushion_pct: float = 15.0,
        hard_min_cushion_pct: float = 10.0,
        max_single_trade_risk_pct_nlv: float = 2.0,
        max_beta_leverage: float = 2.2,
        quote_max_age_seconds: float = 60.0,
    ) -> None:
        self.min_safe_cushion_pct = min_safe_cushion_pct
        self.hard_min_cushion_pct = hard_min_cushion_pct
        self.max_single_trade_risk_pct_nlv = max_single_trade_risk_pct_nlv
        self.max_beta_leverage = max_beta_leverage
        self.quote_max_age_seconds = quote_max_age_seconds

    def evaluate(
        self,
        broker: BrokerAdapter,
        market_data: MarketDataProvider,
        proposal: OrderProposal,
        quote_override: Optional[Quote] = None,
        now: Optional[datetime] = None,
        pending_orders: Optional[List[OrderProposal]] = None,
    ) -> PreTradeCheckResult:
        now_utc = now or datetime.now(timezone.utc)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)

        pre_summary = broker.get_account_summary()
        positions = broker.get_positions()
        currencies = broker.get_currency_balances()

        prof = market_data.get_profile(proposal.symbol)
        proposal.symbol = prof.symbol
        proposal.asset_class = prof.asset_class

        quote = quote_override if quote_override is not None else broker.get_quote(prof.symbol)
        quote_age = round(quote.age_seconds(now_utc), 1) if quote is not None else None
        quote_lbl = quote.type_label if quote is not None else "無報價"

        # 補充 A：若真實帳戶核心官方欄位缺失，立即回傳 UNAVAILABLE 並停用送單
        if pre_summary.is_live_ib and not pre_summary.official_data_complete:
            missing_str = ", ".join(pre_summary.missing_official_tags)
            return self._unavailable_result(
                proposal=proposal,
                pre_summary=pre_summary,
                prof=prof,
                quote_lbl=quote_lbl,
                quote_age=quote_age,
                reason=f"IBKR 官方帳戶核心欄位未完整回傳（缺少：{missing_str}），已停用審查與送單。",
            )

        can_eval, can_submit, block_reason, quote_warn = evaluate_quote_gate(
            is_live_ib=pre_summary.is_live_ib,
            is_paper_account=pre_summary.is_paper_account,
            real_trading_blocked=pre_summary.real_trading_blocked,
            quote=quote,
            now=now_utc,
            max_age_seconds=self.quote_max_age_seconds,
        )

        if not can_eval:
            return self._unavailable_result(
                proposal=proposal,
                pre_summary=pre_summary,
                prof=prof,
                quote_lbl=quote_lbl,
                quote_age=quote_age,
                reason=block_reason,
            )

        quote_px = quote.reference_price if quote is not None else prof.price
        ref_price = proposal.limit_price if (proposal.limit_price and proposal.limit_price > 0) else quote_px
        if ref_price is None or ref_price <= 0:
            return self._unavailable_result(
                proposal=proposal,
                pre_summary=pre_summary,
                prof=prof,
                quote_lbl=quote_lbl,
                quote_age=quote_age,
                reason="無有效參考價格，無法計算委託金額與保證金變化。",
            )

        proposal.quote_received_at = quote.received_at if quote is not None else now_utc
        proposal.quote_source = quote.source if quote is not None else prof.data_sources.get("price", "missing")

        signed_qty = proposal.quantity if proposal.side == OrderSide.BUY else -proposal.quantity
        if prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD."):
            order_notional_usd = abs(proposal.quantity)
        else:
            order_notional_usd = abs(proposal.quantity * ref_price)

        # 1. 評估標的市場流動性與滑價衝擊（優先使用即時報價 Bid-Ask 價差，缺資料不猜測）
        live_spread_bps = quote.spread_bps if (quote is not None and quote.spread_bps is not None) else prof.spread_bps
        spread_src = "ibkr" if (quote is not None and quote.spread_bps is not None and quote.source == "ibkr") else prof.data_sources.get("spread_bps", "missing")

        adv_participation_pct: Optional[float] = None
        est_slippage_bps: Optional[float] = None
        if prof.adv_usd is not None and prof.adv_usd > 0 and live_spread_bps is not None:
            adv_participation_pct = (order_notional_usd / prof.adv_usd) * 100.0
            est_slippage_bps = live_spread_bps * 0.5 + 35.0 * math.sqrt(order_notional_usd / prof.adv_usd)
            if adv_participation_pct < 0.2 and live_spread_bps <= 3.0:
                liq_grade = "A (深度極佳)"
            elif adv_participation_pct < 1.0 and live_spread_bps <= 8.0:
                liq_grade = "B (流動性良好)"
            elif adv_participation_pct < 3.0 and live_spread_bps <= 20.0:
                liq_grade = "C (流動性偏薄・留意滑價)"
            else:
                liq_grade = "D (流動性枯竭警告・停損易嚴重滑價)"
        else:
            liq_grade = "無法評估 (缺成交量或價差)"

        # 2. 判斷此委託是否屬於「減倉降險單」、「賣超持股誤轉放空」或「無持股直接放空」
        #    保守原則（券商級風控口徑）：
        #    (a) 同時納入其他待核准委託 (pending_orders) 與券商端已送出尚未成交之主動委託單 (broker.get_open_orders() 中非 STP 停損單)
        #    (b) 未成交的買單絕不計入「可賣持股」，未成交的賣單絕不計入「可回補空單」，避免先核准賣單誤觸放空
        other_pending = list(pending_orders or [])
        broker_working_orders: List[OrderProposal] = []
        open_same_side_stp_qty: float = 0.0
        raw_open_orders = broker.get_open_orders() if hasattr(broker, "get_open_orders") else []
        for bo in raw_open_orders or []:
            bo_type = str(bo.get("order_type") or "").upper()
            bo_sym = str(bo.get("symbol") or "").upper().replace(" ", ".")
            bo_side_str = str(bo.get("side") or "").upper()
            raw_rem = bo.get("remaining_quantity")
            bo_qty = float(raw_rem if raw_rem is not None else (bo.get("quantity") or 0.0))
            bo_px = float(bo.get("price") or 0.0)
            if bo_qty <= 0 or not bo_sym or bo_side_str not in ("BUY", "SELL"):
                continue
            # 保護性停損單 (STP / STP LMT / TRAIL) 不計入主動掛單扣減，但記錄同向停損股數以便在賣光持股時提醒撤單
            if bo_type in ("STP", "STP LMT", "STP_LMT", "TRAIL"):
                if bo_sym == prof.symbol and bo_side_str == proposal.side.value:
                    open_same_side_stp_qty += bo_qty
                continue
            broker_working_orders.append(
                OrderProposal(
                    symbol=bo_sym,
                    side=OrderSide(bo_side_str),
                    quantity=bo_qty,
                    order_type=OrderType.LMT if bo_px > 0 else OrderType.MKT,
                    limit_price=bo_px if bo_px > 0 else None,
                )
            )

        all_working_orders = other_pending + broker_working_orders
        working_sell_qty = sum(
            o.quantity for o in all_working_orders if o.symbol.upper() == prof.symbol and o.side == OrderSide.SELL
        )
        working_buy_qty = sum(
            o.quantity for o in all_working_orders if o.symbol.upper() == prof.symbol and o.side == OrderSide.BUY
        )

        existing = next((p for p in positions if p.symbol == prof.symbol), None)
        existing_qty = existing.quantity if existing else 0.0
        available_long_to_sell = max(0.0, existing_qty) - working_sell_qty
        available_short_to_cover = max(0.0, -existing_qty) - working_buy_qty

        is_reducing_position = (
            existing_qty > 0 and signed_qty < 0 and available_long_to_sell > 0 and abs(signed_qty) <= available_long_to_sell
        ) or (
            existing_qty < 0 and signed_qty > 0 and available_short_to_cover > 0 and abs(signed_qty) <= available_short_to_cover
        )
        is_oversell_to_short = existing_qty > 0 and signed_qty < 0 and abs(signed_qty) > max(0.0, available_long_to_sell)
        is_naked_short = existing_qty <= 0 and signed_qty < 0 and prof.asset_class == AssetClass.STK
        is_overbuy_to_long = existing_qty < 0 and signed_qty > 0 and abs(signed_qty) > max(0.0, available_short_to_cover)

        # 3. 模擬下單後持倉與保證金（先套用其他待核准與券商掛單，再套用本筆委託）
        #    重要修正：限價 ref_price 只用於計算成交現金流與新開成本，絕不覆寫既有持倉的市價 (mark_price)！
        mark_price = quote_px if (quote_px is not None and quote_px > 0) else ref_price
        sim_positions: List[Position] = [p.model_copy(deep=True) for p in positions]
        sim_currencies: List[CurrencyBalance] = [c.model_copy(deep=True) for c in currencies]

        usd_ccy = next((c for c in sim_currencies if c.currency == "USD"), None)
        if usd_ccy is None:
            usd_ccy = CurrencyBalance(currency="USD", cash_balance=0.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, param_source="ibkr")
            sim_currencies.insert(0, usd_ccy)

        for pend in all_working_orders:
            p_sym = pend.symbol.upper()
            p_prof = market_data.get_profile(p_sym)
            p_signed = pend.quantity if pend.side == OrderSide.BUY else -pend.quantity
            p_exec_px = pend.limit_price if (pend.limit_price and pend.limit_price > 0) else (p_prof.price or 0.0)
            p_mark_px = p_prof.price if (p_prof.price is not None and p_prof.price > 0) else p_exec_px
            if p_exec_px <= 0:
                continue
            p_exist = next((p for p in sim_positions if p.symbol == p_sym), None)
            # 保守單向原則：未成交的減倉單（如多單的待成交賣單、空單的待成交回補單）尚未真正釋放保證金，
            # 絕不可計入已釋放之現金與保證金來美化新委託的 Cushion；僅將「會新占用保證金／消耗流動性」的未成交委託納入模擬！
            if p_exist is not None and (p_exist.quantity * p_signed < 0):
                # 若該未成交委託僅為減倉（未超過反向翻倉），跳過其保證金釋放效果；若超過既有部位，僅模擬超額新開倉部分
                if abs(p_signed) <= abs(p_exist.quantity):
                    continue
                excess_open_signed = p_signed + p_exist.quantity
                if p_prof.asset_class == AssetClass.STK:
                    usd_ccy.cash_balance -= excess_open_signed * p_exec_px
                p_exist.quantity = excess_open_signed
                continue

            if p_prof.asset_class == AssetClass.STK:
                usd_ccy.cash_balance -= p_signed * p_exec_px
            if p_exist is None:
                sim_positions.append(
                    Position(
                        symbol=p_sym,
                        asset_class=p_prof.asset_class,
                        currency="USD",
                        quantity=p_signed,
                        avg_cost=p_exec_px,
                        market_price=p_mark_px,
                        beta=p_prof.effective_beta_neutral,
                        beta_source=p_prof.beta_source,
                        beta_conservative=p_prof.beta_conservative,
                        atr_14=p_prof.atr_14,
                        adv_usd=p_prof.adv_usd,
                        spread_bps=p_prof.spread_bps,
                        init_margin_rate=p_prof.init_margin_rate,
                        maint_margin_rate=p_prof.maint_margin_rate,
                        stop_loss_price=pend.stop_loss_price,
                        data_sources=dict(p_prof.data_sources),
                    )
                )
            else:
                p_exist.quantity = p_exist.quantity + p_signed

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
                    market_price=mark_price,
                    beta=prof.effective_beta_neutral,
                    beta_source=prof.beta_source,
                    beta_conservative=prof.beta_conservative,
                    atr_14=prof.atr_14,
                    adv_usd=prof.adv_usd,
                    spread_bps=live_spread_bps,
                    init_margin_rate=prof.init_margin_rate,
                    maint_margin_rate=prof.maint_margin_rate,
                    stop_loss_price=proposal.stop_loss_price,
                    data_sources=dict(prof.data_sources),
                )
            )
        else:
            new_qty = sim_existing.quantity + signed_qty
            if abs(new_qty) < 1e-6:
                sim_positions.remove(sim_existing)
            else:
                sim_existing.quantity = new_qty
                # 保留既有持倉之實際市價（不可拿使用者輸入的限價覆寫整個持倉的市價！）
                if proposal.stop_loss_price:
                    sim_existing.stop_loss_price = proposal.stop_loss_price

        post_summary = compute_account_summary_from_holdings(
            account_id=pre_summary.account_id,
            scenario_name=pre_summary.scenario_name,
            is_live_ib=pre_summary.is_live_ib,
            positions=sim_positions,
            currencies=sim_currencies,
        )

        live_whatif = broker.what_if_margin_impact(proposal)
        if live_whatif is not None:
            post_elv, post_imr, post_mmr = live_whatif
            if post_elv > 0 or pre_summary.equity_with_loan <= 0:
                post_summary.equity_with_loan = round(post_elv, 2)
                post_summary.net_liquidation = round(post_elv, 2)
            post_summary.init_margin_req = round(post_imr, 2)
            post_summary.maint_margin_req = round(post_mmr, 2)
            post_summary.available_funds = round(post_summary.equity_with_loan - post_imr, 2)
            post_summary.excess_liquidity = round(post_summary.equity_with_loan - post_mmr, 2)
            post_summary.cushion = (
                round(post_summary.excess_liquidity / post_summary.net_liquidation, 4)
                if post_summary.net_liquidation > 0
                else -1.0
            )
            post_summary.effective_margin_ratio_pct = round(
                (post_summary.equity_with_loan / post_mmr * 100.0)
                if (post_mmr > 0 and post_summary.equity_with_loan > 0)
                else (0.0 if post_mmr > 0 else 999.0),
                2,
            )
        elif pre_summary.is_live_ib:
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
            post_summary.cushion = (
                round(post_summary.excess_liquidity / pre_summary.net_liquidation, 4)
                if pre_summary.net_liquidation > 0
                else -1.0
            )
            post_summary.effective_margin_ratio_pct = round(
                (pre_summary.equity_with_loan / post_mmr * 100.0)
                if (post_mmr > 0 and pre_summary.equity_with_loan > 0)
                else (0.0 if post_mmr > 0 else 999.0),
                2,
            )

        # 4. 計算 ATR 動態停損價與單筆折損率（第 3 項：缺 ATR 時不編造停損價與安全股數）
        atr_mult = 2.0
        default_stop: Optional[float] = None
        if prof.atr_14 is not None and prof.atr_14 > 0:
            if proposal.side == OrderSide.BUY:
                default_stop = max(0.01, ref_price - atr_mult * prof.atr_14)
            else:
                default_stop = ref_price + atr_mult * prof.atr_14

        effective_stop: Optional[float] = (
            proposal.stop_loss_price
            if (proposal.stop_loss_price and proposal.stop_loss_price > 0)
            else default_stop
        )

        stop_dist: Optional[float] = None
        stop_loss_risk_usd: Optional[float] = None
        stop_loss_risk_pct_nlv: Optional[float] = None

        if is_reducing_position:
            stop_loss_risk_usd = 0.0
            stop_loss_risk_pct_nlv = 0.0
        elif effective_stop is not None:
            stop_dist = abs(ref_price - effective_stop)
            if prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD."):
                raw_risk = proposal.quantity * (stop_dist / max(ref_price, 1e-6))
            else:
                raw_risk = proposal.quantity * stop_dist
            slippage_cost_usd = order_notional_usd * ((est_slippage_bps or 0.0) / 10_000.0)
            stop_loss_risk_usd = raw_risk + slippage_cost_usd
            if pre_summary.net_liquidation > 0:
                stop_loss_risk_pct_nlv = (stop_loss_risk_usd / pre_summary.net_liquidation) * 100.0
            else:
                stop_loss_risk_pct_nlv = 100.0

        # 5. 反推安全最大數量（缺 ATR 且未自填停損時回傳 None，不捏造數字）
        max_safe_qty = self._compute_max_safe_quantity(
            pre_summary=pre_summary,
            prof=prof,
            ref_price=ref_price,
            stop_dist=(max(stop_dist, 0.5 * prof.atr_14) if (stop_dist is not None and prof.atr_14 is not None) else stop_dist),
            is_reducing=is_reducing_position,
            requested_qty=proposal.quantity,
        )

        # 6. 風控裁決邏輯 (PASS / WARNING / REJECT)
        reasons: List[str] = []
        recs: List[str] = []
        verdict = RiskVerdict.PASS

        if quote_warn:
            reasons.append(quote_warn)

        collar_hit, collar_msg = check_limit_price_collar(proposal.side, proposal.limit_price, quote)
        if collar_hit:
            if verdict == RiskVerdict.PASS:
                verdict = RiskVerdict.WARNING
            reasons.append(f"【限價偏離盤口警示】{collar_msg}")

        pre_cushion_pct = pre_summary.cushion * 100.0
        post_cushion_pct = post_summary.cushion * 100.0

        if is_reducing_position:
            reasons.append(
                f"此委託屬於【減倉釋放流動性】操作：超額流動性將由 ${pre_summary.excess_liquidity:,.0f} "
                f"提升至 ${post_summary.excess_liquidity:,.0f}（Cushion {pre_cushion_pct:.1f}% -> {post_cushion_pct:.1f}%）。"
            )
            remaining_after_reduce = max(0.0, abs(existing_qty) - abs(signed_qty))
            if open_same_side_stp_qty > remaining_after_reduce + 1e-6:
                verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【既有停損掛單未連動提醒】帳上仍有 {prof.symbol} 保護性停損單共 {open_same_side_stp_qty:g} 股掛單中；"
                    f"本筆減倉成交後剩餘部位為 {remaining_after_reduce:g} 股，請務必同步撤銷或調降原停損單股數，否則停損單日後觸發將變成反向開倉（放空）！"
                )
            if liq_grade.startswith("D"):
                verdict = RiskVerdict.WARNING
                reasons.append(f"標的盤口流動性偏弱（佔日均量 {adv_participation_pct or 0:.2f}%），市價單易產生較大滑價。")
            title = "綠燈通過（正向釋放保證金與流動性）" if verdict == RiskVerdict.PASS else "黃燈警戒（減倉釋放流動性・請留意附帶提醒）"
        else:
            # P0 防呆 A：賣超既有持股（含累計待核准與券商掛單）、無持股直接放空（或空單回補超買）-> 強制紅燈攔截
            if is_oversell_to_short:
                remaining_long = max(0.0, float(available_long_to_sell))
                short_excess = abs(signed_qty) - remaining_long
                verdict = RiskVerdict.REJECT
                max_safe_qty = remaining_long
                if working_sell_qty > 0:
                    reasons.append(
                        f"【累計賣超・誤轉放空攔截】目前持有 {existing_qty:g} 股 {prof.symbol}，扣除其他待核准／券商未成交賣單 ({working_sell_qty:g} 股) 後"
                        f"剩餘可平倉部位僅 {remaining_long:g} 股；再賣出 {proposal.quantity:g} 股將累計超賣並反手放空 {short_excess:g} 股，已攔截送單。"
                    )
                else:
                    reasons.append(
                        f"【賣超持股・誤轉放空攔截】目前僅持有 {existing_qty:g} 股 {prof.symbol}，賣出 {proposal.quantity:g} 股將超賣並反手放空 {short_excess:g} 股；"
                        f"為避免誤下空單已攔截送單（若僅欲平倉，上限為 {existing_qty:g} 股）。"
                    )
            elif is_naked_short:
                verdict = RiskVerdict.REJECT
                max_safe_qty = 0.0
                pending_buy_note = (
                    f"（尚未成交的待核准買單 {working_buy_qty:g} 股不計入可賣持股）" if working_buy_qty > 0 else ""
                )
                reasons.append(
                    f"【無持股放空攔截】目前帳戶實際持有 {prof.symbol} 為 {existing_qty:g} 股{pending_buy_note}，直接賣出 {proposal.quantity:g} 股將構成新開空單（放空虧損理論無上限）；"
                    f"為避免誤開無保護空倉已攔截送單。"
                )
            elif is_overbuy_to_long:
                remaining_short = max(0.0, float(available_short_to_cover))
                long_excess = abs(signed_qty) - remaining_short
                verdict = RiskVerdict.REJECT
                max_safe_qty = remaining_short
                reasons.append(
                    f"【回補超買・誤轉作多攔截】目前可回補空單僅 {remaining_short:g} 股 {prof.symbol}，買進 {proposal.quantity:g} 股將超買並反手作多 {long_excess:g} 股；"
                    f"已攔截送單（若僅欲回補平倉，上限為 {remaining_short:g} 股）。"
                )

            # P0 防呆 B：停損價方向填反（買進停損 >= 參考價，或放空停損 <= 參考價）-> 一成立即觸發，強制紅燈攔截
            if proposal.stop_loss_price is not None and proposal.stop_loss_price > 0:
                if proposal.side == OrderSide.BUY and proposal.stop_loss_price >= ref_price:
                    verdict = RiskVerdict.REJECT
                    max_safe_qty = 0.0
                    reasons.append(
                        f"【停損方向錯誤（禁止送單）】買進委託之保護性停損價 (${proposal.stop_loss_price:,.2f}) "
                        f"不得高於或等於參考價 (${ref_price:,.2f})，否則停損單一成立將立即觸發平倉。"
                    )
                elif proposal.side == OrderSide.SELL and proposal.stop_loss_price <= ref_price:
                    verdict = RiskVerdict.REJECT
                    max_safe_qty = 0.0
                    reasons.append(
                        f"【停損方向錯誤（禁止送單）】賣出／放空委託之保護性停損價 (${proposal.stop_loss_price:,.2f}) "
                        f"不得低於或等於參考價 (${ref_price:,.2f})，否則停損單一成立將立即觸發回補。"
                    )

            if post_summary.net_liquidation <= 0 or post_summary.excess_liquidity <= 0:
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【超額流動性低於零】下單後預估可用資金為 ${post_summary.available_funds:,.0f}，"
                    f"超額流動性為 ${post_summary.excess_liquidity:,.0f}（低於零；依 IBKR 規則可拒單或啟動自動平倉）。"
                )
            elif post_summary.available_funds < 0:
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【初始保證金不足】下單後預估可用資金 (Available Funds) 為 ${post_summary.available_funds:,.0f}（低於零；依 IBKR 規則無法新開倉），"
                    f"預估超額流動性為 ${post_summary.excess_liquidity:,.0f}。"
                )

            if post_summary.excess_liquidity > 0:
                if post_cushion_pct < self.hard_min_cushion_pct:
                    verdict = RiskVerdict.REJECT
                    dist_note = (
                        f"，多頭簡化模型下大盤回檔 {post_summary.distance_to_liquidation_pct:.1f}% 時超額流動性將降至零"
                        if post_summary.distance_to_liquidation_pct is not None
                        else "（持倉含空頭或負向部位，超出多頭破線距離簡化模型）"
                    )
                    reasons.append(
                        f"【低於自訂紅線門檻】成交後 Cushion 為 {post_cushion_pct:.1f}%（低於自訂紅線 {self.hard_min_cushion_pct:.0f}%，亦低於 IBKR 10% 提醒線）{dist_note}。"
                    )
                elif post_cushion_pct < self.min_safe_cushion_pct:
                    if verdict == RiskVerdict.PASS:
                        verdict = RiskVerdict.WARNING
                    reasons.append(
                        f"【流動性緩衝偏低】成交後 Cushion 將降至 {post_cushion_pct:.1f}%（低於本專案自訂安全門檻 {self.min_safe_cushion_pct:.0f}%）。"
                    )

            # 第 3 項：缺 Beta / ATR / ADV 時明確標示「無法評估」，最終結論最多 WARNING，不可為 PASS
            if prof.asset_class == AssetClass.STK and prof.beta_source == "missing":
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                cons_b = prof.beta_conservative or market_data.default_conservative_beta
                reasons.append(
                    f"【Beta 無法評估】標的缺少滿 24 個月歷史資料（{prof.beta_note}）；壓力區間上限採用樣本內參考上限 {cons_b:.2f}。"
                )
            elif post_summary.beta_model_out_of_scope:
                if verdict == RiskVerdict.PASS and abs(post_summary.beta_weighted_leverage) > self.max_beta_leverage:
                    verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【超出多頭簡化模型】成交後組合含空頭或加權 Beta 為負 ({post_summary.beta_weighted_leverage:+.2f}x)，"
                    f"風險方向為大盤上漲而非下跌，不輸出大盤下跌破線距離。"
                )
            elif post_summary.beta_weighted_leverage > self.max_beta_leverage:
                if verdict != RiskVerdict.REJECT and post_summary.beta_weighted_leverage > self.max_beta_leverage * 1.25:
                    verdict = RiskVerdict.REJECT
                elif verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【超過自訂 Beta 槓桿上限】標的 Beta 為 {(prof.beta or 0.0):.2f}，成交後已涵蓋部位之多頭 Beta 加權槓桿為 "
                    f"{post_summary.beta_weighted_leverage:.2f}x（高於自訂上限 {self.max_beta_leverage:.1f}x）。"
                )

            if stop_loss_risk_pct_nlv is None:
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append("【停損風險無法評估】標的缺少 ATR(14) 資料且未填寫停損價，無法計算單筆折損率與數量上限。")
                recs.append("需輸入停損價或於左側『自訂參數』設定 ATR(14) 方可計算單筆折損率。")
            elif stop_loss_risk_pct_nlv > self.max_single_trade_risk_pct_nlv * 1.75:
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【單筆停損折損過大】若觸發停損（${effective_stop or 0:,.2f}），單筆損失達 ${stop_loss_risk_usd or 0:,.0f} "
                    f"（佔帳戶淨值 {stop_loss_risk_pct_nlv:.2f}%，超過 {self.max_single_trade_risk_pct_nlv:.1f}% 自訂上限）。"
                )
            elif stop_loss_risk_pct_nlv > self.max_single_trade_risk_pct_nlv:
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【超過單筆風險門檻】預估停損折損佔帳戶淨值 {stop_loss_risk_pct_nlv:.2f}%（高於自訂門檻 {self.max_single_trade_risk_pct_nlv:.1f}%）。"
                )

            if proposal.stop_loss_price is None or proposal.stop_loss_price <= 0:
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append("【未設定停損價】此筆委託未輸入保護性停損價。")
                if default_stop is not None:
                    recs.append(f"若依自訂公式（參考價 ± 2 倍 ATR）換算，對應停損價為 ${default_stop:,.2f}。")
            elif prof.atr_14 is not None and stop_dist is not None and stop_dist < 0.5 * prof.atr_14:
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append(
                    f"【停損距離過窄】設定停損距離 (${stop_dist:,.2f}) 小於 0.5 倍日均波幅 ATR (${prof.atr_14:,.2f})，低於一般日內波動範圍。"
                )

            if liq_grade.startswith("無法評估"):
                if verdict == RiskVerdict.PASS:
                    verdict = RiskVerdict.WARNING
                reasons.append("【市場流動性無法評估】缺少 20 日均成交額或買賣價差資料。")
            elif liq_grade.startswith("D"):
                verdict = RiskVerdict.REJECT
                reasons.append(
                    f"【標的流動性不足】委託金額佔該股 20 日均量達 {adv_participation_pct or 0:.2f}% 且買賣價差達 {live_spread_bps or 0:.1f} bps，"
                    f"預估單邊衝擊滑價達 {est_slippage_bps or 0:.1f} bps。"
                )
            elif liq_grade.startswith("C") and verdict == RiskVerdict.PASS:
                verdict = RiskVerdict.WARNING
                reasons.append(f"【市場流動性偏薄】預估單邊衝擊滑價約 {est_slippage_bps or 0:.1f} bps（佔 20 日均量比例偏高）。")

            if max_safe_qty is not None and max_safe_qty < proposal.quantity:
                recs.append(
                    f"依自訂門檻（Cushion >= {self.min_safe_cushion_pct:.0f}% 且單筆風險 <= {self.max_single_trade_risk_pct_nlv:.1f}% NLV），"
                    f"上限為 {max_safe_qty:g}（目前輸入為 {proposal.quantity:g}）。"
                )
            elif verdict == RiskVerdict.PASS:
                dist_ok_txt = (
                    f"，多頭簡化模型下距離自動平倉線可承受 SPY 跌幅約 {post_summary.distance_to_liquidation_pct:.1f}%"
                    if post_summary.distance_to_liquidation_pct is not None
                    else ""
                )
                reasons.append(
                    f"符合自訂流動性與風險門檻：下單後 Cushion 為 {post_cushion_pct:.1f}%{dist_ok_txt}。"
                )

            if verdict == RiskVerdict.PASS:
                title = "綠燈通過（符合自訂流動性與風險門檻）"
            elif verdict == RiskVerdict.WARNING:
                title = "黃燈警戒（觸及自訂風險門檻或部分指標缺資料）"
            else:
                title = "紅燈攔截（超出自訂超額流動性或風險門檻）"

        if verdict == RiskVerdict.REJECT:
            can_submit = False
            if not block_reason:
                block_reason = "未通過風控守門員審查（紅燈攔截）"

        sources_out = dict(prof.data_sources)
        sources_out["price"] = proposal.quote_source or sources_out.get("price", "missing")
        sources_out["spread_bps"] = spread_src

        return PreTradeCheckResult(
            proposal=proposal,
            verdict=verdict,
            verdict_title=title,
            reference_price=round(ref_price, 4),
            order_notional_usd=round(order_notional_usd, 2),
            quote_label=quote_lbl,
            quote_age_seconds=quote_age,
            quote_warning=quote_warn,
            submit_allowed=can_submit,
            submit_block_reason=block_reason,
            data_sources=sources_out,
            symbol_beta=prof.beta,
            symbol_atr_14=prof.atr_14,
            symbol_atr_pct=round((prof.atr_14 / max(ref_price, 1e-6)) * 100.0, 2) if prof.atr_14 is not None else None,
            adv_participation_pct=round(adv_participation_pct, 4) if adv_participation_pct is not None else None,
            estimated_slippage_bps=round(est_slippage_bps, 2) if est_slippage_bps is not None else None,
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
            suggested_stop_loss=round(default_stop, 4) if default_stop is not None else None,
            stop_loss_risk_usd=round(stop_loss_risk_usd, 2) if stop_loss_risk_usd is not None else None,
            stop_loss_risk_pct_nlv=round(stop_loss_risk_pct_nlv, 2) if stop_loss_risk_pct_nlv is not None else None,
            max_safe_quantity=max_safe_qty,
            reasons=reasons,
            recommendations=recs,
        )

    def _unavailable_result(
        self,
        proposal: OrderProposal,
        pre_summary,
        prof,
        quote_lbl: str,
        quote_age: Optional[float],
        reason: str,
    ) -> PreTradeCheckResult:
        pre_cushion_pct = pre_summary.cushion * 100.0
        return PreTradeCheckResult(
            proposal=proposal,
            verdict=RiskVerdict.UNAVAILABLE,
            verdict_title="灰燈停用（資料不足或報價無效，無法審查）",
            reference_price=None,
            order_notional_usd=0.0,
            quote_label=quote_lbl,
            quote_age_seconds=quote_age,
            quote_warning="",
            submit_allowed=False,
            submit_block_reason=reason,
            data_sources=dict(prof.data_sources),
            symbol_beta=prof.beta,
            symbol_atr_14=prof.atr_14,
            symbol_atr_pct=None,
            adv_participation_pct=None,
            estimated_slippage_bps=None,
            market_liquidity_grade="無法評估",
            pre_excess_liquidity=pre_summary.excess_liquidity,
            post_excess_liquidity=pre_summary.excess_liquidity,
            pre_available_funds=pre_summary.available_funds,
            post_available_funds=pre_summary.available_funds,
            pre_cushion_pct=round(pre_cushion_pct, 2),
            post_cushion_pct=round(pre_cushion_pct, 2),
            pre_effective_margin_pct=pre_summary.effective_margin_ratio_pct,
            post_effective_margin_pct=pre_summary.effective_margin_ratio_pct,
            pre_gross_leverage=pre_summary.gross_leverage,
            post_gross_leverage=pre_summary.gross_leverage,
            pre_beta_leverage=pre_summary.beta_weighted_leverage,
            post_beta_leverage=pre_summary.beta_weighted_leverage,
            post_distance_to_liq_pct=pre_summary.distance_to_liquidation_pct,
            suggested_stop_loss=None,
            stop_loss_risk_usd=None,
            stop_loss_risk_pct_nlv=None,
            max_safe_quantity=None,
            reasons=[reason],
            recommendations=["需具備開盤時段 60 秒內有效報價，或切換至模擬／自訂參數模式方可試算。"],
        )

    def _compute_max_safe_quantity(
        self,
        pre_summary,
        prof,
        ref_price: float,
        stop_dist: Optional[float],
        is_reducing: bool,
        requested_qty: float,
    ) -> Optional[float]:
        if is_reducing:
            return requested_qty
        if stop_dist is None or stop_dist <= 0 or pre_summary.net_liquidation <= 0:
            return None

        unit_notional = 1.0 if (prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD.")) else ref_price
        if unit_notional <= 0:
            return 0.0

        target_min_excess = pre_summary.net_liquidation * (self.min_safe_cushion_pct / 100.0)
        spare_excess_liq = max(0.0, pre_summary.excess_liquidity - target_min_excess)
        qty_by_cushion = spare_excess_liq / max(unit_notional * prof.maint_margin_rate, 1e-6)

        spare_avail = max(0.0, pre_summary.available_funds)
        qty_by_init_margin = spare_avail / max(unit_notional * prof.init_margin_rate, 1e-6)

        max_risk_dollars = pre_summary.net_liquidation * (self.max_single_trade_risk_pct_nlv / 100.0)
        if prof.asset_class == AssetClass.CASH and prof.symbol.startswith("USD."):
            unit_risk = stop_dist / max(ref_price, 1e-6)
        else:
            unit_risk = stop_dist
        qty_by_risk_budget = max_risk_dollars / max(unit_risk, 1e-6)

        caps = [qty_by_cushion, qty_by_init_margin, qty_by_risk_budget]
        if prof.adv_usd is not None and prof.adv_usd > 0:
            caps.append((prof.adv_usd * 0.02) / unit_notional)

        raw_max = max(0.0, min(caps))
        if prof.asset_class == AssetClass.CASH:
            return float(math.floor(raw_max / 1000.0) * 1000.0)
        return float(math.floor(raw_max))


def verify_order_before_execution(
    broker: BrokerAdapter,
    market_data: MarketDataProvider,
    proposal: OrderProposal,
    pending_orders: Optional[List[OrderProposal]] = None,
    now: Optional[datetime] = None,
    quote_max_age_seconds: float = 60.0,
) -> Tuple[bool, str, Optional[PreTradeCheckResult]]:
    """
    架構級送出前終極防線：不論委託來自對話、風控頁或網格頁，按下「確認送出」時一律重跑完整
    PreTradeRiskGatekeeper（以當下即時持倉＋報價＋其他待核准委託重新驗算），紅燈或資料不足即禁止送出。
    """
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    if proposal.quote_received_at is not None:
        q_ts = (
            proposal.quote_received_at
            if proposal.quote_received_at.tzinfo is not None
            else proposal.quote_received_at.replace(tzinfo=timezone.utc)
        )
        card_age = max(0.0, (now_utc - q_ts).total_seconds())
        if card_age > quote_max_age_seconds:
            return (
                False,
                f"此委託草稿報價已過期（{card_age:.0f} 秒 > {quote_max_age_seconds:.0f} 秒），請先點擊「重新審查報價」。",
                None,
            )

    latest_q = broker.get_quote(proposal.symbol)
    gate = PreTradeRiskGatekeeper(quote_max_age_seconds=quote_max_age_seconds)
    check = gate.evaluate(
        broker=broker,
        market_data=market_data,
        proposal=proposal,
        quote_override=latest_q,
        now=now_utc,
        pending_orders=pending_orders,
    )
    if check.verdict in (RiskVerdict.REJECT, RiskVerdict.UNAVAILABLE) or not check.submit_allowed:
        reason_detail = "；".join(check.reasons) if check.reasons else check.submit_block_reason
        return (
            False,
            f"送出前完整風控複檢攔截（{check.verdict.value}）：{reason_detail}",
            check,
        )
    return True, "", check
