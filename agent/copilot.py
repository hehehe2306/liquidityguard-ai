"""Dual-Provider AI Risk Copilot (supports Gemini Interactions API, Anthropic Claude, and Smart Offline CRO Mode)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from agent.prompts import CRO_SYSTEM_PROMPT
from agent.tools import AgentToolExecutor, get_claude_tools, get_gemini_tools
from core.broker_base import BrokerAdapter
from core.market_data import DEFAULT_ASSET_CATALOG, MarketDataProvider
from core.models import OrderProposal


SUPPORTED_GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-4-argon",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-3.5-flash-lite",
]

SUPPORTED_CLAUDE_MODELS = [
    "claude-sonnet-4-5",
    "claude-opus-4-5",
    "claude-haiku-4-5",
]


@dataclass
class CopilotTurnResponse:
    reply_markdown: str
    provider_used: str
    tool_calls_made: List[Dict[str, Any]] = field(default_factory=list)
    staged_orders: List[OrderProposal] = field(default_factory=list)
    gemini_interaction_id: Optional[str] = None


class LiquidityGuardCopilot:
    """統一對話控制器：自動調度 Gemini 4 Interactions API、Claude Tool Use 或內建離線規則引擎"""

    def __init__(
        self,
        provider: str = "gemini",
        model_name: Optional[str] = None,
        gemini_api_key: Optional[str] = None,
        anthropic_api_key: Optional[str] = None,
    ) -> None:
        self.provider = provider.lower()
        self.gemini_api_key = gemini_api_key or os.getenv("GEMINI_API_KEY", "").strip()
        self.anthropic_api_key = anthropic_api_key or os.getenv("ANTHROPIC_API_KEY", "").strip()

        if self.provider == "gemini":
            raw_m = model_name or os.getenv("GEMINI_MODEL", "gemini-4-hydrogen")
            # 若誤填舊版已淘汰模型，自動升級為 gemini-4-hydrogen
            if raw_m.startswith(("gemini-1.5", "gemini-2.0", "gemini-2.5")):
                raw_m = "gemini-4-hydrogen"
            self.model_name = raw_m
        elif self.provider == "claude":
            self.model_name = model_name or os.getenv("CLAUDE_MODEL", "claude-sonnet-4-5")
        else:
            self.model_name = "deterministic-cro-engine"

    def chat(
        self,
        user_message: str,
        broker: BrokerAdapter,
        market_data: MarketDataProvider,
        chat_history: Optional[List[Dict[str, str]]] = None,
        previous_gemini_interaction_id: Optional[str] = None,
    ) -> CopilotTurnResponse:
        executor = AgentToolExecutor(broker=broker, market_data=market_data)

        if self.provider == "gemini" and self.gemini_api_key:
            try:
                return self._run_gemini_interactions(
                    user_message=user_message,
                    executor=executor,
                    previous_interaction_id=previous_gemini_interaction_id,
                )
            except Exception as exc:
                fallback = self._run_offline_smart_cro(user_message, executor)
                fallback.reply_markdown = (
                    f"> ⚠️ **Gemini API 連線提醒**（`{exc}`）——已自動無縫切換至**內建量化風控推論引擎**完成精算：\n\n"
                    + fallback.reply_markdown
                )
                return fallback

        if self.provider == "claude" and self.anthropic_api_key:
            try:
                return self._run_claude_messages(
                    user_message=user_message,
                    executor=executor,
                    chat_history=chat_history or [],
                )
            except Exception as exc:
                fallback = self._run_offline_smart_cro(user_message, executor)
                fallback.reply_markdown = (
                    f"> ⚠️ **Claude API 連線提醒**（`{exc}`）——已自動無縫切換至**內建量化風控推論引擎**完成精算：\n\n"
                    + fallback.reply_markdown
                )
                return fallback

        # 未設定 API Key 或明確選擇離線模式時，使用 100% 確定性量化風控推論引擎（期末 Demo 斷網也穩如泰山）
        return self._run_offline_smart_cro(user_message, executor)

    # ------------------------------------------------------------------
    # 1. Google Gemini Interactions API (google-genai >= 3.5.0)
    # ------------------------------------------------------------------
    def _run_gemini_interactions(
        self,
        user_message: str,
        executor: AgentToolExecutor,
        previous_interaction_id: Optional[str],
    ) -> CopilotTurnResponse:
        from google import genai  # type: ignore

        client = genai.Client(api_key=self.gemini_api_key)
        tools = get_gemini_tools()

        create_kwargs: Dict[str, Any] = {
            "model": self.model_name,
            "input": user_message,
            "system_instruction": CRO_SYSTEM_PROMPT,
            "tools": tools,
        }
        if previous_interaction_id:
            create_kwargs["previous_interaction_id"] = previous_interaction_id

        interaction = client.interactions.create(**create_kwargs)

        # 多輪工具呼叫迴圈 (最多 6 輪，支援先查帳戶 -> 再跑守門員/網格 -> 再建立待審批單)
        for _ in range(6):
            fn_calls = [
                step for step in (interaction.steps or []) if getattr(step, "type", "") == "function_call"
            ]
            if not fn_calls:
                break

            fn_results_input = []
            for call_step in fn_calls:
                raw_args = getattr(call_step, "arguments", None) or {}
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except Exception:
                        raw_args = {}
                result_str = executor.execute(call_step.name, dict(raw_args))
                fn_results_input.append(
                    {
                        "type": "function_result",
                        "call_id": call_step.id,
                        "name": call_step.name,
                        "result": [{"type": "text", "text": result_str}],
                    }
                )

            interaction = client.interactions.create(
                model=self.model_name,
                previous_interaction_id=interaction.id,
                system_instruction=CRO_SYSTEM_PROMPT,
                tools=tools,
                input=fn_results_input,
            )

        reply_text = getattr(interaction, "output_text", None) or "已完成量化工具檢測，請參閱工具審計紀錄。"
        return CopilotTurnResponse(
            reply_markdown=reply_text,
            provider_used=f"Google Gemini ({self.model_name})",
            tool_calls_made=executor.audit_logs,
            staged_orders=executor.staged_orders,
            gemini_interaction_id=getattr(interaction, "id", None),
        )

    # ------------------------------------------------------------------
    # 2. Anthropic Claude Messages API
    # ------------------------------------------------------------------
    def _run_claude_messages(
        self,
        user_message: str,
        executor: AgentToolExecutor,
        chat_history: List[Dict[str, str]],
    ) -> CopilotTurnResponse:
        import anthropic  # type: ignore

        client = anthropic.Anthropic(api_key=self.anthropic_api_key)
        tools = get_claude_tools()

        messages: List[Dict[str, Any]] = []
        for msg in chat_history[-8:]:
            if msg.get("role") in ("user", "assistant") and msg.get("content"):
                messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": user_message})

        final_text = ""
        for _ in range(6):
            resp = client.messages.create(
                model=self.model_name,
                max_tokens=2048,
                system=CRO_SYSTEM_PROMPT,
                tools=tools,
                messages=messages,
            )

            assistant_content = resp.content
            messages.append({"role": "assistant", "content": assistant_content})

            tool_uses = [block for block in assistant_content if getattr(block, "type", "") == "tool_use"]
            text_blocks = [block.text for block in assistant_content if getattr(block, "type", "") == "text"]
            if text_blocks:
                final_text = "\n".join(text_blocks)

            if not tool_uses:
                break

            tool_results = []
            for tu in tool_uses:
                res_str = executor.execute(tu.name, dict(tu.input or {}))
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tu.id,
                        "content": res_str,
                    }
                )
            messages.append({"role": "user", "content": tool_results})

        return CopilotTurnResponse(
            reply_markdown=final_text or "已完成風控試算，請查看下方審計紀錄。",
            provider_used=f"Anthropic Claude ({self.model_name})",
            tool_calls_made=executor.audit_logs,
            staged_orders=executor.staged_orders,
        )

    # ------------------------------------------------------------------
    # 3. 內建智慧量化風控官備援引擎 (無 API Key / 斷網時自動啟用，呼叫同一套工具)
    # ------------------------------------------------------------------
    def _run_offline_smart_cro(self, user_message: str, executor: AgentToolExecutor) -> CopilotTurnResponse:
        msg_upper = user_message.upper()
        snap = json.loads(executor.execute("get_ibkr_account_snapshot", {}))
        acct = snap["account_summary"]

        # 偵測訊息中提及的標的代號
        detected_symbol: Optional[str] = None
        for known_sym in DEFAULT_ASSET_CATALOG.keys():
            if known_sym in msg_upper or known_sym.replace(".", "/") in msg_upper:
                detected_symbol = known_sym
                break
        if detected_symbol is None:
            m_sym = re.search(r"\b([A-Z]{2,5}(?:\.[A-Z]{3})?)\b", msg_upper)
            if m_sym and m_sym.group(1) not in {"IB", "IBKR", "USD", "TWD", "JPY", "EUR", "ATR", "SPY", "NLV", "SMA", "BUY", "SELL"}:
                detected_symbol = m_sym.group(1)
            elif "SPY" in msg_upper and any(k in user_message for k in ["買", "賣", "網格", "股"]):
                detected_symbol = "SPY"

        # 情境 A：網格交易規劃 / 破網測試
        if any(k in user_message for k in ["網格", "grid", "Grid", "破網"]):
            sym = detected_symbol or "NVDA"
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", user_message)]
            shares_per_g = nums[0] if nums else 25.0
            res = json.loads(
                executor.execute(
                    "simulate_grid_strategy_risk",
                    {"symbol": sym, "grid_count": 8, "shares_per_grid": shares_per_g},
                )
            )
            badge = {"PASS": "🟢 通過審查", "WARNING": "🟡 黃燈警戒", "REJECT": "🔴 紅燈攔截"}[res["verdict"]]
            lines = [
                f"### 🛡️ CRO 網格流動性與破網停損審查報告：{sym}（{badge}）",
                "",
                "做網格交易絕對不能只看單格震盪價差，必須先算**「價格一路跌穿下界買滿倉時，會不會在碰到停損價之前先被 IB 強制砍倉」**：",
                "",
                f"- **現價 / 日均波幅 ATR(14)**：`${res['current_price']:,.2f}` / `${res['atr_14']:,.2f}`（風險係數 Beta `{res['beta']}`）",
                f"- **動態 ATR 網格區間**：`${res['lower_price']:,.2f}` ~ `${res['upper_price']:,.2f}`（共 `{res['grid_count']}` 格，單格間距 `${res['grid_step_usd']:,.2f}`）",
                f"- **破網硬停損價**：`${res['stop_loss_price']:,.2f}`",
                f"- **滿倉最大累積股數 / 總投入本金**：`{res['total_max_shares']:,.0f} 股` / `${res['total_capital_required_usd']:,.0f}`",
                f"- **跌至破網停損時剩餘超額流動性 (Excess Liquidity)**：`${res['worst_case_excess_liquidity_at_stop']:,.0f}`（Cushion `{res['worst_case_cushion_at_stop_pct']:.1f}%`）",
                f"- **破網最大總虧損**：`${res['total_loss_at_stop_usd']:,.0f}`（佔帳戶總淨值 `{res['total_loss_at_stop_pct_nlv']:.2f}%`）",
                f"- **安全每格股數上限**：**`{res['safe_shares_per_grid']:,.0f} 股 / 格`**",
                "",
                "#### 關鍵風控結論",
            ]
            for n in res["notes"]:
                lines.append(f"- {n}")
            return CopilotTurnResponse(
                reply_markdown="\n".join(lines),
                provider_used="內建確定性量化風控推論引擎 (Offline CRO Mode)",
                tool_calls_made=executor.audit_logs,
                staged_orders=executor.staged_orders,
            )

        # 情境 B：外匯保證金 / 跨幣別負美元診斷
        if any(k in user_message for k in ["外匯", "換匯", "匯率", "跨幣別", "負美元", "日圓", "台幣", "雙殺", "FX", "fx"]):
            fx_res = json.loads(executor.execute("analyze_fx_and_currency_liquidity", {}))
            badge = {"PASS": "🟢 結構健康", "WARNING": "🟡 跨幣別錯配警示", "REJECT": "🔴 股匯雙殺高危"}[fx_res["verdict"]]
            lines = [
                f"### 💱 CRO 跨幣別資金水位與外匯保證金診斷（{badge}）",
                "",
                f"- **非美正現金抵押總額**：`${fx_res['total_positive_collateral_usd']:,.0f}`（被 IB 扣減 Haircut 折價：`${fx_res['total_haircut_loss_usd']:,.0f}`）",
                f"- **負美元融資借款 (Negative USD Cash)**：`-${fx_res['negative_usd_loan']:,.0f}`",
                f"- **預估全年淨利息收支**：`${fx_res['estimated_annual_net_interest_usd']:,.0f} / 年`（對淨值拖累 `{fx_res['annual_interest_drag_pct_nlv']:.2f}%`）",
                f"- **股匯雙殺壓力測試 (-8% 美股 / -8% 非美匯率)**：超額流動性將變為 `${fx_res['dual_shock_excess_liquidity']:,.0f}`（Cushion `{fx_res['dual_shock_cushion_pct']:.1f}%`）",
                "",
                "#### 資金調度與換匯平帳建議",
            ]
            for r in fx_res["conversion_recommendations"]:
                lines.append(f"- {r}")
            return CopilotTurnResponse(
                reply_markdown="\n".join(lines),
                provider_used="內建確定性量化風控推論引擎 (Offline CRO Mode)",
                tool_calls_made=executor.audit_logs,
                staged_orders=executor.staged_orders,
            )

        # 情境 C：買進 / 賣出 / 加碼 / 追高 -> 下單前風控守門員
        if any(k in user_message for k in ["買", "賣", "加碼", "追", "做多", "做空", "開倉", "下單", "BUY", "SELL"]):
            sym = detected_symbol or "NVDA"
            side = "SELL" if any(k in user_message for k in ["賣", "減倉", "做空", "平倉", "SELL"]) else "BUY"
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", user_message.replace(",", ""))]
            qty = nums[0] if nums else 150.0
            check = json.loads(
                executor.execute("evaluate_pretrade_order", {"symbol": sym, "side": side, "quantity": qty})
            )
            badge = {"PASS": "🟢 綠燈放行", "WARNING": "🟡 黃燈警戒", "REJECT": "🔴 紅燈攔截"}[check["verdict"]]

            # 自動準備修正後的安全委託單至待審批區
            safe_q = check["max_safe_quantity"] if check["verdict"] != "PASS" else qty
            stage_qty = min(qty, safe_q) if side == "BUY" else qty
            if stage_qty > 0:
                executor.execute(
                    "stage_order_for_approval",
                    {
                        "symbol": sym,
                        "side": side,
                        "quantity": stage_qty,
                        "limit_price": check["reference_price"],
                        "stop_loss_price": check["suggested_stop_loss"] if side == "BUY" else None,
                        "rationale": f"經 CRO 守門員審核 ({check['verdict']})，控制在安全流動性緩衝與 2x ATR 保護性停損內。",
                    },
                )

            lines = [
                f"### 🚦 下單前風控守門員裁決：{side} {qty:,.0f} {sym} ➔ {badge}",
                "",
                "> 💡 **風控長提醒**：切勿因為標的短線急拉或「價格漲跌加速度」強勁就重倉追價！在 IBKR 實盤中，我們只看這筆單會不會把你的 `Excess Liquidity` 推向強平邊緣：",
                "",
                f"| 指標項目 | 下單前 | 下單後預估 | 安全標準 |",
                f"| :--- | :---: | :---: | :---: |",
                f"| **超額流動性 (Excess Liquidity)** | `${check['pre_excess_liquidity']:,.0f}` | `${check['post_excess_liquidity']:,.0f}` | `> $0` (強平線) |",
                f"| **IB Cushion 緩衝率** | `{check['pre_cushion_pct']:.1f}%` | `{check['post_cushion_pct']:.1f}%` | `>= 15.0%` |",
                f"| **等效維持率** | `{check['pre_effective_margin_pct']:.1f}%` | `{check['post_effective_margin_pct']:.1f}%` | 越高越安全 |",
                f"| **Beta 風險調整後槓桿** | `{check['pre_beta_leverage']:.2f}x` | `{check['post_beta_leverage']:.2f}x` | `<= 2.20x` |",
                "",
                f"- **標的風險與市場流動性**：Beta `{check['symbol_beta']}` ｜ 日均波幅 ATR `${check['symbol_atr_14']:,.2f}` (`{check['symbol_atr_pct']:.2f}%`) ｜ 流動性評級 `{check['market_liquidity_grade']}`（預估滑價 `{check['estimated_slippage_bps']:.1f} bps`）",
                f"- **2x ATR 建議停損價**：`${check['suggested_stop_loss']:,.2f}`（單筆停損折損 `${check['stop_loss_risk_usd']:,.0f}`，佔 NLV `{check['stop_loss_risk_pct_nlv']:.2f}%`）",
                f"- **CRO 核定最大安全數量**：**`{check['max_safe_quantity']:,.0f}`**",
                "",
                "#### 審查明細與操作建議",
            ]
            for r in check["reasons"] + check["recommendations"]:
                lines.append(f"- {r}")
            if executor.staged_orders:
                lines.append(
                    f"\n✅ 已為您將調整後的安全委託單（`{side} {stage_qty:,.0f} {sym}`，附帶停損價 `${check['suggested_stop_loss']:,.2f}`）送至下方**待人工核准執行卡**。"
                )
            return CopilotTurnResponse(
                reply_markdown="\n".join(lines),
                provider_used="內建確定性量化風控推論引擎 (Offline CRO Mode)",
                tool_calls_made=executor.audit_logs,
                staged_orders=executor.staged_orders,
            )

        # 情境 D：預設執行全帳戶流動性健檢 + 黑天鵝壓力測試減倉建議
        stress = json.loads(executor.execute("run_portfolio_stress_test", {}))
        fx_res = json.loads(executor.execute("analyze_fx_and_currency_liquidity", {}))
        cushion_pct = acct["cushion"] * 100.0
        health_icon = "🟢" if cushion_pct >= 15 else ("🟡" if cushion_pct >= 10 else "🔴")

        lines = [
            f"### 📊 IBKR 帳戶資金流動性全方位健檢報告（{health_icon} Cushion `{cushion_pct:.1f}%`）",
            "",
            f"- **淨清算價值 (NLV)**：`${acct['net_liquidation']:,.0f}` ｜ **維持保證金 (MMR)**：`${acct['maint_margin_req']:,.0f}`",
            f"- **超額流動性 (Excess Liquidity)**：**`${acct['excess_liquidity']:,.0f}`**（距離 IB 盤中強平尚可承受 SPY 下跌 `{acct['distance_to_liquidation_pct']:.1f}%`）",
            f"- **原始總槓桿 vs. Beta 風險係數槓桿**：`{acct['gross_leverage']:.2f}x` vs. **`{acct['beta_weighted_leverage']:.2f}x`**",
            f"- **未掛設停損單之裸奔持倉**：`{acct['unprotected_positions_count']} 檔`",
            "",
            "#### 🌪️ 黑天鵝壓力測試與動態減倉建議",
        ]
        for note in stress["summary_notes"]:
            lines.append(f"- {note}")
        if stress["deleveraging_plan"]:
            lines.append("")
            lines.append("| 優先序 | 標的 | 建議減碼股數 | 釋放保證金 | 壓力下提升流動性 | 優先減倉量化依據 |")
            lines.append("| :---: | :---: | :---: | :---: | :---: | :--- |")
            for act in stress["deleveraging_plan"]:
                lines.append(
                    f"| #{act['priority_rank']} | **{act['symbol']}** | `{act['suggested_sell_qty']:,.0f}` | "
                    f"`${act['margin_released_usd']:,.0f}` | `+${act['excess_liquidity_gained_usd']:,.0f}` | {act['reason']} |"
                )

        if fx_res["negative_usd_loan"] > 1000:
            lines.append("\n#### 💱 跨幣別資金水位提醒")
            lines.append(f"- {fx_res['conversion_recommendations'][0]}")

        return CopilotTurnResponse(
            reply_markdown="\n".join(lines),
            provider_used="內建確定性量化風控推論引擎 (Offline CRO Mode)",
            tool_calls_made=executor.audit_logs,
            staged_orders=executor.staged_orders,
        )
