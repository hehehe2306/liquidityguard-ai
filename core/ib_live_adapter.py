"""Live Interactive Brokers (IBKR) TWS / IB Gateway Adapter powered by ib_async (thread-safe for Streamlit)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import math
import threading
from typing import Any, Coroutine, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from core.broker_base import BrokerAdapter, is_paper_account_id, is_real_trading_blocked
from core.ib_mock_adapter import compute_beta_leverage_and_coverage
from core.market_data import MarketDataProvider
from core.models import (
    AccountSummary,
    AssetClass,
    CurrencyBalance,
    OrderProposal,
    OrderSide,
    OrderType,
    Position,
    Quote,
)

_IB_TZ_ALIASES: Dict[str, str] = {
    "EST5EDT": "America/New_York",
    "US/EASTERN": "America/New_York",
    "EST": "America/New_York",
    "CST6CDT": "America/Chicago",
    "US/CENTRAL": "America/Chicago",
    "PST8PDT": "America/Los_Angeles",
    "US/PACIFIC": "America/Los_Angeles",
    "GMT": "UTC",
    "UTC": "UTC",
}

REQUIRED_OFFICIAL_IB_TAGS: Tuple[str, ...] = (
    "NetLiquidation",
    "EquityWithLoanValue",
    "InitMarginReq",
    "MaintMarginReq",
    "AvailableFunds",
    "ExcessLiquidity",
)


def _resolve_tz(tz_id: Optional[str]) -> ZoneInfo:
    if not tz_id:
        return ZoneInfo("America/New_York")
    cleaned = tz_id.strip()
    mapped = _IB_TZ_ALIASES.get(cleaned.upper(), cleaned)
    try:
        return ZoneInfo(mapped)
    except Exception:
        return ZoneInfo("America/New_York")


def parse_ib_liquid_hours(
    liquid_hours: Optional[str],
    tz_id: Optional[str],
    now_utc: datetime,
) -> Optional[bool]:
    """
    解析 IBKR ContractDetails.liquidHours 字串，判斷 now_utc 是否落在正常交易時段內。
    支援格式：
      - "20261204:0930-20261204:1600;20261205:CLOSED"
      - "20261204:0930-1600;20261205:CLOSED"
    若字串為空或無法解析則回傳 None。
    """
    if not liquid_hours or not liquid_hours.strip():
        return None

    tz = _resolve_tz(tz_id)
    aware_utc = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    local_now = aware_utc.astimezone(tz)

    parsed_any = False
    for raw_seg in liquid_hours.split(";"):
        seg = raw_seg.strip()
        if not seg:
            continue
        if ":CLOSED" in seg.upper():
            parsed_any = True
            continue
        if "-" not in seg or ":" not in seg:
            continue
        left, right = seg.split("-", 1)
        try:
            d1_str, t1_str = left.strip().split(":", 1)
            if ":" in right:
                d2_str, t2_str = right.strip().split(":", 1)
            else:
                d2_str, t2_str = d1_str, right.strip()
            start_dt = datetime.strptime(f"{d1_str}{t1_str[:4]}", "%Y%m%d%H%M").replace(tzinfo=tz)
            end_dt = datetime.strptime(f"{d2_str}{t2_str[:4]}", "%Y%m%d%H%M").replace(tzinfo=tz)
            parsed_any = True
            if start_dt <= local_now <= end_dt:
                return True
        except Exception:
            continue

    return False if parsed_any else None


def _clean_tick_price(val: Any) -> Optional[float]:
    """過濾 IBKR 無報價時回傳之 nan、0 或 -1.0。"""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f) or f <= 0.0:
        return None
    return round(f, 5)


class LiveIBAdapter(BrokerAdapter):
    """
    真實串接盈透證券 TWS 或 IB Gateway（預設 Paper Trading Port 7497）。
    - 嚴格保留 IBKR 官方帳戶數值，不反推縮放單檔保證金率、不偷偷補寫死匯率或購買力。
    - 透過 reqMarketDataType(4) + reqTickersAsync + ContractDetails.liquidHours 檢查報價類型與交易時段。
    - 非 D 開頭之真實帳戶預設鎖定所有下單與換匯功能。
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
        self._account_id: str = ""
        self._contract_hours_cache: Dict[str, Tuple[Optional[str], Optional[str]]] = {}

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
                return True, f"已連線至 IBKR ({self.host}:{self.port}) 帳號：{self._account_id}"

            async def _do_connect() -> str:
                self._ib = IB()
                await self._ib.connectAsync(
                    self.host,
                    self.port,
                    clientId=self.client_id,
                    timeout=8.0,
                )
                # 設定為 4 (Delayed-Frozen)：有訂閱且開盤自動給 1(即時)，休市給 2(凍結)，無訂閱開盤給 3(延遲)，休市給 4(延遲凍結)
                self._ib.reqMarketDataType(4)
                accounts = self._ib.managedAccounts()
                return accounts[0] if accounts else "Unknown"

            acct_str = self._run_coro(_do_connect(), timeout=10.0)
            self._account_id = acct_str
            acct_tag = "模擬帳戶 (Paper)" if is_paper_account_id(acct_str) else "真實帳戶 (送單已自動鎖定)"
            return True, f"成功連線至 IBKR TWS/Gateway！帳號：{acct_str} [{acct_tag}]"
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
        self._account_id = ""
        self._contract_hours_cache.clear()

    @property
    def is_connected(self) -> bool:
        return bool(self._ib is not None and self._ib.isConnected())

    @property
    def current_account_id(self) -> str:
        return self._account_id

    def _build_contract(self, symbol: str, asset_class: AssetClass):
        from ib_async import Forex, Stock  # type: ignore

        sym = symbol.strip().upper().replace("/", ".")
        if asset_class == AssetClass.CASH or ("." in sym and len(sym) == 7):
            pair = sym.replace(".", "")
            return Forex(pair)
        # 美股雙類別股（如 BRK.B、BF.B）在 IBKR SMART 合約代號使用空白分隔 "BRK B"
        ib_sym = sym.replace(".", " ") if "." in sym else sym
        return Stock(ib_sym, "SMART", "USD")

    def _build_order(self, proposal: OrderProposal):
        from ib_async import LimitOrder, MarketOrder, StopOrder  # type: ignore

        action = proposal.side.value
        qty = proposal.quantity
        if proposal.order_type == OrderType.LMT and proposal.limit_price:
            return LimitOrder(action, qty, proposal.limit_price)
        if proposal.order_type == OrderType.STP and proposal.limit_price:
            return StopOrder(action, qty, proposal.limit_price)
        return MarketOrder(action, qty)

    def _build_bracket_orders(
        self,
        proposal: OrderProposal,
        parent_order_id: Optional[int] = None,
    ):
        """建立 IBKR 主從委託單 (Bracket Order)：
        當附帶停損價時，設定 parent.transmit = False 與 child.parentId = parent.orderId、child.transmit = True，
        確保停損單嚴格綁定主單，不會在主單未成交時獨立觸發。
        """
        from ib_async import StopOrder  # type: ignore

        parent_order = self._build_order(proposal)
        if parent_order_id is not None:
            parent_order.orderId = int(parent_order_id)

        if proposal.stop_loss_price and proposal.stop_loss_price > 0:
            parent_order.transmit = False
            reverse_action = "SELL" if proposal.side == OrderSide.BUY else "BUY"
            stop_order = StopOrder(reverse_action, proposal.quantity, proposal.stop_loss_price)
            stop_order.parentId = int(parent_order.orderId)
            stop_order.transmit = True
            stop_order.tif = "GTC"
            return parent_order, stop_order

        parent_order.transmit = True
        return parent_order, None

    def get_quote(self, symbol: str) -> Optional[Quote]:
        """從 IBKR 取得單一標的報價、報價類型 (1~4) 與交易時段狀態；received_at 記本程式收到時間。"""
        if not self.is_connected:
            return None
        sym = symbol.strip().upper().replace("/", ".")
        ac = AssetClass.CASH if ("." in sym and len(sym) == 7) else AssetClass.STK

        try:
            async def _fetch_q():
                contract = self._build_contract(sym, ac)
                await self._ib.qualifyContractsAsync(contract)

                if sym not in self._contract_hours_cache:
                    details = await self._ib.reqContractDetailsAsync(contract)
                    if details:
                        cd = details[0]
                        liq_h = getattr(cd, "liquidHours", None) or getattr(cd, "tradingHours", None)
                        tz_id = getattr(cd, "timeZoneId", None)
                        self._contract_hours_cache[sym] = (liq_h, tz_id)
                    else:
                        self._contract_hours_cache[sym] = (None, None)

                self._ib.reqMarketDataType(4)
                tickers = await self._ib.reqTickersAsync(contract)
                return tickers[0] if tickers else None

            ticker = self._run_coro(_fetch_q(), timeout=7.0)
            now_utc = datetime.now(timezone.utc)
            if ticker is None:
                return None

            liq_h, tz_id = self._contract_hours_cache.get(sym, (None, None))
            in_hours = parse_ib_liquid_hours(liq_h, tz_id, now_utc)
            mdt = getattr(ticker, "marketDataType", None)
            mdt_int = int(mdt) if mdt in (1, 2, 3, 4) else None

            return Quote(
                symbol=sym,
                last=_clean_tick_price(getattr(ticker, "last", None)),
                bid=_clean_tick_price(getattr(ticker, "bid", None)),
                ask=_clean_tick_price(getattr(ticker, "ask", None)),
                close=_clean_tick_price(getattr(ticker, "close", None)),
                source="ibkr",
                market_data_type=mdt_int,
                in_trading_hours=in_hours,
                received_at=now_utc,
            )
        except Exception:
            return None

    def get_positions(self) -> List[Position]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線")

        async def _fetch_pos():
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
                ib_px = _clean_tick_price(getattr(item, "marketPrice", None))
                # 不再將價格寫回 market_data 共用快取，亦不偷偷回退至寫死示範價
                sources = dict(prof.data_sources)
                if ib_px is not None:
                    px_val = round(ib_px, 4)
                    sources["price"] = "ibkr"
                elif prof.price is not None and sources.get("price") == "custom":
                    px_val = round(prof.price, 4)
                else:
                    px_val = 0.0
                    sources["price"] = "missing"

                result.append(
                    Position(
                        symbol=sym,
                        asset_class=ac,
                        currency=item.contract.currency or "USD",
                        quantity=qty,
                        avg_cost=float(item.averageCost),
                        market_price=px_val,
                        beta=prof.effective_beta_neutral,
                        beta_source=prof.beta_source,
                        beta_conservative=prof.beta_conservative,
                        atr_14=prof.atr_14,
                        adv_usd=prof.adv_usd,
                        spread_bps=prof.spread_bps,
                        init_margin_rate=prof.init_margin_rate,
                        maint_margin_rate=prof.maint_margin_rate,
                        stop_loss_price=stop_map.get(item.contract.symbol),
                        data_sources=sources,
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
            sources = dict(prof.data_sources)
            if prof.price is not None and sources.get("price") == "custom":
                px_val = prof.price
            else:
                px_val = 0.0
                sources["price"] = "missing"

            result.append(
                Position(
                    symbol=sym,
                    asset_class=ac,
                    currency=rp.contract.currency or "USD",
                    quantity=float(rp.position),
                    avg_cost=float(rp.avgCost),
                    market_price=px_val,
                    beta=prof.effective_beta_neutral,
                    beta_source=prof.beta_source,
                    beta_conservative=prof.beta_conservative,
                    atr_14=prof.atr_14,
                    adv_usd=prof.adv_usd,
                    spread_bps=prof.spread_bps,
                    init_margin_rate=prof.init_margin_rate,
                    maint_margin_rate=prof.maint_margin_rate,
                    stop_loss_price=stop_map.get(rp.contract.symbol),
                    data_sources=sources,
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
        # 第 5 項：刪掉 TWD=0.0308 等寫死匯率備援；僅 USD=1.0 固定，其餘必須由 IBKR ExchangeRate 或使用者自訂提供
        fx_rates: Dict[str, float] = {"USD": 1.0}

        for v in vals:
            if v.tag in ("CashBalance", "TotalCashBalance") and v.currency not in ("BASE", ""):
                try:
                    if v.tag == "CashBalance" or v.currency not in cash_by_ccy:
                        cash_by_ccy[v.currency] = float(v.value)
                except ValueError:
                    pass
            elif v.tag == "ExchangeRate" and v.currency not in ("BASE", "USD", ""):
                try:
                    rate_val = float(v.value)
                    if rate_val > 0:
                        fx_rates[v.currency] = rate_val
                except ValueError:
                    pass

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

        balances: List[CurrencyBalance] = []
        for ccy, amt in cash_by_ccy.items():
            custom_fx = self.market_data.get_custom_fx_params(ccy)
            ib_rate = fx_rates.get(ccy)
            rate_to_usd = custom_fx.get("fx_rate_to_usd") if custom_fx.get("fx_rate_to_usd") is not None else ib_rate

            # 第 5 項：真實模式下非 USD 的折減率 (Haircut) 與融資/存款利率不填預設值，除非使用者在自訂區設定
            if ccy == "USD":
                haircut = 0.0
            else:
                haircut = custom_fx.get("collateral_haircut")
            borrow_apr = custom_fx.get("borrow_apr")
            credit_apr = custom_fx.get("credit_apr")

            if custom_fx:
                p_src = "custom"
            elif rate_to_usd is not None:
                p_src = "ibkr"
            else:
                p_src = "missing"

            balances.append(
                CurrencyBalance(
                    currency=ccy,
                    cash_balance=amt,
                    fx_rate_to_usd=rate_to_usd,
                    collateral_haircut=haircut,
                    borrow_apr=borrow_apr,
                    credit_apr=credit_apr,
                    param_source=p_src,
                )
            )
        return balances

    def get_account_summary(self) -> AccountSummary:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線")

        async def _fetch_summary():
            vals = await self._ib.accountSummaryAsync()
            accts = self._ib.managedAccounts()
            return vals, (accts[0] if accts else "IBKR_LIVE")

        vals, acct_id = self._run_coro(_fetch_summary(), timeout=8.0)
        self._account_id = acct_id
        tag_map: Dict[str, float] = {}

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

        # 補充 A：檢查核心官方欄位是否完整回傳，絕不默默拿估計值冒充官方數字，也不以 max(nlv, 1.0) 掩蓋負淨值
        missing_tags = [t for t in REQUIRED_OFFICIAL_IB_TAGS if t not in tag_map]
        official_complete = len(missing_tags) == 0

        positions = self.get_positions()
        est_mmr_sum = sum(p.maint_margin_req_usd for p in positions)

        nlv = tag_map.get("NetLiquidation", 0.0)
        elv = tag_map.get("EquityWithLoanValue", 0.0)
        total_cash = tag_map.get("TotalCashValue", 0.0)
        gpv = tag_map.get("GrossPositionValue", sum(p.abs_notional_usd for p in positions))
        imr = tag_map.get("InitMarginReq", 0.0)
        mmr = tag_map.get("MaintMarginReq", 0.0)
        avail = tag_map.get("AvailableFunds", 0.0)
        excess_liq = tag_map.get("ExcessLiquidity", 0.0)
        sma = tag_map.get("SMA", 0.0)
        bp = tag_map.get("BuyingPower", 0.0)

        # 第 4 項：已刪除原本 308-314 行等比例縮放各持倉 maint_margin_rate 的程式碼！
        # 各持倉保留原始假設保證金率，並同時回傳官方 maint_margin_req 與持倉估計加總 est_maint_margin_sum

        if nlv <= 0:
            cushion = -1.0
            gross_lev = 99.9 if gpv > 0 else 0.0
        else:
            cushion = excess_liq / nlv
            gross_lev = gpv / nlv

        # 補充 C：等效維持率統一採用 ELV ÷ MMR
        if mmr <= 0:
            eff_margin_pct = 999.0
        elif elv <= 0:
            eff_margin_pct = 0.0
        else:
            eff_margin_pct = (elv / mmr) * 100.0

        beta_lev, beta_cov_pct, beta_missing, out_of_scope = compute_beta_leverage_and_coverage(positions, nlv)

        dist_liq_opt: Optional[float]
        if out_of_scope:
            dist_liq_opt = None
        else:
            erosion_slope = sum(
                p.market_value_usd * p.beta_for(conservative=True) * (1.0 - p.maint_margin_rate)
                for p in positions
                if p.asset_class == AssetClass.STK and p.market_value_usd * p.beta_for(conservative=True) > 0
            )
            if excess_liq <= 0 or nlv <= 0:
                dist_liq_opt = 0.0
            elif erosion_slope <= 1.0:
                dist_liq_opt = 99.9
            else:
                dist_liq_opt = round(max(0.0, min(99.9, (excess_liq / erosion_slope) * 100.0)), 2)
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
            distance_to_liquidation_pct=dist_liq_opt,
            unprotected_positions_count=unprotected_count,
            maint_margin_source="ibkr" if "MaintMarginReq" in tag_map else "missing",
            est_maint_margin_sum=round(est_mmr_sum, 2),
            beta_coverage_pct=round(beta_cov_pct, 1),
            beta_missing_symbols=beta_missing,
            beta_model_out_of_scope=out_of_scope,
            official_data_complete=official_complete,
            missing_official_tags=missing_tags,
            is_paper_account=is_paper_account_id(acct_id),
            real_trading_blocked=is_real_trading_blocked(acct_id, True),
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
            raise RuntimeError("IBKR 尚未連線，無法送出委託單")
        if is_real_trading_blocked(self._account_id, True):
            raise PermissionError(
                f"偵測到非 D 開頭之真實帳戶 ({self._account_id})，系統已強制鎖定所有送單功能以保護實盤資金。"
            )
        async def _do_exec():
            contract = self._build_contract(proposal.symbol, proposal.asset_class)
            await self._ib.qualifyContractsAsync(contract)

            has_stop = bool(proposal.stop_loss_price and proposal.stop_loss_price > 0)
            parent_id = int(self._ib.client.getReqId()) if has_stop else None
            parent_order, stop_order = self._build_bracket_orders(proposal, parent_order_id=parent_id)
            trade = self._ib.placeOrder(contract, parent_order)

            stop_trade = None
            if stop_order is not None:
                # 確保子單 parentId 與實際送出之主單 orderId 完全一致
                actual_parent_id = int(getattr(trade.order, "orderId", 0) or parent_order.orderId or 0)
                if actual_parent_id > 0:
                    stop_order.parentId = actual_parent_id
                stop_trade = self._ib.placeOrder(contract, stop_order)

            await asyncio.sleep(0.5)
            return trade, stop_trade

        trade, stop_trade = self._run_coro(_do_exec(), timeout=8.0)
        res_dict: Dict[str, str | float] = {
            "status": trade.orderStatus.status or "SUBMITTED",
            "order_id": int(getattr(trade.order, "orderId", 0) or 0),
            "symbol": proposal.symbol.upper(),
            "side": proposal.side.value,
            "quantity": proposal.quantity,
            "avg_fill_price": float(trade.orderStatus.avgFillPrice or proposal.limit_price or 0.0),
            "stop_loss_attached": proposal.stop_loss_price or 0.0,
        }
        if stop_trade is not None:
            res_dict["stop_order_id"] = int(getattr(stop_trade.order, "orderId", 0) or 0)
            res_dict["stop_parent_id"] = int(getattr(stop_trade.order, "parentId", 0) or 0)
        return res_dict

    def execute_fx_conversion(self, from_currency: str, to_currency: str, to_amount: float) -> Dict[str, str | float]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線，無法執行換匯")
        if is_real_trading_blocked(self._account_id, True):
            raise PermissionError(
                f"偵測到非 D 開頭之真實帳戶 ({self._account_id})，系統已強制鎖定換匯下單功能以保護實盤資金。"
            )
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

    def attach_stop_loss(self, symbol: str, stop_price: float) -> Dict[str, str | float]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線，無法補掛停損單")
        if is_real_trading_blocked(self._account_id, True):
            raise PermissionError(
                f"偵測到非 D 開頭之真實帳戶 ({self._account_id})，系統已強制鎖定補掛停損單功能以保護實盤資金。"
            )
        if stop_price <= 0:
            raise ValueError("停損價必須大於 0")

        sym = symbol.strip().upper()
        cur_positions = self.get_positions()
        pos = next((p for p in cur_positions if p.symbol.upper() == sym and abs(p.quantity) > 1e-6), None)
        if pos is None:
            raise ValueError(f"目前 TWS 帳戶查無 {sym} 持倉")
        if pos.quantity > 0 and pos.market_price > 0 and stop_price >= pos.market_price:
            raise ValueError(f"多頭部位 {sym} 之停損價 (${stop_price:,.2f}) 必須低於市價 (${pos.market_price:,.2f})")
        if pos.quantity < 0 and pos.market_price > 0 and stop_price <= pos.market_price:
            raise ValueError(f"空頭部位 {sym} 之停損價 (${stop_price:,.2f}) 必須高於市價 (${pos.market_price:,.2f})")

        from ib_async import Contract, StopOrder  # type: ignore

        reverse_action = "SELL" if pos.quantity > 0 else "BUY"
        qty_abs = abs(pos.quantity)
        stop_px = round(float(stop_price), 4)

        async def _do_stop():
            contract = None
            for item in list(self._ib.portfolio()) + list(self._ib.positions()):
                ib_c = getattr(item, "contract", None)
                if ib_c is None:
                    continue
                c_sec = str(getattr(ib_c, "secType", "") or "")
                c_sym = f"{ib_c.symbol}.{ib_c.currency}" if c_sec == "CASH" else str(getattr(ib_c, "symbol", "") or "")
                if c_sym.upper() == sym and getattr(ib_c, "conId", 0):
                    contract = Contract(
                        conId=int(ib_c.conId),
                        symbol=ib_c.symbol,
                        secType=ib_c.secType,
                        exchange=getattr(ib_c, "exchange", "") or "SMART",
                        currency=getattr(ib_c, "currency", "") or "USD",
                    )
                    break
            if contract is None:
                contract = self._build_contract(pos.symbol, pos.asset_class)
                await self._ib.qualifyContractsAsync(contract)

            stp = StopOrder(reverse_action, qty_abs, stop_px, tif="GTC")
            trade = self._ib.placeOrder(contract, stp)
            await asyncio.sleep(1.0)
            return trade

        trade = self._run_coro(_do_stop(), timeout=15.0)
        status_str = str(getattr(trade.orderStatus, "status", "") or "SUBMITTED")
        err_msgs = [
            f"[{getattr(lg, 'errorCode', 0)}] {getattr(lg, 'message', '')}".strip()
            for lg in getattr(trade, "log", [])
            if getattr(lg, "errorCode", 0) not in (0, 2104, 2106, 2158, 399, 2109)
            and getattr(lg, "errorCode", 0) >= 100
            and getattr(lg, "message", "")
        ]
        if status_str in ("Cancelled", "ApiCancelled", "Inactive") or err_msgs:
            detail_msg = "；".join(err_msgs) if err_msgs else f"委託狀態為 {status_str}"
            return {"status": "ERROR", "message": f"TWS 拒絕委託：{detail_msg}"}
        return {
            "status": status_str,
            "order_id": int(getattr(trade.order, "orderId", 0) or 0),
            "symbol": sym,
            "side": reverse_action,
            "order_type": "STP",
            "quantity": qty_abs,
            "stop_price": stop_px,
        }

    def get_open_orders(self) -> List[Dict[str, Any]]:
        if not self.is_connected:
            return []

        async def _fetch_open():
            try:
                await self._ib.reqOpenOrdersAsync()
            except Exception:
                pass
            return list(self._ib.openTrades())

        trades = self._run_coro(_fetch_open(), timeout=8.0)
        terminal_statuses = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
        rows: List[Dict[str, Any]] = []
        for tr in trades:
            try:
                status_str = str(getattr(tr.orderStatus, "status", "") or "")
                if status_str in terminal_statuses:
                    continue
                c = tr.contract
                o = tr.order
                sec_type = str(getattr(c, "secType", "") or "")
                sym = (
                    f"{getattr(c, 'symbol', '')}.{getattr(c, 'currency', '')}"
                    if sec_type == "CASH"
                    else str(getattr(c, "symbol", "") or "").replace(" ", ".")
                )
                otype = str(getattr(o, "orderType", "") or "")
                lmt_p = float(getattr(o, "lmtPrice", 0) or 0.0)
                aux_p = float(getattr(o, "auxPrice", 0) or 0.0)
                if lmt_p > 1e12:
                    lmt_p = 0.0
                if aux_p > 1e12:
                    aux_p = 0.0
                px = lmt_p if otype == "LMT" else (aux_p or lmt_p)
                total_q = float(getattr(o, "totalQuantity", 0) or 0.0)
                filled_q = float(getattr(tr.orderStatus, "filled", 0) or 0.0)
                rem_attr = getattr(tr.orderStatus, "remaining", None)
                if rem_attr is not None and (filled_q > 0 or float(rem_attr) > 0):
                    rem_q = max(0.0, float(rem_attr))
                else:
                    rem_q = max(0.0, total_q - filled_q)
                if rem_q <= 0:
                    continue
                rows.append(
                    {
                        "order_id": int(getattr(o, "orderId", 0) or 0),
                        "symbol": sym,
                        "side": str(getattr(o, "action", "") or ""),
                        "order_type": otype,
                        "quantity": rem_q,
                        "remaining_quantity": rem_q,
                        "total_quantity": total_q,
                        "filled_quantity": filled_q,
                        "price": round(px, 4),
                        "status": status_str or "Submitted",
                    }
                )
            except Exception:
                continue
        rows.sort(key=lambda r: int(r["order_id"]))
        return rows

    def cancel_order(self, order_id: int) -> Dict[str, Any]:
        if not self.is_connected:
            raise RuntimeError("IBKR 尚未連線，無法撤銷委託單")
        if is_real_trading_blocked(self._account_id, True):
            raise PermissionError(
                f"偵測到非 D 開頭之真實帳戶 ({self._account_id})，系統已強制鎖定撤單功能以保護實盤資金。"
            )
        target_id = int(order_id)

        async def _do_cancel():
            found = next(
                (tr for tr in self._ib.openTrades() if int(getattr(tr.order, "orderId", -1) or -1) == target_id),
                None,
            )
            if found is None:
                try:
                    await self._ib.reqOpenOrdersAsync()
                except Exception:
                    pass
                found = next(
                    (tr for tr in self._ib.openTrades() if int(getattr(tr.order, "orderId", -1) or -1) == target_id),
                    None,
                )
            if found is None:
                return None
            self._ib.cancelOrder(found.order)
            await asyncio.sleep(0.8)
            return found

        tr_cancelled = self._run_coro(_do_cancel(), timeout=12.0)
        if tr_cancelled is None:
            return {"status": "ERROR", "message": f"TWS 目前查無未成交委託單 #{target_id}"}
        return {
            "status": "CANCELLED",
            "order_id": target_id,
            "symbol": str(getattr(tr_cancelled.contract, "symbol", "") or ""),
        }
