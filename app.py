"""LiquidityGuard AI — IBKR Account Liquidity-Centric Risk & Trading Copilot Dashboard."""

from __future__ import annotations

import html
import os
from typing import Any, Dict, List

from dotenv import load_dotenv
import plotly.graph_objects as go
import streamlit as st

from agent.copilot import (
    LiquidityGuardCopilot,
    SUPPORTED_CLAUDE_MODELS,
    SUPPORTED_GEMINI_MODELS,
)
from core.fx_manager import FxLiquidityManager
from core.grid_simulator import GridMarginSimulator
from core.ib_live_adapter import LiveIBAdapter
from core.ib_mock_adapter import MockIBAdapter, SCENARIO_DESCRIPTIONS
from core.market_data import DEFAULT_ASSET_CATALOG, MarketDataProvider
from core.models import OrderProposal, OrderSide, OrderType, RiskVerdict
from core.risk_engine import PreTradeRiskGatekeeper
from core.stress_tester import PortfolioStressTester

load_dotenv()

st.set_page_config(
    page_title="LiquidityGuard AI | IBKR 帳戶流動性核心風控戰情室",
    page_icon="🛡️",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 自訂專業金融深色介面微調樣式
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
    .philosophy-banner {
        background: linear-gradient(90deg, rgba(14,116,144,0.28) 0%, rgba(30,41,59,0.55) 100%);
        border: 1px solid rgba(56, 189, 248, 0.35);
        padding: 0.7rem 1.05rem;
        border-radius: 8px;
        margin-bottom: 0.9rem;
        font-size: 0.9rem;
        line-height: 1.55;
    }
    .kpi-grid {
        display: grid;
        grid-template-columns: repeat(6, minmax(0, 1fr));
        gap: 10px;
        margin-bottom: 1rem;
    }
    @media (max-width: 1320px) {
        .kpi-grid {
            grid-template-columns: repeat(3, minmax(0, 1fr));
        }
    }
    @media (max-width: 720px) {
        .kpi-grid {
            grid-template-columns: repeat(2, minmax(0, 1fr));
        }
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
    .kpi-sub {
        display: inline-block;
        font-size: 0.76rem;
        padding: 2px 8px;
        border-radius: 999px;
        width: fit-content;
        max-width: 100%;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    .sub-neutral { background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }
    .sub-good { background: rgba(16, 185, 129, 0.18); color: #34d399; }
    .sub-warn { background: rgba(245, 158, 11, 0.20); color: #fbbf24; }
    .sub-bad { background: rgba(239, 68, 68, 0.22); color: #f87171; }
    .fin-table-wrap { overflow-x: auto; border: 1px solid #1e293b; border-radius: 8px; margin-bottom: 0.5rem; }
    .fin-table { width: 100%; border-collapse: collapse; font-size: 0.83rem; background: #0f172a; }
    .fin-table th { background: #1e293b; color: #38bdf8; text-align: left; padding: 7px 8px; border-bottom: 1px solid #334155; white-space: nowrap; }
    .fin-table td { padding: 6px 8px; border-bottom: 1px solid #1e293b; color: #e2e8f0; white-space: nowrap; }
    .fin-table tr:hover td { background: rgba(56, 189, 248, 0.08); }
    </style>
    """,
    unsafe_allow_html=True,
)


def render_fin_table(rows: List[Dict[str, Any]]) -> None:
    """渲染高質感深色金融報表（純原生 HTML，完全免除 Windows Smart App Control 對 pandas/pyarrow DLL 的封鎖）"""
    if not rows:
        return
    headers = list(rows[0].keys())
    th_html = "".join(f"<th>{html.escape(str(h))}</th>" for h in headers)
    body_rows = []
    for r in rows:
        tds = "".join(f"<td>{html.escape(str(r[h]))}</td>" for h in headers)
        body_rows.append(f"<tr>{tds}</tr>")
    table_html = f"<div class='fin-table-wrap'><table class='fin-table'><thead><tr>{th_html}</tr></thead><tbody>{''.join(body_rows)}</tbody></table></div>"
    st.markdown(table_html, unsafe_allow_html=True)


# ----------------------------------------------------------------------
# Session State 初始化
# ----------------------------------------------------------------------
def init_state() -> None:
    if "market_data" not in st.session_state:
        st.session_state.market_data = MarketDataProvider(use_live_yfinance=False)
    if "mock_broker" not in st.session_state:
        st.session_state.mock_broker = MockIBAdapter(
            st.session_state.market_data, scenario_key="scenario_a_balanced"
        )
    if "live_broker" not in st.session_state:
        st.session_state.live_broker = LiveIBAdapter(
            st.session_state.market_data,
            host=os.getenv("IB_HOST", "127.0.0.1"),
            port=int(os.getenv("IB_PORT", "7497")),
            client_id=int(os.getenv("IB_CLIENT_ID", "18")),
        )
    if "ib_mode" not in st.session_state:
        st.session_state.ib_mode = os.getenv("IB_MODE", "mock")
    if "chat_messages" not in st.session_state:
        st.session_state.chat_messages = [
            {
                "role": "assistant",
                "content": (
                    "你好！我是 **LiquidityGuard AI 首席風控官**。\n\n"
                    "與一般只看「價格漲跌加速度」追高殺低的機器人不同，我以 **盈透證券 (IBKR) 帳戶超額流動性 (Excess Liquidity)**、"
                    "**風險係數 (Beta & ATR)**、**市場流動性深度 (ADV)** 與 **破網停損壓力** 為核心決策依據。\n\n"
                    "你可以直接點選上方的**展示快捷指令**，或輸入任何交易想法（例如：`我想買進 300 股 TSLA`、`幫我評估 NVDA 網格`、`檢查外匯負美元風險`）！"
                ),
                "provider": "System Ready",
                "tools": [],
            }
        ]
    if "pending_orders" not in st.session_state:
        st.session_state.pending_orders = []
    if "gemini_prev_id" not in st.session_state:
        st.session_state.gemini_prev_id = None


init_state()


def get_active_broker():
    if st.session_state.ib_mode == "live" and st.session_state.live_broker.is_connected:
        return st.session_state.live_broker
    return st.session_state.mock_broker


# ----------------------------------------------------------------------
# 左側控制欄：雙模式 IBKR 連線、期末展示劇本切換、AI 引擎設定
# ----------------------------------------------------------------------
with st.sidebar:
    st.markdown("## 🛡️ LiquidityGuard AI")
    st.caption("以帳戶資金流動性為核心之 IBKR 智能交易輔助系統")
    st.divider()

    st.markdown("### 1️⃣ 盈透證券 (IBKR) 串接模式")
    mode_choice = st.radio(
        "選擇帳本來源",
        options=["mock", "live"],
        format_func=lambda x: "🧪 內建高擬真模擬帳戶 (Demo 推薦)" if x == "mock" else "🔌 真實串接 IB TWS / Gateway",
        index=0 if st.session_state.ib_mode == "mock" else 1,
    )
    st.session_state.ib_mode = mode_choice

    if mode_choice == "mock":
        selected_scen = st.selectbox(
            "🎭 一鍵切換期末 Demo 操盤劇本",
            options=list(SCENARIO_DESCRIPTIONS.keys()),
            format_func=lambda k: SCENARIO_DESCRIPTIONS[k].split("：")[0],
            index=list(SCENARIO_DESCRIPTIONS.keys()).index(st.session_state.mock_broker.scenario_key),
        )
        st.caption(SCENARIO_DESCRIPTIONS[selected_scen].split("：")[1])
        col_s1, col_s2 = st.columns(2)
        if selected_scen != st.session_state.mock_broker.scenario_key:
            st.session_state.mock_broker.load_scenario(selected_scen)
            st.session_state.pending_orders = []
            st.session_state.gemini_prev_id = None
            st.rerun()
        if col_s1.button("🔄 重置此劇本", width="stretch"):
            st.session_state.mock_broker.load_scenario(selected_scen)
            st.session_state.pending_orders = []
            st.rerun()
        use_yf = col_s2.toggle("即時行情", value=st.session_state.market_data.use_live_yfinance, help="開啟後透過 yfinance 更新最新美股報價與 ATR；關閉則使用穩定離線快照")
        st.session_state.market_data.use_live_yfinance = use_yf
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
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)
            st.info("尚未連線時，畫面暫以模擬帳本預覽；連線成功後即自動切換為真實 TWS 帳戶與 `whatIfOrder` 保證金試算。")
        else:
            st.success(f"🟢 已連線 TWS ({ib_host}:{ib_port})")
            if st.button("中斷連線", width="stretch"):
                st.session_state.live_broker.disconnect()
                st.rerun()

    st.divider()
    st.markdown("### 2️⃣ AI 風控官模型設定")
    llm_provider = st.selectbox(
        "LLM 供應商",
        options=["gemini", "claude", "offline"],
        format_func=lambda x: {
            "gemini": "Google Gemini (Interactions API)",
            "claude": "Anthropic Claude (Tool Use)",
            "offline": "內建確定性量化風控引擎 (免金鑰離線)",
        }[x],
    )
    if llm_provider == "gemini":
        selected_model = st.selectbox("Gemini 模型", options=SUPPORTED_GEMINI_MODELS, index=0)
        api_key_input = st.text_input(
            "GEMINI_API_KEY (未填自動啟用離線引擎)",
            value=os.getenv("GEMINI_API_KEY", ""),
            type="password",
        )
    elif llm_provider == "claude":
        selected_model = st.selectbox("Claude 模型", options=SUPPORTED_CLAUDE_MODELS, index=0)
        api_key_input = st.text_input(
            "ANTHROPIC_API_KEY (未填自動啟用離線引擎)",
            value=os.getenv("ANTHROPIC_API_KEY", ""),
            type="password",
        )
    else:
        selected_model = "deterministic-cro-engine"
        api_key_input = ""


# ----------------------------------------------------------------------
# 讀取當前帳戶與持倉快照
# ----------------------------------------------------------------------
broker = get_active_broker()
market_data: MarketDataProvider = st.session_state.market_data
summary = broker.get_account_summary()
positions = broker.get_positions()
currencies = broker.get_currency_balances()

# ----------------------------------------------------------------------
# 頂部標題與設計核心橫幅
# ----------------------------------------------------------------------
mode_badge = "🟢 LIVE IBKR TWS" if summary.is_live_ib else "🧪 IBKR 模擬帳本"
short_acct = summary.account_id.split(" ")[0]
st.markdown(
    f"""
    <div class="hero-bar">
        <div class="hero-title">🛡️ LiquidityGuard AI — 盈透證券 (IBKR) 帳戶流動性核心風控戰情室</div>
        <div class="hero-badge">{mode_badge} ｜ 帳號 {html.escape(short_acct)}</div>
    </div>
    <div class="philosophy-banner">
    📌 <b>目前載入帳本：</b>{html.escape(summary.scenario_name)}<br>
    💡 <b>操盤實務核心指引：</b>IBKR 無追繳寬限期，一旦 <code>Excess Liquidity &lt;= $0</code> 即刻觸發盤中演算法強制平倉！本系統拒絕單純看「價格漲跌加速度」追漲殺跌，強制將 <b>風險係數 (Beta / ATR)</b>、<b>市場流動性 (ADV)</b>、<b>維持率緩衝 (Cushion)</b> 與 <b>跨幣別資金水位</b> 納入決策。
    </div>
    """,
    unsafe_allow_html=True,
)

# ----------------------------------------------------------------------
# 帳戶流動性 6 大核心 KPI 指標列 (自適應卡片網格，不截字、不亂加假箭頭)
# ----------------------------------------------------------------------
cushion_pct = summary.cushion * 100.0
eff_m_str = "999%+" if summary.effective_margin_ratio_pct >= 999 else f"{summary.effective_margin_ratio_pct:.0f}%"
if cushion_pct >= 15:
    cushion_cls, cushion_tag = "sub-good", f"🟢 維持率 {eff_m_str}"
elif cushion_pct >= 10:
    cushion_cls, cushion_tag = "sub-warn", f"🟡 維持率 {eff_m_str}"
else:
    cushion_cls, cushion_tag = "sub-bad", f"🔴 維持率 {eff_m_str}"

ex_cls = "sub-good" if summary.excess_liquidity > summary.net_liquidation * 0.15 else ("sub-warn" if summary.excess_liquidity > 0 else "sub-bad")
lev_cls = "sub-bad" if summary.beta_weighted_leverage > 2.2 else ("sub-warn" if summary.beta_weighted_leverage > 1.5 else "sub-neutral")
dist_str = "無強平風險 (>95%)" if summary.distance_to_liquidation_pct >= 95.0 else f"SPY -{summary.distance_to_liquidation_pct:.1f}%"
dist_cls = "sub-good" if summary.distance_to_liquidation_pct >= 25.0 else ("sub-warn" if summary.distance_to_liquidation_pct >= 12.0 else "sub-bad")
stop_cls = "sub-bad" if summary.unprotected_positions_count > 0 else "sub-good"
stop_tag = "⚠️ 需補掛 ATR 停損" if summary.unprotected_positions_count > 0 else "🟢 全數受停損保護"

st.markdown(
    f"""
    <div class="kpi-grid">
        <div class="kpi-card">
            <div class="kpi-label">淨清算價值 (NLV)</div>
            <div class="kpi-val">${summary.net_liquidation:,.0f}</div>
            <div class="kpi-sub sub-neutral">總持倉 ${summary.gross_position_value:,.0f}</div>
        </div>
        <div class="kpi-card">
            <div class="kpi-label">超額流動性 (Excess Liq.)</div>
            <div class="kpi-val">${summary.excess_liquidity:,.0f}</div>
            <div class="kpi-sub {ex_cls}">維持保證金 ${summary.maint_margin_req:,.0f}</div>
        </div>
        <div class="kpi-card">
            <div class="kpi-label">IB Cushion 緩衝率</div>
            <div class="kpi-val">{cushion_pct:.1f}%</div>
            <div class="kpi-sub {cushion_cls}">{cushion_tag}</div>
        </div>
        <div class="kpi-card">
            <div class="kpi-label">Beta 風險調整後槓桿</div>
            <div class="kpi-val">{summary.beta_weighted_leverage:.2f}x</div>
            <div class="kpi-sub {lev_cls}">原始帳面槓桿 {summary.gross_leverage:.2f}x</div>
        </div>
        <div class="kpi-card">
            <div class="kpi-label">距離強平可承受大盤跌幅</div>
            <div class="kpi-val">{dist_str}</div>
            <div class="kpi-sub {dist_cls}">可用資金 ${summary.available_funds:,.0f}</div>
        </div>
        <div class="kpi-card">
            <div class="kpi-label">未設停損裸奔部位</div>
            <div class="kpi-val">{summary.unprotected_positions_count} 檔</div>
            <div class="kpi-sub {stop_cls}">{stop_tag}</div>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)

# 折疊式即時視覺化圖表區（Cushion 儀表盤 + 各持倉風險與保證金結構）
with st.expander("📊 展開即時帳戶流動性表盤與持倉風險係數明細", expanded=True):
    g_col, bar_col = st.columns([1.0, 2.3])
    with g_col:
        st.markdown(
            "<div style='text-align:center; font-size:0.86rem; color:#cbd5e1; font-weight:600; margin-bottom:2px;'>IB Cushion 緩衝率 (強平生死錶)</div>",
            unsafe_allow_html=True,
        )
        gauge_max = 100 if cushion_pct > 50 else 50
        gauge_fig = go.Figure(
            go.Indicator(
                mode="gauge+number",
                domain={"x": [0.08, 0.92], "y": [0.06, 0.92]},
                value=round(cushion_pct, 1),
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
        st.plotly_chart(gauge_fig, width="stretch")

    with bar_col:
        if positions:
            render_fin_table(
                [
                    {
                        "標的": p.symbol,
                        "數量": f"{p.quantity:g}",
                        "現價": f"${p.market_price:,.2f}",
                        "市值": f"${p.market_value_usd:,.0f}",
                        "未實現損益": f"${p.unrealized_pnl_usd:+,.0f}",
                        "Beta": f"{p.beta:.2f}",
                        "Beta 曝險": f"${p.abs_notional_usd * p.beta:,.0f}",
                        "維持保證金": f"${p.maint_margin_req_usd:,.0f}",
                        "ATR(14)": f"${p.atr_14:,.2f}",
                        "保護停損價": f"${p.stop_loss_price:,.2f}" if p.stop_loss_price else "⚠️ 未設定",
                    }
                    for p in positions
                ]
            )
        else:
            st.info("目前帳上無持倉部位。")


# ----------------------------------------------------------------------
# 五大核心功能分頁
# ----------------------------------------------------------------------
tab_ai, tab_gate, tab_grid, tab_stress, tab_fx = st.tabs(
    [
        "🤖 AI 首席風控官對話 & 審批",
        "🚦 下單前風控守門員 (What-If)",
        "🕸️ 美股動態網格 + 破網停損",
        "🌪️ 持倉壓力測試 & 最佳減倉",
        "💱 外匯保證金 & 跨幣別水位",
    ]
)


def render_verdict_box(verdict: RiskVerdict, title: str, bullets: List[str]) -> None:
    css = {
        RiskVerdict.PASS: "verdict-pass",
        RiskVerdict.WARNING: "verdict-warn",
        RiskVerdict.REJECT: "verdict-reject",
    }[verdict]
    icon = {RiskVerdict.PASS: "🟢", RiskVerdict.WARNING: "🟡", RiskVerdict.REJECT: "🔴"}[verdict]
    items_html = "".join(f"<li style='margin-top:4px;'>{b}</li>" for b in bullets)
    st.markdown(
        f"<div class='{css}'><b>{icon} {title}</b><ul style='margin-bottom:0;'>{items_html}</ul></div>",
        unsafe_allow_html=True,
    )


# ======================================================================
# Tab 1: AI 首席風控官對話與 Human-in-the-Loop 委託審批
# ======================================================================
with tab_ai:
    st.markdown("#### ⚡ 一鍵體驗展示指令（點擊立即請 AI 風控官調用量化引擎審核）")
    r1_c1, r1_c2 = st.columns(2)
    r2_c1, r2_c2 = st.columns(2)
    quick_prompt = None
    if r1_c1.button("🔥 追高反例：NVDA 急拉買 450 股", width="stretch"):
        quick_prompt = "NVDA 今天價格漲跌加速度超猛，我想直接追價買進 450 股 NVDA，請幫我審核能不能下單！"
    if r1_c2.button("🕸️ 網格破網測試：TSLA 網格每格 45 股", width="stretch"):
        quick_prompt = "我想開 TSLA 美股網格交易，設定每格買入 45 股（共 8 格），幫我測試跌破網格時維持率撐不撐得住？"
    if r2_c1.button("🌪️ 閃崩壓力測試與優先減倉建議", width="stretch"):
        quick_prompt = "幫我對目前帳戶做全套流動性健檢與黑天鵝壓力測試，如果需要減倉降槓桿應該優先賣誰？"
    if r2_c2.button("💱 跨幣別負美元與匯率雙殺診斷", width="stretch"):
        quick_prompt = "請分析我帳戶裡的外匯與跨幣別現金水位，有沒有負美元融資利息或股匯雙殺風險？該怎麼換匯平帳？"

    # 顯示待人工核准之委託單 (Human-in-the-Loop)
    if st.session_state.pending_orders:
        st.markdown("#### 📝 待人工最終核准之安全委託單 (Human-in-the-Loop Approval)")
        for idx, po in enumerate(list(st.session_state.pending_orders)):
            with st.container(border=True):
                oc1, oc2, oc3 = st.columns([3.5, 1.2, 1.0])
                stop_str = f"${po.stop_loss_price:,.2f}" if po.stop_loss_price else "未附帶"
                oc1.markdown(
                    f"**待執行委託：`{po.side.value} {po.quantity:g} {po.symbol}`** ＠ 參考價 `${po.limit_price or 0:,.2f}` ｜ 保護性停損單：`{stop_str}`\n\n"
                    f"<span style='color:#94a3b8; font-size:0.88rem;'>CRO 審核依據：{po.rationale}</span>",
                    unsafe_allow_html=True,
                )
                if oc2.button("✅ 確認送入 IBKR", key=f"approve_ord_{idx}", type="primary", width="stretch"):
                    fill_res = broker.execute_order(po)
                    st.session_state.pending_orders.pop(idx)
                    st.toast(f"已送出委託：{fill_res['side']} {fill_res['quantity']} {fill_res['symbol']} ({fill_res['status']})", icon="✅")
                    st.rerun()
                if oc3.button("取消", key=f"cancel_ord_{idx}", width="stretch"):
                    st.session_state.pending_orders.pop(idx)
                    st.rerun()

    # 對話歷史紀錄呈現
    for msg in st.session_state.chat_messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg.get("tools"):
                with st.expander(f"🔍 查看 Agent 調用的量化風控工具與精算數據 ({len(msg['tools'])} 次呼叫 · 引擎：{msg.get('provider', '')})"):
                    for t_log in msg["tools"]:
                        st.markdown(f"**呼叫工具：`{t_log['tool_name']}`** ｜ 參數：`{t_log['arguments']}`")
                        st.json(t_log["result"], expanded=False)

    typed_prompt = st.chat_input("輸入你的交易想法或風控問題（例如：買進 200 股 ILLQ 冷門股安全嗎？ / 賣出 100 股 NVDA 釋放保證金）...")
    active_prompt = quick_prompt or typed_prompt

    if active_prompt:
        st.session_state.chat_messages.append({"role": "user", "content": active_prompt})
        with st.chat_message("user"):
            st.markdown(active_prompt)

        copilot = LiquidityGuardCopilot(
            provider=llm_provider,
            model_name=selected_model,
            gemini_api_key=api_key_input if llm_provider == "gemini" else None,
            anthropic_api_key=api_key_input if llm_provider == "claude" else None,
        )
        with st.chat_message("assistant"):
            with st.spinner("LiquidityGuard AI 正在讀取 IBKR 帳戶水位並執行量化風控模型..."):
                turn_res = copilot.chat(
                    user_message=active_prompt,
                    broker=broker,
                    market_data=market_data,
                    chat_history=st.session_state.chat_messages[:-1],
                    previous_gemini_interaction_id=st.session_state.gemini_prev_id,
                )
            st.markdown(turn_res.reply_markdown)
            if turn_res.gemini_interaction_id:
                st.session_state.gemini_prev_id = turn_res.gemini_interaction_id
            if turn_res.staged_orders:
                st.session_state.pending_orders.extend(turn_res.staged_orders)

        st.session_state.chat_messages.append(
            {
                "role": "assistant",
                "content": turn_res.reply_markdown,
                "provider": turn_res.provider_used,
                "tools": turn_res.tool_calls_made,
            }
        )
        st.rerun()


# ======================================================================
# Tab 2: 下單前風控守門員 (Pre-Trade Risk Gatekeeper)
# ======================================================================
with tab_gate:
    st.markdown("#### 🚦 下單前「風控守門員」— 試算保證金衝擊、市場流動性滑價與 ATR 動態停損")
    f_col, r_col = st.columns([1.15, 2.0])

    with f_col:
        symbol_options = list(DEFAULT_ASSET_CATALOG.keys())
        sel_sym = st.selectbox(
            "選擇交易標的（含高 Beta 股、3x 槓桿 ETF、冷門股 ILLQ 與外匯）",
            options=symbol_options,
            format_func=lambda s: f"{s} — {DEFAULT_ASSET_CATALOG[s].name} (Beta {DEFAULT_ASSET_CATALOG[s].beta})",
        )
        prof_preview = market_data.get_profile(sel_sym)
        st.caption(
            f"現價 `${prof_preview.price:,.4f}` ｜ ATR(14) `${prof_preview.atr_14:,.4f}` ｜ "
            f"IB 維持保證金率 `{prof_preview.maint_margin_rate*100:.1f}%` ｜ 日均量 `${prof_preview.adv_usd/1e6:,.1f}M`"
        )

        g_c1, g_c2 = st.columns(2)
        ord_side = g_c1.selectbox("買賣方向", options=["BUY", "SELL"])
        default_qty = 50000.0 if prof_preview.asset_class.value == "CASH" else 200.0
        ord_qty = g_c2.number_input("委託數量 (股 / 外匯單位)", min_value=1.0, value=default_qty, step=10.0)

        auto_atr_stop = (
            round(max(0.01, prof_preview.price - 2.0 * prof_preview.atr_14), 4)
            if ord_side == "BUY"
            else round(prof_preview.price + 2.0 * prof_preview.atr_14, 4)
        )
        attach_stop = st.checkbox("附帶保護性停損單 (預設依 2x ATR 波幅計算，取消勾選可測試裸奔警告)", value=True)
        stop_val = st.number_input("保護性停損價", min_value=0.01, value=float(auto_atr_stop)) if attach_stop else None

    with r_col:
        gatekeeper = PreTradeRiskGatekeeper()
        proposal_obj = OrderProposal(
            symbol=sel_sym,
            side=OrderSide(ord_side),
            quantity=float(ord_qty),
            order_type=OrderType.LMT,
            limit_price=prof_preview.price,
            stop_loss_price=stop_val,
        )
        check_res = gatekeeper.evaluate(broker, market_data, proposal_obj)

        render_verdict_box(
            check_res.verdict,
            f"守門員裁決：{check_res.verdict_title}",
            check_res.reasons + check_res.recommendations,
        )
        st.write("")

        m1, m2, m3, m4 = st.columns(4)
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
        m3.metric(
            "單筆停損風險 (% NLV)",
            f"{check_res.stop_loss_risk_pct_nlv:.2f}%",
            f"-${check_res.stop_loss_risk_usd:,.0f} (@ ${stop_val or check_res.suggested_stop_loss:,.2f})",
            delta_color="inverse" if check_res.stop_loss_risk_pct_nlv > 2.0 else "normal",
        )
        m4.metric(
            "核定最大安全數量",
            f"{check_res.max_safe_quantity:,.0f}",
            f"市場流動性 {check_res.market_liquidity_grade.split(' ')[0]}",
        )

        btn_c1, btn_c2 = st.columns(2)
        if check_res.verdict != RiskVerdict.REJECT:
            if btn_c1.button("✅ 依目前數量送出委託至 IBKR", key="direct_exec_btn", type="primary", width="stretch"):
                broker.execute_order(proposal_obj)
                st.success(f"已成交：{ord_side} {ord_qty:g} {sel_sym}！")
                st.rerun()
        if check_res.max_safe_quantity > 0 and check_res.max_safe_quantity != ord_qty:
            if btn_c2.button(
                f"🛡️ 改用 CRO 安全上限 ({check_res.max_safe_quantity:,.0f}) 並附帶 2x ATR 停損下單",
                key="safe_exec_btn",
                width="stretch",
            ):
                safe_prop = OrderProposal(
                    symbol=sel_sym,
                    side=OrderSide(ord_side),
                    quantity=check_res.max_safe_quantity,
                    order_type=OrderType.LMT,
                    limit_price=prof_preview.price,
                    stop_loss_price=check_res.suggested_stop_loss,
                )
                broker.execute_order(safe_prop)
                st.success(f"已依安全上限成交：{ord_side} {check_res.max_safe_quantity:g} {sel_sym}（停損 ${check_res.suggested_stop_loss:,.2f}）！")
                st.rerun()


# ======================================================================
# Tab 3: 美股動態網格 + 破網停損全滿壓力模擬器
# ======================================================================
with tab_grid:
    st.markdown("#### 🕸️ 美股動態網格 + 破網停損壓力測試（驗證跌穿下界全滿倉時是否會先觸發 IB 強平）")
    gc_left, gc_right = st.columns([1.05, 2.15])

    with gc_left:
        stk_symbols = [k for k, v in DEFAULT_ASSET_CATALOG.items() if v.asset_class.value == "STK"]
        grid_sym = st.selectbox("網格標的代號", options=stk_symbols, index=0)
        g_prof = market_data.get_profile(grid_sym)
        st.caption(f"現價 `${g_prof.price:,.2f}` ｜ 日均波幅 ATR(14) `${g_prof.atr_14:,.2f}` ｜ Beta `{g_prof.beta}`")

        grid_n = st.slider("網格格數 (Grid Count)", min_value=4, max_value=20, value=8)
        grid_shares = st.number_input("每格買入股數 (Shares per Grid)", min_value=1.0, value=30.0, step=5.0)
        custom_bounds = st.checkbox("手動自訂上下界與破網停損價（未勾選則依 ATR 風險係數自動規劃）", value=False)
        if custom_bounds:
            g_low = st.number_input("網格下界 ($)", value=round(max(1.0, g_prof.price - 3.5 * g_prof.atr_14), 2))
            g_high = st.number_input("網格上界 ($)", value=round(g_prof.price + 2.5 * g_prof.atr_14, 2))
            g_stop = st.number_input("破網硬停損價 ($)", value=round(max(0.5, g_low - 1.25 * g_prof.atr_14), 2))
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
            f"{g_res.symbol} 網格區間 [${g_res.lower_price:,.2f} ~ ${g_res.upper_price:,.2f}] ｜ 破網停損價 ${g_res.stop_loss_price:,.2f}",
            g_res.notes,
        )
        st.write("")

        gm1, gm2, gm3, gm4 = st.columns(4)
        gm1.metric("單格間距 / 單格毛利", f"${g_res.grid_step_usd:,.2f} ({g_res.grid_step_pct:.1f}%)", f"每格約賺 ${g_res.est_profit_per_grid_usd:,.1f}")
        gm2.metric("滿倉最大累積本金", f"${g_res.total_capital_required_usd:,.0f}", f"累積買入 {g_res.total_max_shares:,.0f} 股")
        gm3.metric(
            "破網停損點超額流動性",
            f"${g_res.worst_case_excess_liquidity_at_stop:,.0f}",
            f"Cushion {g_res.worst_case_cushion_at_stop_pct:.1f}%",
            delta_color="normal" if g_res.worst_case_excess_liquidity_at_stop > 0 else "inverse",
        )
        gm4.metric("CRO 建議安全每格股數", f"{g_res.safe_shares_per_grid:,.0f} 股/格", f"破網總回撤 {g_res.total_loss_at_stop_pct_nlv:.1f}% NLV")

        # 繪製逐格跌穿之超額流動性曲線 vs IB $0 強平生死線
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
            annotation_text="IB 強制平倉線 ($0 Excess Liquidity)",
            annotation_position="bottom right",
        )
        fig_grid.update_layout(
            title="股價逐格跌穿至破網停損價之【超額流動性 vs. 維持保證金】壓力曲線",
            height=340,
            margin=dict(l=20, r=20, t=45, b=20),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(15,23,42,0.5)",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        )
        st.plotly_chart(fig_grid, width="stretch")


# ======================================================================
# Tab 4: 持倉壓力測試與最佳化動態減倉建議
# ======================================================================
with tab_stress:
    st.markdown("#### 🌪️ 黑天鵝持倉壓力測試與「流動性釋放效率最佳化」動態減倉清單")
    sc1, sc2, sc3, sc4 = st.columns(4)
    custom_spy = sc1.slider("自訂大盤 (SPY) 閃崩跌幅 (%)", min_value=-60.0, max_value=0.0, value=-20.0, step=1.0)
    custom_mh = sc2.slider("IB 緊急調升維持保證金倍數", min_value=1.0, max_value=4.0, value=1.50, step=0.10)
    custom_fx_s = sc3.slider("非美抵押貨幣貶值幅度 (%)", min_value=0.0, max_value=40.0, value=8.0, step=1.0)
    pos_scale = sc4.slider(
        "模擬融資擴倉倍數 (What-If 槓桿)",
        min_value=1.0,
        max_value=8.0,
        value=1.0,
        step=0.5,
        help="1.0x 代表目前真實持倉；若目前帳上現金極多（無融資借款），可拉高至 4x~6x 模擬借入保證金滿倉後的斷頭壓力！",
    )

    tester = PortfolioStressTester(target_min_cushion_pct=15.0)
    stress_rep = tester.run_stress_test(
        broker=broker,
        custom_spy_shock_pct=custom_spy,
        custom_margin_hike_mult=custom_mh,
        custom_fx_shock_pct=custom_fx_s,
        position_scale=pos_scale,
    )

    for note in stress_rep.summary_notes:
        st.info(note)

    render_fin_table(
        [
            {
                "壓力情境": r.scenario_label,
                "持倉損益預估": f"${r.projected_portfolio_pnl_usd:+,.0f}",
                "匯率折算衝擊": f"${r.projected_fx_impact_usd:+,.0f}",
                "壓力後淨值 (NLV)": f"${r.projected_nlv:,.0f}",
                "壓力後維持保證金": f"${r.projected_maint_margin:,.0f}",
                "壓力後超額流動性": f"${r.projected_excess_liquidity:,.0f}",
                "壓力後 Cushion": f"{r.projected_cushion_pct:.1f}%",
                "診斷狀態": r.status_detail or {"PASS": "🟢 安全", "WARNING": "🟡 警戒", "REJECT": "🔴 強平高危"}[r.status.value],
            }
            for r in stress_rep.scenarios
        ]
    )

    if stress_rep.deleveraging_plan:
        st.markdown("##### 🛠️ CRO 最佳化動態減倉順序（依保證金釋放率 × Beta 降險貢獻 ÷ 滑價成本排序）")
        render_fin_table(
            [
                {
                    "減倉優先序": f"#{a.priority_rank}",
                    "標的": a.symbol,
                    "測試持倉數": f"{a.current_qty:g}",
                    "建議賣出數量": f"{a.suggested_sell_qty:g}",
                    "減碼市值 (USD)": f"${a.sell_notional_usd:,.0f}",
                    "立即釋放保證金": f"${a.margin_released_usd:,.0f}",
                    "壓力下提升超額流動性": f"+${a.excess_liquidity_gained_usd:,.0f}",
                    "效率評分": a.liquidity_release_score,
                    "入選原因": a.reason,
                }
                for a in stress_rep.deleveraging_plan
            ]
        )

        if abs(pos_scale - 1.0) < 1e-3:
            if st.button("⚡ 一鍵執行上述減倉計畫（釋放保證金並將壓力後 Cushion 拉回 15% 安全線）", type="primary"):
                for act in stress_rep.deleveraging_plan:
                    side = OrderSide.SELL if act.current_qty > 0 else OrderSide.BUY
                    broker.execute_order(
                        OrderProposal(symbol=act.symbol, side=side, quantity=act.suggested_sell_qty, order_type=OrderType.MKT)
                    )
                st.success("已完成動態減倉！請查看上方即時回升之超額流動性與 Cushion 表盤。")
                st.rerun()
        else:
            st.caption(f"💡 目前為模擬融資擴倉 `{pos_scale:.1f}x` 預演模式；將擴倉倍數調回 `1.0x` 即可對實盤/劇本帳本直接一鍵執行減倉單。")


# ======================================================================
# Tab 5: 外匯保證金與跨幣別資金水位管理
# ======================================================================
with tab_fx:
    st.markdown("#### 💱 外匯保證金與跨幣別資金水位管理（偵測負美元融資拖累、Haircut 折價與股匯雙殺）")
    fx_mgr = FxLiquidityManager()
    fx_rep = fx_mgr.analyze(broker)

    render_verdict_box(
        fx_rep.verdict,
        "跨幣別資金結構與外匯保證金診斷結果",
        fx_rep.conversion_recommendations,
    )
    st.write("")

    fx1, fx2, fx3, fx4 = st.columns(4)
    fx1.metric("非美正現金抵押總額", f"${fx_rep.total_positive_collateral_usd:,.0f}", f"Haircut 折損 -${fx_rep.total_haircut_loss_usd:,.0f}")
    fx2.metric(
        "負美元融資借款 (USD Loan)",
        f"-${fx_rep.negative_usd_loan:,.0f}",
        f"年淨利息 ${fx_rep.estimated_annual_net_interest_usd:+,.0f}/年",
        delta_color="inverse" if fx_rep.negative_usd_loan > 1000 else "normal",
    )
    fx3.metric("外匯保證金部位名目本金", f"${fx_rep.fx_positions_notional_usd:,.0f}", f"FX 槓桿 {fx_rep.fx_effective_leverage:.2f}x")
    fx4.metric(
        "股匯雙殺 (-8%/-8%) Cushion",
        f"{fx_rep.dual_shock_cushion_pct:.1f}%",
        f"超額流動性 ${fx_rep.dual_shock_excess_liquidity:,.0f}",
        delta_color="normal" if fx_rep.dual_shock_cushion_pct >= 15 else "inverse",
    )

    ccy_col1, ccy_col2 = st.columns([1.65, 1.15])
    with ccy_col1:
        render_fin_table(
            [
                {
                    "幣別": r["currency"],
                    "原幣餘額": f"{float(r['cash_balance']):,.2f}",
                    "匯率": r["fx_rate_to_usd"],
                    "等值 USD": f"${float(r['usd_equivalent']):,.0f}",
                    "有效抵押值": f"${float(r['effective_collateral_usd']):,.0f}",
                    "折扣": f"{r['haircut_pct']}%",
                    "預估年息": f"${float(r['annual_interest_usd']):+,.0f}",
                }
                for r in fx_rep.currency_breakdown
            ]
        )

    with ccy_col2:
        fig_ccy = go.Figure(
            go.Bar(
                x=[str(r["currency"]) for r in fx_rep.currency_breakdown],
                y=[float(r["usd_equivalent"]) for r in fx_rep.currency_breakdown],
                marker_color=[
                    "#ef4444" if float(r["usd_equivalent"]) < 0 else "#10b981"
                    for r in fx_rep.currency_breakdown
                ],
                text=[f"${float(r['usd_equivalent']):,.0f}" for r in fx_rep.currency_breakdown],
                textposition="auto",
            )
        )
        fig_ccy.update_layout(
            title="各幣別帳面現金餘額分佈 (折合 USD)",
            height=260,
            margin=dict(l=20, r=20, t=40, b=20),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(15,23,42,0.5)",
        )
        st.plotly_chart(fig_ccy, width="stretch")

        if fx_rep.negative_usd_loan > 500 and fx_rep.total_positive_collateral_usd > 500:
            if st.button("💱 一鍵執行 IBKR FXCONV 換匯平帳（賣出非美閒置現金補平負美元借款）", type="primary", width="stretch"):
                rem = min(fx_rep.negative_usd_loan, fx_rep.total_positive_collateral_usd * 0.98)
                for c in sorted(currencies, key=lambda x: x.usd_equivalent, reverse=True):
                    if c.currency == "USD" or c.cash_balance <= 0 or rem <= 50:
                        continue
                    buy_usd = min(rem, c.usd_equivalent * 0.98)
                    broker.execute_fx_conversion(c.currency, "USD", round(buy_usd, 2))
                    rem -= buy_usd
                st.success("已完成跨幣別 FXCONV 換匯平帳！消除了負美元融資利息並釋放了跨幣別 Haircut 折價。")
                st.rerun()
