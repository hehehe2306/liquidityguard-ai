"""High-fidelity Interactive Brokers (IBKR) Mock Adapter with 3 realistic trading scenarios for live demo."""

from __future__ import annotations

import csv
import io
import re
from typing import Any, Dict, List, Optional, Tuple

from core.broker_base import BrokerAdapter, is_paper_account_id, is_real_trading_blocked
from core.market_data import MarketDataProvider
from core.models import (
    AccountSummary,
    AssetClass,
    CurrencyBalance,
    OrderProposal,
    OrderSide,
    Position,
    Quote,
)


SCENARIO_DESCRIPTIONS: Dict[str, str] = {
    "scenario_a_balanced": "劇本 A【穩健跨幣別配置帳戶（模擬）】：零融資借款、流動性充裕 (Cushion ~84%)，適合展示「美股動態網格規劃」與「下單守門員試算」",
    "scenario_b_high_leverage": "劇本 B【高槓桿科技股集中帳戶（模擬）】：持倉集中高 Beta 標的且未設停損，Cushion 約 14.3%；適合展示「下單門檻攔截」與「壓力測試減倉試算」",
    "scenario_c_fx_carry": "劇本 C【借美元買美股之股匯雙殺帳戶（模擬）】：放台幣與日圓抵押卻借 -$92,000 負美元買美股，適合展示「外幣折價、融資利息拖累與換匯平帳」",
    "custom_csv": "📂 CSV 匯入持倉帳本（模擬）：由使用者上傳之標準 CSV 或 IBKR Activity Statement 匯入，免開 TWS 即可套用自有持倉進行全套風控試算",
}

SAMPLE_PORTFOLIO_CSV: str = (
    "symbol,quantity,avg_cost,market_price,stop_loss_price,currency\n"
    "SPY,100,585.0,595.0,575.0,USD\n"
    "NVDA,250,128.0,135.0,,USD\n"
    "AAPL,120,225.0,232.0,218.0,USD\n"
    "CASH,45000,1.0,1.0,,USD\n"
    "CASH,300000,1.0,1.0,,TWD\n"
)


def _to_float_opt(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("$", "")
    if not s or s in ("-", "--", "N/A", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_portfolio_csv(csv_text: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    """解析標準持倉 CSV 或 IBKR Activity Statement CSV（純標準庫，無需 pandas）。

    回傳：(positions_list, cash_list, detected_format_label)
    """
    clean_text = csv_text.lstrip("\ufeff").strip()
    if not clean_text:
        raise ValueError("CSV 內容為空，請確認檔案後重試。")

    rows = list(csv.reader(io.StringIO(clean_text)))
    if not rows:
        raise ValueError("CSV 無任何資料列。")

    # 1. 偵測是否為 IBKR Activity Statement 格式（含 Open Positions 區塊）
    is_ibkr_stmt = any(len(r) >= 2 and r[0].strip() == "Open Positions" for r in rows)
    if is_ibkr_stmt:
        pos_headers: List[str] = []
        cash_headers: List[str] = []
        positions_out: List[Dict[str, Any]] = []
        cash_out: List[Dict[str, Any]] = []
        for r in rows:
            if len(r) < 3:
                continue
            sec = r[0].strip()
            kind = r[1].strip()
            if sec == "Open Positions" and kind == "Header":
                pos_headers = [c.strip().lower() for c in r]
            elif sec == "Open Positions" and kind == "Data" and pos_headers:
                rec = {pos_headers[i]: (r[i].strip() if i < len(r) else "") for i in range(len(pos_headers))}
                # 跳過小計 / Total 列
                disc = rec.get("datadiscriminator", "").lower()
                if disc and disc != "summary":
                    continue
                sym = rec.get("symbol", "").upper()
                qty = _to_float_opt(rec.get("quantity"))
                if not sym or qty is None or abs(qty) < 1e-9:
                    continue
                asset_cat = (rec.get("asset category") or rec.get("asset_class") or "").strip().lower()
                mult_raw = _to_float_opt(rec.get("multiplier") or rec.get("mult"))
                raw_cost_px = _to_float_opt(rec.get("cost price"))
                raw_close_px = _to_float_opt(rec.get("close price"))
                raw_val = _to_float_opt(rec.get("value") or rec.get("market value"))
                is_opt_sym = bool(
                    re.search(r"(?:\d{6}[CP]\d{8}|\b\d{1,2}[A-Z]{3}\d{2}\s+\d+(?:\.\d+)?\s+[CP]\b)", sym)
                )
                if mult_raw is not None and mult_raw > 0:
                    mult = float(mult_raw)
                elif "opt" in asset_cat or is_opt_sym:
                    mult = 100.0
                elif (
                    raw_val is not None
                    and raw_close_px is not None
                    and abs(qty * raw_close_px) > 1e-9
                    and 99.0 <= (abs(raw_val) / abs(qty * raw_close_px)) <= 101.0
                ):
                    mult = 100.0
                else:
                    mult = 1.0

                basis = _to_float_opt(rec.get("cost basis"))
                cost_missing = raw_cost_px is None and basis is None
                price_provided = raw_close_px is not None and raw_close_px > 0

                cost_unit: Optional[float]
                if raw_cost_px is not None:
                    cost_unit = raw_cost_px * mult
                elif basis is not None and abs(qty) > 0:
                    # IBKR Cost Basis 已含合約乘數（例如 2 口 × 100 × $5.5 = $1,100 -> 每口 $550）
                    cost_unit = abs(basis / qty)
                else:
                    cost_unit = (raw_close_px * mult) if raw_close_px is not None else None

                close_unit: Optional[float] = (raw_close_px * mult) if (raw_close_px is not None and raw_close_px > 0) else cost_unit
                positions_out.append(
                    {
                        "symbol": sym,
                        "quantity": qty,
                        "avg_cost": float(cost_unit or 0.0),
                        "market_price": float(close_unit or 0.0),
                        "stop_loss_price": None,
                        "currency": (rec.get("currency") or "USD").upper(),
                        "multiplier": mult,
                        "cost_missing": cost_missing,
                        "price_provided": price_provided,
                    }
                )
            elif sec == "Cash Report" and kind == "Header":
                cash_headers = [c.strip().lower() for c in r]
            elif sec == "Cash Report" and kind == "Data" and cash_headers:
                rec = {cash_headers[i]: (r[i].strip() if i < len(r) else "") for i in range(len(cash_headers))}
                summary_lbl = rec.get("currency summary", "").lower()
                ccy = (rec.get("currency") or "").upper()
                if "ending cash" in summary_lbl and ccy and ccy != "BASE CURRENCY SUMMARY":
                    bal = _to_float_opt(rec.get("total"))
                    if bal is not None:
                        cash_out.append({"currency": ccy, "cash_balance": bal})
        if not positions_out:
            raise ValueError("已偵測到 IBKR Activity Statement 格式，但未找到有效的 Open Positions 持倉列。")
        return positions_out, cash_out, "IBKR Activity Statement"

    # 2. 標準精簡 CSV 格式
    reader = csv.DictReader(io.StringIO(clean_text))
    if not reader.fieldnames:
        raise ValueError("CSV 缺少欄位標題列（至少需包含 symbol 與 quantity）。")
    positions_out = []
    cash_out = []
    for raw_row in reader:
        norm = {str(k).strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in raw_row.items() if k}
        sym = (norm.get("symbol") or norm.get("ticker") or norm.get("標的") or "").upper()
        if not sym:
            continue
        qty = _to_float_opt(norm.get("quantity") or norm.get("qty") or norm.get("shares") or norm.get("股數") or norm.get("數量"))
        if qty is None or abs(qty) < 1e-9:
            continue
        ccy = (norm.get("currency") or norm.get("幣別") or "USD").upper()
        if sym in ("CASH", "現金"):
            cash_out.append({"currency": ccy, "cash_balance": qty})
            continue
        avg_cost = _to_float_opt(
            norm.get("avg_cost")
            or norm.get("average cost")
            or norm.get("average_cost")
            or norm.get("avg cost")
            or norm.get("cost")
            or norm.get("cost_price")
            or norm.get("cost price")
            or norm.get("均價")
            or norm.get("平均成本")
            or norm.get("成本")
        )
        mkt_px = _to_float_opt(
            norm.get("market_price")
            or norm.get("market price")
            or norm.get("price")
            or norm.get("close_price")
            or norm.get("close price")
            or norm.get("last price")
            or norm.get("mark price")
            or norm.get("現價")
            or norm.get("市價")
        )
        sl_px = _to_float_opt(
            norm.get("stop_loss_price")
            or norm.get("stop loss price")
            or norm.get("stop_loss")
            or norm.get("stop loss")
            or norm.get("停損價")
        )
        asset_cat_std = (norm.get("asset_class") or norm.get("asset category") or norm.get("類型") or "").strip().lower()
        mult_std_raw = _to_float_opt(norm.get("multiplier") or norm.get("mult") or norm.get("乘數"))
        is_opt_std = "opt" in asset_cat_std or bool(
            re.search(r"(?:\d{6}[CP]\d{8}|\b\d{1,2}[A-Z]{3}\d{2}\s+\d+(?:\.\d+)?\s+[CP]\b)", sym)
        )
        mult_std = float(mult_std_raw) if (mult_std_raw is not None and mult_std_raw > 0) else (100.0 if is_opt_std else 1.0)

        cost_missing = avg_cost is None
        price_provided = mkt_px is not None and mkt_px > 0
        if avg_cost is not None:
            avg_cost = avg_cost * mult_std
        if mkt_px is not None:
            mkt_px = mkt_px * mult_std
        if sl_px is not None and mult_std > 1.0:
            sl_px = sl_px * mult_std
        if avg_cost is None and mkt_px is not None:
            avg_cost = mkt_px
        if mkt_px is None and avg_cost is not None:
            mkt_px = avg_cost
        positions_out.append(
            {
                "symbol": sym,
                "quantity": qty,
                "avg_cost": float(avg_cost or 0.0),
                "market_price": float(mkt_px or avg_cost or 0.0),
                "stop_loss_price": sl_px if (sl_px is not None and sl_px > 0) else None,
                "currency": ccy,
                "multiplier": mult_std,
                "cost_missing": cost_missing,
                "price_provided": price_provided,
            }
        )
    if not positions_out and not cash_out:
        raise ValueError("未解析到任何有效持倉或現金列，請確認 CSV 包含 symbol 與 quantity 欄位。")
    return positions_out, cash_out, "標準持倉 CSV"


class MockIBAdapter(BrokerAdapter):
    """內建 IBKR Reg-T 保證金與多幣別清算邏輯模擬器（所有示範參數均標明來源為 demo / assumption）"""

    def __init__(self, market_data: MarketDataProvider, scenario_key: str = "scenario_a_balanced") -> None:
        self.market_data = market_data
        self.scenario_key = scenario_key
        self.account_id = "DU8829401 (模擬帳本)"
        self.positions: List[Position] = []
        self.currencies: List[CurrencyBalance] = []
        self.order_history: List[Dict[str, str | float]] = []
        self.load_scenario(scenario_key)

    def load_scenario(self, scenario_key: str) -> None:
        self.scenario_key = scenario_key
        self.positions = []
        self.currencies = []

        if scenario_key == "scenario_b_high_leverage":
            self.currencies = [
                CurrencyBalance(currency="USD", cash_balance=-198_500.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=0.0539, credit_apr=0.0389, param_source="demo"),
                CurrencyBalance(currency="TWD", cash_balance=200_000.0, fx_rate_to_usd=0.0308, collateral_haircut=0.05, borrow_apr=0.035, credit_apr=0.012, param_source="demo"),
            ]
            self.positions = [
                self._make_pos("NVDA", 950, 126.0, stop_loss=None),
                self._make_pos("TSLA", 320, 310.0, stop_loss=None),
                self._make_pos("PLTR", 650, 61.0, stop_loss=None),
                self._make_pos("TQQQ", 340, 78.0, stop_loss=69.0),
            ]
        elif scenario_key == "scenario_c_fx_carry":
            self.currencies = [
                CurrencyBalance(currency="USD", cash_balance=-92_000.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=0.0539, credit_apr=0.0389, param_source="demo"),
                CurrencyBalance(currency="TWD", cash_balance=2_600_000.0, fx_rate_to_usd=0.0308, collateral_haircut=0.05, borrow_apr=0.035, credit_apr=0.012, param_source="demo"),
                CurrencyBalance(currency="JPY", cash_balance=7_500_000.0, fx_rate_to_usd=0.00658, collateral_haircut=0.05, borrow_apr=0.018, credit_apr=0.002, param_source="demo"),
                CurrencyBalance(currency="EUR", cash_balance=12_000.0, fx_rate_to_usd=1.058, collateral_haircut=0.03, borrow_apr=0.048, credit_apr=0.028, param_source="demo"),
            ]
            self.positions = [
                self._make_pos("NVDA", 350, 131.0, stop_loss=122.0),
                self._make_pos("AAPL", 220, 224.0, stop_loss=212.0),
                self._make_pos("MSFT", 90, 418.0, stop_loss=None),
                self._make_pos("USD.JPY", 40_000, 149.50, stop_loss=146.80),
            ]
        else:
            self.currencies = [
                CurrencyBalance(currency="USD", cash_balance=42_500.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=0.0539, credit_apr=0.0389, param_source="demo"),
                CurrencyBalance(currency="TWD", cash_balance=450_000.0, fx_rate_to_usd=0.0308, collateral_haircut=0.05, borrow_apr=0.035, credit_apr=0.012, param_source="demo"),
            ]
            self.positions = [
                self._make_pos("SPY", 80, 585.0, stop_loss=572.0),
                self._make_pos("NVDA", 200, 128.0, stop_loss=122.0),
                self._make_pos("AAPL", 100, 225.0, stop_loss=None),
                self._make_pos("TLT", 180, 93.8, stop_loss=89.0),
            ]
            self.account_id = "DU8829401 (模擬帳本)"

    def load_csv_portfolio(self, csv_text: str, default_usd_cash: float = 50_000.0) -> Dict[str, Any]:
        """從標準 CSV 或 IBKR Activity Statement 載入自有持倉與現金餘額至模擬帳本。"""
        parsed_pos, parsed_cash, fmt_label = parse_portfolio_csv(csv_text)
        self.scenario_key = "custom_csv"
        self.account_id = "DU8829401 (CSV 匯入帳本)"
        self.positions = []
        self.currencies = []

        # 預設常見幣別示範匯率（僅用於 CSV 匯入之非美元現金折算，若為其他幣別則不捏造）
        _fx_ref = {
            "USD": (1.0, 0.0, 0.0539, 0.0389),
            "TWD": (0.0308, 0.05, 0.035, 0.012),
            "JPY": (0.00658, 0.05, 0.018, 0.002),
            "EUR": (1.058, 0.03, 0.048, 0.028),
            "GBP": (1.27, 0.03, 0.055, 0.035),
            "HKD": (0.1285, 0.04, 0.052, 0.025),
        }

        if parsed_cash:
            for c_item in parsed_cash:
                ccy = str(c_item["currency"]).upper()
                bal = float(c_item["cash_balance"])
                if ccy in _fx_ref:
                    rate, hc, b_apr, c_apr = _fx_ref[ccy]
                    self.currencies.append(
                        CurrencyBalance(
                            currency=ccy,
                            cash_balance=bal,
                            fx_rate_to_usd=rate,
                            collateral_haircut=hc,
                            borrow_apr=b_apr,
                            credit_apr=c_apr,
                            param_source="custom" if ccy == "USD" else "demo",
                        )
                    )
                else:
                    self.currencies.append(
                        CurrencyBalance(
                            currency=ccy,
                            cash_balance=bal,
                            fx_rate_to_usd=None,
                            collateral_haircut=None,
                            borrow_apr=None,
                            credit_apr=None,
                            param_source="missing",
                        )
                    )
        else:
            self.currencies = [
                CurrencyBalance(
                    currency="USD",
                    cash_balance=float(default_usd_cash),
                    fx_rate_to_usd=1.0,
                    collateral_haircut=0.0,
                    borrow_apr=0.0539,
                    credit_apr=0.0389,
                    param_source="custom",
                )
            ]

        warnings: List[str] = []
        for item in parsed_pos:
            sym = str(item["symbol"]).upper()
            qty = float(item["quantity"])
            ccy = str(item.get("currency") or "USD").upper()
            mult = float(item.get("multiplier") or 1.0)
            raw_avg_cost = float(item["avg_cost"])
            raw_mkt_px = float(item["market_price"]) if item.get("market_price") else raw_avg_cost
            raw_sl = item.get("stop_loss_price")
            cost_missing = bool(item.get("cost_missing"))
            price_provided = bool(item.get("price_provided", True))

            if mult > 1.0:
                warnings.append(
                    f"偵測到合約乘數／選擇權部位 {sym}（Multiplier = {mult:g}），已乘上合約乘數計算市值（選擇權具非線性風險，股票保證金模型僅供近似參考）。"
                )

            fx_rate = 1.0
            if ccy != "USD":
                if ccy in _fx_ref:
                    fx_rate = _fx_ref[ccy][0]
                    warnings.append(
                        f"標的 {sym} 計價幣別為 {ccy}，已依參考匯率 (1 {ccy} = ${fx_rate:.5f} USD) 折算為美元市值，避免原幣價格被誤當美元計算。"
                    )
                else:
                    warnings.append(
                        f"標的 {sym} 計價幣別 {ccy} 缺少對美元匯率，為避免將原幣價格誤算為美元，已跳過匯入該筆持倉。"
                    )
                    continue

            avg_cost_usd = round(raw_avg_cost * fx_rate, 4)
            mkt_px_usd = round(raw_mkt_px * fx_rate, 4)
            sl_usd = round(float(raw_sl) * fx_rate, 4) if (raw_sl is not None and float(raw_sl) > 0) else None

            pos = self._make_pos(sym, qty, avg_cost_usd, stop_loss=sl_usd, fallback_price=mkt_px_usd if mkt_px_usd > 0 else avg_cost_usd)
            pos.currency = ccy
            # 若 CSV 明確提供現價（或非美元／乘數部位），保留 CSV 現價而不被示範清單價格覆寫
            if mkt_px_usd > 0 and (price_provided or ccy != "USD" or mult > 1.0):
                pos.market_price = mkt_px_usd
                pos.data_sources["price"] = "csv"

            # 嚴謹處理缺成本或同時缺成本與現價之情況，絕不讓 avg_cost=0 搭配正市價導致未實現損益虛增
            if cost_missing and not price_provided:
                if pos.market_price > 0:
                    pos.avg_cost = pos.market_price
                    warnings.append(
                        f"標的 {sym} 未填寫成本與現價，已暫以系統參考價 (${pos.market_price:,.2f}) 同時帶入現價與成本（未實現損益設為 $0），請補齊 CSV 價格欄位。"
                    )
                else:
                    pos.avg_cost = 0.0
                    pos.market_price = 0.0
                    warnings.append(
                        f"標的 {sym} 未填寫成本與現價且無系統參考價，市值與成本均為 $0（無法評估損益與保證金），請補齊 CSV 價格欄位。"
                    )
            elif cost_missing and price_provided:
                pos.avg_cost = pos.market_price
                warnings.append(
                    f"標的 {sym} 未讀到成本欄位（支援 avg_cost / Average Cost / 成本），已暫以 CSV 現價 (${pos.market_price:,.2f}) 替代成本（未實現損益設為 $0），請確認欄位名稱。"
                )

            self.positions.append(pos)

        return {
            "format": fmt_label,
            "positions_count": len(self.positions),
            "currencies_count": len(self.currencies),
            "symbols": [p.symbol for p in self.positions],
            "warnings": warnings,
        }

    def _make_pos(self, symbol: str, qty: float, avg_cost: float, stop_loss: Optional[float], fallback_price: Optional[float] = None) -> Position:
        prof = self.market_data.get_profile(symbol)
        # 劇本載入時若切在 custom 模式尚未填寫價格，保底以示範清單價格或成交價顯示既有部位，但風險係數嚴格保留 missing
        px = prof.price if prof.price is not None else fallback_price
        if px is None:
            from core.market_data import DEFAULT_ASSET_CATALOG
            px = DEFAULT_ASSET_CATALOG[prof.symbol].price if prof.symbol in DEFAULT_ASSET_CATALOG else avg_cost
        return Position(
            symbol=prof.symbol,
            asset_class=prof.asset_class,
            currency="USD",
            quantity=qty,
            avg_cost=avg_cost,
            market_price=float(px or avg_cost),
            beta=prof.effective_beta_neutral,
            beta_source=prof.beta_source,
            beta_conservative=prof.beta_conservative,
            atr_14=prof.atr_14,
            adv_usd=prof.adv_usd,
            spread_bps=prof.spread_bps,
            init_margin_rate=prof.init_margin_rate,
            maint_margin_rate=prof.maint_margin_rate,
            stop_loss_price=stop_loss,
            data_sources=dict(prof.data_sources),
        )

    def _refresh_prices(self) -> None:
        for p in self.positions:
            prof = self.market_data.get_profile(p.symbol)
            # 若為 CSV 匯入持倉且處於示範模式，保留使用者 CSV 提供之現價，不被示範價覆蓋
            is_csv_px = p.data_sources.get("price") == "csv"
            if prof.price is not None and not (is_csv_px and self.market_data.data_mode == "demo"):
                p.market_price = prof.price
            p.atr_14 = prof.atr_14
            p.beta = prof.effective_beta_neutral
            p.beta_source = prof.beta_source
            p.beta_conservative = prof.beta_conservative
            p.adv_usd = prof.adv_usd
            p.spread_bps = prof.spread_bps
            p.init_margin_rate = prof.init_margin_rate
            p.maint_margin_rate = prof.maint_margin_rate
            p.data_sources = dict(prof.data_sources)

    def get_positions(self) -> List[Position]:
        self._refresh_prices()
        return [p.model_copy(deep=True) for p in self.positions]

    def get_currency_balances(self) -> List[CurrencyBalance]:
        out: List[CurrencyBalance] = []
        for c in self.currencies:
            cc = c.model_copy(deep=True)
            custom_fx = self.market_data.get_custom_fx_params(cc.currency)
            if custom_fx:
                if custom_fx.get("fx_rate_to_usd") is not None:
                    cc.fx_rate_to_usd = custom_fx["fx_rate_to_usd"]
                if custom_fx.get("collateral_haircut") is not None:
                    cc.collateral_haircut = custom_fx["collateral_haircut"]
                if custom_fx.get("borrow_apr") is not None:
                    cc.borrow_apr = custom_fx["borrow_apr"]
                if custom_fx.get("credit_apr") is not None:
                    cc.credit_apr = custom_fx["credit_apr"]
                cc.param_source = "custom"
            out.append(cc)
        return out

    def get_quote(self, symbol: str) -> Optional[Quote]:
        return self.market_data.get_quote(symbol, broker=None)

    def get_account_summary(self) -> AccountSummary:
        self._refresh_prices()
        return compute_account_summary_from_holdings(
            account_id=self.account_id,
            scenario_name=SCENARIO_DESCRIPTIONS.get(self.scenario_key, self.scenario_key),
            is_live_ib=False,
            positions=self.positions,
            currencies=self.get_currency_balances(),
        )

    def what_if_margin_impact(self, proposal: OrderProposal) -> Optional[Tuple[float, float, float]]:
        return None

    def execute_order(self, proposal: OrderProposal) -> Dict[str, str | float]:
        self._refresh_prices()
        prof = self.market_data.get_profile(proposal.symbol)
        exec_price = proposal.limit_price if (proposal.limit_price and proposal.limit_price > 0) else prof.price
        if exec_price is None or exec_price <= 0:
            raise ValueError(f"標的 {prof.symbol} 無可用報價，請輸入限價或在自訂參數中設定價格。")
        signed_qty = proposal.quantity if proposal.side == OrderSide.BUY else -proposal.quantity

        usd_bal = next((c for c in self.currencies if c.currency == "USD"), None)
        if usd_bal is None:
            usd_bal = CurrencyBalance(
                currency="USD", cash_balance=0.0, fx_rate_to_usd=1.0, collateral_haircut=0.0, borrow_apr=0.0539, credit_apr=0.0389, param_source="demo"
            )
            self.currencies.insert(0, usd_bal)

        if prof.asset_class == AssetClass.STK:
            usd_bal.cash_balance -= signed_qty * exec_price

        existing = next((p for p in self.positions if p.symbol == prof.symbol), None)
        if existing is None:
            new_pos = self._make_pos(prof.symbol, signed_qty, exec_price, proposal.stop_loss_price, fallback_price=exec_price)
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
        if src.fx_rate_to_usd is None or dst.fx_rate_to_usd is None:
            return {"status": "ERROR", "message": f"缺少匯率資料，無法換算 ({from_currency} -> {to_currency})"}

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

    def attach_stop_loss(self, symbol: str, stop_price: float) -> Dict[str, str | float]:
        sym = symbol.strip().upper()
        existing = next((p for p in self.positions if p.symbol.upper() == sym), None)
        if existing is None:
            return {"status": "ERROR", "message": f"帳上查無 {sym} 持倉"}
        if stop_price <= 0:
            return {"status": "ERROR", "message": "停損價必須大於 0"}
        if existing.quantity > 0 and existing.market_price > 0 and stop_price >= existing.market_price:
            return {
                "status": "ERROR",
                "message": f"多頭部位 {sym} 之停損價 (${stop_price:,.2f}) 必須低於目前市價 (${existing.market_price:,.2f})",
            }
        if existing.quantity < 0 and existing.market_price > 0 and stop_price <= existing.market_price:
            return {
                "status": "ERROR",
                "message": f"空頭部位 {sym} 之停損價 (${stop_price:,.2f}) 必須高於目前市價 (${existing.market_price:,.2f})",
            }

        reverse_side = "SELL" if existing.quantity > 0 else "BUY"
        existing.stop_loss_price = round(float(stop_price), 4)
        record: Dict[str, str | float] = {
            "status": "SUBMITTED (Simulated STP)",
            "symbol": sym,
            "side": reverse_side,
            "order_type": "STP",
            "quantity": abs(existing.quantity),
            "stop_price": existing.stop_loss_price,
        }
        self.order_history.append(record)
        return record

    def get_open_orders(self) -> List[Dict[str, Any]]:
        open_list: List[Dict[str, Any]] = []
        for idx, p in enumerate(self.positions, start=1):
            if p.stop_loss_price is not None and p.stop_loss_price > 0:
                open_list.append(
                    {
                        "order_id": 1000 + idx,
                        "symbol": p.symbol,
                        "side": "SELL" if p.quantity > 0 else "BUY",
                        "order_type": "STP",
                        "quantity": abs(p.quantity),
                        "price": round(float(p.stop_loss_price), 4),
                        "status": "PreSubmitted (模擬停損單)",
                    }
                )
        return open_list

    def cancel_order(self, order_id: int) -> Dict[str, Any]:
        target_id = int(order_id)
        for idx, p in enumerate(self.positions, start=1):
            if (1000 + idx) == target_id and p.stop_loss_price is not None and p.stop_loss_price > 0:
                p.stop_loss_price = None
                rec: Dict[str, Any] = {
                    "status": "CANCELLED (Simulated)",
                    "order_id": target_id,
                    "symbol": p.symbol,
                }
                self.order_history.append(rec)
                return rec
        return {"status": "ERROR", "message": f"查無未成交掛單 #{target_id}"}


def compute_beta_leverage_and_coverage(
    positions: List[Position],
    net_liquidation: float,
) -> Tuple[float, float, List[str], bool]:
    """
    計算多頭簡化模型之 Beta 加權槓桿與涵蓋率（折衷方案 C）：
    - 公式：Σ(持倉市值 × Beta) ÷ NLV，不取絕對值，保留正負方向，避免將做空怕漲與做多怕跌混為同一數字。
    - 只加總有實際 Beta（beta_source != 'missing'）的股票部位，另回傳涵蓋率 (%) 與缺 Beta 清單。
    - 若含股票空頭部位或加權 Beta < 0，標記 out_of_scope=True（超出多頭簡化模型，不輸出大盤下跌破線距離）。
    """
    stk_positions = [p for p in positions if p.asset_class == AssetClass.STK]
    total_stk_notional = sum(p.abs_notional_usd for p in stk_positions)
    covered_stk = [p for p in stk_positions if p.has_beta]
    missing_syms = [p.symbol for p in stk_positions if not p.has_beta]

    coverage_pct = (sum(p.abs_notional_usd for p in covered_stk) / total_stk_notional * 100.0) if total_stk_notional > 0 else 100.0
    signed_beta_dollars = sum(p.market_value_usd * p.beta for p in covered_stk)
    has_short_stk = any(p.quantity < 0 for p in stk_positions)
    out_of_scope = has_short_stk or (bool(covered_stk) and signed_beta_dollars < 0.0)

    if net_liquidation <= 0:
        beta_lev = 99.9 if signed_beta_dollars > 0 else (-99.9 if signed_beta_dollars < 0 else 0.0)
    else:
        beta_lev = signed_beta_dollars / net_liquidation
    return beta_lev, coverage_pct, missing_syms, out_of_scope


def compute_account_summary_from_holdings(
    account_id: str,
    scenario_name: str,
    is_live_ib: bool,
    positions: List[Position],
    currencies: List[CurrencyBalance],
) -> AccountSummary:
    """依照盈透證券 (IBKR) Reg-T 保證金與跨幣別抵押折扣規則精算帳戶核心流動性指標"""
    total_cash_usd = sum((c.usd_equivalent or 0.0) for c in currencies)
    effective_cash_collateral = sum(
        (c.effective_collateral_usd if c.effective_collateral_usd is not None else (c.usd_equivalent or 0.0))
        for c in currencies
    )

    stock_equity = sum(p.market_value_usd for p in positions if p.asset_class == AssetClass.STK)
    fx_unrealized = sum(p.unrealized_pnl_usd for p in positions if p.asset_class == AssetClass.CASH)

    net_liquidation = total_cash_usd + stock_equity + fx_unrealized
    haircut_deduction = total_cash_usd - effective_cash_collateral
    equity_with_loan = net_liquidation - haircut_deduction

    gross_position_value = sum(p.abs_notional_usd for p in positions)
    init_margin_req = sum(p.init_margin_req_usd for p in positions)
    maint_margin_req = sum(p.maint_margin_req_usd for p in positions)

    available_funds = equity_with_loan - init_margin_req
    excess_liquidity = equity_with_loan - maint_margin_req
    reg_t_50_req = sum(0.50 * p.abs_notional_usd for p in positions if p.asset_class == AssetClass.STK)
    sma = equity_with_loan - max(init_margin_req, reg_t_50_req)
    buying_power = max(0.0, available_funds * 4.0) if available_funds > 0 else 0.0

    # 補充 A：不使用 max(net_liquidation, 1.0) 掩蓋負淨值；淨值 <= 0 時明確標為負緩衝
    if net_liquidation <= 0:
        cushion = -1.0
        gross_leverage = 99.9 if gross_position_value > 0 else 0.0
    else:
        cushion = excess_liquidity / net_liquidation
        gross_leverage = gross_position_value / net_liquidation

    # 補充 C：等效維持率統一採用 ELV ÷ MMR（與 IBKR 官方 Excess Liquidity = ELV - MMR 分子一致）
    if maint_margin_req <= 0:
        effective_margin_ratio_pct = 999.0
    elif equity_with_loan <= 0:
        effective_margin_ratio_pct = 0.0
    else:
        effective_margin_ratio_pct = (equity_with_loan / maint_margin_req) * 100.0

    beta_weighted_leverage, beta_cov_pct, beta_missing, out_of_scope = compute_beta_leverage_and_coverage(positions, net_liquidation)

    # 距離強平安全邊際（僅適用多頭簡化模型；含空頭或加權 Beta < 0 時設為 None，不輸出失真破線距離）
    distance_to_liq_pct: Optional[float]
    if out_of_scope:
        distance_to_liq_pct = None
    else:
        net_liq_erosion_per_100pct_drop = sum(
            p.market_value_usd * p.beta_for(conservative=True) * (1.0 - p.maint_margin_rate)
            for p in positions
            if p.asset_class == AssetClass.STK and p.market_value_usd * p.beta_for(conservative=True) > 0
        )
        if excess_liquidity <= 0 or net_liquidation <= 0:
            distance_to_liq_pct = 0.0
        elif net_liq_erosion_per_100pct_drop <= 1.0:
            distance_to_liq_pct = 99.9
        else:
            distance_to_liq_pct = round(min(99.9, (excess_liquidity / net_liq_erosion_per_100pct_drop) * 100.0), 2)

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
        distance_to_liquidation_pct=distance_to_liq_pct,
        unprotected_positions_count=unprotected_count,
        maint_margin_source="ibkr" if is_live_ib else "demo",
        est_maint_margin_sum=round(maint_margin_req, 2),
        beta_coverage_pct=round(beta_cov_pct, 1),
        beta_missing_symbols=beta_missing,
        beta_model_out_of_scope=out_of_scope,
        official_data_complete=True,
        missing_official_tags=[],
        is_paper_account=is_paper_account_id(account_id),
        real_trading_blocked=is_real_trading_blocked(account_id, is_live_ib),
    )
