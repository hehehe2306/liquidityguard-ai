"""Structured quantitative tools exposed to Gemini Interactions API and Claude Messages API."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from core.broker_base import BrokerAdapter
from core.fx_manager import FxLiquidityManager
from core.grid_simulator import GridMarginSimulator
from core.market_data import MarketDataProvider
from core.models import OrderProposal, OrderSide, OrderType
from core.risk_engine import PreTradeRiskGatekeeper
from core.stress_tester import PortfolioStressTester


RAW_TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "get_ibkr_account_snapshot",
        "description": "讀取目前盈透證券 (IBKR) 帳戶的完整資金流動性快照，包含淨清算價值 (NLV)、超額流動性 (Excess Liquidity)、維持保證金、Cushion 緩衝率、等效維持率、Beta 加權槓桿、距離強平大盤跌幅，以及所有持倉與多幣別現金明細。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "get_asset_risk_liquidity_profile",
        "description": "查詢指定美股/ETF 或外匯貨幣對 (如 NVDA, TSLA, ILLQ, TQQQ, USD.JPY) 的最新報價、Beta 風險係數、14 日 ATR 波幅、20 日均成交額 (ADV)、買賣價差 (bps) 與 IB 保證金率。",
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
        "description": "【下單前風控守門員】試算一筆買進或賣出委託對帳戶超額流動性 (Excess Liquidity)、Cushion、維持率、Beta 槓桿的影響，評估標的盤口流動性滑價與 ATR 停損風險，並回傳 PASS/WARNING/REJECT 裁決與最大安全股數。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "標的代號，如 NVDA, TSLA, USD.JPY"},
                "side": {"type": "string", "enum": ["BUY", "SELL"], "description": "買進 BUY 或賣出 SELL"},
                "quantity": {"type": "number", "description": "委託股數（外匯則為基準貨幣數量，如 50000）"},
                "limit_price": {"type": "number", "description": "選填：限價單價格（未填則使用最新市價）"},
                "stop_loss_price": {"type": "number", "description": "選填：預計掛設的保護性停損價"},
            },
            "required": ["symbol", "side", "quantity"],
        },
    },
    {
        "name": "simulate_grid_strategy_risk",
        "description": "【美股動態網格 + 破網停損壓力測試】規劃或檢驗一組股票網格參數，逐格模擬股價一路跌穿網格下界全滿倉、並觸及破網硬停損價時的累積資金消耗與維持保證金壓力，檢測是否會在觸及停損價前就先被 IB 強制平倉。",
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
        "description": "【持倉壓力測試與最佳化減倉建議】模擬大盤閃崩 (SPY 下跌)、VIX 飆升導致 IB 臨時調高維持保證金率、以及匯率波動對帳戶維持率的衝擊，並依『流動性釋放效率』產出優先減倉清單。",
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
            },
            "required": [],
        },
    },
    {
        "name": "analyze_fx_and_currency_liquidity",
        "description": "【外匯保證金與跨幣別資金水位管理】分析帳上多幣別現金（如 TWD, JPY, EUR, USD）、跨幣別抵押折扣 (Haircut)、負美元融資年化利息拖累、股匯雙殺風險，並給出具體 FXCONV 換匯平帳建議。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "stage_order_for_approval",
        "description": "將通過評估（或修正為安全股數並附帶 ATR 停損價）的委託單送交戰情室介面『待人工核准執行卡』，供操盤手一鍵確認送入 IBKR（絕不繞過人類直接偷下單）。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "標的代號"},
                "side": {"type": "string", "enum": ["BUY", "SELL"], "description": "BUY 或 SELL"},
                "quantity": {"type": "number", "description": "建議委託股數/數量"},
                "limit_price": {"type": "number", "description": "限價單價格"},
                "stop_loss_price": {"type": "number", "description": "保護性停損價（開新倉強烈建議必填）"},
                "rationale": {"type": "string", "description": "風控官核准或調整此委託單的量化理由摘要"},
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

    def __init__(self, broker: BrokerAdapter, market_data: MarketDataProvider) -> None:
        self.broker = broker
        self.market_data = market_data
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

        result_json = json.dumps(payload, ensure_ascii=False)
        self.audit_logs.append({"tool_name": name, "arguments": args, "result": payload})
        return result_json

    def _dispatch(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "get_ibkr_account_snapshot":
            summary = self.broker.get_account_summary()
            positions = self.broker.get_positions()
            currencies = self.broker.get_currency_balances()
            return {
                "account_summary": summary.model_dump(),
                "positions": [
                    {
                        **p.model_dump(),
                        "market_value_usd": round(p.market_value_usd, 2),
                        "unrealized_pnl_usd": round(p.unrealized_pnl_usd, 2),
                        "maint_margin_req_usd": round(p.maint_margin_req_usd, 2),
                    }
                    for p in positions
                ],
                "currencies": [
                    {
                        **c.model_dump(),
                        "usd_equivalent": round(c.usd_equivalent, 2),
                        "effective_collateral_usd": round(c.effective_collateral_usd, 2),
                        "annual_interest_usd": round(c.annual_interest_usd, 2),
                    }
                    for c in currencies
                ],
            }

        if name == "get_asset_risk_liquidity_profile":
            prof = self.market_data.get_profile(str(args["symbol"]))
            return {
                "symbol": prof.symbol,
                "name": prof.name,
                "asset_class": prof.asset_class.value,
                "price": prof.price,
                "beta": prof.beta,
                "atr_14": prof.atr_14,
                "atr_pct": round((prof.atr_14 / max(prof.price, 1e-6)) * 100.0, 2),
                "adv_usd": prof.adv_usd,
                "spread_bps": prof.spread_bps,
                "init_margin_rate": prof.init_margin_rate,
                "maint_margin_rate": prof.maint_margin_rate,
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
            res = self.gatekeeper.evaluate(self.broker, self.market_data, proposal)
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

        if name == "run_portfolio_stress_test":
            res = self.stress_tester.run_stress_test(
                broker=self.broker,
                custom_spy_shock_pct=float(args["custom_spy_shock_pct"]) if args.get("custom_spy_shock_pct") is not None else None,
                custom_margin_hike_mult=float(args["custom_margin_hike_mult"]) if args.get("custom_margin_hike_mult") is not None else None,
                custom_fx_shock_pct=float(args["custom_fx_shock_pct"]) if args.get("custom_fx_shock_pct") is not None else None,
            )
            return res.model_dump()

        if name == "analyze_fx_and_currency_liquidity":
            res = self.fx_manager.analyze(self.broker)
            return res.model_dump()

        if name == "stage_order_for_approval":
            prof = self.market_data.get_profile(str(args["symbol"]))
            proposal = OrderProposal(
                symbol=prof.symbol,
                asset_class=prof.asset_class,
                side=OrderSide(str(args["side"]).upper()),
                quantity=float(args["quantity"]),
                order_type=OrderType.LMT if args.get("limit_price") else OrderType.MKT,
                limit_price=float(args["limit_price"]) if args.get("limit_price") else prof.price,
                stop_loss_price=float(args["stop_loss_price"]) if args.get("stop_loss_price") else None,
                rationale=str(args.get("rationale", "")),
            )
            if proposal.quantity > 0:
                self.staged_orders.append(proposal)
                return {
                    "staged": True,
                    "message": f"已將 {proposal.side.value} {proposal.quantity:g} {proposal.symbol} (@ ${proposal.limit_price:,.2f}, 停損 ${proposal.stop_loss_price or 0:,.2f}) 送至戰情室待核准區。",
                    "proposal": proposal.model_dump(),
                }
            return {"staged": False, "message": "建議安全數量為 0，因此未建立待執行委託單。"}

        return {"error": f"未知的工具名稱：{name}"}
