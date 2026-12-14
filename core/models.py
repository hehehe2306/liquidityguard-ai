"""Data models for IBKR account liquidity, positions, FX balances, orders, and risk evaluations."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional
from pydantic import BaseModel, Field


# 資料來源代碼 → 畫面顯示名稱（每個風險數字都要標明來源，拿不到就是 missing，不給預設值）
SOURCE_LABELS: Dict[str, str] = {
    "ibkr": "IBKR",
    "yahoo": "Yahoo 計算",
    "nyfed": "紐約聯準會官方",
    "fred": "FRED 官方",
    "nasdaq": "Nasdaq 即時財報日曆",
    "estimated_cycle": "前季週期推算（非官方）",
    "schedule_ref": "官方排程參考",
    "demo": "示範資料",
    "custom": "自訂",
    "assumption": "假設值",
    "missing": "缺資料",
    "not_applicable": "不適用",
}


def source_label(code: Optional[str]) -> str:
    return SOURCE_LABELS.get(code or "missing", code or "缺資料")


class AssetClass(str, Enum):
    STK = "STK"      # 股票 / ETF
    CASH = "CASH"    # 外匯現貨 / 保證金貨幣對 (e.g. USD.JPY, EUR.USD)


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MKT = "MKT"
    LMT = "LMT"
    STP = "STP"


class RiskVerdict(str, Enum):
    PASS = "PASS"          # 綠燈：通過風控守門員審核
    WARNING = "WARNING"    # 黃燈：觸及警戒閾值，建議縮減部位或強制附帶停損
    REJECT = "REJECT"      # 紅燈：嚴重威脅超額流動性或觸發強平風險，拒絕放行
    UNAVAILABLE = "UNAVAILABLE"  # 灰燈：資料不足（無報價或報價過期），無法審查


class Quote(BaseModel):
    """單一標的報價快照。received_at 是本程式收到的時間，不是交易所成交時間。"""
    symbol: str
    last: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    close: Optional[float] = None
    source: str = Field("demo", description="ibkr / yahoo / demo / custom")
    market_data_type: Optional[int] = Field(
        None, description="IBKR 報價類型：1=即時、2=凍結(休市)、3=延遲、4=延遲凍結；非 IBKR 來源為 None"
    )
    in_trading_hours: Optional[bool] = Field(None, description="依 IBKR liquidHours 判斷是否在交易時段；未知為 None")
    received_at: datetime

    def age_seconds(self, now: datetime) -> float:
        return max(0.0, (now - self.received_at).total_seconds())

    @property
    def reference_price(self) -> Optional[float]:
        if self.last is not None:
            return self.last
        if self.bid is not None and self.ask is not None:
            return (self.bid + self.ask) / 2.0
        return self.close

    @property
    def spread_bps(self) -> Optional[float]:
        if self.bid is None or self.ask is None or self.ask < self.bid:
            return None
        mid = (self.bid + self.ask) / 2.0
        if mid <= 0:
            return None
        return (self.ask - self.bid) / mid * 10_000.0

    @property
    def type_label(self) -> str:
        if self.source != "ibkr":
            return source_label(self.source)
        return {1: "IBKR 即時", 2: "IBKR 凍結（休市）", 3: "IBKR 延遲", 4: "IBKR 延遲凍結"}.get(
            self.market_data_type or 0, "IBKR（類型未知）"
        )


class CurrencyBalance(BaseModel):
    """IBKR 多幣別現金餘額明細（例如正 TWD/JPY 抵押、負 USD 融資借款）"""
    currency: str = Field(..., description="幣別代碼，例如 USD, TWD, JPY, EUR")
    cash_balance: float = Field(..., description="該幣別帳面現金餘額（負數代表向 IB 融資借入該幣別）")
    fx_rate_to_usd: Optional[float] = Field(
        None, description="1 單位該幣別折合多少 USD；真實模式若 IBKR 未回傳 ExchangeRate 則為 None（不給寫死備援）"
    )
    collateral_haircut: Optional[float] = Field(
        None, description="非基準幣別作為跨幣別保證金抵押時的折扣率 (Haircut)，USD 為 0.0；未設定時為 None"
    )
    borrow_apr: Optional[float] = Field(
        None, description="該幣別負餘額融資年化利率；未設定時為 None"
    )
    credit_apr: Optional[float] = Field(
        None, description="該幣別正餘額閒置計息年化利率；未設定時為 None"
    )
    param_source: str = Field("demo", description="匯率與利率參數來源：ibkr / demo / custom / missing")

    @property
    def usd_equivalent(self) -> Optional[float]:
        if self.fx_rate_to_usd is None:
            return None
        return self.cash_balance * self.fx_rate_to_usd

    @property
    def effective_collateral_usd(self) -> Optional[float]:
        """扣除跨幣別抵押折扣 (Haircut) 後對保證金的有效貢獻值"""
        val = self.usd_equivalent
        if val is None:
            return None
        if val > 0 and self.currency != "USD":
            if self.collateral_haircut is None:
                return None
            return val * (1.0 - self.collateral_haircut)
        return val

    @property
    def annual_interest_usd(self) -> Optional[float]:
        """年化利息收支預估（負數代表每年需支付給 IB 的融資利息拖累）；未設定利率時回傳 None"""
        val = self.usd_equivalent
        if val is None:
            return None
        if val < 0:
            return (val * self.borrow_apr) if self.borrow_apr is not None else None
        return (val * self.credit_apr) if self.credit_apr is not None else None


class Position(BaseModel):
    """帳戶持倉部位（支援美股/ETF 與外匯貨幣對）"""
    symbol: str = Field(..., description="標的代號，如 NVDA, TSLA, SPY, TLT, USD.JPY, EUR.USD")
    asset_class: AssetClass = Field(AssetClass.STK)
    currency: str = Field("USD", description="計價幣別")
    quantity: float = Field(..., description="持倉數量（正數做多、負數做空；FX 為基準貨幣單位數）")
    avg_cost: float = Field(..., description="平均成本價")
    market_price: float = Field(..., description="最新市價")
    beta: float = Field(0.0, description="計算用 Beta（缺資料時區間下限以 0.0 計，假設不為負，不填 1.0 預設值；並以 beta_source='missing' 標示）")
    beta_source: str = Field("demo", description="Beta 來源：demo / yahoo / ibkr / custom / assumption / missing / not_applicable")
    beta_conservative: Optional[float] = Field(
        None, description="缺 Beta 時的樣本內參考上限 σ_i/σ_SPY（僅界住該段樣本，非未來保證），資料不足時改用使用者自訂假設"
    )
    atr_14: Optional[float] = Field(None, description="14 日 ATR（14 日真實波幅的簡單平均，非 Wilder 平滑）；缺資料為 None")
    adv_usd: Optional[float] = Field(None, description="20 日平均日成交金額 (USD)；缺資料為 None")
    spread_bps: Optional[float] = Field(None, description="買賣價差基點 (bps)；缺資料為 None")
    init_margin_rate: float = Field(0.25, description="假設初始保證金率（IBKR 沒有單檔 API，一律標為假設值）")
    maint_margin_rate: float = Field(0.25, description="假設維持保證金率（IBKR 沒有單檔 API，一律標為假設值）")
    stop_loss_price: Optional[float] = Field(None, description="目前已設定的保護性停損價（None 代表未附帶停損價）")
    data_sources: Dict[str, str] = Field(default_factory=dict, description="各欄位資料來源代碼")

    def beta_for(self, conservative: bool) -> float:
        """區間下限對缺 Beta 持倉以 0.0 計（假設不為負）；區間上限採用樣本內參考上限或自訂保守假設。"""
        if self.beta_source == "missing":
            if conservative and self.beta_conservative is not None:
                return self.beta_conservative
            return 0.0
        return self.beta

    @property
    def has_beta(self) -> bool:
        return self.beta_source != "missing"

    @property
    def market_value_usd(self) -> float:
        """部位美元市值（外匯部位若為 USD.JPY 則 quantity 即為 USD 名目本金）"""
        if self.asset_class == AssetClass.CASH:
            if self.symbol.startswith("USD."):
                return self.quantity
            # 如 EUR.USD，market_price 為 1 EUR 兌多少 USD
            return self.quantity * self.market_price
        return self.quantity * self.market_price

    @property
    def abs_notional_usd(self) -> float:
        return abs(self.market_value_usd)

    @property
    def unrealized_pnl_usd(self) -> float:
        if self.asset_class == AssetClass.CASH and self.symbol.startswith("USD."):
            # 例如 USD.JPY 買入 50,000 USD @ 150.0, 現價 152.0 -> 獲利 (152-150)/152 * 50000 USD
            if self.market_price <= 0:
                return 0.0
            return self.quantity * (self.market_price - self.avg_cost) / self.market_price
        return self.quantity * (self.market_price - self.avg_cost)

    @property
    def init_margin_req_usd(self) -> float:
        return self.abs_notional_usd * self.init_margin_rate

    @property
    def maint_margin_req_usd(self) -> float:
        return self.abs_notional_usd * self.maint_margin_rate

    @property
    def atr_pct(self) -> Optional[float]:
        if self.market_price <= 0 or self.atr_14 is None:
            return None
        return (self.atr_14 / self.market_price) * 100.0


class AccountSummary(BaseModel):
    """盈透證券 (IBKR) 帳戶資金流動性與保證金核心快照"""
    account_id: str
    scenario_name: str = Field("Custom", description="目前載入之帳戶劇本名稱")
    is_live_ib: bool = Field(False, description="是否為真實連線 TWS/Gateway")
    base_currency: str = "USD"
    net_liquidation: float = Field(..., description="淨清算價值 (NLV)")
    equity_with_loan: float = Field(..., description="含貸款價值資產 (ELV)")
    total_cash_usd: float = Field(..., description="折合美元總現金淨額")
    gross_position_value: float = Field(..., description="總持倉絕對市值 (GPV)")
    init_margin_req: float = Field(..., description="初始保證金需求 (IMR)")
    maint_margin_req: float = Field(..., description="維持保證金需求 (MMR)")
    available_funds: float = Field(..., description="可用資金 (ELV - IMR，決定能否開新倉)")
    excess_liquidity: float = Field(..., description="超額流動性 (ELV - MMR，IB 盤中即時強平生死線，<=0 立即砍倉)")
    sma: float = Field(..., description="特殊備忘錄帳戶 (Reg-T 隔夜維持緩衝，美東 16:00 不可為負)")
    buying_power: float = Field(..., description="購買力")
    cushion: float = Field(..., description="IB 風險緩衝率 = ExcessLiquidity / NetLiquidation")
    effective_margin_ratio_pct: float = Field(
        ..., description="本專案自訂等效維持率 (%) = EquityWithLoan / MaintMarginReq * 100（與 IBKR 官方 ELV - MMR 分子一致；無部位時為 999.0）"
    )
    gross_leverage: float = Field(..., description="原始總槓桿倍數 = GrossPositionValue / NetLiquidation")
    beta_weighted_leverage: float = Field(..., description="Beta 風險調整後槓桿 = Σ(持倉市值 × Beta) / NetLiquidation（不取絕對值，保留多空方向；僅適用多頭簡化模型）")
    distance_to_liquidation_pct: Optional[float] = Field(None, description="多頭簡化模型下距離自動平倉可承受之大盤 (SPY) 跌幅百分比；超出簡化模型時為 None")
    unprotected_positions_count: int = Field(0, description="未設定停損價的持倉檔數")
    # 第 4 項：官方值與估計值並列，不再反推各持倉保證金率
    maint_margin_source: str = Field("demo", description="maint_margin_req 的來源：ibkr（官方）/ demo（模擬計算）/ missing")
    est_maint_margin_sum: Optional[float] = Field(None, description="各持倉以假設保證金率估計的維持保證金加總")
    # 第 3 項：Beta 涵蓋率與多頭簡化模型適用範圍
    beta_coverage_pct: float = Field(100.0, description="有 Beta 的股票市值 ÷ 股票總市值 (%)")
    beta_missing_symbols: List[str] = Field(default_factory=list)
    beta_model_out_of_scope: bool = Field(False, description="若含空頭股票部位或加權 Beta < 0，標示超出多頭簡化模型")
    # 補充 A 與實盤帳號保護：記錄官方核心欄位是否齊全，以及是否為模擬帳號 (D 開頭)
    official_data_complete: bool = Field(True, description="真實模式下 IBKR 官方核心欄位是否完整回傳")
    missing_official_tags: List[str] = Field(default_factory=list)
    is_paper_account: bool = Field(True, description="帳號是否為 D 開頭之模擬帳戶")
    real_trading_blocked: bool = Field(False, description="若為非 D 開頭真實帳戶且未開啟 ALLOW_REAL_TRADING，則鎖定所有送單功能")

    @property
    def maint_margin_gap(self) -> Optional[float]:
        if self.est_maint_margin_sum is None:
            return None
        return self.maint_margin_req - self.est_maint_margin_sum


class OrderProposal(BaseModel):
    """待審核或待執行的交易委託單"""
    symbol: str
    asset_class: AssetClass = AssetClass.STK
    side: OrderSide
    quantity: float = Field(..., gt=0)
    order_type: OrderType = OrderType.LMT
    limit_price: Optional[float] = None
    stop_loss_price: Optional[float] = None
    rationale: str = ""
    quote_received_at: Optional[datetime] = Field(None, description="建立委託時所用報價的收到時間（核准時超過 60 秒需重新審查）")
    quote_source: Optional[str] = None


class PreTradeCheckResult(BaseModel):
    """模組 1：下單前風控守門員評估報告"""
    proposal: OrderProposal
    verdict: RiskVerdict
    verdict_title: str
    reference_price: Optional[float]
    order_notional_usd: float
    # 報價與送單閘門（第 2 項）
    quote_label: str = ""
    quote_age_seconds: Optional[float] = None
    quote_warning: str = ""
    submit_allowed: bool = True
    submit_block_reason: str = ""
    data_sources: Dict[str, str] = Field(default_factory=dict)
    # 標的風險與市場流動性指標（缺資料為 None，畫面顯示「無法評估」）
    symbol_beta: Optional[float]
    symbol_atr_14: Optional[float]
    symbol_atr_pct: Optional[float]
    adv_participation_pct: Optional[float] = Field(..., description="委託金額佔 20 日均成交額百分比")
    estimated_slippage_bps: Optional[float]
    market_liquidity_grade: str = Field(..., description="A (極佳) / B (良好) / C (偏薄) / D (枯竭危險)")
    # 下單前後帳戶流動性變化
    pre_excess_liquidity: float
    post_excess_liquidity: float
    pre_available_funds: float
    post_available_funds: float
    pre_cushion_pct: float
    post_cushion_pct: float
    pre_effective_margin_pct: float
    post_effective_margin_pct: float
    pre_gross_leverage: float
    post_gross_leverage: float
    pre_beta_leverage: float
    post_beta_leverage: float
    post_distance_to_liq_pct: Optional[float]
    # 停損風險與修正建議
    suggested_stop_loss: Optional[float]
    stop_loss_risk_usd: Optional[float] = Field(..., description="若觸發停損單，對帳戶 NLV 的單筆折損金額")
    stop_loss_risk_pct_nlv: Optional[float] = Field(..., description="單筆停損佔總淨值 NLV 百分比（實務建議 <= 1.5%~2.0%）")
    max_safe_quantity: Optional[float] = Field(..., description="維持 Cushion >= 15% 且單筆風險 <= 2% NLV 的最大安全數量；缺停損距離時為 None")
    reasons: List[str] = Field(default_factory=list)
    recommendations: List[str] = Field(default_factory=list)


class GridLevelRow(BaseModel):
    """網格逐格跌穿模擬列"""
    level_index: int
    trigger_price: float
    cumulative_shares: float
    cumulative_invested_usd: float
    grid_unrealized_pnl_usd: float
    projected_nlv: float
    projected_maint_margin: float
    projected_excess_liquidity: float
    projected_cushion_pct: float
    projected_margin_ratio_pct: float
    is_liquidated: bool


class GridSimulationResult(BaseModel):
    """模組 2：美股動態網格 + 破網停損壓力測試報告"""
    symbol: str
    current_price: float
    atr_14: float
    beta: Optional[float]
    upper_price: float
    lower_price: float
    stop_loss_price: float
    grid_count: int
    shares_per_grid: float
    grid_step_usd: float
    grid_step_pct: float
    est_profit_per_grid_usd: float
    # 最壞情況（全滿倉至下界 & 觸發破網停損）
    total_max_shares: float
    total_capital_required_usd: float
    worst_case_excess_liquidity_at_lower: float
    worst_case_excess_liquidity_at_stop: float
    worst_case_cushion_at_stop_pct: float
    total_loss_at_stop_usd: float
    total_loss_at_stop_pct_nlv: float
    liquidated_before_stop: bool = Field(..., description="是否在跌到破網停損價之前，就會先因為超額流動性歸零被 IB 強制砍倉！")
    first_liquidation_price: Optional[float] = None
    safe_shares_per_grid: float
    verdict: RiskVerdict
    notes: List[str] = Field(default_factory=list)
    levels: List[GridLevelRow] = Field(default_factory=list)


class StressScenarioRow(BaseModel):
    """單一壓力測試情境結果"""
    scenario_label: str
    spy_shock_pct: float
    margin_hike_multiplier: float
    fx_usd_appreciation_pct: float
    projected_portfolio_pnl_usd: float
    projected_fx_impact_usd: float
    projected_nlv: float
    projected_maint_margin: float
    projected_excess_liquidity: float
    projected_cushion_pct: float
    projected_margin_ratio_pct: float
    status: RiskVerdict
    status_detail: str = ""
    # 第 4 項：壓力 MMR = max(官方 + 估計變化量, 官方 × 估計比例)；校正係數 = 壓力 MMR ÷ 純估計壓力 MMR
    margin_calibration_factor: float = 1.0
    # 第 3 項：有持倉缺 Beta 時，分別以下限 0.0（假設不為負）與樣本內參考上限計算區間，守門判定取較差端警示
    cushion_pct_neutral: Optional[float] = None
    cushion_pct_conservative: Optional[float] = None
    # 經濟面 → 強平線瀑布拆解欄位（恆等式：baseline_el + portfolio_pnl + fx_impact + margin_change_impact == projected_excess_liquidity）
    baseline_excess_liquidity: float = 0.0
    margin_change_impact_usd: float = 0.0


class DeleveragingAction(BaseModel):
    """最佳化動態減倉建議項目"""
    priority_rank: int
    symbol: str
    current_qty: float
    suggested_sell_qty: float
    sell_notional_usd: float
    margin_released_usd: float
    excess_liquidity_gained_usd: float
    beta_exposure_reduced_usd: float
    liquidity_release_score: float = Field(..., description="流動性釋放效率綜合評分")
    reason: str


class StressTestReport(BaseModel):
    """模組 3：持倉壓力測試與動態減倉建議報告"""
    target_min_cushion_pct: float
    scenarios: List[StressScenarioRow]
    target_scenario_evaluated: str
    liquidity_shortfall_usd: float
    deleveraging_plan: List[DeleveragingAction]
    post_plan_excess_liquidity: float
    post_plan_cushion_pct: float
    summary_notes: List[str]
    beta_missing_symbols: List[str] = Field(default_factory=list)
    beta_uncovered_pct: float = 0.0
    data_insufficient: bool = Field(False, description="缺 Beta 市值占比超過門檻（預設 20%）時，結果僅供參考")


class FxExposureReport(BaseModel):
    """模組 4：外匯保證金與跨幣別資金水位報告"""
    total_positive_collateral_usd: float
    total_haircut_loss_usd: Optional[float] = None
    negative_usd_loan: float
    estimated_annual_net_interest_usd: Optional[float] = None
    annual_interest_drag_pct_nlv: Optional[float] = None
    fx_positions_notional_usd: float
    fx_effective_leverage: float
    dual_shock_excess_liquidity: float = Field(..., description="股匯雙殺情境（非美貨幣貶值 8% + 美股下跌 8%）下之超額流動性")
    dual_shock_cushion_pct: float
    verdict: RiskVerdict
    conversion_recommendations: List[str]
    currency_breakdown: List[Dict[str, Optional[float] | str]]
    missing_fx_rates: List[str] = Field(default_factory=list)
    haircut_configured: bool = True
    interest_configured: bool = True
