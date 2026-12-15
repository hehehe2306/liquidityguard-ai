"""LiquidityGuard AI — IBKR Account Liquidity-Centric Risk & Trading Copilot Dashboard."""

from __future__ import annotations

import builtins
from datetime import datetime, timezone
import html
import importlib
import os
import re
import sys
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
import plotly.graph_objects as go
import streamlit as st

APP_SCHEMA_VERSION = "2026.12.15.v17"
_SUBMODULES_IN_ORDER = (
    "core.models",
    "core.broker_base",
    "core.market_data",
    "core.macro_context",
    "core.alert_monitor",
    "core.ib_mock_adapter",
    "core.ib_live_adapter",
    "core.risk_engine",
    "core.grid_simulator",
    "core.stress_tester",
    "core.fx_manager",
    "agent.prompts",
    "agent.tools",
    "agent.copilot",
)
if getattr(builtins, "_LG_SCHEMA_VER", None) != APP_SCHEMA_VERSION:
    for _mod_name in _SUBMODULES_IN_ORDER:
        if _mod_name in sys.modules:
            try:
                importlib.reload(sys.modules[_mod_name])
            except Exception:
                pass
    setattr(builtins, "_LG_SCHEMA_VER", APP_SCHEMA_VERSION)

from agent.copilot import (
    LiquidityGuardCopilot,
    SUPPORTED_CLAUDE_MODELS,
    SUPPORTED_GEMINI_MODELS,
    check_provider_models,
)
from core.alert_monitor import (
    AlertConfig,
    evaluate_account_alerts,
    format_alert_message,
    is_us_market_open,
    send_alert_notification,
)
from core.fx_manager import FxLiquidityManager
from core.grid_simulator import GridMarginSimulator
from core.ib_live_adapter import LiveIBAdapter
from core.ib_mock_adapter import MockIBAdapter, SAMPLE_PORTFOLIO_CSV, SCENARIO_DESCRIPTIONS
from core.macro_context import HISTORICAL_MACRO_EVENTS, MAJOR_AI_EARNINGS_SYMBOLS, MacroContextProvider
from core.market_data import DEFAULT_ASSET_CATALOG, MarketDataProvider
from core.models import OrderProposal, OrderSide, OrderType, RiskVerdict, source_label
from core.risk_engine import (
    PreTradeRiskGatekeeper,
    check_limit_price_collar,
    evaluate_quote_gate,
    verify_order_before_execution,
)
from core.stress_tester import PortfolioStressTester

load_dotenv()

st.set_page_config(
    page_title="LiquidityGuard AI | IBKR 帳戶流動性核心風控戰情室",
    page_icon="🛡️",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    .block-container {
        padding-top: 3.6rem !important;
        padding-bottom: 2.2rem !important;
        padding-left: 2rem !important;
        padding-right: 2rem !important;
        max-width: 100% !important;
    }
    .hero-bar {
        display: flex;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 12px;
        margin-bottom: 0.75rem;
    }
    .hero-title {
        font-size: 1.48rem;
        font-weight: 700;
        color: #f8fafc;
        margin: 0;
        line-height: 1.35;
    }
    .hero-badge {
        background: #1e293b;
        border: 1px solid #38bdf8;
        color: #e0f2fe;
        padding: 5px 14px;
        border-radius: 999px;
        font-size: 0.82rem;
        font-weight: 600;
        white-space: nowrap;
    }
    .verdict-pass { background: rgba(16, 185, 129, 0.15); border-left: 5px solid #10b981; padding: 0.85rem 1.1rem; border-radius: 6px; }
    .verdict-warn { background: rgba(245, 158, 11, 0.15); border-left: 5px solid #f59e0b; padding: 0.85rem 1.1rem; border-radius: 6px; }
    .verdict-reject { background: rgba(239, 68, 68, 0.18); border-left: 5px solid #ef4444; padding: 0.85rem 1.1rem; border-radius: 6px; }
    .verdict-unavail { background: rgba(148, 163, 184, 0.15); border-left: 5px solid #94a3b8; padding: 0.85rem 1.1rem; border-radius: 6px; }
    .philosophy-banner {
        background: linear-gradient(90deg, rgba(14,116,144,0.28) 0%, rgba(30,41,59,0.55) 100%);
        border: 1px solid rgba(56, 189, 248, 0.35);
        padding: 0.7rem 1.05rem;
        border-radius: 8px;
        margin-bottom: 0.9rem;
        font-size: 0.88rem;
        line-height: 1.55;
    }
    .kpi-grid {
        display: grid;
        grid-template-columns: repeat(6, minmax(0, 1fr));
        gap: 10px;
        margin-bottom: 1rem;
    }
    @media (max-width: 1320px) {
        .kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    }
    @media (max-width: 720px) {
        .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .kpi-card {
        background: #131c2e;
        border: 1px solid #1e293b;
        border-radius: 10px;
        padding: 11px 13px;
        display: flex;
        flex-direction: column;
        justify-content: space-between;
    }
    .kpi-label { font-size: 0.78rem; color: #94a3b8; margin-bottom: 4px; font-weight: 500; }
    .kpi-val { font-size: 1.42rem; font-weight: 700; color: #f8fafc; line-height: 1.25; margin-bottom: 6px; }
    .kpi-val-muted { font-size: 1.42rem; font-weight: 700; color: #94a3b8; line-height: 1.25; margin-bottom: 6px; }
    .kpi-sub {
        display: inline-block;
        font-size: 0.74rem;
        padding: 2px 8px;
        border-radius: 999px;
        width: fit-content;
        max-width: 100%;
        white-space: normal;
        line-height: 1.3;
    }
    .sub-neutral { background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }
    .sub-good { background: rgba(16, 185, 129, 0.18); color: #34d399; }
    .sub-warn { background: rgba(245, 158, 11, 0.20); color: #fbbf24; }
    .sub-bad { background: rgba(239, 68, 68, 0.22); color: #f87171; }
    .fin-table-wrap { overflow-x: auto; border: 1px solid #1e293b; border-radius: 8px; margin-bottom: 0.5rem; }
    .fin-table { width: 100%; border-collapse: collapse; font-size: 0.80rem; background: #0f172a; }
    .fin-table th { background: #1e293b; color: #38bdf8; text-align: left; padding: 6px 6px; border-bottom: 1px solid #334155; white-space: normal; line-height: 1.25; }
    .fin-table td { padding: 5px 6px; border-bottom: 1px solid #1e293b; color: #e2e8f0; white-space: nowrap; }
    .fin-table tr:hover td { background: rgba(56, 189, 248, 0.08); }
    </style>
    """,
    unsafe_allow_html=True,
)


def render_fin_table(rows: List[Dict[str, Any]]) -> None:
    """渲染深色金融報表（純原生 HTML，長文字自動換行防水平跑版，免除 pandas DLL 依賴）"""
    if not rows:
        return
    headers = list(rows[0].keys())
    th_html = "".join(f"<th>{html.escape(str(h))}</th>" for h in headers)
    body_rows = []
    for r in rows:
        tds_parts = []
        for h in headers:
            val_str = str(r[h])
            if len(val_str) > 26:
                tds_parts.append(
                    f"<td style='white-space:normal; min-width:200px; max-width:360px; line-height:1.45;'>{html.escape(val_str)}</td>"
                )
            else:
                tds_parts.append(f"<td>{html.escape(val_str)}</td>")
        body_rows.append(f"<tr>{''.join(tds_parts)}</tr>")
    table_html = f"<div class='fin-table-wrap'><table class='fin-table'><thead><tr>{th_html}</tr></thead><tbody>{''.join(body_rows)}</tbody></table></div>"
    st.markdown(table_html, unsafe_allow_html=True)


def init_state() -> None:
    schema_mismatch = st.session_state.get("app_schema_version") != APP_SCHEMA_VERSION
    if schema_mismatch:
        prev_data_mode = getattr(st.session_state.get("market_data"), "data_mode", "demo")
        prev_scen = getattr(
            st.session_state.get("mock_broker"),
            "scenario_key",
            os.getenv("DEMO_DEFAULT_SCENARIO", "scenario_a_balanced"),
        )
        old_lb = st.session_state.get("live_broker")
        prev_host = getattr(old_lb, "host", os.getenv("IB_HOST", "127.0.0.1"))
        prev_port = int(getattr(old_lb, "port", int(os.getenv("IB_PORT", "7497"))))
        prev_cid = int(getattr(old_lb, "client_id", int(os.getenv("IB_CLIENT_ID", "18"))))
        if old_lb is not None and getattr(old_lb, "is_connected", False):
            try:
                old_lb.disconnect()
            except Exception:
                pass
        st.session_state.market_data = MarketDataProvider(data_mode=prev_data_mode)
        st.session_state.macro_provider = MacroContextProvider()
        st.session_state.mock_broker = MockIBAdapter(st.session_state.market_data, scenario_key=prev_scen)
        st.session_state.live_broker = LiveIBAdapter(
            st.session_state.market_data,
            host=prev_host,
            port=prev_port,
            client_id=prev_cid,
        )
        st.session_state.app_schema_version = APP_SCHEMA_VERSION

    if "market_data" not in st.session_state or not hasattr(st.session_state.market_data, "data_mode"):
        st.session_state.market_data = MarketDataProvider(data_mode="demo")
    if "macro_provider" not in st.session_state or not hasattr(st.session_state.macro_provider, "parse_fred_walcl_csv"):
        st.session_state.macro_provider = MacroContextProvider()
    if "mock_broker" not in st.session_state or not hasattr(st.session_state.mock_broker, "cancel_order"):
        st.session_state.mock_broker = MockIBAdapter(
            st.session_state.market_data,
            scenario_key=os.getenv("DEMO_DEFAULT_SCENARIO", "scenario_a_balanced"),
        )
    if "live_broker" not in st.session_state or not hasattr(st.session_state.live_broker, "cancel_order"):
        st.session_state.live_broker = LiveIBAdapter(
            st.session_state.market_data,
            host=os.getenv("IB_HOST", "127.0.0.1"),
            port=int(os.getenv("IB_PORT", "7497")),
            client_id=int(os.getenv("IB_CLIENT_ID", "18")),
        )
    if "ib_mode" not in st.session_state:
        st.session_state.ib_mode = os.getenv("IB_MODE", "mock")
    if "verified_models" not in st.session_state:
        st.session_state.verified_models = {}
    if "model_check_msg" not in st.session_state:
        st.session_state.model_check_msg = ""
    if "chat_messages" not in st.session_state:
        st.session_state.chat_messages = [
            {
                "role": "assistant",
                "content": (
                    "你好，我是 **LiquidityGuard AI 帳戶流動性風控助理**。\n\n"
                    "本系統不將短線價格漲跌加速度納入計算，而是依據工具回傳的 **IBKR 超額流動性 (Excess Liquidity)**、"
                    "**風險係數 (Beta & ATR)**、**市場流動性 (ADV)** 與 **破網停損壓力** 進行量化條件試算，並標示每一筆數據的來源。\n\n"
                    "可點選上方的**展示快捷指令**，或輸入交易參數（例如：`買進 300 股 TSLA`、`評估 NVDA 網格`、`檢查外匯負美元水位`）。"
                ),
                "provider": "System Ready",
                "tools": [],
            }
        ]
    if "pending_orders" not in st.session_state:
        st.session_state.pending_orders = []
    if "gemini_prev_id" not in st.session_state:
        st.session_state.gemini_prev_id = None


def _detect_cloud_demo_mode() -> bool:
    """偵測是否執行於雲端公開展示環境（Streamlit Community Cloud 或 CLOUD_DEMO_MODE=true）。"""
    flag = os.getenv("CLOUD_DEMO_MODE", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return os.path.exists("/mount/src") or bool(os.getenv("STREAMLIT_SHARING_MODE"))


def _get_secret_or_env(key: str) -> str:
    """優先讀取環境變數，若無則安全讀取 Streamlit Cloud Secrets（無 secrets.toml 時不報錯）。"""
    val = os.getenv(key, "")
    if val:
        return val
    try:
        return str(st.secrets.get(key, ""))
    except Exception:
        return ""


IS_CLOUD_DEMO = _detect_cloud_demo_mode()

init_state()


def get_active_broker():
    if (not IS_CLOUD_DEMO) and st.session_state.ib_mode == "live" and st.session_state.live_broker.is_connected:
        return st.session_state.live_broker
    return st.session_state.mock_broker


# ----------------------------------------------------------------------
# 左側控制欄：1. 帳本來源  2. 風險與行情資料來源（示範 / 聯網 / 自訂）  3. AI 模型
# ----------------------------------------------------------------------
market_data: MarketDataProvider = st.session_state.market_data

with st.sidebar:
    st.markdown("## 🛡️ LiquidityGuard AI")
    st.caption("以帳戶資金流動性為核心之 IBKR 風險檢核與輔助系統")
    st.divider()

    st.markdown("### 1️⃣ 盈透證券 (IBKR) 帳本模式")
    if IS_CLOUD_DEMO:
        mode_choice = "mock"
        st.session_state.ib_mode = "mock"
        st.caption("☁️ **雲端公開體驗版**：採用內建模擬帳本（真實 TWS `127.0.0.1` 串接限本機環境使用）。")
    else:
        mode_choice = st.radio(
            "選擇帳本來源",
            options=["mock", "live"],
            format_func=lambda x: "🧪 內建模擬帳本 (雲端公開展示 / 離線)" if x == "mock" else "🔌 真實串接 IB TWS / Gateway (本機)",
            index=0 if st.session_state.ib_mode == "mock" else 1,
        )
        st.session_state.ib_mode = mode_choice

    if mode_choice == "mock":
        selected_scen = st.selectbox(
            "🎭 切換模擬操盤劇本",
            options=list(SCENARIO_DESCRIPTIONS.keys()),
            format_func=lambda k: SCENARIO_DESCRIPTIONS[k].split("：")[0],
            index=list(SCENARIO_DESCRIPTIONS.keys()).index(st.session_state.mock_broker.scenario_key),
        )
        st.caption(SCENARIO_DESCRIPTIONS[selected_scen].split("：")[1])
        if selected_scen != st.session_state.mock_broker.scenario_key:
            st.session_state.mock_broker.load_scenario(selected_scen)
            st.session_state.pending_orders = []
            st.session_state.gemini_prev_id = None
            st.session_state.chat_messages = [
                {
                    "role": "assistant",
                    "content": f"已切換至 **{SCENARIO_DESCRIPTIONS[selected_scen].split('：')[0]}**，舊帳戶對話已清空。請輸入你的交易想法或點選上方快捷測試。",
                    "provider": "系統提示",
                    "tools": [],
                }
            ]
            st.rerun()
        if st.button("🔄 重置此模擬劇本", width="stretch"):
            scen_to_reset = "scenario_a_balanced" if selected_scen == "custom_csv" else selected_scen
            st.session_state.mock_broker.load_scenario(scen_to_reset)
            st.session_state.pending_orders = []
            st.session_state.gemini_prev_id = None
            st.session_state.chat_messages = [
                {
                    "role": "assistant",
                    "content": f"已重置 **{SCENARIO_DESCRIPTIONS[scen_to_reset].split('：')[0]}**，待核准委託與舊對話已一併清空。請輸入你的交易想法或點選上方快捷測試。",
                    "provider": "系統提示",
                    "tools": [],
                }
            ]
            st.rerun()

        with st.expander("📂 匯入自有持倉 CSV（支援 IBKR 報表）", expanded=False):
            st.caption("免開 TWS 即可上傳標準 CSV 或 IBKR Activity Statement（`Open Positions`），自動載入持倉與現金。")
            st.download_button(
                "📥 下載標準 CSV 範本",
                data=SAMPLE_PORTFOLIO_CSV.encode("utf-8-sig"),
                file_name="liquidityguard_portfolio_template.csv",
                mime="text/csv",
                width="stretch",
            )
            uploaded_csv = st.file_uploader("選擇持倉 CSV 檔案", type=["csv"], key="portfolio_csv_uploader")
            csv_default_usd = st.number_input(
                "預設美元現金（若 CSV 無現金列時採用）",
                value=50_000.0,
                step=5_000.0,
                key="csv_default_usd",
            )
            if uploaded_csv is not None and st.button("📤 套用 CSV 持倉至戰情室", type="primary", width="stretch"):
                try:
                    raw_csv_text = uploaded_csv.getvalue().decode("utf-8-sig", errors="replace")
                    imp_info = st.session_state.mock_broker.load_csv_portfolio(
                        raw_csv_text, default_usd_cash=float(csv_default_usd)
                    )
                    st.session_state.pending_orders = []
                    st.session_state.gemini_prev_id = None
                    imp_warnings = imp_info.get("warnings") or []
                    warn_md = ""
                    if imp_warnings:
                        warn_md = "\n\n⚠️ **匯入提醒**：\n" + "\n".join(f"- {w}" for w in imp_warnings)
                    st.session_state.csv_import_warnings = imp_warnings
                    st.session_state.chat_messages = [
                        {
                            "role": "assistant",
                            "content": f"已匯入 **{imp_info['format']}**（{imp_info['positions_count']} 檔持倉），舊帳戶對話已清空。請輸入風控問題或點選上方快捷測試。{warn_md}",
                            "provider": "系統提示",
                            "tools": [],
                        }
                    ]
                    st.toast(
                        f"已載入 {imp_info['format']}：{imp_info['positions_count']} 檔持倉、{imp_info['currencies_count']} 種幣別現金",
                        icon="📂",
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"CSV 解析失敗：{exc}")
    else:
        ib_host = st.text_input("TWS / Gateway Host", value=st.session_state.live_broker.host)
        c_p1, c_p2 = st.columns(2)
        ib_port = c_p1.number_input("Port (Paper=7497)", value=int(st.session_state.live_broker.port), step=1)
        ib_cid = c_p2.number_input("Client ID", value=int(st.session_state.live_broker.client_id), step=1)
        st.session_state.live_broker.host = ib_host
        st.session_state.live_broker.port = int(ib_port)
        st.session_state.live_broker.client_id = int(ib_cid)

        if not st.session_state.live_broker.is_connected:
            if st.button("🔌 連線至 IBKR TWS / Gateway", type="primary", width="stretch"):
                ok, msg = st.session_state.live_broker.connect()
                if ok:
                    st.session_state.pending_orders = []
                    st.session_state.gemini_prev_id = None
                    st.session_state.chat_messages = [
                        {
                            "role": "assistant",
                            "content": f"已連線至 **Live IBKR TWS ({st.session_state.live_broker.current_account_id})**，舊帳戶對話已清空。",
                            "provider": "系統提示",
                            "tools": [],
                        }
                    ]
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)
            st.info("尚未連線時，畫面暫以模擬帳本預覽；連線成功後即自動切換為真實 TWS 帳戶。")
        else:
            acct_now = st.session_state.live_broker.current_account_id
            if acct_now.upper().startswith("D"):
                st.success(f"🟢 已連線模擬帳戶 `{acct_now}` ({ib_host}:{ib_port})")
            else:
                st.warning(f"🔒 已連線真實帳戶 `{acct_now}` — 所有送單與換匯按鈕已自動鎖定保護")
            if st.button("中斷連線", width="stretch"):
                st.session_state.live_broker.disconnect()
                st.rerun()

    st.divider()
    st.markdown("### 2️⃣ 風險係數與行情來源")
    data_mode_opts = ["demo", "custom"] if IS_CLOUD_DEMO else ["demo", "live", "custom"]
    if market_data.data_mode not in data_mode_opts:
        market_data.data_mode = "demo"
    data_mode_sel = st.radio(
        "選擇風險參數模式",
        options=data_mode_opts,
        format_func=lambda m: {
            "demo": "📦 內建示範資料 (雲端公開展示適用)",
            "live": "🌐 本機聯網計算 (Yahoo 還原價 + 波動度比)",
            "custom": "✏️ 手動自訂參數 (自由設定標的與外幣)",
        }[m],
        index=data_mode_opts.index(market_data.data_mode),
        help="雲端公開展示使用『內建示範資料』或『手動自訂參數』；『本機聯網計算』限本機 127.0.0.1 執行。",
    )
    if IS_CLOUD_DEMO:
        st.caption("☁️ 雲端版開放示範資料與手動自訂參數（Yahoo 聯網計算限本機執行）。")
    if data_mode_sel != market_data.data_mode:
        market_data.data_mode = data_mode_sel
        st.rerun()

    cons_beta_val = st.slider(
        "缺資料時之自訂保守 Beta（不足 20 日線時採用）",
        min_value=1.0,
        max_value=4.0,
        value=float(market_data.default_conservative_beta),
        step=0.1,
        help="當標的連 20 個交易日的日線都拿不到、無法計算波動度比上界 σ_i/σ_SPY 時，壓力測試保守端採用此自訂假設值。",
    )
    market_data.default_conservative_beta = cons_beta_val

    with st.expander("✏️ 新增／覆寫自訂標的與外幣參數", expanded=(data_mode_sel == "custom")):
        if st.button("📥 載入內建清單作為自訂底稿", width="stretch"):
            market_data.seed_custom_from_demo()
            st.toast("已載入示範清單至自訂表，可直接修改任意標的！", icon="✅")
            st.rerun()

        c_sym = st.text_input("標的代號（如 NVDA, RDDT, USD.JPY）", value="NVDA").strip().upper().replace("/", ".")
        existing_c = market_data.custom_profiles.get(c_sym) or DEFAULT_ASSET_CATALOG.get(c_sym)
        cc1, cc2 = st.columns(2)
        c_px = cc1.number_input("自訂價格 ($)", min_value=0.0, value=float(existing_c.price or 100.0) if existing_c else 100.0, step=1.0)
        c_beta = cc2.number_input("自訂 Beta (0=未填)", min_value=0.0, value=float(existing_c.beta or 0.0) if existing_c else 1.2, step=0.05)
        cc3, cc4 = st.columns(2)
        c_atr = cc3.number_input("自訂 ATR(14) ($)", min_value=0.0, value=float(existing_c.atr_14 or 0.0) if existing_c else 3.5, step=0.1)
        c_adv_m = cc4.number_input("日均量 ($百萬)", min_value=0.0, value=float((existing_c.adv_usd or 0.0) / 1e6) if existing_c else 500.0, step=10.0)
        cc5, cc6 = st.columns(2)
        c_sp = cc5.number_input("買賣價差 (bps)", min_value=0.0, value=float(existing_c.spread_bps or 1.5) if existing_c else 2.0, step=0.5)
        c_mmr = cc6.number_input("假設維持保證金率", min_value=0.01, max_value=1.0, value=float(existing_c.maint_margin_rate) if existing_c else 0.25, step=0.05)

        b_save1, b_save2 = st.columns(2)
        if b_save1.button("💾 儲存標的參數", width="stretch"):
            market_data.set_custom_profile(
                symbol=c_sym,
                price=c_px if c_px > 0 else None,
                beta=c_beta if c_beta > 0 else None,
                atr_14=c_atr if c_atr > 0 else None,
                adv_usd=(c_adv_m * 1e6) if c_adv_m > 0 else None,
                spread_bps=c_sp,
                init_margin_rate=max(c_mmr, existing_c.init_margin_rate if existing_c else c_mmr),
                maint_margin_rate=c_mmr,
            )
            st.toast(f"已儲存 {c_sym} 自訂參數（來源標記：自訂）", icon="💾")
            st.rerun()
        if c_sym in market_data.custom_profiles and b_save2.button("🗑️ 移除此自訂", width="stretch"):
            market_data.remove_custom_profile(c_sym)
            st.rerun()

        st.markdown("---")
        st.caption("💱 **自訂外幣匯率／折減率 (Haircut)／年利率**（供真實模式或自訂試算使用）")
        fx_ccy = st.selectbox("設定幣別", options=["TWD", "JPY", "EUR", "HKD", "USD"])
        cur_fx_cfg = market_data.get_custom_fx_params(fx_ccy)
        fc1, fc2 = st.columns(2)
        fx_r_in = fc1.number_input(
            "兌 USD 匯率 (0=不覆寫)",
            min_value=0.0,
            value=float(cur_fx_cfg.get("fx_rate_to_usd") or 0.0),
            format="%.5f",
        )
        fx_hc_in = fc2.number_input(
            "抵押折減率 Haircut (%)",
            min_value=0.0,
            max_value=50.0,
            value=float((cur_fx_cfg.get("collateral_haircut") or 0.0) * 100.0),
            step=0.5,
        )
        fc3, fc4 = st.columns(2)
        fx_b_in = fc3.number_input("融資借款年利率 (%)", min_value=0.0, max_value=30.0, value=float((cur_fx_cfg.get("borrow_apr") or 0.0) * 100.0), step=0.1)
        fx_c_in = fc4.number_input("正餘額存款年利率 (%)", min_value=0.0, max_value=30.0, value=float((cur_fx_cfg.get("credit_apr") or 0.0) * 100.0), step=0.1)
        if st.button("💾 儲存外幣參數", width="stretch"):
            market_data.set_custom_fx_params(
                currency=fx_ccy,
                fx_rate_to_usd=fx_r_in if fx_r_in > 0 else None,
                collateral_haircut=(fx_hc_in / 100.0),
                borrow_apr=(fx_b_in / 100.0),
                credit_apr=(fx_c_in / 100.0),
            )
            st.toast(f"已儲存 {fx_ccy} 自訂外幣參數", icon="💱")
            st.rerun()

    st.divider()
    st.markdown("### 3️⃣ AI 風控助理設定")
    llm_provider = st.selectbox(
        "回應引擎",
        options=["gemini", "claude", "offline"],
        format_func=lambda x: {
            "gemini": "Google Gemini (Interactions API)",
            "claude": "Anthropic Claude (Tool Use)",
            "offline": "規則引擎（非 AI・免金鑰離線）",
        }[x],
    )
    if llm_provider == "gemini":
        model_opts = st.session_state.verified_models.get("gemini") or SUPPORTED_GEMINI_MODELS
        selected_model = st.selectbox("Gemini 模型", options=model_opts, index=0)
        api_key_input = st.text_input(
            "GEMINI_API_KEY (未填則使用規則引擎)",
            value=_get_secret_or_env("GEMINI_API_KEY"),
            type="password",
        )
    elif llm_provider == "claude":
        model_opts = st.session_state.verified_models.get("claude") or SUPPORTED_CLAUDE_MODELS
        selected_model = st.selectbox("Claude 模型", options=model_opts, index=0)
        api_key_input = st.text_input(
            "ANTHROPIC_API_KEY (未填則使用規則引擎)",
            value=_get_secret_or_env("ANTHROPIC_API_KEY"),
            type="password",
        )
    else:
        selected_model = "deterministic-cro-engine"
        api_key_input = ""

    if llm_provider in ("gemini", "claude"):
        if st.button("🔍 檢查可用模型清單", width="stretch"):
            ok_m, m_list, m_msg = check_provider_models(llm_provider, api_key_input)
            st.session_state.model_check_msg = m_msg
            if ok_m and m_list:
                st.session_state.verified_models[llm_provider] = m_list
                st.rerun()
        if st.session_state.model_check_msg:
            st.caption(st.session_state.model_check_msg)


# ----------------------------------------------------------------------
# 讀取當前帳戶與持倉快照
# ----------------------------------------------------------------------
broker = get_active_broker()
summary = broker.get_account_summary()
positions = broker.get_positions()
currencies = broker.get_currency_balances()

with st.sidebar:
    st.divider()
    st.markdown("### 4️⃣ 盤中巡檢與推播提醒")
    if "alert_config" not in st.session_state:
        st.session_state.alert_config = AlertConfig()
    alert_cfg: AlertConfig = st.session_state.alert_config
    _sb_held_stk = [p.symbol for p in positions if p.asset_class.value == "STK"]
    _sb_macro_provider: MacroContextProvider = st.session_state.macro_provider
    _sb_evs = _sb_macro_provider.get_upcoming_events(
        held_symbols=_sb_held_stk,
        days_ahead=max(1, int(alert_cfg.upcoming_event_days)),
        data_mode=market_data.data_mode,
    )
    active_alerts = evaluate_account_alerts(summary, positions, _sb_evs, alert_cfg)
    if any(a.severity == "CRITICAL" for a in active_alerts):
        st.error(f"🔴 巡檢觸發 {len(active_alerts)} 項警示（含危急水位）")
    elif active_alerts:
        st.warning(f"🟡 巡檢觸發 {len(active_alerts)} 項警戒提醒")
    else:
        st.success("🟢 目前水位、停損與近期事件巡檢正常")

    with st.expander("🔔 推播管道設定、預覽與背景排程", expanded=False):
        sess_opts = ["rth", "23x5", "always"]
        cur_sess = getattr(alert_cfg, "session_mode", "rth")
        a_sess = st.selectbox(
            "推播生效時段（休市自動靜音）",
            options=sess_opts,
            index=sess_opts.index(cur_sess) if cur_sess in sess_opts else 0,
            format_func=lambda s: {
                "rth": "🔔 僅美股正規盤 (美東 09:30–16:00)",
                "23x5": "🌙 美股 23/5 全時段 (含夜盤・排除維護)",
                "always": "⚡ 全天候不限時段",
            }[s],
            key="al_sess_sel",
        )
        mkt_open_now, mkt_status_txt = is_us_market_open(session_mode=a_sess)
        if mkt_open_now:
            st.caption(f"🟢 {mkt_status_txt}")
        else:
            st.caption(f"⏸️ {mkt_status_txt}")

        a_warn = st.number_input("Cushion 警戒線 (%)", min_value=5.0, max_value=40.0, value=float(alert_cfg.cushion_warn_pct), step=1.0, key="al_warn_pct")
        a_unp = st.checkbox("偵測到未設停損持倉時提醒", value=bool(alert_cfg.warn_unprotected_positions), key="al_unp_chk")
        a_days = st.slider("高波動事件提前預警天數", min_value=1, max_value=14, value=int(alert_cfg.upcoming_event_days), key="al_ev_days")
        ch_opts = ["none", "webhook", "telegram"]
        a_ch = st.selectbox(
            "推播通知管道",
            options=ch_opts,
            index=ch_opts.index(alert_cfg.channel) if alert_cfg.channel in ch_opts else 0,
            format_func=lambda c: {
                "none": "僅於畫面顯示（不外送）",
                "webhook": "Discord / Slack / 自訂 Webhook",
                "telegram": "Telegram Bot API",
            }[c],
            key="al_ch_sel",
        )
        a_wh = alert_cfg.webhook_url
        a_tg_tok = alert_cfg.telegram_bot_token
        a_tg_cid = alert_cfg.telegram_chat_id
        if a_ch == "webhook":
            a_wh = st.text_input("Webhook URL", value=alert_cfg.webhook_url, placeholder="https://discord.com/api/webhooks/...", type="password", key="al_wh_url")
        elif a_ch == "telegram":
            a_tg_tok = st.text_input("Telegram Bot Token", value=alert_cfg.telegram_bot_token, type="password", key="al_tg_tok")
            a_tg_cid = st.text_input("Telegram Chat ID", value=alert_cfg.telegram_chat_id, key="al_tg_cid")

        st.session_state.alert_config = AlertConfig(
            cushion_warn_pct=float(a_warn),
            cushion_crit_pct=min(10.0, float(a_warn)),
            warn_unprotected_positions=bool(a_unp),
            upcoming_event_days=int(a_days),
            channel=a_ch,
            market_hours_only=(a_sess != "always"),
            session_mode=a_sess,
            webhook_url=a_wh,
            telegram_bot_token=a_tg_tok,
            telegram_chat_id=a_tg_cid,
        )
        preview_msg = format_alert_message(summary, active_alerts)
        st.text_area("巡檢訊息預覽", value=preview_msg, height=130, disabled=True)
        if st.button("📨 立即發送測試推播（忽略休市限制）", width="stretch", key="send_test_alert_btn"):
            ok_push, push_msg = send_alert_notification(st.session_state.alert_config, preview_msg, force_test=True)
            if ok_push:
                st.success(push_msg)
            else:
                st.warning(push_msg)
        st.caption("💻 本機背景自動巡檢指令（預設僅開盤時推播）：")
        st.code(f"python -m core.alert_monitor --mode tws --port 7497 --interval 60 --session {a_sess}", language="bash")

    with st.expander("📋 目前假設值與規則依據清單"):
        st.markdown(
            f"- **資料模式**：`{source_label(market_data.data_mode)}`（自訂標的 `{len(market_data.custom_profiles)}` 檔）\n"
            f"- **維持保證金來源**：`{source_label(summary.maint_margin_source)}`\n"
            f"- **單檔保證金率**：IBKR 無公開單檔 API，持倉表比率皆為 `假設值` 或 `自訂`\n"
            f"- **15% / 10% Cushion 紅綠燈**：**本專案自訂警戒門檻**（IBKR 官方強平線為 `Excess Liquidity < 0`）\n"
            f"- **等效維持率**：`ELV ÷ MMR`（本專案自訂指標）\n"
            f"- **報價時效上限**：`60 秒`（`received_at` 為本程式收到時間）\n"
            f"- [IBKR Excess Liquidity 官方說明](https://www.ibkrcampus.com/campus/glossary/excess-liquidity/)\n"
            f"- [IBKR 保證金與利率官方頁](https://www.interactivebrokers.com/en/trading/margin-requirements.php)"
        )

# ----------------------------------------------------------------------
# 頂部標題與設計核心橫幅
# ----------------------------------------------------------------------
if summary.is_live_ib:
    mode_badge = "🟢 LIVE IBKR (模擬帳戶)" if summary.is_paper_account else "🔒 LIVE IBKR (真實帳戶・唯讀鎖單)"
else:
    mode_badge = "🧪 IBKR 模擬帳本"

data_badge = {"demo": "示範資料", "live": "Yahoo 聯網計算", "custom": "自訂參數"}[market_data.data_mode]
short_acct = summary.account_id.split(" ")[0]

short_scen_name = summary.scenario_name.split("：")[0]
st.markdown(
    f"<div class='hero-bar'>"
    f"<div class='hero-title'>🛡️ LiquidityGuard AI — IBKR 帳戶流動性風控戰情室</div>"
    f"<div class='hero-badge'>{mode_badge} ｜ 帳號 {html.escape(short_acct)} ｜ 參數：{data_badge}</div>"
    f"</div>"
    f"<div class='philosophy-banner' style='padding:0.5rem 0.9rem; margin-bottom:0.6rem; font-size:0.84rem;'>"
    f"💡 <b>一句話看懂：</b>美股下單前的安全檢查站——幫你先算清楚融資、網格或換匯會不會觸發 "
    f"<a href='https://www.ibkrcampus.com/campus/glossary/excess-liquidity/' target='_blank' style='color:#38bdf8;'>IBKR 盤中強制平倉</a>"
    f"（<code>Excess Liquidity &lt; $0</code> 無寬限期）。目前載入 <b>{html.escape(short_scen_name)}</b>（試算僅供參考，<b>非投資建議</b>）。"
    f"</div>",
    unsafe_allow_html=True,
)

if summary.is_live_ib and not summary.official_data_complete:
    st.error(
        f"⚠️ **IBKR 官方核心欄位未完整回傳**（缺少：`{', '.join(summary.missing_official_tags)}`）。"
        "系統不使用估計值冒充官方帳戶數字，下單前審查與送單已自動停用。"
    )

if summary.real_trading_blocked:
    st.warning(
        f"🔒 **實盤資金安全鎖已啟動**：偵測到非 `D` 開頭之真實帳戶（`{summary.account_id}`），"
        "所有委託送單與一鍵換匯按鈕已強制停用，僅供唯讀風險檢核。"
    )

# ----------------------------------------------------------------------
# 新手 30 秒導覽與白話字典（回應試用者回饋：降低第一次開啟的理解門檻）
# ----------------------------------------------------------------------
with st.expander("👋 第一次使用看不懂？點此看 30 秒操作導覽與白話名詞字典（含一鍵切換劇本 B）", expanded=False):
    st.markdown(
        "**一句話說明**：這是一個「**美股下單前的安全檢查站**」。在盈透證券 (IBKR) 融資買股、開網格或換外幣前，"
        "幫你先算清楚「會不會跌到一半被券商盤中強制砍倉」。**目前為模擬環境，怎麼點都不會花到真錢，請放心體驗！**"
    )
    g1, g2, g3 = st.columns(3)
    g1.markdown(
        "**① 先選一個體驗情境**\n"
        "- 預設是安全的「劇本 A」；想看系統怎麼擋下危險下單，建議切到「**劇本 B（高槓桿）**」。\n"
        "- 也可從左側欄上傳自己的 CSV 持股。"
    )
    g2.markdown(
        "**② 先看下方 3 個關鍵數字**\n"
        "- **超額流動性**：距離被強制砍倉還剩多少美元緩衝（`<= $0` 隨時平倉）。\n"
        "- **IB Cushion**：緩衝佔淨值比例（`<15%` 黃燈、`<10%` 紅燈）。\n"
        "- **未設停損持倉**：忘記掛停損單的股票。"
    )
    g3.markdown(
        "**③ 挑一個分頁玩玩看**\n"
        "- **Tab 1**：點快捷鍵問 AI「買這筆安不安全」。\n"
        "- **Tab 3**：看網格會不會還沒停損就先爆倉。\n"
        "- **Tab 4**：看五大總經、台北時間日曆與**經濟面→強平瀑布圖**。"
    )
    st.markdown(
        "<div style='background:rgba(30,41,59,0.55);border:1px solid rgba(148,163,184,0.22);border-radius:8px;padding:8px 12px;font-size:0.84rem;color:#cbd5e1;margin-top:4px;'>"
        "📖 <b>專有名詞一句話白話翻譯：</b>"
        "<code>Beta 槓桿</code> = 考慮股價劇烈波動後的真實槓桿（NVDA 波動約大盤 2 倍，買 1 倍等於扛 2 倍風險） ｜ "
        "<code>ATR(14)</code> = 過去 14 天平均每天震盪幾美元（常用 2×ATR 設停損） ｜ "
        "<code>MMR</code> = 券商規定至少要留著的最低保證金"
        "</div>",
        unsafe_allow_html=True,
    )
    if (not summary.is_live_ib) and st.session_state.mock_broker.scenario_key != "scenario_b_high_leverage":
        if st.button("🚀 一鍵切換「劇本 B（高槓桿帳戶）」體驗紅燈攔截與瀑布圖", key="quick_switch_scen_b_btn"):
            st.session_state.mock_broker.load_scenario("scenario_b_high_leverage")
            st.session_state.pending_orders = []
            st.session_state.gemini_prev_id = None
            st.session_state.chat_messages = [
                {
                    "role": "assistant",
                    "content": "已切換至 **劇本 B【高槓桿科技股集中帳戶（模擬）】**，舊帳戶對話已清空。請點選下方快捷測試或輸入風控問題。",
                    "provider": "系統提示",
                    "tools": [],
                }
            ]
            st.toast("已切換為劇本 B（高槓桿科技股帳戶），歡迎到 Tab 1 / Tab 3 / Tab 4 體驗紅燈預警！", icon="🚀")
            st.rerun()

# ----------------------------------------------------------------------
# 帳戶流動性 6 大核心 KPI 指標列
# ----------------------------------------------------------------------
cushion_pct = summary.cushion * 100.0
eff_m_str = "999%+" if summary.effective_margin_ratio_pct >= 999 else f"{summary.effective_margin_ratio_pct:.0f}%"
if cushion_pct >= 15:
    cushion_cls, cushion_tag = "sub-good", f"🟢 等效維持率 {eff_m_str}"
elif cushion_pct >= 10:
    cushion_cls, cushion_tag = "sub-warn", f"🟡 等效維持率 {eff_m_str}"
else:
    cushion_cls, cushion_tag = "sub-bad", f"🔴 等效維持率 {eff_m_str}"

ex_cls = "sub-good" if summary.excess_liquidity > max(0.0, summary.net_liquidation * 0.15) else ("sub-warn" if summary.excess_liquidity > 0 else "sub-bad")
mmr_src_txt = "IBKR官方" if summary.maint_margin_source == "ibkr" else "模擬估算"

beta_low_cov = summary.beta_coverage_pct < 80.0
beta_val_cls = "kpi-val-muted" if (beta_low_cov or summary.beta_model_out_of_scope) else "kpi-val"
if summary.beta_model_out_of_scope:
    lev_cls = "sub-warn"
    lev_sub = "⚠️ 超出多頭簡化模型 (含空頭/負Beta)"
elif beta_low_cov:
    lev_cls = "sub-warn"
    lev_sub = f"⚠️ 資料不足 (涵蓋 {summary.beta_coverage_pct:.0f}%)"
else:
    lev_cls = "sub-bad" if summary.beta_weighted_leverage > 2.2 else ("sub-warn" if summary.beta_weighted_leverage > 1.5 else "sub-neutral")
    lev_sub = f"原始槓桿 {summary.gross_leverage:.2f}x · 涵蓋 {summary.beta_coverage_pct:.0f}%"

if summary.distance_to_liquidation_pct is None:
    dist_str = "超出簡化模型"
    dist_cls = "sub-warn"
elif summary.distance_to_liquidation_pct >= 95.0:
    dist_str = "簡化模型下 >95%"
    dist_cls = "sub-good"
else:
    dist_str = f"SPY -{summary.distance_to_liquidation_pct:.1f}%"
    dist_cls = "sub-good" if summary.distance_to_liquidation_pct >= 25.0 else ("sub-warn" if summary.distance_to_liquidation_pct >= 12.0 else "sub-bad")
stop_cls = "sub-bad" if summary.unprotected_positions_count > 0 else "sub-good"
stop_tag = "⚠️ 未附帶停損單" if summary.unprotected_positions_count > 0 else "🟢 全數附帶停損單"

st.markdown(
    f"<div class='kpi-grid'>"
    f"<div class='kpi-card'><div class='kpi-label'>淨清算價值 (NLV)</div><div class='kpi-val'>${summary.net_liquidation:,.0f}</div><div class='kpi-sub sub-neutral'>總持倉 ${summary.gross_position_value:,.0f}</div></div>"
    f"<div class='kpi-card'><div class='kpi-label'>超額流動性 (Excess Liq.)</div><div class='kpi-val'>${summary.excess_liquidity:,.0f}</div><div class='kpi-sub {ex_cls}'>MMR ${summary.maint_margin_req:,.0f} ({mmr_src_txt})</div></div>"
    f"<div class='kpi-card'><div class='kpi-label'>IB Cushion 緩衝率</div><div class='kpi-val'>{cushion_pct:.1f}%</div><div class='kpi-sub {cushion_cls}'>{cushion_tag}</div></div>"
    f"<div class='kpi-card'><div class='kpi-label'>Beta 風險調整後槓桿</div><div class='{beta_val_cls}'>{summary.beta_weighted_leverage:.2f}x</div><div class='kpi-sub {lev_cls}'>{lev_sub}</div></div>"
    f"<div class='kpi-card'><div class='kpi-label'>距離強平可承受大盤跌幅</div><div class='kpi-val'>{dist_str}</div><div class='kpi-sub {dist_cls}'>可用資金 ${summary.available_funds:,.0f}</div></div>"
    f"<div class='kpi-card'><div class='kpi-label'>未設停損持倉數</div><div class='kpi-val'>{summary.unprotected_positions_count} 檔</div><div class='kpi-sub {stop_cls}'>{stop_tag}</div></div>"
    f"</div>",
    unsafe_allow_html=True,
)

# 折疊式即時視覺化圖表區（預設收合以降低首屏資訊密度，讓核心功能分頁直接可見）
open_orders = broker.get_open_orders() if hasattr(broker, "get_open_orders") else []
_unp_hint = f" · ⚠️ {summary.unprotected_positions_count} 檔未設停損" if summary.unprotected_positions_count > 0 else ""
with st.expander(
    f"📊 展開即時帳戶流動性表盤、持倉明細與掛單管理（{len(positions)} 檔持倉 · {len(open_orders)} 筆掛單{_unp_hint}）",
    expanded=False,
):
    g_col, meta_col = st.columns([1.0, 2.2])
    with g_col:
        st.markdown(
            "<div style='text-align:center; font-size:0.86rem; color:#cbd5e1; font-weight:600; margin-bottom:2px;'>IB Cushion 緩衝率 (15%/10% 為自訂警戒線)</div>",
            unsafe_allow_html=True,
        )
        gauge_max = 100 if cushion_pct > 50 else 50
        gauge_fig = go.Figure(
            go.Indicator(
                mode="gauge+number",
                domain={"x": [0.08, 0.92], "y": [0.06, 0.92]},
                value=round(max(-20.0, cushion_pct), 1),
                number={"suffix": "%", "font": {"size": 30, "color": "#f8fafc"}},
                gauge={
                    "axis": {"range": [0, gauge_max], "tickfont": {"size": 11}},
                    "bar": {"color": "#38bdf8", "thickness": 0.34},
                    "steps": [
                        {"range": [0, 10], "color": "rgba(239, 68, 68, 0.45)"},
                        {"range": [10, 15], "color": "rgba(245, 158, 11, 0.42)"},
                        {"range": [15, gauge_max], "color": "rgba(16, 185, 129, 0.28)"},
                    ],
                    "threshold": {"line": {"color": "#ef4444", "width": 3}, "thickness": 0.82, "value": 10.0},
                },
            )
        )
        gauge_fig.update_layout(height=185, margin=dict(l=28, r=28, t=10, b=10), paper_bgcolor="rgba(0,0,0,0)")
        st.plotly_chart(gauge_fig, width="stretch", config={"displayModeBar": False})

    with meta_col:
        # 第 4 項：並列顯示官方維持保證金、單檔假設估計加總與差距
        if summary.est_maint_margin_sum is not None:
            gap_v = summary.maint_margin_gap or 0.0
            gap_note = ""
            if summary.is_live_ib and summary.est_maint_margin_sum > 0 and abs(gap_v) > 10:
                pct_diff = gap_v / summary.est_maint_margin_sum * 100.0
                gap_note = f"（IBKR 實收比單檔假設比率{'多' if gap_v > 0 else '少'} {abs(pct_diff):.1f}%）"
            st.info(
                f"🔍 **維持保證金對照**\n\n"
                f"- 帳戶採用值：`${summary.maint_margin_req:,.0f}`（來源：`{source_label(summary.maint_margin_source)}`）\n"
                f"- 各持倉假設比率加總：`${summary.est_maint_margin_sum:,.0f}`\n"
                f"- 差距：`${gap_v:+,.0f}` {gap_note}"
            )

    if positions:
        render_fin_table(
            [
                {
                    "標的": p.symbol,
                    "數量": f"{p.quantity:g}",
                    "現價": f"${p.market_price:,.2f}" if p.market_price > 0 else "缺報價",
                    "市值": f"${p.market_value_usd:,.0f}",
                    "未實現": f"${p.unrealized_pnl_usd:+,.0f}",
                    "Beta (來源)": (
                        "不適用 (FX)"
                        if p.asset_class.value == "CASH"
                        else (
                            f"{p.beta:.2f} ({source_label(p.beta_source)})"
                            if p.has_beta
                            else f"無 Beta (上限 {p.beta_conservative or market_data.default_conservative_beta:.2f})"
                        )
                    ),
                    "維持保證金 (假設)": f"${p.maint_margin_req_usd:,.0f} ({p.maint_margin_rate*100:.0f}%)",
                    "ATR(14)": f"${p.atr_14:,.2f}" if p.atr_14 is not None else "缺資料",
                    "停損價": f"${p.stop_loss_price:,.2f}" if p.stop_loss_price else "⚠️ 未設定",
                }
                for p in positions
            ]
        )
        unprotected_list = [p for p in positions if p.stop_loss_price is None and p.market_price > 0]
        if unprotected_list:
            st.markdown("##### 🛡️ 既有未設停損持倉 — 補掛保護性停損單 (STP)")
            up_sym = st.selectbox(
                "選擇欲補掛停損單之持倉",
                options=[p.symbol for p in unprotected_list],
                format_func=lambda s: next(
                    f"{p.symbol}（{'多頭' if p.quantity > 0 else '空頭'} {abs(p.quantity):g} 股 · 現價 ${p.market_price:,.2f}）"
                    for p in unprotected_list
                    if p.symbol == s
                ),
                key="attach_stp_sym_sel",
            )
            sel_p = next(p for p in unprotected_list if p.symbol == up_sym)
            is_long = sel_p.quantity > 0
            if sel_p.atr_14 is not None and sel_p.atr_14 > 0:
                rec_stp = round(
                    max(0.01, sel_p.market_price - 2.0 * sel_p.atr_14)
                    if is_long
                    else (sel_p.market_price + 2.0 * sel_p.atr_14),
                    2,
                )
                stp_basis = f"預設為現價 {'-' if is_long else '+'} 2×ATR(14)（ATR=${sel_p.atr_14:,.2f}）"
            else:
                rec_stp = round(max(0.01, sel_p.market_price * (0.95 if is_long else 1.05)), 2)
                stp_basis = "缺 ATR(14) 資料，預設帶入 ±5% 參考價，請自行核對"

            sp_c1, sp_c2, sp_c3 = st.columns([1.2, 1.8, 1.3])
            new_stp_px = sp_c1.number_input(
                f"{sel_p.symbol} 停損觸發價 ($)",
                min_value=0.01,
                value=float(rec_stp),
                step=0.5 if sel_p.market_price >= 10 else 0.05,
                key=f"stp_px_{sel_p.symbol}_{summary.account_id}",
            )
            est_stop_loss_usd = (
                max(0.0, (sel_p.market_price - new_stp_px) * sel_p.quantity)
                if is_long
                else max(0.0, (new_stp_px - sel_p.market_price) * abs(sel_p.quantity))
            )
            est_stop_loss_pct = (
                (est_stop_loss_usd / summary.net_liquidation) * 100.0
                if summary.net_liquidation > 0
                else 0.0
            )
            dir_ok = (new_stp_px < sel_p.market_price) if is_long else (new_stp_px > sel_p.market_price)
            sp_c2.caption(
                f"{stp_basis}\n\n"
                f"若觸發 `${new_stp_px:,.2f}` 停損，預估折損 **`-${est_stop_loss_usd:,.0f}`**（佔帳戶淨值 **`{est_stop_loss_pct:.2f}%`**）"
            )
            if not dir_ok:
                sp_c2.error(
                    f"停損價須{'低於' if is_long else '高於'}目前市價 (${sel_p.market_price:,.2f})。"
                )

            with sp_c3:
                if summary.real_trading_blocked:
                    st.button("🔒 真實帳戶鎖單", key="stp_real_locked_btn", disabled=True, width="stretch")
                else:
                    ack_stp = st.checkbox(
                        f"確認補掛 {sel_p.symbol} STP",
                        key=f"ack_stp_{sel_p.symbol}",
                    )
                    if st.button(
                        "🛡️ 補掛停損單 (STP)",
                        key="exec_attach_stp_btn",
                        type="primary",
                        disabled=(not ack_stp or not dir_ok),
                        width="stretch",
                    ):
                        try:
                            stp_res = broker.attach_stop_loss(sel_p.symbol, float(new_stp_px))
                            if str(stp_res.get("status", "")).startswith("ERROR"):
                                st.error(str(stp_res.get("message", "補掛失敗")))
                            else:
                                st.success(
                                    f"已補掛停損單：{stp_res['side']} {stp_res['quantity']:g} {stp_res['symbol']} STP @ ${float(stp_res['stop_price']):,.2f}"
                                )
                                st.rerun()
                        except Exception as exc:
                            err_detail = (
                                f"{type(exc).__name__}: {exc}"
                                if str(exc).strip()
                                else f"{type(exc).__name__}（TWS 回應逾時，請確認 TWS API 設定未勾選 Read-Only API 且無彈窗阻擋）"
                            )
                            st.error(f"補掛停損單失敗：{err_detail}")
    else:
        st.info("目前帳上無持倉部位。")

    if open_orders:
        st.markdown(f"##### 📋 目前未成交掛單（共 {len(open_orders)} 筆 · 支援撤銷刪單）")
        render_fin_table(
            [
                {
                    "委託編號": f"#{o['order_id']}",
                    "標的": o["symbol"],
                    "方向": o["side"],
                    "單別": o["order_type"],
                    "數量": f"{float(o['quantity']):g}",
                    "價格 / 觸發價": f"${float(o['price']):,.4f}" if float(o.get("price", 0) or 0) > 0 else "市價",
                    "狀態": o["status"],
                }
                for o in open_orders
            ]
        )
        co_c1, co_c2 = st.columns([2.4, 1.2])
        sel_cancel_id = co_c1.selectbox(
            "選擇欲撤銷之未成交掛單",
            options=[int(o["order_id"]) for o in open_orders],
            format_func=lambda oid: next(
                f"#{o['order_id']} · {o['side']} {float(o['quantity']):g} {o['symbol']} {o['order_type']} @ ${float(o['price']):,.2f} ({o['status']})"
                for o in open_orders
                if int(o["order_id"]) == oid
            ),
            key="cancel_oid_sel",
        )
        with co_c2:
            st.write("")
            st.write("")
            if summary.real_trading_blocked:
                st.button("🔒 真實帳戶鎖定撤單", key="cancel_real_locked_btn", disabled=True, width="stretch")
            else:
                if st.button("🗑️ 撤銷掛單", key="exec_cancel_ord_btn", width="stretch"):
                    try:
                        c_res = broker.cancel_order(int(sel_cancel_id))
                        if str(c_res.get("status", "")).startswith("ERROR"):
                            st.error(str(c_res.get("message", "撤單失敗")))
                        else:
                            st.success(f"已撤銷掛單 #{sel_cancel_id} ({c_res.get('symbol', '')})")
                            st.rerun()
                    except Exception as exc:
                        err_detail = (
                            f"{type(exc).__name__}: {exc}"
                            if str(exc).strip()
                            else f"{type(exc).__name__}（TWS 回應逾時，請確認 TWS API 設定未勾選 Read-Only API）"
                        )
                        st.error(f"撤單失敗：{err_detail}")


# ----------------------------------------------------------------------
# 五大核心功能分頁
# ----------------------------------------------------------------------
tab_ai, tab_gate, tab_grid, tab_stress, tab_fx = st.tabs(
    [
        "🤖 AI 審批",
        "🚦 下單守門",
        "🕸️ 網格破網",
        "🌐 總經壓測",
        "💱 外匯跨幣",
    ]
)


def _inline_md_to_safe_html(text: str) -> str:
    """先跳脫 HTML 再將行內 **粗體** 與 `code` 轉為 HTML 標籤，防止在 HTML <div> 區塊內顯示未轉換的星號。"""
    escaped = html.escape(str(text))
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def render_verdict_box(verdict: RiskVerdict, title: str, bullets: List[str]) -> None:
    css = {
        RiskVerdict.PASS: "verdict-pass",
        RiskVerdict.WARNING: "verdict-warn",
        RiskVerdict.REJECT: "verdict-reject",
        RiskVerdict.UNAVAILABLE: "verdict-unavail",
    }[verdict]
    icon = {
        RiskVerdict.PASS: "🟢",
        RiskVerdict.WARNING: "🟡",
        RiskVerdict.REJECT: "🔴",
        RiskVerdict.UNAVAILABLE: "⚪",
    }[verdict]
    safe_title = _inline_md_to_safe_html(title)
    items_html = "".join(f"<li style='margin-top:4px;'>{_inline_md_to_safe_html(b)}</li>" for b in bullets)
    st.markdown(
        f"<div class='{css}'><b>{icon} {safe_title}</b><ul style='margin-bottom:0;'>{items_html}</ul></div>",
        unsafe_allow_html=True,
    )


# ======================================================================
# Tab 1: AI 風控助理對話與 Human-in-the-Loop 委託審批
# ======================================================================
with tab_ai:
    copilot_preview = LiquidityGuardCopilot(
        provider=llm_provider,
        model_name=selected_model,
        gemini_api_key=api_key_input if llm_provider == "gemini" else None,
        anthropic_api_key=api_key_input if llm_provider == "claude" else None,
    )
    if copilot_preview.will_use_rule_engine:
        st.caption("ℹ️ **目前回答來源：規則引擎（非 AI）** — 未填入 API 金鑰或選擇離線模式時，由確定性 Python 規則直接彙整量化工具結果。")
    else:
        st.caption(f"🤖 **目前回答來源：{llm_provider.upper()} (`{selected_model}`)** — 所有數字皆由本地 Python 工具計算回傳。")

    st.markdown("#### ⚡ 一鍵體驗展示指令（點擊立即調用量化引擎審核）")
    r1_c1, r1_c2 = st.columns(2)
    r2_c1, r2_c2 = st.columns(2)
    quick_prompt = None
    if r1_c1.button("🚦 超額委託測試：NVDA 買進 450 股", width="stretch"):
        quick_prompt = "NVDA 今天短線急拉，我想買進 450 股 NVDA，請幫我檢核下單前後的超額流動性與風險門檻變化。"
    if r1_c2.button("🕸️ 網格破網測試：TSLA 網格每格 45 股", width="stretch"):
        quick_prompt = "我想開 TSLA 美股網格交易，設定每格買入 45 股（共 8 格），幫我測試跌破網格時維持率撐不撐得住？"
    if r2_c1.button("🌐 總經傳導分析：2022 升息與 VIX 衝擊", width="stretch"):
        quick_prompt = "請結合目前 VIX、美國 10 年公債殖利率與美元指數，試算「2022 聯準會暴力升息」情境下對目前帳戶的傳導影響與流動性缺口。"
    if r2_c2.button("💱 跨幣別負美元與匯率雙殺診斷", width="stretch"):
        quick_prompt = "請分析我帳戶裡的外匯與跨幣別現金水位，有沒有負美元融資利息或股匯雙殺風險？該怎麼換匯平帳？"

    # 待人工核准之委託單 (第 2 項：檢查 60 秒報價時效與真實帳戶鎖定)
    if st.session_state.pending_orders:
        st.markdown("#### 📝 待人工最終核准之委託單 (Human-in-the-Loop · 報價 60 秒時效)")
        now_card = datetime.now(timezone.utc)
        for idx, po in enumerate(list(st.session_state.pending_orders)):
            with st.container(border=True):
                oc1, oc2, oc3 = st.columns([3.4, 1.3, 1.0])
                stop_str = f"${po.stop_loss_price:,.2f}" if po.stop_loss_price else "未附帶"
                age_sec = (
                    max(0.0, (now_card - (po.quote_received_at if po.quote_received_at.tzinfo else po.quote_received_at.replace(tzinfo=timezone.utc))).total_seconds())
                    if po.quote_received_at
                    else 999.0
                )
                is_expired = age_sec > 60.0
                age_badge = f"⚠️ 已逾時 ({age_sec:.0f}s > 60s)" if is_expired else f"🟢 時效內 ({age_sec:.0f}s)"

                oc1.markdown(
                    f"**待執行委託：`{po.side.value} {po.quantity:g} {po.symbol}`** ＠ 限價 `${po.limit_price or 0:,.2f}` ｜ 停損：`{stop_str}` ｜ 報價：`{age_badge}`\n\n"
                    f"<span style='color:#94a3b8; font-size:0.86rem;'>審核依據：{html.escape(po.rationale)}</span>",
                    unsafe_allow_html=True,
                )
                if summary.real_trading_blocked:
                    oc2.button("🔒 真實帳戶鎖單", key=f"locked_ord_{idx}", disabled=True, width="stretch")
                elif is_expired:
                    if oc2.button("🔄 重新審查報價", key=f"recheck_ord_{idx}", width="stretch"):
                        now_re = datetime.now(timezone.utc)
                        fresh_q = broker.get_quote(po.symbol)
                        re_gate = PreTradeRiskGatekeeper()
                        other_pending = [o for i, o in enumerate(st.session_state.pending_orders) if i != idx]
                        fresh_check = re_gate.evaluate(
                            broker,
                            market_data,
                            po,
                            quote_override=fresh_q,
                            now=now_re,
                            pending_orders=other_pending,
                        )
                        if fresh_check.verdict not in (RiskVerdict.UNAVAILABLE, RiskVerdict.REJECT) and fresh_check.submit_allowed and fresh_check.reference_price:
                            po.limit_price = fresh_check.reference_price
                            po.quote_received_at = fresh_q.received_at if (fresh_q and fresh_q.received_at) else now_re
                            st.toast(f"已更新 {po.symbol} 最新報價 (${po.limit_price:,.2f}) 並通過完整風控複檢！", icon="🔄")
                        else:
                            reason_msg = "；".join(fresh_check.reasons) if fresh_check.reasons else fresh_check.submit_block_reason
                            st.error(f"重新審查未通過（{fresh_check.verdict.value}）：{reason_msg}")
                        st.rerun()
                else:
                    approve_lbl = "✅ 確認送入 IBKR TWS" if summary.is_live_ib else "✅ 確認送出（模擬帳本）"
                    if oc2.button(approve_lbl, key=f"approve_ord_{idx}", type="primary", width="stretch"):
                        now_exec = datetime.now(timezone.utc)
                        other_pending = [o for i, o in enumerate(st.session_state.pending_orders) if i != idx]
                        ok_exec, blk_msg, _recheck = verify_order_before_execution(
                            broker=broker,
                            market_data=market_data,
                            proposal=po,
                            pending_orders=other_pending,
                            now=now_exec,
                        )
                        if not ok_exec:
                            st.error(blk_msg)
                        else:
                            fill_res = broker.execute_order(po)
                            st.session_state.pending_orders.pop(idx)
                            # 檢查減倉／平倉後是否仍有未連動的保護性停損單 (STP) 留在帳上，避免日後觸發變放空
                            post_pos = next((p for p in broker.get_positions() if p.symbol.upper() == po.symbol.upper()), None)
                            post_qty = abs(post_pos.quantity) if post_pos else 0.0
                            lingering_stps = [
                                bo for bo in (broker.get_open_orders() or [])
                                if str(bo.get("symbol") or "").upper().replace(" ", ".") == po.symbol.upper()
                                and str(bo.get("order_type") or "").upper() in ("STP", "STP LMT", "STP_LMT", "TRAIL")
                                and str(bo.get("side") or "").upper() == po.side.value
                            ]
                            stp_sum = sum(float(bo.get("remaining_quantity") or bo.get("quantity") or 0.0) for bo in lingering_stps)
                            if stp_sum > post_qty + 1e-6:
                                st.session_state.chat_messages.append(
                                    {
                                        "role": "assistant",
                                        "content": (
                                            f"⚠️ **停損掛單未連動提醒**：`{po.symbol}` 已送出減倉／平倉委託，目前帳上仍有獨立停損單共 **`{stp_sum:g} 股`** 掛單中"
                                            f"（高於剩餘部位 `{post_qty:g} 股`）。請至「帳上未成交掛單」同步撤銷或調降原停損單，避免停損觸發後變成反向放空！"
                                        ),
                                        "provider": "風控守門員提醒",
                                        "tools": [],
                                    }
                                )
                            st.toast(f"已送出委託：{fill_res['side']} {fill_res['quantity']:g} {fill_res['symbol']} ({fill_res['status']})", icon="✅")
                            st.rerun()
                if oc3.button("取消", key=f"cancel_ord_{idx}", width="stretch"):
                    st.session_state.pending_orders.pop(idx)
                    st.rerun()

    for msg_idx, msg in enumerate(st.session_state.chat_messages):
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            drafts = msg.get("draft_orders") or []
            if drafts:
                now_draft = datetime.now(timezone.utc)
                for d_idx, d_ord in enumerate(drafts):
                    d_side_zh = "買進" if d_ord.side == OrderSide.BUY else "賣出"
                    d_stop_str = f"停損 ${d_ord.stop_loss_price:,.2f}" if d_ord.stop_loss_price else "無附帶停損"
                    d_age = (
                        max(0.0, (now_draft - (d_ord.quote_received_at if d_ord.quote_received_at.tzinfo else d_ord.quote_received_at.replace(tzinfo=timezone.utc))).total_seconds())
                        if d_ord.quote_received_at
                        else 999.0
                    )
                    d_expired = d_age > 60.0
                    d_age_lbl = f"⚠️ 已逾時 ({d_age:.0f}s)" if d_expired else f"🟢 時效內 ({d_age:.0f}s)"
                    with st.container(border=True):
                        dc1, dc2 = st.columns([3.0, 1.6])
                        dc1.markdown(
                            f"📋 **確認試算意圖**：`{d_side_zh} ({d_ord.side.value})` ｜ **`{d_ord.symbol}`** ｜ **`{d_ord.quantity:g} 股`** ＠ `${d_ord.limit_price or 0:,.2f}`（{d_stop_str} · {d_age_lbl}）"
                        )
                        btn_lbl = "🔄 重新抓價並加入待核准" if d_expired else "➕ 確認無誤，加入待核准"
                        if dc2.button(
                            btn_lbl,
                            key=f"stage_draft_{msg_idx}_{d_idx}",
                            type="secondary",
                            width="stretch",
                        ):
                            now_btn = datetime.now(timezone.utc)
                            if d_expired:
                                fresh_q = broker.get_quote(d_ord.symbol)
                                if fresh_q is not None and fresh_q.reference_price and fresh_q.reference_price > 0:
                                    d_ord.limit_price = fresh_q.reference_price
                                    d_ord.quote_received_at = fresh_q.received_at if fresh_q.received_at else now_btn
                            ok_stage, stage_blk, _chk = verify_order_before_execution(
                                broker=broker,
                                market_data=market_data,
                                proposal=d_ord,
                                pending_orders=st.session_state.pending_orders,
                                now=now_btn,
                            )
                            if not ok_stage:
                                st.error(stage_blk)
                            else:
                                st.session_state.pending_orders.append(d_ord)
                                msg["draft_orders"] = [x for j, x in enumerate(drafts) if j != d_idx]
                                st.toast(f"已加入待核准佇列：{d_side_zh} {d_ord.quantity:g} 股 {d_ord.symbol}", icon="📌")
                                st.rerun()
            if msg.get("tools"):
                with st.expander(f"🔍 查看調用的量化風控工具與精算數據 ({len(msg['tools'])} 次呼叫 · 來源：{msg.get('provider', '')})"):
                    for t_log in msg["tools"]:
                        st.markdown(f"**呼叫工具：`{t_log['tool_name']}`** ｜ 參數：`{t_log['arguments']}`")
                        st.json(t_log["result"], expanded=False)

    typed_prompt = st.chat_input("輸入你的交易想法或風控問題（例如：買進 200 股 ILLQ 安全嗎？ / 賣出 100 股 NVDA 釋放保證金）...")
    active_prompt = quick_prompt or typed_prompt

    if active_prompt:
        st.session_state.chat_messages.append({"role": "user", "content": active_prompt})
        with st.chat_message("user"):
            st.markdown(active_prompt)

        with st.chat_message("assistant"):
            with st.spinner("正在讀取帳戶水位並執行量化風控模型..."):
                turn_res = copilot_preview.chat(
                    user_message=active_prompt,
                    broker=broker,
                    market_data=market_data,
                    chat_history=st.session_state.chat_messages[:-1],
                    previous_gemini_interaction_id=st.session_state.gemini_prev_id,
                    macro_provider=st.session_state.macro_provider,
                    pending_orders=st.session_state.pending_orders,
                )
            st.markdown(turn_res.reply_markdown)
            if turn_res.gemini_interaction_id:
                st.session_state.gemini_prev_id = turn_res.gemini_interaction_id

        st.session_state.chat_messages.append(
            {
                "role": "assistant",
                "content": turn_res.reply_markdown,
                "provider": turn_res.provider_used,
                "tools": turn_res.tool_calls_made,
                "draft_orders": turn_res.draft_orders,
            }
        )
        st.rerun()


# ======================================================================
# Tab 2: 下單前風控守門員 (Pre-Trade Risk Gatekeeper)
# ======================================================================
with tab_gate:
    st.markdown("#### 🚦 下單前「風控守門員」— 報價時效閘門、保證金衝擊、盤口流動性與 ATR 停損審查")
    f_col, r_col = st.columns([1.15, 2.0])

    with f_col:
        symbol_options = list(dict.fromkeys(list(DEFAULT_ASSET_CATALOG.keys()) + list(market_data.custom_profiles.keys()))) + ["➕ 手動輸入其他代號..."]
        picked_opt = st.selectbox(
            "選擇交易標的（或測試表外代號缺資料保護）",
            options=symbol_options,
            format_func=lambda s: (
                s
                if s.startswith("➕")
                else f"{s} — {(market_data.custom_profiles.get(s) or DEFAULT_ASSET_CATALOG.get(s)).name}"
            ),
        )
        if picked_opt.startswith("➕"):
            sel_sym = st.text_input("輸入美股或外匯代號（例如 RDDT, ARM, USD.JPY）", value="RDDT").strip().upper().replace("/", ".")
        else:
            sel_sym = picked_opt

        now_gate = datetime.now(timezone.utc)
        prof_preview = market_data.get_profile(sel_sym)
        quote_preview = broker.get_quote(sel_sym)
        q_px = quote_preview.reference_price if quote_preview is not None else None
        q_age_str = f"{quote_preview.age_seconds(now_gate):.0f}s 前" if quote_preview is not None else "無報價"
        q_src_str = quote_preview.type_label if quote_preview is not None else "缺資料"
        px_txt = f"${q_px:,.4f}" if q_px is not None else "無報價"
        atr_txt = f"${prof_preview.atr_14:,.4f} ({source_label(prof_preview.data_sources.get('atr_14'))})" if prof_preview.atr_14 is not None else "缺資料"
        adv_txt = f"${prof_preview.adv_usd/1e6:,.1f}M" if prof_preview.adv_usd is not None else "缺資料"

        st.caption(
            f"報價 `{px_txt}` ｜ 來源 `{q_src_str}` ｜ 接收 `{q_age_str}`\n\n"
            f"ATR(14) `{atr_txt}` ｜ 假設維持保證金率 `{prof_preview.maint_margin_rate*100:.1f}%` ｜ 日均量 `{adv_txt}`"
        )

        g_c1, g_c2 = st.columns(2)
        ord_side = g_c1.selectbox("買賣方向", options=["BUY", "SELL"])
        default_qty = 50000.0 if prof_preview.asset_class.value == "CASH" else 200.0
        ord_qty = g_c2.number_input("委託數量 (股 / 外匯單位)", min_value=1.0, value=default_qty, step=10.0)

        default_lmt = float(q_px) if (q_px is not None and q_px > 0) else 0.0
        user_lmt = st.number_input(
            "委託限價 ($, 必填；預設帶入最新報價)",
            min_value=0.0,
            value=round(default_lmt, 4),
            step=0.5 if default_lmt >= 10 else 0.01,
            key=f"lmt_in_{sel_sym}_{market_data.data_mode}",
        )

        if q_px is not None and prof_preview.atr_14 is not None:
            auto_atr_stop = (
                round(max(0.01, q_px - 2.0 * prof_preview.atr_14), 4)
                if ord_side == "BUY"
                else round(q_px + 2.0 * prof_preview.atr_14, 4)
            )
        else:
            auto_atr_stop = round(max(0.01, default_lmt * (0.95 if ord_side == "BUY" else 1.05)), 4) if default_lmt > 0 else 1.0

        attach_stop = st.checkbox("附帶保護性停損單", value=True, help="預設帶入 2×ATR 換算停損價")
        stop_val = st.number_input("保護性停損價 ($)", min_value=0.01, value=float(max(0.01, auto_atr_stop))) if attach_stop else None

    with r_col:
        gatekeeper = PreTradeRiskGatekeeper()
        proposal_obj = OrderProposal(
            symbol=sel_sym,
            side=OrderSide(ord_side),
            quantity=float(ord_qty),
            order_type=OrderType.LMT,
            limit_price=user_lmt if user_lmt > 0 else None,
            stop_loss_price=stop_val,
        )
        check_res = gatekeeper.evaluate(
            broker,
            market_data,
            proposal_obj,
            quote_override=quote_preview,
            now=now_gate,
            pending_orders=st.session_state.pending_orders,
        )

        render_verdict_box(
            check_res.verdict,
            f"守門員裁決：{check_res.verdict_title}",
            check_res.reasons + check_res.recommendations,
        )
        st.write("")

        m1, m2 = st.columns(2)
        m1.metric(
            "下單後超額流動性",
            f"${check_res.post_excess_liquidity:,.0f}",
            f"{check_res.post_excess_liquidity - check_res.pre_excess_liquidity:+,.0f} USD",
        )
        m2.metric(
            "下單後 IB Cushion",
            f"{check_res.post_cushion_pct:.1f}%",
            f"{check_res.post_cushion_pct - check_res.pre_cushion_pct:+.1f}%",
        )
        m3, m4 = st.columns(2)
        m3.metric(
            "單筆停損風險 (% NLV)",
            f"{check_res.stop_loss_risk_pct_nlv:.2f}%" if check_res.stop_loss_risk_pct_nlv is not None else "無法評估",
            (
                f"-${check_res.stop_loss_risk_usd:,.0f}"
                if check_res.stop_loss_risk_usd is not None
                else "缺 ATR 或停損價"
            ),
            delta_color=(
                "off"
                if check_res.stop_loss_risk_usd is None
                else ("inverse" if (check_res.stop_loss_risk_pct_nlv or 0.0) > 2.0 else "normal")
            ),
        )
        m4.metric(
            "自訂門檻數量上限",
            f"{check_res.max_safe_quantity:g}" if check_res.max_safe_quantity is not None else "無法評估",
            f"流動性：{check_res.market_liquidity_grade.split(' ')[0]}",
            delta_color="off",
        )

        # 第 2 項必做：限價合理性防呆二次確認
        collar_triggered, collar_warn_text = check_limit_price_collar(
            OrderSide(ord_side), user_lmt if user_lmt > 0 else None, quote_preview
        )
        collar_confirmed = True
        if collar_triggered:
            st.warning(f"⚠️ **限價偏離防呆攔截**：{collar_warn_text}")
            collar_confirmed = st.checkbox(
                "我已再次核對委託限價與小數點無誤，確認要以此偏離限價送出",
                key=f"collar_ack_{sel_sym}_{ord_side}_{user_lmt}",
            )

        can_click = check_res.submit_allowed and (user_lmt > 0) and collar_confirmed
        if not check_res.submit_allowed and check_res.submit_block_reason:
            st.caption(f"🚫 送單按鈕已停用：{check_res.submit_block_reason}")
        elif user_lmt <= 0:
            st.caption("🚫 請先輸入大於 0 的委託限價。")

        btn_c1, btn_c2 = st.columns(2)
        if btn_c1.button(
            "✅ 送出目前委託",
            key="direct_exec_btn",
            type="primary",
            disabled=not can_click,
            width="stretch",
        ):
            # 送出前再重新抓取並檢查一次報價新鮮度（防止畫面停留超過 60 秒）
            re_q = broker.get_quote(sel_sym)
            ok_ev, ok_sub, blk_reason, _ = evaluate_quote_gate(
                summary.is_live_ib, summary.is_paper_account, summary.real_trading_blocked, re_q
            )
            if not ok_ev or not ok_sub:
                st.error(f"送出前即時複檢未通過：{blk_reason}")
            else:
                broker.execute_order(proposal_obj)
                st.success(f"已送出委託：{ord_side} {ord_qty:g} {sel_sym} @ ${user_lmt:,.4f}！")
                st.rerun()

        safe_q_val = check_res.max_safe_quantity
        can_click_safe = (
            can_click
            and safe_q_val is not None
            and safe_q_val > 0
            and safe_q_val != ord_qty
        )
        safe_btn_label = (
            f"🛡️ 套用上限 ({safe_q_val:,.0f}) 下單"
            if (safe_q_val is not None and safe_q_val > 0)
            else "🛡️ 套用門檻上限（不適用）"
        )
        if btn_c2.button(
            safe_btn_label,
            key="safe_exec_btn",
            disabled=not can_click_safe,
            width="stretch",
        ):
            re_q = broker.get_quote(sel_sym)
            ok_ev, ok_sub, blk_reason, _ = evaluate_quote_gate(
                summary.is_live_ib, summary.is_paper_account, summary.real_trading_blocked, re_q
            )
            if not ok_ev or not ok_sub:
                st.error(f"送出前即時複檢未通過：{blk_reason}")
            else:
                safe_prop = OrderProposal(
                    symbol=sel_sym,
                    side=OrderSide(ord_side),
                    quantity=float(safe_q_val or 1.0),
                    order_type=OrderType.LMT,
                    limit_price=user_lmt,
                    stop_loss_price=check_res.suggested_stop_loss or stop_val,
                )
                broker.execute_order(safe_prop)
                st.success(f"已依安全上限送出：{ord_side} {safe_q_val:g} {sel_sym}！")
                st.rerun()


# ======================================================================
# Tab 3: 美股動態網格 + 破網停損全滿壓力模擬器
# ======================================================================
with tab_grid:
    st.markdown("#### 🕸️ 美股動態網格 + 破網停損壓力測試（驗證跌穿下界全滿倉時是否會先觸發自動平倉）")
    gc_left, gc_right = st.columns([1.05, 2.15])

    with gc_left:
        stk_symbols = [k for k, v in DEFAULT_ASSET_CATALOG.items() if v.asset_class.value == "STK"]
        for c_k, c_v in market_data.custom_profiles.items():
            if c_v.asset_class.value == "STK" and c_k not in stk_symbols:
                stk_symbols.append(c_k)
        grid_sym = st.selectbox("網格標的代號", options=stk_symbols, index=0)
        g_prof = market_data.get_profile(grid_sym)
        g_quote = broker.get_quote(grid_sym)
        g_px = (g_quote.reference_price if g_quote else None) or g_prof.price
        g_px_txt = f"${g_px:,.2f}" if g_px else "無報價"
        g_atr_txt = f"${g_prof.atr_14:,.2f}" if g_prof.atr_14 is not None else "缺資料"
        g_beta_txt = f"{g_prof.beta:.2f}" if g_prof.beta is not None else "缺資料"
        st.caption(f"參考價 `{g_px_txt}` ｜ ATR(14) `{g_atr_txt}` ｜ Beta `{g_beta_txt}`")

        grid_n = st.slider("網格格數 (Grid Count)", min_value=4, max_value=20, value=8)
        grid_shares = st.number_input("每格買入股數 (Shares per Grid)", min_value=1.0, value=30.0, step=5.0)
        custom_bounds = st.checkbox(
            "手動自訂上下界與破網停損價",
            value=(g_prof.atr_14 is None),
            help="缺 ATR 資料時請勾選此項手動設定上下界與破網停損價。",
        )
        if custom_bounds:
            base_p = g_px or 100.0
            base_atr = g_prof.atr_14 or (base_p * 0.03)
            g_low = st.number_input("網格下界 ($)", value=round(max(1.0, base_p - 3.5 * base_atr), 2))
            g_high = st.number_input("網格上界 ($)", value=round(base_p + 2.5 * base_atr, 2))
            g_stop = st.number_input("破網硬停損價 ($)", value=round(max(0.5, g_low - 1.25 * base_atr), 2))
        else:
            g_low, g_high, g_stop = None, None, None

    with gc_right:
        grid_sim = GridMarginSimulator()
        g_res = grid_sim.simulate(
            broker=broker,
            market_data=market_data,
            symbol=grid_sym,
            grid_count=grid_n,
            shares_per_grid=grid_shares,
            lower_price=g_low,
            upper_price=g_high,
            stop_loss_price=g_stop,
        )

        render_verdict_box(
            g_res.verdict,
            (
                f"{g_res.symbol} 網格區間 [${g_res.lower_price:,.2f} ~ ${g_res.upper_price:,.2f}] ｜ 破網停損價 ${g_res.stop_loss_price:,.2f}"
                if g_res.verdict != RiskVerdict.UNAVAILABLE
                else f"{g_res.symbol} 網格模擬停用（資料不足）"
            ),
            g_res.notes,
        )
        if g_res.levels:
            st.write("")
            gm1, gm2 = st.columns(2)
            gm1.metric(
                "單格間距",
                f"${g_res.grid_step_usd:,.2f}",
                f"間距 {g_res.grid_step_pct:.1f}% · 每格 ${g_res.est_profit_per_grid_usd:,.0f}",
                delta_color="off",
            )
            gm2.metric(
                "滿倉最大累積本金",
                f"${g_res.total_capital_required_usd:,.0f}",
                f"累積買入 {g_res.total_max_shares:,.0f} 股",
                delta_color="off",
            )
            gm3, gm4 = st.columns(2)
            gm3.metric(
                "破網停損點超額流動性",
                f"${g_res.worst_case_excess_liquidity_at_stop:,.0f}",
                f"Cushion {g_res.worst_case_cushion_at_stop_pct:.1f}%",
                delta_color="off",
            )
            gm4.metric(
                "自訂門檻每格上限",
                f"{g_res.safe_shares_per_grid:,.0f} 股/格",
                f"僅計本網格停損虧損 {g_res.total_loss_at_stop_pct_nlv:.1f}% NLV（不含既有持倉）",
                delta_color="off",
            )

            lvl_labels = [
                f"第{r.level_index}格 (${r.trigger_price})" if i < len(g_res.levels) - 1 else f"🛑 破網停損 (${r.trigger_price})"
                for i, r in enumerate(g_res.levels)
            ]
            fig_grid = go.Figure()
            fig_grid.add_trace(
                go.Bar(
                    x=lvl_labels,
                    y=[r.projected_maint_margin for r in g_res.levels],
                    name="累積維持保證金需求 (MMR)",
                    marker_color="rgba(245, 158, 11, 0.55)",
                )
            )
            fig_grid.add_trace(
                go.Scatter(
                    x=lvl_labels,
                    y=[r.projected_excess_liquidity for r in g_res.levels],
                    mode="lines+markers",
                    name="剩餘超額流動性 (Excess Liquidity)",
                    line=dict(color="#38bdf8", width=3),
                    marker=dict(size=9),
                )
            )
            fig_grid.add_hline(
                y=0,
                line_dash="dash",
                line_color="#ef4444",
                annotation_text="IBKR 自動平倉線 ($0 Excess Liquidity)",
                annotation_position="bottom right",
            )
            fig_grid.update_layout(
                title=dict(
                    text="破網壓力曲線：超額流動性 vs. 維持保證金",
                    y=0.96,
                    x=0.01,
                    xanchor="left",
                    font=dict(size=14),
                ),
                height=370,
                margin=dict(l=20, r=20, t=70, b=20),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(15,23,42,0.5)",
                yaxis=dict(automargin=True),
                legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
            )
            st.plotly_chart(fig_grid, width="stretch", config={"displayModeBar": False})


# ======================================================================
# Tab 4: 五大總經支柱 ＋ 未來財報／會議日曆 ＋ 歷史經濟事件壓力測試
# ======================================================================
with tab_stress:
    macro_provider: MacroContextProvider = st.session_state.macro_provider
    macro_snap = macro_provider.get_snapshot(market_data.data_mode)

    macro_heading = {
        "live": "#### 🌐 五大總經支柱即時看板（NY Fed · FRED · Yahoo 聯網數據）",
        "custom": "#### 🌐 五大總經支柱看板（手動自訂假設）",
    }.get(market_data.data_mode, "#### 🌐 五大總經支柱看板（示範基準資料・非即時報價）")
    st.markdown(macro_heading)

    def _fmt_macro_delta(key: str, suffix: str = "", scale: float = 1.0, decimals: int = 2) -> tuple[str, str]:
        deltas_map = getattr(macro_snap, "deltas", None) or {}
        units_map = getattr(macro_snap, "delta_units", None) or {}
        d_val = deltas_map.get(key)
        period = units_map.get(key, "較前次")
        if d_val is None:
            return f"{period} 無前值", "sub-neutral"
        v = d_val * scale
        if abs(v) < 10 ** (-(decimals + 1)):
            return f"━ {period} 持平 (0{suffix})", "sub-neutral"
        if v > 0:
            return f"▲ {period} 增加 +{v:.{decimals}f}{suffix}", "sub-bad" if key in ("vix", "cpi_yoy_pct", "unemployment_rate_pct", "hy_credit_spread_pct", "us10y_yield_pct", "ibkr_usd_margin_apr_est") else "sub-good"
        return f"▼ {period} 減少 {v:.{decimals}f}{suffix}", "sub-good" if key in ("vix", "cpi_yoy_pct", "unemployment_rate_pct", "hy_credit_spread_pct", "us10y_yield_pct", "ibkr_usd_margin_apr_est") else "sub-bad"

    effr_src_lbl = source_label(macro_snap.data_sources.get("fed_funds_rate_pct", "missing"))
    vix_d_txt, vix_d_cls = _fmt_macro_delta("vix", "", 1.0, 2)
    y10_d_txt, y10_d_cls = _fmt_macro_delta("us10y_yield_pct", "%", 1.0, 2)
    dxy_d_txt, dxy_d_cls = _fmt_macro_delta("dxy_index", "", 1.0, 2)
    apr_d_txt, apr_d_cls = _fmt_macro_delta("ibkr_usd_margin_apr_est", "%", 1.0, 2)
    cpi_d_txt, cpi_d_cls = _fmt_macro_delta("cpi_yoy_pct", "%", 1.0, 2)
    un_d_txt, un_d_cls = _fmt_macro_delta("unemployment_rate_pct", "%", 1.0, 1)
    sp_d_txt, sp_d_cls = _fmt_macro_delta("yield_spread_10y2y_pct", "%", 1.0, 2)
    hy_d_txt, _ = _fmt_macro_delta("hy_credit_spread_pct", "%", 1.0, 2)
    wal_d_txt, wal_d_cls = _fmt_macro_delta("fed_balance_sheet_trillion", "B", 1000.0, 1)

    macro_cards = [
        (
            "① 美國 CPI 通膨年增率",
            f"{macro_snap.cpi_yoy_pct:.2f}%" if macro_snap.cpi_yoy_pct is not None else "缺資料",
            cpi_d_txt,
            cpi_d_cls,
            f"來源：{source_label(macro_snap.data_sources.get('cpi_yoy_pct', 'missing'))}",
        ),
        (
            "② 美國失業率 (UNRATE)",
            f"{macro_snap.unemployment_rate_pct:.1f}%" if macro_snap.unemployment_rate_pct is not None else "缺資料",
            un_d_txt,
            un_d_cls,
            f"來源：{source_label(macro_snap.data_sources.get('unemployment_rate_pct', 'missing'))}",
        ),
        (
            "③ 10Y-2Y 利差 / HY 信用利差",
            (
                f"{macro_snap.yield_spread_10y2y_pct:+.2f}% / {macro_snap.hy_credit_spread_pct:.2f}%"
                if (macro_snap.yield_spread_10y2y_pct is not None and macro_snap.hy_credit_spread_pct is not None)
                else (f"{macro_snap.yield_spread_10y2y_pct:+.2f}%" if macro_snap.yield_spread_10y2y_pct is not None else "缺資料")
            ),
            f"10Y-2Y {sp_d_txt.split(' ', 1)[-1]} · HY {hy_d_txt.split(' ', 1)[-1]}",
            sp_d_cls,
            f"來源：{source_label(macro_snap.data_sources.get('yield_spread_10y2y_pct', 'missing'))}",
        ),
        (
            "④ 美元指數 (DXY)",
            f"{macro_snap.dxy_index:.1f}" if macro_snap.dxy_index is not None else "缺資料",
            dxy_d_txt,
            dxy_d_cls,
            f"來源：{source_label(macro_snap.data_sources.get('dxy_index', 'missing'))}",
        ),
        (
            "⑤ Fed 資產負債表 (WALCL)",
            f"${macro_snap.fed_balance_sheet_trillion:.2f}T" if macro_snap.fed_balance_sheet_trillion is not None else "缺資料",
            wal_d_txt,
            wal_d_cls,
            f"{macro_snap.fed_qt_qe_status} · {source_label(macro_snap.data_sources.get('fed_balance_sheet_trillion', 'missing'))}",
        ),
        (
            "CBOE VIX 恐慌指數",
            f"{macro_snap.vix:.1f}" if macro_snap.vix is not None else "缺資料",
            vix_d_txt,
            vix_d_cls,
            f"來源：{source_label(macro_snap.data_sources.get('vix', 'missing'))}",
        ),
        (
            "美國 10 年公債殖利率",
            f"{macro_snap.us10y_yield_pct:.2f}%" if macro_snap.us10y_yield_pct is not None else "缺資料",
            y10_d_txt,
            y10_d_cls,
            f"來源：{source_label(macro_snap.data_sources.get('us10y_yield_pct', 'missing'))}",
        ),
        (
            "估算 IBKR 美元融資利率",
            f"{macro_snap.ibkr_usd_margin_apr_est:.2f}%" if macro_snap.ibkr_usd_margin_apr_est is not None else "未設定",
            apr_d_txt,
            apr_d_cls,
            f"EFFR {macro_snap.fed_funds_rate_pct:.2f}%+1.5% · {effr_src_lbl}" if macro_snap.fed_funds_rate_pct is not None else "需填基準利率",
        ),
    ]
    cards_html = "".join(
        f"<div class='kpi-card' style='padding:12px 14px;'>"
        f"<div class='kpi-label' style='font-size:0.78rem; white-space:normal;'>{html.escape(title)}</div>"
        f"<div class='kpi-val' style='font-size:clamp(1.02rem, 1.3vw, 1.25rem); margin:4px 0 3px; white-space:normal; word-break:break-word; line-height:1.25;'>{html.escape(val)}</div>"
        f"<div class='kpi-sub {d_cls}' style='font-size:0.76rem; white-space:normal;'>{html.escape(d_txt)}</div>"
        f"<div style='font-size:0.71rem; color:#94a3b8; margin-top:3px; white-space:normal;'>{html.escape(src_txt)}</div>"
        f"</div>"
        for title, val, d_txt, d_cls, src_txt in macro_cards
    )
    st.markdown(
        f"<style>.macro-grid-4x2{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:12px;}}@media(max-width:900px){{.macro-grid-4x2{{grid-template-columns:repeat(2,minmax(0,1fr));}}}}</style>"
        f"<div class='macro-grid-4x2'>{cards_html}</div>",
        unsafe_allow_html=True,
    )

    if market_data.data_mode == "live" and any(
        macro_snap.data_sources.get(k) == "missing"
        for k in ("cpi_yoy_pct", "unemployment_rate_pct", "yield_spread_10y2y_pct", "fed_balance_sheet_trillion")
    ):
        rc1, rc2 = st.columns([3.8, 1.2])
        rc1.info(
            "⚠️ **聖路易聯準會 (FRED) 公開伺服器目前暫時逾時無回應**（常見於週末系統維護）。"
            "系統嚴格不捏造假數值；你可以稍後點右側按鈕重試、於下方展開手動填入，或切換為「內建示範資料」展示。"
        )
        if rc2.button("🔄 重試連線 FRED", width="stretch", key="retry_fred_btn"):
            macro_provider.clear_live_cache()
            st.rerun()

    with st.expander("📖 查看五大總經支柱傳導說明（並可自訂總經基準假設）", expanded=False):
        for m_note in macro_snap.transmission_notes:
            st.markdown(f"- {m_note}")
        st.caption("✏️ 若需測試不同通膨、利率、信用利差或流動性環境，可直接調整下方總經基準並套用：")
        me1, me2, me3, me4 = st.columns(4)
        in_vix = me1.number_input("自訂 VIX", min_value=5.0, max_value=100.0, value=float(macro_snap.vix or 18.5), step=1.0)
        in_10y = me2.number_input("自訂 US10Y (%)", min_value=0.0, max_value=12.0, value=float(macro_snap.us10y_yield_pct or 4.25), step=0.25)
        in_dxy = me3.number_input("自訂 DXY", min_value=70.0, max_value=140.0, value=float(macro_snap.dxy_index or 105.2), step=1.0)
        in_fed = me4.number_input("自訂 EFFR (%)", min_value=0.0, max_value=12.0, value=float(macro_snap.fed_funds_rate_pct or 3.89), step=0.25)
        me5, me6, me7, me8 = st.columns(4)
        in_cpi = me5.number_input("自訂 CPI 年增率 (%)", min_value=-2.0, max_value=15.0, value=float(macro_snap.cpi_yoy_pct or 2.75), step=0.1)
        in_unemp = me6.number_input("自訂失業率 (%)", min_value=1.0, max_value=15.0, value=float(macro_snap.unemployment_rate_pct or 4.0), step=0.1)
        in_t10y2y = me7.number_input("自訂 10Y-2Y 利差 (%)", min_value=-3.0, max_value=4.0, value=float(macro_snap.yield_spread_10y2y_pct if macro_snap.yield_spread_10y2y_pct is not None else 0.22), step=0.1)
        in_hy = me8.number_input("自訂 HY 信用利差 (%)", min_value=1.0, max_value=15.0, value=float(macro_snap.hy_credit_spread_pct or 3.55), step=0.25)
        if st.button("💾 套用自訂總經基準", key="save_macro_btn"):
            macro_provider.set_custom_macro(
                vix=in_vix,
                us10y_yield_pct=in_10y,
                dxy_index=in_dxy,
                fed_funds_rate_pct=in_fed,
                cpi_yoy_pct=in_cpi,
                unemployment_rate_pct=in_unemp,
                yield_spread_10y2y_pct=in_t10y2y,
                hy_credit_spread_pct=in_hy,
                fed_balance_sheet_trillion=macro_snap.fed_balance_sheet_trillion,
            )
            st.toast("已更新五大總經基準假設", icon="🌐")
            st.rerun()

    # ------------------------------------------------------------------
    # 未來財報與總經重大會議事件日曆（事件跳空風險預警）
    # ------------------------------------------------------------------
    st.markdown("#### 📅 未來公司財報與總經重大會議日曆（事件跳空風險預警）")
    held_syms_list = [p.symbol for p in positions if p.asset_class.value == "STK"]
    major_ai_set = set(MAJOR_AI_EARNINGS_SYMBOLS)
    cal_c1, cal_c2 = st.columns([1.1, 2.9])
    cal_days = cal_c1.slider("檢視未來天數", min_value=14, max_value=120, value=90, step=7, key="cal_days_slider")
    cal_filter = cal_c2.radio(
        "篩選事件類型",
        options=["all", "macro", "summit", "earnings", "ai", "held"],
        horizontal=True,
        format_func=lambda x: {
            "all": "全部事件",
            "macro": "🏛️ 僅看總經會議／數據",
            "summit": "🌐 僅看高峰會／川習會",
            "earnings": "📊 僅看公司財報",
            "ai": "🤖 僅看大型 AI 公司財報",
            "held": "⭐ 僅看目前持倉財報",
        }[x],
    )
    upcoming_evs = macro_provider.get_upcoming_events(
        held_symbols=held_syms_list,
        days_ahead=cal_days,
        data_mode=market_data.data_mode,
    )
    if cal_filter == "macro":
        filtered_evs = [e for e in upcoming_evs if e.category not in ("公司財報", "國際高峰會")]
    elif cal_filter == "summit":
        filtered_evs = [e for e in upcoming_evs if e.category == "國際高峰會"]
    elif cal_filter == "earnings":
        filtered_evs = [e for e in upcoming_evs if e.category == "公司財報"]
    elif cal_filter == "ai":
        filtered_evs = [
            e for e in upcoming_evs
            if e.category == "公司財報" and e.symbol and e.symbol.upper() in major_ai_set
        ]
    elif cal_filter == "held":
        filtered_evs = [e for e in upcoming_evs if e.is_held_position]
    else:
        filtered_evs = upcoming_evs

    imminent_evs = [e for e in upcoming_evs if e.days_until is not None and e.days_until <= 14]
    if imminent_evs:
        imm_txt = " ｜ ".join(
            f"**D-{e.days_until} ({e.event_date}{(' ' + getattr(e, 'weekday_zh', '')) if getattr(e, 'weekday_zh', '') else ''} · 台北 {getattr(e, 'taipei_time_label', '')})** {e.title}"
            + (
                " ⭐持倉"
                if e.is_held_position
                else (
                    " 🌐高峰會"
                    if e.category == "國際高峰會"
                    else (" 🤖大型AI" if e.symbol and e.symbol.upper() in major_ai_set else "")
                )
            )
            for e in imminent_evs[:4]
        )
        st.warning(f"⏰ **未來 14 天內高波動事件預警**：{imm_txt}")

    if filtered_evs:
        def _fmt_cal_symbol(ev: Any) -> str:
            if ev.category == "國際高峰會" and not ev.symbol:
                return "地緣政治／全球股匯"
            sym = (ev.symbol or "").upper()
            is_ai = sym in major_ai_set
            if ev.is_held_position and is_ai:
                return f"{ev.symbol} (目前持倉・大型 AI)"
            if ev.is_held_position:
                return f"{ev.symbol} (目前持倉)"
            if is_ai:
                return f"{ev.symbol} (大型 AI 指標)"
            return ev.symbol or "總經全市場"

        def _fmt_cal_title(ev: Any) -> str:
            if ev.is_held_position:
                return f"⭐ {ev.title}"
            if ev.category == "國際高峰會":
                return f"🌐 {ev.title}"
            if ev.symbol and ev.symbol.upper() in major_ai_set:
                return f"🤖 {ev.title}"
            return ev.title

        render_fin_table(
            [
                {
                    "倒數": f"D-{e.days_until}" if e.days_until is not None else "-",
                    "日期（美東／當地）": f"{e.event_date} ({getattr(e, 'weekday_zh', '')})" if getattr(e, "weekday_zh", "") else e.event_date,
                    "公布時間（台北 UTC+8）": getattr(e, "taipei_time_label", "") or "-",
                    "類型": e.category,
                    "事件名稱": _fmt_cal_title(e),
                    "關聯標的": _fmt_cal_symbol(e),
                    "預期跳空": f"{e.expected_gap_atr_mult:.1f}x ATR",
                    "對帳戶與價格之風險傳導": e.impact_note,
                    "來源": source_label(e.source),
                }
                for e in filtered_evs
            ]
        )
    else:
        st.info("所選範圍內無符合條件之即將發生事件。")

    ai_syms_str = " / ".join(MAJOR_AI_EARNINGS_SYMBOLS)
    if market_data.data_mode == "live":
        found_earn_syms = {
            e.symbol.upper()
            for e in upcoming_evs
            if e.category == "公司財報" and e.symbol
        }
        unannounced_syms = [s for s in held_syms_list if s.upper() not in found_earn_syms]
        if unannounced_syms:
            st.caption(
                f"📡 **聯網即時財報日曆**：總經會議與國際高峰會（含川習會、WEF 達沃斯、MSC、G7／G20）依據官方公開排程；"
                f"個股財報自動追蹤**目前持倉**與**大型 AI 指標股（{ai_syms_str}）**，優先查詢 Nasdaq 公開日曆，未正式公告者依前季實際財報日 +91 天推算並標註「非官方」。"
                f"無季報（如 ETF）或查詢無資料之持倉：`{', '.join(unannounced_syms)}`。"
            )
        else:
            st.caption(
                f"📡 **聯網即時財報日曆**：總經會議與國際高峰會（含川習會、WEF 達沃斯、MSC、G7／G20）依據官方公開排程；"
                f"已自動追蹤**目前持倉**與**大型 AI 指標股（{ai_syms_str}）**之 Nasdaq 公開日曆（未正式公告者依前季實際財報日推算並標註「非官方」）。"
            )
    else:
        st.caption(
            f"📘 **資料來源說明**：總經會議與國際高峰會（含川習會、WEF 達沃斯、MSC、G7／G20）依據官方公開排程；"
            f"示範模式已內建**大型 AI 指標股（{ai_syms_str}）**與示範持倉之「往年慣例預估・示範」財報，切換至「本機聯網計算」將自動查詢 Nasdaq 即時財報日曆。"
        )

    with st.expander("➕ 新增自訂公司財報、國際高峰會或總經會議日期", expanded=False):
        ae1, ae2, ae3, ae4 = st.columns([1.2, 1.8, 1.0, 1.0])
        new_ev_date = ae1.date_input("事件日期", value=datetime.now(timezone.utc).date(), key="new_ev_date")
        new_ev_title = ae2.text_input("事件名稱", value="MSFT 季度財報公布（盤後）", key="new_ev_title")
        new_ev_cat = ae3.selectbox("分類", options=["公司財報", "國際高峰會", "FOMC 利率決議", "CPI 通膨數據", "非農就業 NFP", "央行會議", "自訂事件"], key="new_ev_cat")
        new_ev_sym = ae4.text_input("標的代號（選填）", value="MSFT", key="new_ev_sym")
        ae5, ae6, ae7 = st.columns([1.2, 0.9, 2.5])
        time_slot_options = {
            "after_hours": "美股盤後（16:00 ET）",
            "pre_market": "美股盤前（09:30 ET 前）",
            "08:30": "美東 08:30（CPI / NFP / PCE）",
            "14:00": "美東 14:00（FOMC 決議）",
            "": "未定 / 不指定",
        }
        new_ev_slot = ae5.selectbox(
            "公布時段（自動換算台北時間）",
            options=list(time_slot_options.keys()),
            format_func=lambda k: time_slot_options[k],
            key="new_ev_slot",
        )
        new_ev_gap = ae6.number_input("預期跳空 (x ATR)", min_value=1.0, max_value=10.0, value=4.0, step=0.5, key="new_ev_gap")
        new_ev_note = ae7.text_input("風險傳導備註", value="盤後財報指引變動可能導致隔夜跳空穿價。", key="new_ev_note")
        if st.button("📅 加入事件日曆", key="add_cal_ev_btn"):
            macro_provider.add_custom_calendar_event(
                event_date=new_ev_date.isoformat(),
                title=new_ev_title,
                category=new_ev_cat,
                symbol=new_ev_sym if new_ev_cat == "公司財報" or new_ev_sym.strip() else None,
                expected_gap_atr_mult=new_ev_gap,
                impact_note=new_ev_note,
                local_time=new_ev_slot or None,
                local_tz="America/New_York",
            )
            st.toast(f"已將「{new_ev_title}」加入事件日曆", icon="📅")
            st.rerun()

    st.markdown("#### 🌪️ 真實歷史經濟事件壓力測試（官方保證金雙公式校準＋缺 Beta 區間估算）")
    ev_keys = ["custom"] + list(HISTORICAL_MACRO_EVENTS.keys())
    selected_ev_key = st.selectbox(
        "選擇歷史經濟事件劇本（自動帶入對應 SPY 跌幅、保證金倍數與匯率衝擊，或選自訂滑桿）",
        options=ev_keys,
        index=1,
        format_func=lambda k: (
            "🎛️ 手動自訂滑桿參數"
            if k == "custom"
            else f"📉 {HISTORICAL_MACRO_EVENTS[k].name}（{HISTORICAL_MACRO_EVENTS[k].period}）"
        ),
    )
    active_ev = HISTORICAL_MACRO_EVENTS.get(selected_ev_key)
    if active_ev is not None:
        usd_debt = abs(min(0.0, next((c.cash_balance for c in currencies if c.currency == "USD"), 0.0)))
        extra_rate_cost = usd_debt * (active_ev.rate_hike_bps / 10000.0) if active_ev.rate_hike_bps > 0 else 0.0
        gap_loss_est = sum(
            abs(p.quantity) * (p.atr_14 * active_ev.gap_atr_mult)
            for p in positions
            if p.asset_class.value == "STK" and p.atr_14 is not None
        )
        st.markdown(
            f"<div class='philosophy-banner'>"
            f"<b>📊 經濟面觸發因子（{html.escape(active_ev.period)}）：</b>{html.escape(active_ev.macro_driver)}<br>"
            f"<b>🔗 金融傳導機制：</b>{html.escape(active_ev.transmission_chain)}<br>"
            f"<b>📌 附加量化影響：</b>"
            f"事件日隔夜跳空假設 <code>{active_ev.gap_atr_mult:.1f}x ATR</code>（現有股票持倉單日跳空風險估計 <code>${gap_loss_est:,.0f}</code>）"
            + (
                f" ｜ 升息 <code>+{active_ev.rate_hike_bps} bps</code> 使目前負美元借款額外增加年息約 <code>${extra_rate_cost:,.0f}/年</code>"
                if active_ev.rate_hike_bps > 0 and usd_debt > 0
                else ""
            )
            + "</div>",
            unsafe_allow_html=True,
        )
        bond_held = [p.symbol for p in positions if p.symbol.upper() in ("TLT", "IEF", "EDV", "ZROZ", "BND", "AGG")]
        if active_ev.rate_hike_bps >= 100 and bond_held:
            st.caption(
                f"⚠️ **長債利率久期提醒**：目前持倉含債券 ETF（`{', '.join(bond_held)}`），下方壓力表係依股票對 SPY 之 Beta 估算；"
                f"在大幅升息情境（`+{active_ev.rate_hike_bps} bps`）下，長天期美債（如 TLT 久期約 16~17 年）實際跌幅可能達 25%~35%+，顯著高於股票 Beta 推估值。"
            )

    def_spy = float(active_ev.spy_shock_pct) if active_ev else -20.0
    def_mh = float(active_ev.margin_hike_mult) if active_ev else 1.50
    def_fx = float(active_ev.fx_shock_pct) if active_ev else 8.0

    sc1, sc2, sc3, sc4 = st.columns(4)
    custom_spy = sc1.slider("大盤 (SPY) 跌幅 (%)", min_value=-60.0, max_value=0.0, value=def_spy, step=0.5, key=f"spy_{selected_ev_key}")
    custom_mh = sc2.slider("IB 調升維持保證金倍數", min_value=1.0, max_value=4.0, value=def_mh, step=0.05, key=f"mh_{selected_ev_key}")
    custom_fx_s = sc3.slider("非美抵押貨幣貶值幅度 (%)", min_value=0.0, max_value=40.0, value=def_fx, step=1.0, key=f"fx_{selected_ev_key}")
    pos_scale = sc4.slider(
        "模擬融資擴倉倍數 (What-If 槓桿)",
        min_value=1.0,
        max_value=8.0,
        value=1.0,
        step=0.5,
        help="1.0x 代表目前實際持倉；若帳上無融資借款，可拉高至 4x~6x 模擬融資滿倉後的保證金壓力。",
    )

    tester = PortfolioStressTester(target_min_cushion_pct=15.0)
    stress_rep = tester.run_stress_test(
        broker=broker,
        custom_spy_shock_pct=custom_spy,
        custom_margin_hike_mult=custom_mh,
        custom_fx_shock_pct=custom_fx_s,
        position_scale=pos_scale,
    )

    if stress_rep.data_insufficient:
        st.warning(
            f"⚠️ **資料不足，結果僅供參考**：共有 `{len(stress_rep.beta_missing_symbols)}` 檔、占股票持倉市值 `{stress_rep.beta_uncovered_pct:.1f}%` 缺少長期歷史 Beta（超過 20% 門檻）。"
        )

    for note in stress_rep.summary_notes:
        st.info(note)

    # 經濟面 → 帳戶強平「互動瀑布拆解圖」（Macro-to-Margin Waterfall Chart）
    wf_row = stress_rep.scenarios[-1]
    wf_base = float(getattr(wf_row, "baseline_excess_liquidity", summary.excess_liquidity))
    wf_eq = float(wf_row.projected_portfolio_pnl_usd)
    wf_fx = float(wf_row.projected_fx_impact_usd)
    wf_mmr = float(getattr(wf_row, "margin_change_impact_usd", -(wf_row.projected_maint_margin - summary.maint_margin_req)))
    wf_final = float(wf_row.projected_excess_liquidity)
    wf_title_tag = active_ev.name if active_ev is not None else f"自訂情境 (SPY {custom_spy:+.0f}% / 保證金 x{custom_mh:.2f} / 匯率 -{custom_fx_s:.0f}%)"

    def _fmt_wf_val(v: float, signed: bool = True) -> str:
        if signed:
            return f"+${v:,.0f}" if v >= 0 else f"-${abs(v):,.0f}"
        return f"${v:,.0f}" if v >= 0 else f"-${abs(v):,.0f}"

    fig_wf = go.Figure(
        go.Waterfall(
            name="超額流動性傳導",
            orientation="v",
            measure=["absolute", "relative", "relative", "relative", "total"],
            x=[
                "目前基準<br>超額流動性",
                "① 股市衝擊<br>(SPY × Beta)",
                "② 強美元匯損<br>(非美現金抵押)",
                "③ 保證金變動<br>(IBKR MMR)",
                "壓力後剩餘<br>超額流動性",
            ],
            textposition="outside",
            text=[
                _fmt_wf_val(wf_base, signed=False),
                _fmt_wf_val(wf_eq, signed=True),
                _fmt_wf_val(wf_fx, signed=True),
                _fmt_wf_val(wf_mmr, signed=True),
                _fmt_wf_val(wf_final, signed=False),
            ],
            y=[wf_base, wf_eq, wf_fx, wf_mmr, wf_final],
            connector={"line": {"color": "rgba(148, 163, 184, 0.45)", "width": 1.5, "dash": "dot"}},
            decreasing={"marker": {"color": "#ef4444"}},
            increasing={"marker": {"color": "#10b981"}},
            totals={"marker": {"color": "#38bdf8" if wf_final > 0 else "#dc2626"}},
        )
    )
    fig_wf.add_hline(
        y=0,
        line_dash="dash",
        line_color="#ef4444",
        line_width=2,
        annotation_text="IBKR 盤中自動平倉線 ($0 Excess Liquidity)",
        annotation_position="bottom right",
        annotation_font_color="#fca5a5",
    )
    fig_wf.update_layout(
        title=dict(
            text=f"🌊 經濟面 → 帳戶強平傳導瀑布拆解圖：{wf_title_tag}",
            y=0.96,
            x=0.01,
            xanchor="left",
            font=dict(size=15),
        ),
        height=390,
        margin=dict(l=24, r=24, t=72, b=32),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(15,23,42,0.5)",
        yaxis=dict(title="超額流動性 (USD)", tickprefix="$", gridcolor="rgba(148,163,184,0.15)"),
        showlegend=False,
    )
    st.plotly_chart(fig_wf, width="stretch")

    def _fmt_cushion_cell(row) -> str:
        if (
            row.cushion_pct_neutral is not None
            and row.cushion_pct_conservative is not None
            and abs(row.cushion_pct_neutral - row.cushion_pct_conservative) >= 0.05
        ):
            lo = min(row.cushion_pct_neutral, row.cushion_pct_conservative)
            hi = max(row.cushion_pct_neutral, row.cushion_pct_conservative)
            return f"{lo:.1f}% ~ {hi:.1f}%"
        return f"{row.projected_cushion_pct:.1f}%"

    render_fin_table(
        [
            {
                "壓力情境": r.scenario_label,
                "持倉損益預估": f"${r.projected_portfolio_pnl_usd:+,.0f}",
                "匯率折算衝擊": f"${r.projected_fx_impact_usd:+,.0f}",
                "壓力後淨值 (NLV)": f"${r.projected_nlv:,.0f}",
                "壓力後維持保證金": f"${r.projected_maint_margin:,.0f}",
                "壓力後超額流動性": f"${r.projected_excess_liquidity:,.0f}",
                "壓力後 Cushion (區間)": _fmt_cushion_cell(r),
                "診斷狀態": r.status_detail or r.status.value,
            }
            for r in stress_rep.scenarios
        ]
    )

    if stress_rep.deleveraging_plan:
        st.markdown("##### 🛠️ 動態減倉試算順序（依自訂公式：保證金釋放率 × Beta 貢獻 ÷ 滑價成本排序）")
        render_fin_table(
            [
                {
                    "排序": f"#{a.priority_rank}",
                    "標的": a.symbol,
                    "測試持倉數": f"{a.current_qty:g}",
                    "試算減碼數量": f"{a.suggested_sell_qty:g}",
                    "減碼市值 (USD)": f"${a.sell_notional_usd:,.0f}",
                    "釋放保證金": f"${a.margin_released_usd:,.0f}",
                    "壓力下提升流動性": f"+${a.excess_liquidity_gained_usd:,.0f}",
                    "效率評分": a.liquidity_release_score,
                    "入選原因": a.reason,
                }
                for a in stress_rep.deleveraging_plan
            ]
        )

        # 補充 B + 實盤鎖單：二次確認、重新讀取持倉與報價、高價差標的改用限價單防滑價
        if abs(pos_scale - 1.0) < 1e-3:
            if summary.real_trading_blocked:
                st.caption("🔒 真實帳戶已鎖定一鍵減倉送單功能。")
            else:
                confirm_delev = st.checkbox(
                    "⚠️ 我已核對上方減倉標的與股數，確認送出減倉委託（價差偏大標的將自動改用保護性限價單）",
                    key="confirm_delev_chk",
                )
                delev_btn_label = (
                    f"⚡ 執行上述減倉計畫（預估將壓力後 Cushion 拉回 {stress_rep.post_plan_cushion_pct:.1f}%）"
                    if stress_rep.post_plan_cushion_pct >= 15.0
                    else f"⚡ 執行最大幅度減倉（預估 Cushion {stress_rep.post_plan_cushion_pct:.1f}%，極端情境仍低於 15% 需額外補金）"
                )
                if st.button(
                    delev_btn_label,
                    type="primary",
                    disabled=not confirm_delev,
                ):
                    fresh_positions = {p.symbol: p for p in broker.get_positions()}
                    sent_msgs: List[str] = []
                    aborted_msgs: List[str] = []
                    for act in stress_rep.deleveraging_plan:
                        cur_p = fresh_positions.get(act.symbol)
                        if cur_p is None or abs(cur_p.quantity) < 1e-6:
                            aborted_msgs.append(f"{act.symbol}（帳上已無該持倉）")
                            continue
                        q_now = broker.get_quote(act.symbol)
                        ok_ev, ok_sub, blk_r, _ = evaluate_quote_gate(
                            summary.is_live_ib, summary.is_paper_account, summary.real_trading_blocked, q_now
                        )
                        if not ok_ev or not ok_sub:
                            aborted_msgs.append(f"{act.symbol}（{blk_r}）")
                            continue

                        side = OrderSide.SELL if cur_p.quantity > 0 else OrderSide.BUY
                        exec_qty = min(abs(cur_p.quantity), act.suggested_sell_qty)
                        sp_now = (q_now.spread_bps if q_now and q_now.spread_bps is not None else cur_p.spread_bps)
                        # 低流動性或價差不明標的改用限價單避免市價單滑價穿倉
                        if sp_now is None or sp_now > 15.0:
                            ref_p = (q_now.reference_price if q_now else None) or cur_p.market_price
                            collar_lmt = round(ref_p * (0.99 if side == OrderSide.SELL else 1.01), 4)
                            ord_p = OrderProposal(symbol=act.symbol, side=side, quantity=exec_qty, order_type=OrderType.LMT, limit_price=collar_lmt)
                        else:
                            ord_p = OrderProposal(symbol=act.symbol, side=side, quantity=exec_qty, order_type=OrderType.MKT)
                        broker.execute_order(ord_p)
                        sent_msgs.append(f"{side.value} {exec_qty:g} {act.symbol} ({ord_p.order_type.value})")

                    if sent_msgs:
                        st.success(f"已送出減倉委託：{'、'.join(sent_msgs)}")
                    if aborted_msgs:
                        st.warning(f"部分標的未送出：{'、'.join(aborted_msgs)}")
                    st.rerun()
        else:
            st.caption(f"💡 目前為模擬融資擴倉 `{pos_scale:.1f}x` 預演模式；將擴倉倍數調回 `1.0x` 即可對模擬帳本／Paper 帳戶測試減倉執行。")


# ======================================================================
# Tab 5: 外匯保證金與跨幣別資金水位管理
# ======================================================================
with tab_fx:
    st.markdown("#### 💱 外匯保證金與跨幣別資金水位管理（無匯率或未設定利率時如實顯示，不填寫死預設值）")
    fx_mgr = FxLiquidityManager()
    fx_rep = fx_mgr.analyze(broker)

    render_verdict_box(
        fx_rep.verdict,
        "跨幣別資金結構與外匯保證金診斷結果",
        fx_rep.conversion_recommendations,
    )
    st.write("")

    if st.session_state.get("fxconv_success_msg"):
        st.success(st.session_state.pop("fxconv_success_msg"))

    fx1, fx2 = st.columns(2)
    hc_delta = (
        f"Haircut 折損 -${fx_rep.total_haircut_loss_usd:,.0f}"
        if fx_rep.total_haircut_loss_usd is not None
        else "Haircut 未設定"
    )
    int_delta = (
        f"年淨利息 ${fx_rep.estimated_annual_net_interest_usd:+,.0f}/年"
        if fx_rep.estimated_annual_net_interest_usd is not None
        else "利率未設定"
    )
    usd_loan_str = f"-${fx_rep.negative_usd_loan:,.0f}" if fx_rep.negative_usd_loan >= 0.5 else "$0"
    fx1.metric("非美正現金抵押總額", f"${fx_rep.total_positive_collateral_usd:,.0f}", hc_delta, delta_color="off")
    fx2.metric("負美元融資借款 (USD Loan)", usd_loan_str, int_delta, delta_color="off")
    fx3, fx4 = st.columns(2)
    fx3.metric("外匯保證金部位名目本金", f"${fx_rep.fx_positions_notional_usd:,.0f}", f"FX 槓桿 {fx_rep.fx_effective_leverage:.2f}x", delta_color="off")
    fx4.metric(
        "股匯雙殺 (-8%/-8%) Cushion",
        f"{fx_rep.dual_shock_cushion_pct:.1f}%",
        f"超額流動性 ${fx_rep.dual_shock_excess_liquidity:,.0f}",
        delta_color="off",
    )

    render_fin_table(
        [
            {
                "幣別": r["currency"],
                "原幣餘額": f"{float(r['cash_balance']):,.2f}",
                "匯率": f"{float(r['fx_rate_to_usd']):.5f}" if r["fx_rate_to_usd"] is not None else "缺匯率",
                "等值 USD": f"${float(r['usd_equivalent']):,.0f}" if r["usd_equivalent"] is not None else "缺匯率",
                "有效抵押值": (
                    f"${float(r['effective_collateral_usd']):,.0f}"
                    if r["effective_collateral_usd"] is not None
                    else ("缺匯率" if r["fx_rate_to_usd"] is None else "未設定")
                ),
                "折減率": f"{r['haircut_pct']}%" if r["haircut_pct"] is not None else "未設定",
                "預估年息": f"${float(r['annual_interest_usd']):+,.0f}" if r["annual_interest_usd"] is not None else "未設定",
                "參數來源": source_label(str(r.get("param_source", "missing"))),
            }
            for r in fx_rep.currency_breakdown
        ]
    )

    ccy_col1, ccy_col2 = st.columns([2.0, 1.0])
    with ccy_col1:
        valid_bars = [r for r in fx_rep.currency_breakdown if r["usd_equivalent"] is not None]
        if valid_bars:
            y_vals = [float(r["usd_equivalent"]) for r in valid_bars]
            y_min = min(0.0, min(y_vals))
            y_max = max(0.0, max(y_vals))
            y_span = max(y_max - y_min, 1000.0)
            y_pad = y_span * 0.24
            y_range = [y_min - y_pad if y_min < 0 else 0.0, y_max + y_pad if y_max > 0 else y_pad]
            fig_ccy = go.Figure(
                go.Bar(
                    x=[str(r["currency"]) for r in valid_bars],
                    y=y_vals,
                    marker_color=["#ef4444" if v < 0 else "#10b981" for v in y_vals],
                    text=[f"${v:,.0f}" for v in y_vals],
                    textposition="outside",
                    cliponaxis=False,
                )
            )
            fig_ccy.update_layout(
                title=dict(text="各幣別現金餘額 (折合 USD)", font=dict(size=14), x=0.01, xanchor="left"),
                height=270,
                margin=dict(l=20, r=20, t=46, b=24),
                yaxis=dict(range=y_range, automargin=True),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(15,23,42,0.5)",
            )
            st.plotly_chart(fig_ccy, width="stretch", config={"displayModeBar": False})

    with ccy_col2:
        if fx_rep.negative_usd_loan > 500 and fx_rep.total_positive_collateral_usd > 500:
            st.markdown("##### 💱 一鍵換匯平帳")
            st.caption("賣出非美閒置現金，補平負美元融資借款以節省利息與 Haircut 折損。")
            if summary.real_trading_blocked:
                st.caption("🔒 真實帳戶已鎖定 FXCONV 換匯下單功能。")
            else:
                if st.button("💱 執行 FXCONV 換匯平帳", type="primary", width="stretch"):
                    rem = min(fx_rep.negative_usd_loan, fx_rep.total_positive_collateral_usd * 0.98)
                    for c in sorted(
                        [x for x in currencies if x.usd_equivalent is not None],
                        key=lambda x: x.usd_equivalent or 0.0,
                        reverse=True,
                    ):
                        if c.currency == "USD" or c.cash_balance <= 0 or rem <= 50 or c.usd_equivalent is None:
                            continue
                        buy_usd = min(rem, c.usd_equivalent * 0.98)
                        broker.execute_fx_conversion(c.currency, "USD", round(buy_usd, 2))
                        rem -= buy_usd
                    st.toast("已完成跨幣別 FXCONV 換匯平帳！", icon="💱")
                    st.session_state["fxconv_success_msg"] = "✅ 已完成跨幣別 FXCONV 換匯平帳，負美元借款已補平並更新帳面水位。"
                    st.rerun()
