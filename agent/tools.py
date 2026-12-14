"""Structured quantitative tools exposed to Gemini Interactions API and Claude Messages API."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

from core.broker_base import BrokerAdapter
from core.fx_manager import FxLiquidityManager
from core.grid_simulator import GridMarginSimulator
from core.macro_context import HISTORICAL_MACRO_EVENTS, MacroContextProvider
from core.market_data import MarketDataProvider
from core.models import OrderProposal, OrderSide, OrderType
from core.risk_engine import PreTradeRiskGatekeeper, evaluate_quote_gate
from core.stress_tester import PortfolioStressTester


RAW_TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "get_ibkr_account_snapshot",
        "description": "讀取目前盈透證券 (IBKR) 帳戶的完整資金流動性快照，包含淨清算價值 (NLV)、超額流動性 (Excess Liquidity)、官方與估計維持保證金差距、Cushion 緩衝率、等效維持率 (ELV/MMR)、Beta 加權槓桿與涵蓋率，以及所有持倉與多幣別現金明細。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "get_asset_risk_liquidity_profile",
        "description": "查詢指定美股/ETF 或外匯貨幣對 (如 NVDA, TSLA, ILLQ, TQQQ, USD.JPY) 的最新報價、Beta 風險係數（含波動度比上界與資料來源）、14 日 ATR 波幅、20 日均成交額 (ADV)、買賣價差 (bps) 與假設保證金率。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "標的代號，例如 NVDA, TSLA, SPY, TLT, ILLQ, USD.JPY",
                }
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "evaluate_pretrade_order",
        "description": "【下單前風控守門員】檢查報價新鮮度（60 秒時效、交易時段與報價類型）並試算委託對帳戶超額流動性、Cushion、等效維持率、Beta 槓桿的影響，回傳 PASS/WARNING/REJECT/UNAVAILABLE 裁決與最大安全股數。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "標的代號，如 NVDA, TSLA, USD.JPY"},
                "side": {"type": "string", "enum": ["BUY", "SELL"], "description": "買進 BUY 或賣出 SELL"},
                "quantity": {"type": "number", "description": "委託股數（外匯則為基準貨幣數量，如 50000）"},
                "limit_price": {"type": "number", "description": "選填：限價單價格（未填則使用最新有效報價）"},
                "stop_loss_price": {"type": "number", "description": "選填：預計掛設的保護性停損價"},
            },
            "required": ["symbol", "side", "quantity"],
        },
    },
    {
        "name": "simulate_grid_strategy_risk",
        "description": "【美股動態網格 + 破網停損壓力測試】規劃或檢驗一組股票網格參數，逐格模擬股價一路跌穿網格下界全滿倉、並觸及破網硬停損價時的累積資金消耗與維持保證金壓力，檢測是否會在觸及停損價前先觸發自動平倉。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "美股或 ETF 代號，如 NVDA, TSLA, QQQ"},
                "grid_count": {"type": "integer", "description": "網格總格數（預設 8 格）"},
                "shares_per_grid": {"type": "number", "description": "每一格買入股數（預設 25 股）"},
                "lower_price": {"type": "number", "description": "選填：網格區間下界價（未填則依 3.5 倍 ATR 自動規劃）"},
                "upper_price": {"type": "number", "description": "選填：網格區間上界價（未填則依 2.5 倍 ATR 自動規劃）"},
                "stop_loss_price": {"type": "number", "description": "選填：破網硬停損價（未填則設於下界下方 1.25 倍 ATR）"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "run_portfolio_stress_test",
        "description": "【持倉壓力測試與減倉試算排序】模擬大盤閃崩 (SPY 下跌)、VIX 飆升導致 IB 臨時調高維持保證金率、以及匯率波動對帳戶維持率的衝擊（含缺 Beta 部位之中性與保守上界區間），並依『流動性釋放效率』公式列出減倉試算排序。",
        "parameters": {
            "type": "object",
            "properties": {
                "custom_spy_shock_pct": {
                    "type": "number",
                    "description": "選填：自訂大盤 SPY 漲跌幅百分比，例如 -12.0 代表暴跌 12%",
                },
                "custom_margin_hike_mult": {
                    "type": "number",
                    "description": "選填：IB 臨時調高維持保證金倍數，例如 1.25 代表調升 25%",
                },
                "custom_fx_shock_pct": {
                    "type": "number",
                    "description": "選填：非美抵押貨幣貶值百分比，例如 5.0 代表貶值 5%",
                },
                "macro_event_key": {
                    "type": "string",
                    "enum": ["2022_fed_hike", "2024_yen_carry", "cpi_earnings_gap", "2020_liquidity_crunch"],
                    "description": "選填：套用真實歷史經濟壓力劇本（自動帶入對應 SPY 跌幅、保證金倍數與匯率貶幅）",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_macro_market_context",
        "description": "【五大總經支柱與未來事件日曆】讀取完整五大總經指標（VIX、CPI 通膨年增率、NY Fed/FRED 官方 EFFR 與 IBKR 融資利率、失業率、10Y 美債殖利率、10Y-2Y 殖利率差、高收益債信用利差、美元指數 DXY、聯準會資產負債表 QT/QE）、未來財報與 FOMC/CPI/非農會議日曆，以及真實歷史經濟事件劇本。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "analyze_fx_and_currency_liquidity",
        "description": "【外匯保證金與跨幣別資金水位管理】分析帳上多幣別現金（如 TWD, JPY, EUR, USD）、跨幣別抵押折扣 (Haircut)、負美元融資年化利息拖累、股匯雙殺風險，並列出 FXCONV 換匯平帳試算金額。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "stage_order_for_approval",
        "description": "將通過報價新鮮度與風控評估的委託單送交戰情室介面『待人工核准執行卡』，供操盤手確認送入 IBKR（超過 60 秒時效需重新審查；非 D 開頭實盤帳戶自動鎖定送單）。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "標的代號"},
                "side": {"type": "string", "enum": ["BUY", "SELL"], "description": "BUY 或 SELL"},
                "quantity": {"type": "number", "description": "依自訂門檻試算之委託股數/數量"},
                "limit_price": {"type": "number", "description": "限價單價格"},
                "stop_loss_price": {"type": "number", "description": "保護性停損價（選填）"},
                "rationale": {"type": "string", "description": "風控審查與調整此委託單的量化理由摘要"},
            },
            "required": ["symbol", "side", "quantity", "rationale"],
        },
    },
]


def get_gemini_tools() -> List[Dict[str, Any]]:
    """Format tools for google-genai >= 3.5.0 Interactions API."""
    return [
        {
            "type": "function",
            "name": spec["name"],
            "description": spec["description"],
            "parameters": spec["parameters"],
        }
        for spec in RAW_TOOL_SPECS
    ]


def get_claude_tools() -> List[Dict[str, Any]]:
    """Format tools for Anthropic Claude Messages API."""
    return [
        {
            "name": spec["name"],
            "description": spec["description"],
            "input_schema": spec["parameters"],
        }
        for spec in RAW_TOOL_SPECS
    ]


class AgentToolExecutor:
    """Deterministic Python tool dispatcher with full audit logging and staged order tracking."""

    def __init__(
        self,
        broker: BrokerAdapter,
        market_data: MarketDataProvider,
        macro_provider: Optional[MacroContextProvider] = None,
        pending_orders: Optional[List[OrderProposal]] = None,
    ) -> None:
        self.broker = broker
        self.market_data = market_data
        self.macro_provider = macro_provider or MacroContextProvider()
        self.pending_orders: List[OrderProposal] = list(pending_orders or [])
        self.gatekeeper = PreTradeRiskGatekeeper()
        self.grid_sim = GridMarginSimulator()
        self.stress_tester = PortfolioStressTester()
        self.fx_manager = FxLiquidityManager()
        self.staged_orders: List[OrderProposal] = []
        self.audit_logs: List[Dict[str, Any]] = []

    def execute(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> str:
        args = arguments or {}
        try:
            payload = self._dispatch(name, args)
        except Exception as exc:
            payload = {"error": f"工具執行發生例外：{exc}"}

        result_json = json.dumps(payload, ensure_ascii=False, default=str)
        self.audit_logs.append({"tool_name": name, "arguments": args, "result": payload})
        return result_json

    def _dispatch(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "get_ibkr_account_snapshot":
            summary = self.broker.get_account_summary()
            positions = self.broker.get_positions()
            currencies = self.broker.get_currency_balances()
            return {
                "account_summary": {
                    **summary.model_dump(),
                    "maint_margin_gap": round(summary.maint_margin_gap, 2) if summary.maint_margin_gap is not None else None,
                },
                "positions": [
                    {
                        **p.model_dump(),
                        "market_value_usd": round(p.market_value_usd, 2),
                        "unrealized_pnl_usd": round(p.unrealized_pnl_usd, 2),
                        "est_maint_margin_req_usd": round(p.maint_margin_req_usd, 2),
                    }
                    for p in positions
                ],
                "currencies": [
                    {
                        **c.model_dump(),
                        "usd_equivalent": round(c.usd_equivalent, 2) if c.usd_equivalent is not None else None,
                        "effective_collateral_usd": round(c.effective_collateral_usd, 2) if c.effective_collateral_usd is not None else None,
                        "annual_interest_usd": round(c.annual_interest_usd, 2) if c.annual_interest_usd is not None else None,
                    }
                    for c in currencies
                ],
            }

        if name == "get_asset_risk_liquidity_profile":
            prof = self.market_data.get_profile(str(args["symbol"]))
            quote = self.broker.get_quote(prof.symbol)
            px = quote.reference_price if (quote is not None and quote.reference_price is not None) else prof.price
            sp = quote.spread_bps if (quote is not None and quote.spread_bps is not None) else prof.spread_bps
            return {
                "symbol": prof.symbol,
                "name": prof.name,
                "asset_class": prof.asset_class.value,
                "price": px,
                "quote_type": quote.type_label if quote is not None else "無報價",
                "beta": prof.beta,
                "beta_source": prof.beta_source,
                "beta_conservative": prof.beta_conservative,
                "beta_note": prof.beta_note,
                "atr_14": prof.atr_14,
                "atr_pct": round((prof.atr_14 / max(px, 1e-6)) * 100.0, 2) if (prof.atr_14 is not None and px) else None,
                "adv_usd": prof.adv_usd,
                "spread_bps": sp,
                "assumed_init_margin_rate": prof.init_margin_rate,
                "assumed_maint_margin_rate": prof.maint_margin_rate,
                "data_sources": prof.data_sources,
            }

        if name == "evaluate_pretrade_order":
            proposal = OrderProposal(
                symbol=str(args["symbol"]).upper(),
                side=OrderSide(str(args["side"]).upper()),
                quantity=float(args["quantity"]),
                order_type=OrderType.LMT if args.get("limit_price") else OrderType.MKT,
                limit_price=float(args["limit_price"]) if args.get("limit_price") else None,
                stop_loss_price=float(args["stop_loss_price"]) if args.get("stop_loss_price") else None,
            )
            res = self.gatekeeper.evaluate(
                self.broker,
                self.market_data,
                proposal,
                pending_orders=self.pending_orders,
            )
            return res.model_dump()

        if name == "simulate_grid_strategy_risk":
            res = self.grid_sim.simulate(
                broker=self.broker,
                market_data=self.market_data,
                symbol=str(args["symbol"]).upper(),
                grid_count=int(args.get("grid_count", 8)),
                shares_per_grid=float(args.get("shares_per_grid", 25.0)),
                lower_price=float(args["lower_price"]) if args.get("lower_price") else None,
                upper_price=float(args["upper_price"]) if args.get("upper_price") else None,
                stop_loss_price=float(args["stop_loss_price"]) if args.get("stop_loss_price") else None,
            )
            return res.model_dump()

        if name == "get_macro_market_context":
            snap = self.macro_provider.get_snapshot(self.market_data.data_mode)
            held_syms = [p.symbol for p in self.broker.get_positions() if p.asset_class.value == "STK"]
            upcoming = self.macro_provider.get_upcoming_events(
                held_symbols=held_syms,
                days_ahead=90,
                data_mode=self.market_data.data_mode,
            )
            return {
                "macro_snapshot": snap.model_dump(),
                "upcoming_events": [ev.model_dump() for ev in upcoming],
                "historical_events": [ev.model_dump() for ev in HISTORICAL_MACRO_EVENTS.values()],
            }

        if name == "run_portfolio_stress_test":
            ev_key = args.get("macro_event_key")
            ev = HISTORICAL_MACRO_EVENTS.get(str(ev_key)) if ev_key else None
            spy_s = (
                float(args["custom_spy_shock_pct"])
                if args.get("custom_spy_shock_pct") is not None
                else (ev.spy_shock_pct if ev else None)
            )
            mh_m = (
                float(args["custom_margin_hike_mult"])
                if args.get("custom_margin_hike_mult") is not None
                else (ev.margin_hike_mult if ev else None)
            )
            fx_s = (
                float(args["custom_fx_shock_pct"])
                if args.get("custom_fx_shock_pct") is not None
                else (ev.fx_shock_pct if ev else None)
            )
            res = self.stress_tester.run_stress_test(
                broker=self.broker,
                custom_spy_shock_pct=spy_s,
                custom_margin_hike_mult=mh_m,
                custom_fx_shock_pct=fx_s,
            )
            out = res.model_dump()
            if ev:
                out["macro_event_applied"] = ev.model_dump()
            return out

        if name == "analyze_fx_and_currency_liquidity":
            res = self.fx_manager.analyze(self.broker)
            return res.model_dump()

        if name == "stage_order_for_approval":
            prof = self.market_data.get_profile(str(args["symbol"]))
            summary = self.broker.get_account_summary()
            now_utc = datetime.now(timezone.utc)
            quote = self.broker.get_quote(prof.symbol)

            can_eval, can_submit, block_reason, _ = evaluate_quote_gate(
                is_live_ib=summary.is_live_ib,
                is_paper_account=summary.is_paper_account,
                real_trading_blocked=summary.real_trading_blocked,
                quote=quote,
                now=now_utc,
            )
            if not can_eval or not can_submit:
                return {
                    "staged": False,
                    "message": f"未建立待執行委託單：{block_reason}",
                }

            # 第 2 項：不再退回寫死的 prof.price，一律取新鮮報價或明確指定的 limit_price
            explicit_lmt = float(args["limit_price"]) if args.get("limit_price") else None
            ref_px = explicit_lmt if (explicit_lmt and explicit_lmt > 0) else (quote.reference_price if quote else None)
            if ref_px is None or ref_px <= 0:
                return {
                    "staged": False,
                    "message": "無有效報價或限價，無法建立待審批委託單。",
                }

            proposal = OrderProposal(
                symbol=prof.symbol,
                asset_class=prof.asset_class,
                side=OrderSide(str(args["side"]).upper()),
                quantity=float(args["quantity"]),
                order_type=OrderType.LMT,
                limit_price=round(ref_px, 4),
                stop_loss_price=float(args["stop_loss_price"]) if args.get("stop_loss_price") else None,
                rationale=str(args.get("rationale", "")),
                quote_received_at=quote.received_at if quote else now_utc,
                quote_source=quote.source if quote else "missing",
            )
            if proposal.quantity > 0:
                self.staged_orders.append(proposal)
                return {
                    "staged": True,
                    "message": f"已將 {proposal.side.value} {proposal.quantity:g} {proposal.symbol} (@ ${proposal.limit_price:,.2f}, 停損 ${proposal.stop_loss_price or 0:,.2f}) 送至戰情室待核准區（60 秒內有效）。",
                    "proposal": proposal.model_dump(),
                }
            return {"staged": False, "message": "依自訂門檻計算上限為 0，因此未建立待執行委託單。"}

        return {"error": f"未知的工具名稱：{name}"}
