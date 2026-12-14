"""Dual-Provider AI Risk Copilot (supports Gemini Interactions API, Anthropic Claude, and Deterministic Rule Engine)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from agent.prompts import CRO_SYSTEM_PROMPT
from agent.tools import AgentToolExecutor, get_claude_tools, get_gemini_tools
from core.broker_base import BrokerAdapter
from core.macro_context import MacroContextProvider
from core.market_data import DEFAULT_ASSET_CATALOG, MarketDataProvider
from core.models import OrderProposal


SUPPORTED_GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-4-hydrogen",
    "gemini-4-carbon",
]

SUPPORTED_CLAUDE_MODELS = [
    "claude-sonnet-4-5",
    "claude-opus-4-5",
    "claude-haiku-4-5",
]


def check_provider_models(provider: str, api_key: str) -> Tuple[bool, List[str], str]:
    """
    第 5 項 (c)：按需向官方 API 查詢帳號實際可用的模型清單（由側欄按鈕觸發並快取，不在啟動時自動連網）。
    """
    key = (api_key or "").strip()
    if not key:
        return False, [], "請先輸入 API Key 再執行模型清單檢查。"

    try:
        if provider == "gemini":
            from google import genai  # type: ignore

            client = genai.Client(api_key=key)
            names: List[str] = []
            for m in client.models.list():
                raw_name = getattr(m, "name", "") or ""
                short = raw_name.replace("models/", "")
                if "gemini" in short.lower():
                    names.append(short)
            if not names:
                return False, [], "連線成功，但未查到任何 Gemini 模型。"
            return True, sorted(dict.fromkeys(names)), f"成功查得 {len(names)} 個可用 Gemini 模型。"

        if provider == "claude":
            import anthropic  # type: ignore

            client = anthropic.Anthropic(api_key=key)
            page = client.models.list()
            data = getattr(page, "data", []) or []
            names = [getattr(item, "id", "") for item in data if getattr(item, "id", "")]
            if not names:
                return False, [], "連線成功，但未查到任何 Claude 模型。"
            return True, names, f"成功查得 {len(names)} 個可用 Claude 模型。"

        return True, ["deterministic-cro-engine"], "目前為內建規則引擎模式（免金鑰離線執行）。"
    except Exception as exc:
        return False, [], f"查詢可用模型失敗：{type(exc).__name__}: {exc}"


@dataclass
class CopilotTurnResponse:
    reply_markdown: str
    provider_used: str
    is_rule_engine: bool = False
    tool_calls_made: List[Dict[str, Any]] = field(default_factory=list)
    staged_orders: List[OrderProposal] = field(default_factory=list)
    draft_orders: List[OrderProposal] = field(default_factory=list)
    gemini_interaction_id: Optional[str] = None


class LiquidityGuardCopilot:
    """統一對話控制器：調度 Gemini Interactions API、Claude Tool Use 或內建規則引擎（明確標示回答來源）"""

    def __init__(
        self,
        provider: str = "gemini",
        model_name: Optional[str] = None,
        gemini_api_key: Optional[str] = None,
        anthropic_api_key: Optional[str] = None,
    ) -> None:
        self.provider = provider.lower()
        self.gemini_api_key = (gemini_api_key if gemini_api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
        self.anthropic_api_key = (anthropic_api_key if anthropic_api_key is not None else os.getenv("ANTHROPIC_API_KEY", "")).strip()

        if self.provider == "gemini":
            self.model_name = model_name or os.getenv("GEMINI_MODEL", SUPPORTED_GEMINI_MODELS[0])
        elif self.provider == "claude":
            self.model_name = model_name or os.getenv("CLAUDE_MODEL", SUPPORTED_CLAUDE_MODELS[0])
        else:
            self.model_name = "deterministic-cro-engine"

    @property
    def will_use_rule_engine(self) -> bool:
        if self.provider == "gemini" and self.gemini_api_key:
            return False
        if self.provider == "claude" and self.anthropic_api_key:
            return False
        return True

    def chat(
        self,
        user_message: str,
        broker: BrokerAdapter,
        market_data: MarketDataProvider,
        chat_history: Optional[List[Dict[str, str]]] = None,
        previous_gemini_interaction_id: Optional[str] = None,
        macro_provider: Optional[MacroContextProvider] = None,
        pending_orders: Optional[List[OrderProposal]] = None,
    ) -> CopilotTurnResponse:
        executor = AgentToolExecutor(
            broker=broker,
            market_data=market_data,
            macro_provider=macro_provider,
            pending_orders=pending_orders,
        )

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
                    f"> ⚠️ **Gemini API 呼叫失敗**（`{exc}`）——本次改由**規則引擎（非 AI）**依工具數據產出報告：\n\n"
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
                    f"> ⚠️ **Claude API 呼叫失敗**（`{exc}`）——本次改由**規則引擎（非 AI）**依工具數據產出報告：\n\n"
                    + fallback.reply_markdown
                )
                return fallback

        return self._run_offline_smart_cro(user_message, executor)

    # ------------------------------------------------------------------
    # 1. Google Gemini API (支援 Interactions API 與 generate_content 雙相容)
    # ------------------------------------------------------------------
    def _run_gemini_interactions(
        self,
        user_message: str,
        executor: AgentToolExecutor,
        previous_interaction_id: Optional[str],
    ) -> CopilotTurnResponse:
        from google import genai  # type: ignore

        client = genai.Client(api_key=self.gemini_api_key)
        if not hasattr(client, "interactions"):
            raise RuntimeError("目前安裝之 google-genai 套件版本不含 client.interactions 介面")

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
            is_rule_engine=False,
            tool_calls_made=executor.audit_logs,
            staged_orders=[],
            draft_orders=list(executor.staged_orders),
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
            is_rule_engine=False,
            tool_calls_made=executor.audit_logs,
            staged_orders=[],
            draft_orders=list(executor.staged_orders),
        )

    # ------------------------------------------------------------------
    # 3. 內建確定性規則引擎（無 API Key 或選擇離線模式時執行，明確標示為「規則引擎（非 AI）」）
    # ------------------------------------------------------------------
    @staticmethod
    def _fmt_qty(val: float) -> str:
        """格式化股數：整數顯示千分位（如 20、1,000），小數保留有效位數（如 0.5、12.25，絕不四捨五入成 0）。"""
        if abs(val - round(val)) < 1e-6:
            return f"{int(round(val)):,}"
        return f"{val:,.4f}".rstrip("0").rstrip(".")

    @staticmethod
    def _is_negated_trade_intent(user_message: str) -> bool:
        """判斷使用者是否表達「否定交易意圖」或「純資訊查詢」，同時避免把正反問句誤判為否定。"""
        # 先移除正反問句（例如「要不要」「該不該」「能不能」），避免「要不要買」命中「不要買」
        cleaned = re.sub(
            r"(?:要不要|該不該|能不能|可不可以|適不適合|值不值得|行不行|好不好|願不願意|會不會|想不想)",
            "",
            user_message,
        )
        pure_info_phrases = ("只想知道", "只要看", "只需看", "先看目前", "單純查詢", "只是想問")
        if any(p in cleaned for p in pure_info_phrases):
            return True
        neg_pattern = (
            r"(?:並?不太?|不怎麼|沒太|沒什麼|沒|沒有|無|別|勿|切勿|暫不|先不|不曾|從不|絕不)"
            r"(?:打算|計劃|計畫|準備|想要|想|要|會|去|考慮)?"
            r"\s*(?:買進|買入|買|賣出|賣掉|減碼|減倉|賣|加碼|下單|開倉|做多|做空|進場|追價)"
        )
        if re.search(neg_pattern, cleaned):
            return True
        en_neg_pattern = (
            r"\b(?:don['’]?t|do\s+not|never|not|avoid|stop|skip|no)\s+"
            r"(?:want\s+to\s+|plan\s+to\s+|going\s+to\s+)?"
            r"(?:buy|buying|sell|selling|short|shorting|long|order|trade)\b"
        )
        return bool(re.search(en_neg_pattern, cleaned, re.IGNORECASE))

    @staticmethod
    def _detect_trade_side(user_message: str) -> Tuple[bool, str]:
        """偵測是否含交易動作與方向 (BUY/SELL)：
        1. 先排除「賣壓／賣盤／買盤」等市場名詞。
        2. 若句中同時出現多個買賣動詞（例如「想買 20 股 NVDA，之後漲了再賣」或「跌了先賣 50 股 NVDA，再買」），
           優先取『緊接具體股數』的那個動作動詞，避免不帶數量的補充語改變方向。
        """
        cleaned = re.sub(
            r"(?:賣壓|賣盤|賣方|賣家|賣氣|賣訊|買壓|買盤|買方|買家|買氣|買訊|超賣|超買)",
            "",
            user_message,
        ).replace(",", "")
        buy_pat = r"(?:買進|買入|加碼|做多|開倉|買|BUY)"
        sell_pat = r"(?:賣出|賣掉|減碼|減倉|做空|平倉|賣|SELL)"

        # 優先尋找直接帶數量的動作動詞（如「買 20 股」「賣 50 股」「減碼 30 股」）
        with_qty = list(
            re.finditer(
                rf"(?:({buy_pat})|({sell_pat}))\s*-?\d+(?:\.\d+)?",
                cleaned,
                re.IGNORECASE,
            )
        )
        if with_qty:
            chosen = with_qty[-1]
            return True, ("SELL" if chosen.group(2) else "BUY")

        combined = list(re.finditer(rf"({buy_pat})|({sell_pat})", cleaned, re.IGNORECASE))
        if not combined:
            has_other = any(k in cleaned for k in ("下單", "追"))
            return has_other, "BUY"
        last_m = combined[-1]
        side = "SELL" if last_m.group(2) else "BUY"
        return True, side

    @staticmethod
    def _extract_trade_quantity(user_message: str) -> Optional[float]:
        """從自然語言訊息中優先解析『委託股數』（保留負號以便攔截負股數輸入），避免誤抓現價或既有持股數。"""
        text = user_message.replace(",", "")
        # 1. 最優先：緊接在交易動作動詞後的數字（含負數與小數，如「買進 -20 股」「減碼 0.5 股」）
        verb_matches = re.findall(
            r"(?:買進|買入|買|賣出|賣掉|減碼|減倉|賣|加碼|做多|做空|開倉|平倉|BUY|SELL)\s*(-?\d+(?:\.\d+)?)\s*(?:股|張|shares?|shs?)?",
            text,
            re.IGNORECASE,
        )
        if verb_matches:
            return float(verb_matches[-1])
        # 2. 次優先：明確帶「股 / 張 / shares」單位，但排除「持有／持股／原有／現有」前綴
        hold_prefix = re.compile(r"(?:持有|持股|原有|現有|手上有|目前有|已有)\s*$")
        for m in re.finditer(r"(-?\d+(?:\.\d+)?)\s*(?:股|張|shares?|shs?)", text, re.IGNORECASE):
            prefix = text[max(0, m.start() - 6) : m.start()]
            if hold_prefix.search(prefix):
                continue
            return float(m.group(1))
        # 3. 最後才過濾掉明顯屬於價格、年份或百分比的數字
        price_prefix = re.compile(
            r"(?:現價|市價|價格|限價|停損價?|目標價|均價|成本價?|持有|持股|跌到?|漲到?|@|＠|\$|US\$)\s*$",
            re.IGNORECASE,
        )
        for m in re.finditer(r"-?\d+(?:\.\d+)?", text):
            prefix = text[max(0, m.start() - 8) : m.start()]
            suffix = text[m.end() : m.end() + 2]
            if price_prefix.search(prefix):
                continue
            if suffix.startswith(("%", "％", "倍", "年", "月", "日", "元")):
                continue
            return float(m.group(0))
        return None

    def _run_offline_smart_cro(self, user_message: str, executor: AgentToolExecutor) -> CopilotTurnResponse:
        msg_upper = user_message.upper()
        snap = json.loads(executor.execute("get_ibkr_account_snapshot", {}))
        acct = snap["account_summary"]

        detected_symbols: List[str] = []
        for known_sym in DEFAULT_ASSET_CATALOG.keys():
            if re.search(rf"(?<![A-Z0-9]){re.escape(known_sym)}(?![A-Z0-9])", msg_upper) or (
                "." in known_sym and known_sym.replace(".", "/") in msg_upper
            ):
                if known_sym not in detected_symbols:
                    detected_symbols.append(known_sym)
        if not detected_symbols:
            _non_ticker_tokens = {
                "IB", "IBKR", "USD", "TWD", "JPY", "EUR", "ATR", "SPY", "NLV", "SMA",
                "BUY", "SELL", "CPI", "FOMC", "PCE", "GDP", "NFP", "VIX", "DXY", "FED",
                "QT", "QE", "HY", "ETF", "FX", "TWS", "STP", "LMT", "MKT", "DON", "NOT",
                "DONT", "NEVER", "AVOID", "STOP", "SKIP", "NO", "DO", "TO", "WANT", "PLAN",
            }
            for m_sym in re.finditer(r"(?<![A-Z0-9])([A-Z]{1,5}\.[A-Z]{1,3}|[A-Z]{2,5})(?![A-Z0-9]|\.[A-Z])", msg_upper):
                tok = m_sym.group(1)
                if tok not in _non_ticker_tokens and tok not in detected_symbols:
                    detected_symbols.append(tok)
            if not detected_symbols and "SPY" in msg_upper and any(k in user_message for k in ["買", "賣", "減碼", "網格", "股"]):
                detected_symbols.append("SPY")
        detected_symbol: Optional[str] = detected_symbols[0] if len(detected_symbols) == 1 else (detected_symbols[0] if detected_symbols else None)

        verdict_badges = {
            "PASS": "🟢 綠燈放行",
            "WARNING": "🟡 黃燈警戒",
            "REJECT": "🔴 紅燈攔截",
            "UNAVAILABLE": "⚪ 資料不足停用",
        }

        _macro_keywords = (
            "總經", "經濟", "升息", "殖利率", "VIX", "vix", "美元指數", "DXY", "CPI", "通膨",
            "套利", "傳導", "2022", "2024", "財報", "會議", "FOMC", "日曆", "行程",
            "非農", "失業率", "利差", "信用", "縮表", "QT", "QE",
        )
        has_macro_kw = any(k in user_message for k in _macro_keywords)
        is_negated_or_info_only = self._is_negated_trade_intent(user_message)
        has_trade_verb, detected_side = self._detect_trade_side(user_message)
        detected_qty = self._extract_trade_quantity(user_message)
        # 若使用者同時提及總經事件與明確交易委託（例如「CPI 公布前買進 30 股 TSLA」），優先進入下單前守門員審查並附帶事件跳空提示
        has_affirmative_trade = (not is_negated_or_info_only) and has_trade_verb and (detected_qty is not None)

        # 情境 M：五大總經支柱、股市價格傳導與未來財報／會議日曆（僅在非明確下單指令時單獨觸發）
        if has_macro_kw and not has_affirmative_trade:
            macro_res = json.loads(executor.execute("get_macro_market_context", {}))
            ms = macro_res["macro_snapshot"]
            upcoming = macro_res.get("upcoming_events", [])
            if any(k in user_message for k in ["日圓", "套利", "2024"]):
                ev_key = "2024_yen_carry"
            elif any(k in user_message for k in ["CPI", "財報", "跳空", "FOMC"]):
                ev_key = "cpi_earnings_gap"
            elif "2020" in user_message:
                ev_key = "2020_liquidity_crunch"
            else:
                ev_key = "2022_fed_hike"
            stress = json.loads(executor.execute("run_portfolio_stress_test", {"macro_event_key": ev_key}))
            ev_info = stress.get("macro_event_applied", {})
            vix_t = f"{ms['vix']:.1f}" if ms.get("vix") is not None else "缺資料"
            us10y_t = f"{ms['us10y_yield_pct']:.2f}%" if ms.get("us10y_yield_pct") is not None else "缺資料"
            dxy_t = f"{ms['dxy_index']:.1f}" if ms.get("dxy_index") is not None else "缺資料"
            apr_t = f"{ms['ibkr_usd_margin_apr_est']:.2f}%" if ms.get("ibkr_usd_margin_apr_est") is not None else "未設定"
            cpi_t = f"{ms['cpi_yoy_pct']:.2f}%" if ms.get("cpi_yoy_pct") is not None else "缺資料"
            unemp_t = f"{ms['unemployment_rate_pct']:.1f}%" if ms.get("unemployment_rate_pct") is not None else "缺資料"
            spread_t = f"{ms['yield_spread_10y2y_pct']:+.2f}%" if ms.get("yield_spread_10y2y_pct") is not None else "缺資料"
            hy_t = f"{ms['hy_credit_spread_pct']:.2f}%" if ms.get("hy_credit_spread_pct") is not None else "缺資料"
            walcl_t = f"${ms['fed_balance_sheet_trillion']:.2f}T ({ms.get('fed_qt_qe_status', '')})" if ms.get("fed_balance_sheet_trillion") is not None else "缺資料"
            target_row = next(
                (r for r in stress["scenarios"] if r["scenario_label"] == stress["target_scenario_evaluated"]),
                stress["scenarios"][-1],
            )
            lines = [
                f"### 🌐 五大總經支柱與股市價格傳導分析（{ms.get('regime_label', '')}）",
                "",
                "| 總經指標 | 目前數值 | 資料來源 | 對股價與 IBKR 保證金之傳導路徑 |",
                "| :--- | :---: | :---: | :--- |",
                f"| **CPI 通膨年增率 / 融資利率** | `{cpi_t}` / `{apr_t}` | `{ms['data_sources'].get('cpi_yoy_pct', 'missing')}` / `{ms['data_sources'].get('fed_funds_rate_pct', 'missing')}` | 通膨與基準利率 → 成長股折現率與負美元年息成本 |",
                f"| **美國失業率 (UNRATE)** | `{unemp_t}` | `{ms['data_sources'].get('unemployment_rate_pct', 'missing')}` | 就業轉弱 → 景氣衰退定價與企業獲利下修 |",
                f"| **10Y 殖利率 / 10Y-2Y 利差** | `{us10y_t}` / `{spread_t}` | `{ms['data_sources'].get('us10y_yield_pct', 'missing')}` / `{ms['data_sources'].get('yield_spread_10y2y_pct', 'missing')}` | 殖利率倒掛警訊與無風險折現基準 |",
                f"| **高收益債信用利差 (HY)** | `{hy_t}` | `{ms['data_sources'].get('hy_credit_spread_pct', 'missing')}` | 信用利差擴大 → 資金撤離風險資產 |",
                f"| **VIX 恐慌指數 / 美元指數 DXY** | `{vix_t}` / `{dxy_t}` | `{ms['data_sources'].get('vix', 'missing')}` / `{ms['data_sources'].get('dxy_index', 'missing')}` | 隔夜跳空放大＋非美抵押現金折損 |",
                f"| **Fed 資產負債表 (WALCL)** | `{walcl_t}` | `{ms['data_sources'].get('fed_balance_sheet_trillion', 'missing')}` | 縮表 QT 收縮市場活水、高槓桿標的波動放大 |",
                "",
            ]
            if upcoming:
                lines.append("#### 📅 近期重點會議與持倉財報日曆（事件跳空風險預警）")
                for ev in upcoming[:6]:
                    held_tag = " 【目前持倉】" if ev.get("is_held_position") else ""
                    wd_str = f" {ev.get('weekday_zh', '')}" if ev.get("weekday_zh") else ""
                    lines.append(
                        f"- **`D-{ev.get('days_until', '?')}` ({ev['event_date']}{wd_str})** {ev['title']}{held_tag} — 預期跳空 `{ev['expected_gap_atr_mult']:.1f}x ATR`（{ev['impact_note']}）"
                    )
                lines.append("")
            lines.extend(
                [
                    f"#### 📉 對應歷史經濟事件試算：{ev_info.get('name', ev_key)}",
                    f"- **總經觸發因子**：{ev_info.get('macro_driver', '')}",
                    f"- **經濟面傳導鏈**：{ev_info.get('transmission_chain', '')}",
                    f"- **對目前帳戶之衝擊試算**（SPY `{ev_info.get('spy_shock_pct', 0):+.1f}%` / 保證金 `{ev_info.get('margin_hike_mult', 1):.2f}x` / 匯率 `-{ev_info.get('fx_shock_pct', 0):.0f}%`）：",
                    f"  - 壓力後預估淨值 (NLV)：`${target_row['projected_nlv']:,.0f}` ｜ 預估超額流動性：`${target_row['projected_excess_liquidity']:,.0f}`（Cushion `{target_row['projected_cushion_pct']:.1f}%`）",
                    f"  - 距離自訂 15% 門檻之流動性缺口：`${stress['liquidity_shortfall_usd']:,.0f}`",
                ]
            )
            for note in ms.get("transmission_notes", []):
                lines.append(f"- {note}")
            return CopilotTurnResponse(
                reply_markdown="\n".join(lines),
                provider_used="規則引擎（非 AI）",
                is_rule_engine=True,
                tool_calls_made=executor.audit_logs,
                staged_orders=executor.staged_orders,
            )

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
            badge = verdict_badges.get(res["verdict"], res["verdict"])
            beta_txt = f"{res['beta']:.2f}" if res.get("beta") is not None else "缺資料"
            lines = [
                f"### 🛡️ 網格流動性與破網停損審查報告：{sym}（{badge}）",
                "",
                "以下為價格逐格跌穿網格下界全數成交、並跌至破網停損價時之累積資金與超額流動性試算結果：",
                "",
                f"- **現價 / 日均波幅 ATR(14)**：`${res['current_price']:,.2f}` / `${res['atr_14']:,.2f}`（Beta `{beta_txt}`）",
                f"- **動態 ATR 網格區間**：`${res['lower_price']:,.2f}` ~ `${res['upper_price']:,.2f}`（共 `{res['grid_count']}` 格，單格間距 `${res['grid_step_usd']:,.2f}`）",
                f"- **破網硬停損價**：`${res['stop_loss_price']:,.2f}`",
                f"- **滿倉最大累積股數 / 總投入本金**：`{res['total_max_shares']:,.0f} 股` / `${res['total_capital_required_usd']:,.0f}`",
                f"- **跌至破網停損時剩餘超額流動性 (Excess Liquidity)**：`${res['worst_case_excess_liquidity_at_stop']:,.0f}`（Cushion `{res['worst_case_cushion_at_stop_pct']:.1f}%`）",
                f"- **破網最大總虧損**：`${res['total_loss_at_stop_usd']:,.0f}`（佔帳戶總淨值 `{res['total_loss_at_stop_pct_nlv']:.2f}%`）",
                f"- **依自訂門檻每格股數上限**：**`{res['safe_shares_per_grid']:,.0f} 股 / 格`**",
                "",
                "#### 關鍵風控結論",
            ]
            for n in res["notes"]:
                lines.append(f"- {n}")
            return CopilotTurnResponse(
                reply_markdown="\n".join(lines),
                provider_used="規則引擎（非 AI）",
                is_rule_engine=True,
                tool_calls_made=executor.audit_logs,
                staged_orders=executor.staged_orders,
            )

        # 情境 B：外匯保證金 / 跨幣別負美元診斷
        if any(k in user_message for k in ["外匯", "換匯", "匯率", "跨幣別", "負美元", "日圓", "台幣", "雙殺", "FX", "fx"]):
            fx_res = json.loads(executor.execute("analyze_fx_and_currency_liquidity", {}))
            badge = verdict_badges.get(fx_res["verdict"], fx_res["verdict"])
            hc_str = f"${fx_res['total_haircut_loss_usd']:,.0f}" if fx_res.get("total_haircut_loss_usd") is not None else "未設定"
            int_str = (
                f"${fx_res['estimated_annual_net_interest_usd']:,.0f} / 年（佔淨值 {fx_res['annual_interest_drag_pct_nlv']:.2f}%）"
                if fx_res.get("estimated_annual_net_interest_usd") is not None and fx_res.get("annual_interest_drag_pct_nlv") is not None
                else "未設定"
            )
            lines = [
                f"### 💱 跨幣別資金水位與外匯保證金診斷（{badge}）",
                "",
                f"- **非美正現金抵押總額**：`${fx_res['total_positive_collateral_usd']:,.0f}`（跨幣別 Haircut 折損：`{hc_str}`）",
                f"- **負美元融資借款 (Negative USD Cash)**：`-${fx_res['negative_usd_loan']:,.0f}`",
                f"- **預估全年淨利息收支**：`{int_str}`",
                f"- **股匯雙殺壓力測試 (-8% 美股 / -8% 非美匯率)**：超額流動性 `${fx_res['dual_shock_excess_liquidity']:,.0f}`（Cushion `{fx_res['dual_shock_cushion_pct']:.1f}%`）",
                "",
                "#### 跨幣別餘額與換匯平帳試算",
            ]
            for r in fx_res["conversion_recommendations"]:
                lines.append(f"- {r}")
            return CopilotTurnResponse(
                reply_markdown="\n".join(lines),
                provider_used="規則引擎（非 AI）",
                is_rule_engine=True,
                tool_calls_made=executor.audit_logs,
                staged_orders=executor.staged_orders,
            )

        # 情境 C：買進 / 賣出 / 加碼 -> 下單前風控守門員（架構級防呆：對話僅做試算與草稿，絕不自動送入待核准佇列！）
        if (not is_negated_or_info_only) and has_trade_verb:
            # 1. 多標的混合指令（如「賣掉 50 股 NVDA 換成買進 10 股 AAPL」）不猜配對，請使用者拆開試算
            if len(detected_symbols) >= 2:
                syms_txt = "、".join(detected_symbols)
                return CopilotTurnResponse(
                    reply_markdown=(
                        f"### ℹ️ 偵測到多檔標的（`{syms_txt}`），請分開輸入單一標的試算\n\n"
                        f"為避免買賣方向、股數與標的不小心錯配（例如把第一檔的標的配到第二檔的動作），系統不對單句多筆換倉指令自動拆單。\n\n"
                        f"- 請分兩次輸入，例如先輸入：`賣出 50 股 {detected_symbols[0]}`，再輸入：`買進 10 股 {detected_symbols[1]}`。"
                    ),
                    provider_used="規則引擎（非 AI）",
                    is_rule_engine=True,
                    tool_calls_made=executor.audit_logs,
                    staged_orders=[],
                    draft_orders=[],
                )
            # 2. 未提供英文標的代號（如「買進 20 股微軟」或「買進 10 股」）絕不預設猜成 NVDA，直接反問確認
            if not detected_symbol:
                return CopilotTurnResponse(
                    reply_markdown=(
                        "### ℹ️ 請提供明確的美股英文代號（Ticker）以進行風控試算\n\n"
                        "訊息中未偵測到明確的英文標的代號（系統不會自行猜測或預設成 NVDA）。\n\n"
                        "- 請附上代號重試，例如：`買進 20 股 MSFT`、`買進 10 股 NVDA` 或 `賣出 50 股 AAPL`。"
                    ),
                    provider_used="規則引擎（非 AI）",
                    is_rule_engine=True,
                    tool_calls_made=executor.audit_logs,
                    staged_orders=[],
                    draft_orders=[],
                )
            sym = detected_symbol
            side = detected_side
            side_zh = "買進" if side == "BUY" else "賣出"
            if detected_qty is not None and detected_qty < 0:
                return CopilotTurnResponse(
                    reply_markdown=(
                        f"### ⚠️ 委託股數不得為負數（偵測到 `{self._fmt_qty(detected_qty)} 股`）\n\n"
                        f"系統已攔截負數數量，避免將負號忽略而誤算成正數委託。\n\n"
                        f"- 請輸入大於 0 的股數，例如：`買進 20 股 {sym}` 或 `賣出 20 股 {sym}`。"
                    ),
                    provider_used="規則引擎（非 AI）",
                    is_rule_engine=True,
                    tool_calls_made=executor.audit_logs,
                    staged_orders=[],
                    draft_orders=[],
                )
            if detected_qty is None or detected_qty <= 0:
                return CopilotTurnResponse(
                    reply_markdown=(
                        f"### ℹ️ 請提供明確委託數量以進行下單前檢核\n\n"
                        f"偵測到你想評估 `{side_zh} ({side}) {sym}`，但訊息中未指定股數（系統不自行捏造預設股數或建立待核准委託單）。\n\n"
                        f"- 請補充數量，例如：`買進 100 股 {sym}` 或 `賣出 50 股 {sym}`。\n"
                        f"- 若只想查詢目前帳戶槓桿與超額流動性，可直接問「目前帳戶槓桿多少」。"
                    ),
                    provider_used="規則引擎（非 AI）",
                    is_rule_engine=True,
                    tool_calls_made=executor.audit_logs,
                    staged_orders=[],
                    draft_orders=[],
                )
            qty = detected_qty
            check = json.loads(
                executor.execute("evaluate_pretrade_order", {"symbol": sym, "side": side, "quantity": qty})
            )
            badge = verdict_badges.get(check["verdict"], check["verdict"])

            safe_q = check.get("max_safe_quantity")
            stage_qty: float = 0.0
            if check["verdict"] not in ("UNAVAILABLE", "REJECT") and check.get("submit_allowed"):
                if check["verdict"] == "PASS":
                    stage_qty = qty
                elif safe_q is not None and safe_q > 0:
                    stage_qty = min(qty, float(safe_q))

            staged_stop = check.get("suggested_stop_loss") if side == "BUY" else None
            draft_list: List[OrderProposal] = []
            if stage_qty > 0 and check.get("reference_price"):
                was_trimmed = stage_qty < qty
                stop_note = f"並附帶 2x ATR 停損 (${staged_stop:,.2f})" if staged_stop else "（減倉／賣出單未附帶獨立停損）"
                qty_note = f"已由 {qty:g} 股縮減至安全上限 {stage_qty:g} 股" if was_trimmed else f"依輸入數量 {stage_qty:g} 股"
                executor.execute(
                    "stage_order_for_approval",
                    {
                        "symbol": sym,
                        "side": side,
                        "quantity": stage_qty,
                        "limit_price": check["reference_price"],
                        "stop_loss_price": staged_stop,
                        "rationale": f"經守門員審核 ({check['verdict']})，{qty_note}{stop_note}。",
                    },
                )
                draft_list = list(executor.staged_orders)

            beta_str = f"{check['symbol_beta']:.2f}" if check.get("symbol_beta") is not None else "無法評估"
            atr_str = (
                f"${check['symbol_atr_14']:,.2f} ({check['symbol_atr_pct']:.2f}%)"
                if check.get("symbol_atr_14") is not None and check.get("symbol_atr_pct") is not None
                else "無法評估"
            )
            slip_str = f"{check['estimated_slippage_bps']:.1f} bps" if check.get("estimated_slippage_bps") is not None else "無法評估"
            stop_str = (
                f"${check['suggested_stop_loss']:,.2f}（單筆折損 ${check['stop_loss_risk_usd']:,.0f}，佔 NLV {check['stop_loss_risk_pct_nlv']:.2f}%）"
                if check.get("suggested_stop_loss") is not None and check.get("stop_loss_risk_usd") is not None
                else "無法評估"
            )
            safe_q_str = self._fmt_qty(float(safe_q)) if safe_q is not None else "無法評估"
            qty_str = self._fmt_qty(qty)

            lines = [
                f"### 🚦 下單前風控守門員試算：{side} {qty_str} {sym} ➔ {badge}",
                "",
                f"> 🔎 **我理解的是：`{side_zh} ({side})` ／ `{sym}` ／ `{qty_str} 股`**（對話僅供風控試算，**不會自動建立待核准委託**；若方向或股數理解有誤請直接重述，確認無誤後再按下方「加入待核准」）。",
                "",
                "| 指標項目 | 下單前 | 下單後預估 | 門檻說明 |",
                "| :--- | :---: | :---: | :---: |",
                f"| **超額流動性 (Excess Liquidity)** | `${check['pre_excess_liquidity']:,.0f}` | `${check['post_excess_liquidity']:,.0f}` | `> $0` (IBKR 強平線) |",
                f"| **IB Cushion 緩衝率** | `{check['pre_cushion_pct']:.1f}%` | `{check['post_cushion_pct']:.1f}%` | `>= 15.0%` (自訂綠燈) |",
                f"| **等效維持率 (ELV÷MMR)** | `{check['pre_effective_margin_pct']:.1f}%` | `{check['post_effective_margin_pct']:.1f}%` | 本專案自訂指標 |",
                f"| **Beta 風險調整後槓桿** | `{check['pre_beta_leverage']:.2f}x` | `{check['post_beta_leverage']:.2f}x` | `<= 2.20x` (自訂上限) |",
                "",
                f"- **報價來源與狀態**：`{check.get('quote_label', '未知')}`",
                f"- **標的風險與市場流動性**：Beta `{beta_str}` ｜ ATR(14) `{atr_str}` ｜ 流動性評級 `{check['market_liquidity_grade']}`（預估滑價 `{slip_str}`）",
                f"- **2x ATR 公式換算停損價**：`{stop_str}`",
                f"- **依自訂門檻計算上限**：**`{safe_q_str}`**",
                "",
                "#### 門檻檢核明細",
            ]
            for r in check["reasons"] + check["recommendations"]:
                lines.append(f"- {r}")
            if has_macro_kw:
                macro_res = json.loads(executor.execute("get_macro_market_context", {}))
                upcoming = macro_res.get("upcoming_events", [])
                lines.append("")
                lines.append("#### 📅 總經／事件跳空風險補充")
                lines.append(
                    f"- 目前總經環境判讀：`{macro_res.get('macro_snapshot', {}).get('regime_label', '未定')}`；重大數據／財報公布前後可能出現 3.5x–4.5x ATR 隔夜跳空，停損單實際成交價可能產生顯著滑價。"
                )
                for ev in upcoming[:2]:
                    wd_str = f" {ev.get('weekday_zh', '')}" if ev.get("weekday_zh") else ""
                    lines.append(
                        f"- 近期事件：**`D-{ev.get('days_until', '?')}` ({ev['event_date']}{wd_str})** {ev['title']}（預期跳空 `{ev['expected_gap_atr_mult']:.1f}x ATR`）"
                    )
            if draft_list:
                so = draft_list[-1]
                adj_label = "調整後草稿" if so.quantity < qty else "試算草稿"
                lines.append(
                    f"\n📋 已產出{adj_label}（`{side_zh} {self._fmt_qty(so.quantity)} 股 {sym}` ＠ `${so.limit_price or 0:,.2f}`）。**尚未加入待核准佇列**，請核對上述方向與股數無誤後，點擊下方按鈕加入待核准委託。"
                )
            return CopilotTurnResponse(
                reply_markdown="\n".join(lines),
                provider_used="規則引擎（非 AI）",
                is_rule_engine=True,
                tool_calls_made=executor.audit_logs,
                staged_orders=[],
                draft_orders=draft_list,
            )

        # 情境 D：全帳戶流動性健檢 + 壓力測試減倉建議
        stress = json.loads(executor.execute("run_portfolio_stress_test", {}))
        fx_res = json.loads(executor.execute("analyze_fx_and_currency_liquidity", {}))
        cushion_pct = acct["cushion"] * 100.0
        health_icon = "🟢" if cushion_pct >= 15 else ("🟡" if cushion_pct >= 10 else "🔴")

        dist_acct_txt = (
            f"多頭簡化模型下距離自動平倉可承受 SPY 下跌 `{acct['distance_to_liquidation_pct']:.1f}%`"
            if acct.get("distance_to_liquidation_pct") is not None
            else "含空頭或負向部位，超出多頭破線距離簡化模型"
        )
        lines = [
            f"### 📊 IBKR 帳戶資金流動性全方位健檢報告（{health_icon} Cushion `{cushion_pct:.1f}%`）",
            "",
            f"- **淨清算價值 (NLV)**：`${acct['net_liquidation']:,.0f}` ｜ **維持保證金 (MMR)**：`${acct['maint_margin_req']:,.0f}`（來源：`{acct.get('maint_margin_source', 'demo')}`）",
            f"- **超額流動性 (Excess Liquidity)**：**`${acct['excess_liquidity']:,.0f}`**（{dist_acct_txt}）",
            f"- **原始總槓桿 vs. 多頭 Beta 加權槓桿**：`{acct['gross_leverage']:.2f}x` vs. **`{acct['beta_weighted_leverage']:+.2f}x`**（Beta 涵蓋率 `{acct.get('beta_coverage_pct', 100.0):.1f}%`）",
            f"- **未設定停損價之持倉數**：`{acct['unprotected_positions_count']} 檔`",
            "",
            "#### 🌪️ 持倉壓力測試與減倉試算排序",
        ]
        for note in stress["summary_notes"]:
            lines.append(f"- {note}")
        if stress["deleveraging_plan"]:
            lines.append("")
            lines.append("| 優先序 | 標的 | 試算減碼股數 | 釋放保證金 | 壓力下提升流動性 | 公式排序依據 |")
            lines.append("| :---: | :---: | :---: | :---: | :---: | :--- |")
            for act in stress["deleveraging_plan"]:
                lines.append(
                    f"| #{act['priority_rank']} | **{act['symbol']}** | `{act['suggested_sell_qty']:,.0f}` | "
                    f"`${act['margin_released_usd']:,.0f}` | `+${act['excess_liquidity_gained_usd']:,.0f}` | {act['reason']} |"
                )

        if fx_res["negative_usd_loan"] > 1000 and fx_res["conversion_recommendations"]:
            lines.append("\n#### 💱 跨幣別資金水位試算")
            lines.append(f"- {fx_res['conversion_recommendations'][0]}")

        return CopilotTurnResponse(
            reply_markdown="\n".join(lines),
            provider_used="規則引擎（非 AI）",
            is_rule_engine=True,
            tool_calls_made=executor.audit_logs,
            staged_orders=executor.staged_orders,
        )
