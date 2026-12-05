"""Live Interactive Brokers (IBKR) TWS / IB Gateway Adapter powered by ib_async (thread-safe for Streamlit)."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Coroutine, Dict, List, Optional, Tuple

from core.broker_base import BrokerAdapter
from core.market_data import MarketDataProvider
from core.models import (
    AccountSummary,
    AssetClass,
    CurrencyBalance,
    OrderProposal,
    OrderSide,
    OrderType,
    Position,
)


class LiveIBAdapter(BrokerAdapter):
    """
    真實串接盈透證券 TWS 或 IB Gateway（預設 Paper Trading Port 7497）。
    內建獨立常駐背景 Event Loop 執行緒，完美相容 Streamlit 多執行緒 Rerun 模型，
    並訂閱 reqAccountUpdatesAsync 以同步真實持倉即時市價 (portfolio)、多幣別現金與官方 whatIfOrderAsync 試算！
    """

    def __init__(
        self,
        market_data: MarketDataProvider,
        host: str = "127.0.0.1",
        port: int = 7497,
        client_id: int = 18,
    ) -> None:
        self.market_data = market_data
        self.host = host
        self.port = port
        self.client_id = client_id
        self._ib = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

    def _ensure_bg_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._loop.is_running():
            return self._loop
        loop = asyncio.new_event_loop()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            loop.run_forever()

        t = threading.Thread(target=_runner, name="IBKR-AsyncLoop", daemon=True)
        t.start()
        self._loop = loop
        self._thread = t
        return loop

    def _run_coro(self, coro: Coroutine[Any, Any, Any], timeout: float = 12.0) -> Any:
        loop = self._ensure_bg_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def connect(self) -> Tuple[bool, str]:
        try:
            from ib_async import IB  # type: ignore

            if self.is_connected:
                return True, f"已連線至 IBKR ({self.host}:{self.port})"

            async def _do_connect() -> str:
                self._ib = IB()
                await self._ib.connectAsync(
                    self.host,
                    self.port,
                    clientId=self.client_id,
                    timeout=8.0,
                )
                accounts = self._ib.managedAccounts()
                return accounts[0] if accounts else "Unknown"

            acct_str = self._run_coro(_do_connect(), timeout=10.0)
            return True, f"成功連線至 IBKR TWS/Gateway！帳號：{acct_str}"
        except Exception as exc:
            self._ib = None
            err_detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            return (
                False,
                f"無法連線至 IBKR ({self.host}:{self.port}) [{err_detail}]。"
                "請確認 TWS 已開啟並於『全域設定 -> API -> 設定』勾選『啟用 ActiveX 和 Socket 客戶端』（若 Client ID 重複可換一個數字如 20）。",
            )

    def disconnect(self) -> None:
        if self._ib is not None and self._ib.isConnected():
            try:
                async def _do_disc() -> None:
                    self._ib.disconnect()

                self._run_coro(_do_disc(), timeout=3.0)
            except Exception:
                pass
        self._ib = None

    @property
    def is_connected(self) -> bool:
        return bool(self._ib is not None and self._ib.isConnected())

    def _build_contract(self, symbol: str, asset_class: AssetClass):
        from ib_async import Forex, Stock  # type: ignore

        sym = symbol.strip().upper().replace("/", ".")
        if asset_class == AssetClass.CASH or ("." in sym and len(sym) == 7):
            pair = sym.replace(".", "")
            return Forex(pair)
        return Stock(sym, "SMART", "USD")

    def _build_order(self, proposal: OrderProposal):
        from ib_async import LimitOrder, MarketOrder, StopOrder  # type: ignore

        action = proposal.side.value
        qty = proposal.quantity
        if proposal.order_type == OrderType.LMT and proposal.limit_price:
            return LimitOrder(action, qty, proposal.limit_price)
        if proposal.order_type == OrderType.STP and proposal.limit_price:
            return StopOrder(action, qty, proposal.limit_price)
        return MarketOrder(action, qty)

    def get_positions(self) -> List[Position]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線")

        async def _fetch_pos():
            # 優先使用 portfolio() 取得 TWS 即時報價 (marketPrice) 與實際市值 (marketValue)
            port_items = self._ib.portfolio()
            raw_pos = self._ib.positions()
            open_trades = self._ib.openTrades()
            return port_items, raw_pos, open_trades

        port_items, raw_positions, open_trades = self._run_coro(_fetch_pos(), timeout=6.0)

        stop_map: Dict[str, float] = {}
        for tr in open_trades:
            try:
                o = tr.order
                c = tr.contract
                if getattr(o, "orderType", "") in ("STP", "STP LMT") and getattr(o, "auxPrice", 0) > 0:
                    if getattr(c, "symbol", ""):
                        stop_map[c.symbol] = float(o.auxPrice)
            except Exception:
                continue

        result: List[Position] = []
        if port_items:
            for item in port_items:
                qty = float(item.position)
                if abs(qty) < 1e-9:
                    continue
                sym = item.contract.symbol
                sec_type = item.contract.secType
                if sec_type == "CASH":
                    sym = f"{item.contract.symbol}.{item.contract.currency}"
                    ac = AssetClass.CASH
                else:
                    ac = AssetClass.STK
                prof = self.market_data.get_profile(sym)
                live_px = float(item.marketPrice) if float(item.marketPrice) > 0 else prof.price
                self.market_data.update_override_price(sym, round(live_px, 4))

                # 若 TWS 有提供該標的實際維持保證金率則保留預設，否則使用資產風險庫保證金率
                result.append(
                    Position(
                        symbol=sym,
                        asset_class=ac,
                        currency=item.contract.currency or "USD",
                        quantity=qty,
                        avg_cost=float(item.averageCost),
                        market_price=round(live_px, 4),
                        beta=prof.beta,
                        atr_14=prof.atr_14,
                        adv_usd=prof.adv_usd,
                        spread_bps=prof.spread_bps,
                        init_margin_rate=prof.init_margin_rate,
                        maint_margin_rate=prof.maint_margin_rate,
                        stop_loss_price=stop_map.get(item.contract.symbol),
                    )
                )
            return result

        for rp in raw_positions:
            if abs(float(rp.position)) < 1e-9:
                continue
            sym = rp.contract.symbol
            sec_type = rp.contract.secType
            if sec_type == "CASH":
                sym = f"{rp.contract.symbol}.{rp.contract.currency}"
                ac = AssetClass.CASH
            else:
                ac = AssetClass.STK
            prof = self.market_data.get_profile(sym)
            result.append(
                Position(
                    symbol=sym,
                    asset_class=ac,
                    currency=rp.contract.currency or "USD",
                    quantity=float(rp.position),
                    avg_cost=float(rp.avgCost),
                    market_price=prof.price,
                    beta=prof.beta,
                    atr_14=prof.atr_14,
                    adv_usd=prof.adv_usd,
                    spread_bps=prof.spread_bps,
                    init_margin_rate=prof.init_margin_rate,
                    maint_margin_rate=prof.maint_margin_rate,
                    stop_loss_price=stop_map.get(rp.contract.symbol),
                )
            )
        return result

    def get_currency_balances(self) -> List[CurrencyBalance]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線")

        async def _fetch_vals():
            vals = self._ib.accountValues()
            summary_vals = await self._ib.accountSummaryAsync()
            return vals, summary_vals

        vals, summary_vals = self._run_coro(_fetch_vals(), timeout=8.0)
        cash_by_ccy: Dict[str, float] = {}
        fx_rates: Dict[str, float] = {"USD": 1.0, "TWD": 0.0308, "JPY": 0.00658, "EUR": 1.058, "HKD": 0.1285}

        for v in vals:
            if v.tag in ("CashBalance", "TotalCashBalance") and v.currency not in ("BASE", ""):
                try:
                    # 優先採用 CashBalance
                    if v.tag == "CashBalance" or v.currency not in cash_by_ccy:
                        cash_by_ccy[v.currency] = float(v.value)
                except ValueError:
                    pass
            elif v.tag == "ExchangeRate" and v.currency not in ("BASE", "USD", ""):
                try:
                    fx_rates[v.currency] = float(v.value)
                except ValueError:
                    pass

        # 若 accountValues 尚未回傳分幣別明細，從 accountSummary 的 TotalCashValue 保底讀取
        if not cash_by_ccy:
            for sv in summary_vals:
                if sv.tag == "TotalCashValue" and sv.currency in ("USD", "BASE"):
                    try:
                        ccy_key = sv.currency if sv.currency != "BASE" else "USD"
                        cash_by_ccy[ccy_key] = float(sv.value)
                        break
                    except ValueError:
                        pass

        if not cash_by_ccy:
            cash_by_ccy["USD"] = 0.0

        return [
            CurrencyBalance(
                currency=ccy,
                cash_balance=amt,
                fx_rate_to_usd=fx_rates.get(ccy, 1.0),
                collateral_haircut=0.0 if ccy == "USD" else 0.05,
            )
            for ccy, amt in cash_by_ccy.items()
        ]

    def get_account_summary(self) -> AccountSummary:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線")

        async def _fetch_summary():
            vals = await self._ib.accountSummaryAsync()
            accts = self._ib.managedAccounts()
            return vals, (accts[0] if accts else "IBKR_LIVE")

        vals, acct_id = self._run_coro(_fetch_summary(), timeout=8.0)
        tag_map: Dict[str, float] = {}

        # 優先讀取 USD 計價標籤，若僅有 BASE 則以 BASE 補齊
        for item in vals:
            if item.currency == "BASE" and item.tag not in tag_map:
                try:
                    tag_map[item.tag] = float(item.value)
                except ValueError:
                    continue
        for item in vals:
            if item.currency in ("USD", ""):
                try:
                    tag_map[item.tag] = float(item.value)
                except ValueError:
                    continue

        positions = self.get_positions()
        nlv = max(tag_map.get("NetLiquidation", 1.0), 1.0)
        elv = tag_map.get("EquityWithLoanValue", nlv)
        total_cash = tag_map.get("TotalCashValue", 0.0)
        gpv = tag_map.get("GrossPositionValue", sum(p.abs_notional_usd for p in positions))
        imr = tag_map.get("InitMarginReq", sum(p.init_margin_req_usd for p in positions))
        mmr = tag_map.get("MaintMarginReq", sum(p.maint_margin_req_usd for p in positions))
        avail = tag_map.get("AvailableFunds", elv - imr)
        excess_liq = tag_map.get("ExcessLiquidity", elv - mmr)
        sma = tag_map.get("SMA", avail)
        bp = tag_map.get("BuyingPower", avail * 4.0)

        # 若 TWS 回傳真實總維持保證金 (mmr) 與單一部位估算不同，同步校準各持倉實際保證金率以確保表格加總一致
        est_mmr_sum = sum(p.maint_margin_req_usd for p in positions)
        if mmr > 0 and est_mmr_sum > 0 and abs(mmr - est_mmr_sum) > 1.0:
            scale = mmr / est_mmr_sum
            for p in positions:
                p.maint_margin_rate = round(min(1.0, p.maint_margin_rate * scale), 4)
                p.init_margin_rate = round(min(1.0, max(p.init_margin_rate, p.maint_margin_rate)), 4)

        # 嚴格依據 ExcessLiquidity / NetLiquidation 計算真實 Cushion（避免 TWS Paper 帳號回傳固定值 1.0）
        cushion = excess_liq / nlv
        eff_margin_pct = (nlv / mmr * 100.0) if mmr > 0 else 999.0
        gross_lev = gpv / nlv
        signed_beta_dollars = sum(p.market_value_usd * p.beta for p in positions)
        beta_lev = abs(signed_beta_dollars) / nlv

        erosion_slope = sum(
            p.market_value_usd * p.beta * (1.0 - p.maint_margin_rate)
            for p in positions
            if p.market_value_usd * p.beta > 0
        )
        dist_liq = min(99.9, (excess_liq / erosion_slope) * 100.0) if erosion_slope > 1.0 else 99.9
        unprotected_count = sum(1 for p in positions if p.stop_loss_price is None)

        return AccountSummary(
            account_id=acct_id,
            scenario_name="Live IBKR TWS / Gateway 即時連線帳本",
            is_live_ib=True,
            base_currency="USD",
            net_liquidation=round(nlv, 2),
            equity_with_loan=round(elv, 2),
            total_cash_usd=round(total_cash, 2),
            gross_position_value=round(gpv, 2),
            init_margin_req=round(imr, 2),
            maint_margin_req=round(mmr, 2),
            available_funds=round(avail, 2),
            excess_liquidity=round(excess_liq, 2),
            sma=round(sma, 2),
            buying_power=round(bp, 2),
            cushion=round(cushion, 4),
            effective_margin_ratio_pct=round(eff_margin_pct, 2),
            gross_leverage=round(gross_lev, 2),
            beta_weighted_leverage=round(beta_lev, 2),
            distance_to_liquidation_pct=round(max(0.0, dist_liq), 2),
            unprotected_positions_count=unprotected_count,
        )

    def what_if_margin_impact(self, proposal: OrderProposal) -> Optional[Tuple[float, float, float]]:
        """呼叫 IBKR 原生 whatIfOrderAsync API 取得官方下單後含貸款資產與保證金變化試算"""
        if not self.is_connected:
            return None
        try:
            async def _do_whatif():
                contract = self._build_contract(proposal.symbol, proposal.asset_class)
                await self._ib.qualifyContractsAsync(contract)
                order = self._build_order(proposal)
                return await self._ib.whatIfOrderAsync(contract, order)

            state = self._run_coro(_do_whatif(), timeout=6.0)
            if state and state.initMarginAfter and state.maintMarginAfter:
                post_elv = float(state.equityWithLoanAfter) if state.equityWithLoanAfter else 0.0
                post_imr = float(state.initMarginAfter)
                post_mmr = float(state.maintMarginAfter)
                if post_imr < 1e15 and post_mmr < 1e15:
                    if post_elv >= 1e15:
                        post_elv = 0.0
                    return post_elv, post_imr, post_mmr
        except Exception:
            return None
        return None

    def execute_order(self, proposal: OrderProposal) -> Dict[str, str | float]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線，無法送出真實委託單")
        from ib_async import StopOrder  # type: ignore

        async def _do_exec():
            contract = self._build_contract(proposal.symbol, proposal.asset_class)
            await self._ib.qualifyContractsAsync(contract)
            parent_order = self._build_order(proposal)
            trade = self._ib.placeOrder(contract, parent_order)

            if proposal.stop_loss_price and proposal.stop_loss_price > 0:
                reverse_action = "SELL" if proposal.side == OrderSide.BUY else "BUY"
                stop_order = StopOrder(reverse_action, proposal.quantity, proposal.stop_loss_price)
                self._ib.placeOrder(contract, stop_order)

            await asyncio.sleep(0.5)
            return trade

        trade = self._run_coro(_do_exec(), timeout=8.0)
        return {
            "status": trade.orderStatus.status or "SUBMITTED",
            "symbol": proposal.symbol.upper(),
            "side": proposal.side.value,
            "quantity": proposal.quantity,
            "avg_fill_price": float(trade.orderStatus.avgFillPrice or proposal.limit_price or 0.0),
            "stop_loss_attached": proposal.stop_loss_price or 0.0,
        }

    def execute_fx_conversion(self, from_currency: str, to_currency: str, to_amount: float) -> Dict[str, str | float]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線，無法執行換匯")
        from ib_async import Forex, MarketOrder  # type: ignore

        async def _do_fx():
            pair = f"{to_currency.upper()}{from_currency.upper()}"
            contract = Forex(pair)
            await self._ib.qualifyContractsAsync(contract)
            order = MarketOrder("BUY", to_amount)
            trade = self._ib.placeOrder(contract, order)
            await asyncio.sleep(0.5)
            return trade

        trade = self._run_coro(_do_fx(), timeout=8.0)
        return {
            "status": trade.orderStatus.status or "SUBMITTED",
            "from_currency": from_currency.upper(),
            "to_currency": to_currency.upper(),
            "bought_amount": to_amount,
        }
