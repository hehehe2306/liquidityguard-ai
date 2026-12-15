"""Macroeconomic 5-pillar regime provider (NY Fed EFFR, FRED official CSV, Yahoo live) & Upcoming Event Calendar.

Connects all 5 macroeconomic pillars (Inflation/Rates, Growth/Employment, Bond/Credit Risk, FX/DXY,
Fed Liquidity QT/QE) plus upcoming FOMC/CPI/NFP/Earnings calendar directly to IBKR margin & gap risk.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
from typing import Dict, List, Optional, Tuple
import urllib.request
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

_TAIPEI_TZ = timezone(timedelta(hours=8))
_TOKYO_TZ = timezone(timedelta(hours=9))
_WEEKDAYS_ZH = ("週一", "週二", "週三", "週四", "週五", "週六", "週日")


def _us_eastern_tz(d: date):
    """回傳 America/New_York 時區；若環境缺少 tzdata 則依美國官方日光節約規則（3 月第 2 週日 ~ 11 月第 1 週日）換算。"""
    try:
        return ZoneInfo("America/New_York")
    except Exception:
        # 3 月第 2 個週日
        mar1 = date(d.year, 3, 1)
        dst_start = mar1 + timedelta(days=(6 - mar1.weekday()) % 7 + 7)
        # 11 月第 1 個週日
        nov1 = date(d.year, 11, 1)
        dst_end = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
        return timezone(timedelta(hours=-4 if dst_start <= d < dst_end else -5))


def _resolve_tz(local_tz: str, ref_date: date):
    if local_tz == "Asia/Taipei":
        return _TAIPEI_TZ
    if local_tz == "Asia/Tokyo":
        return _TOKYO_TZ
    if local_tz == "America/New_York":
        return _us_eastern_tz(ref_date)
    try:
        return ZoneInfo(local_tz)
    except Exception:
        return timezone.utc


def compute_taipei_time_label(
    event_date: str,
    local_time: Optional[str],
    local_tz: str = "America/New_York",
    category: str = "",
) -> str:
    """將官方當地發布時間（自動考量美東冬／夏令時差）換算為台北時間 (UTC+8) 顯示標籤。"""
    try:
        ev_d = date.fromisoformat(event_date)
    except ValueError:
        return "未公布時間"

    if not local_time:
        if category == "公司財報":
            return "未公布時段（美股盤前或盤後）"
        return "未公布具體時間"

    lt = local_time.strip()
    tz = _resolve_tz(local_tz, ev_d)

    if lt == "after_hours":
        dt_tpe = datetime(ev_d.year, ev_d.month, ev_d.day, 16, 0, tzinfo=tz).astimezone(_TAIPEI_TZ)
        wd = _WEEKDAYS_ZH[dt_tpe.weekday()]
        return f"{dt_tpe.strftime('%m/%d')} ({wd}) {dt_tpe.strftime('%H:%M')} 後（美股盤後）"

    if lt == "pre_market":
        dt_tpe = datetime(ev_d.year, ev_d.month, ev_d.day, 9, 30, tzinfo=tz).astimezone(_TAIPEI_TZ)
        wd = _WEEKDAYS_ZH[dt_tpe.weekday()]
        return f"{dt_tpe.strftime('%m/%d')} ({wd}) {dt_tpe.strftime('%H:%M')} 前（美股盤前）"

    if "-" in lt and ":" in lt:
        parts = [p.strip() for p in lt.split("-", 1)]
        try:
            h1, m1 = (int(x) for x in parts[0].split(":"))
            h2, m2 = (int(x) for x in parts[1].split(":"))
            dt1 = datetime(ev_d.year, ev_d.month, ev_d.day, h1, m1, tzinfo=tz).astimezone(_TAIPEI_TZ)
            dt2 = datetime(ev_d.year, ev_d.month, ev_d.day, h2, m2, tzinfo=tz).astimezone(_TAIPEI_TZ)
            if dt1.date() == ev_d:
                return f"當日約 {dt1.strftime('%H:%M')}~{dt2.strftime('%H:%M')}"
            wd = _WEEKDAYS_ZH[dt1.weekday()]
            return f"{dt1.strftime('%m/%d')} ({wd}) 約 {dt1.strftime('%H:%M')}~{dt2.strftime('%H:%M')}"
        except ValueError:
            return lt

    if ":" in lt:
        try:
            hh, mm = (int(x) for x in lt.split(":", 1))
            dt_tpe = datetime(ev_d.year, ev_d.month, ev_d.day, hh, mm, tzinfo=tz).astimezone(_TAIPEI_TZ)
            if dt_tpe.date() == ev_d:
                return f"當日 {dt_tpe.strftime('%H:%M')}"
            wd = _WEEKDAYS_ZH[dt_tpe.weekday()]
            return f"{dt_tpe.strftime('%m/%d')} ({wd}) {dt_tpe.strftime('%H:%M')}（次日凌晨）"
        except ValueError:
            return lt

    return lt


class MacroSnapshot(BaseModel):
    """五大總經支柱與市場環境基準快照（逐欄位標明來源：nyfed / fred / yahoo / demo / custom / missing）。"""

    # 支柱 1：通膨與貨幣政策 + 市場波動
    vix: Optional[float] = Field(None, description="CBOE VIX 恐慌指數（反映隱含年化波動率）")
    cpi_yoy_pct: Optional[float] = Field(None, description="美國 CPI 通膨年增率 YoY (%)")
    fed_funds_rate_pct: Optional[float] = Field(None, description="聯邦有效基金利率 EFFR (%)")
    fed_effective_date: Optional[str] = Field(None, description="EFFR 官方生效日期 (YYYY-MM-DD)")
    ibkr_usd_margin_apr_est: Optional[float] = Field(
        None, description="估算 IBKR 美元融資利率 (EFFR + 1.50% Tier-1 參考加碼)"
    )
    # 支柱 2：經濟成長與就業
    unemployment_rate_pct: Optional[float] = Field(None, description="美國官方失業率 UNRATE (%)")
    # 支柱 3：債市與信用風險
    us10y_yield_pct: Optional[float] = Field(None, description="美國 10 年期公債殖利率 (%)")
    yield_spread_10y2y_pct: Optional[float] = Field(None, description="10 年期減 2 年期美債殖利率差 T10Y2Y (%)")
    hy_credit_spread_pct: Optional[float] = Field(None, description="高收益債信用利差 BAMLH0A0HYM2 (%)")
    # 支柱 4：匯率與跨國資金流
    dxy_index: Optional[float] = Field(None, description="美元指數 (DXY)")
    # 支柱 5：市場總流動性（Fed 資產負債表）
    fed_balance_sheet_trillion: Optional[float] = Field(None, description="聯準會資產負債表總規模 WALCL (兆美元)")
    fed_qt_qe_status: str = Field("未判定", description="近 13 週資產負債表變化：縮表 QT / 擴表 QE / 持平")

    data_sources: Dict[str, str] = Field(default_factory=dict)
    deltas: Dict[str, Optional[float]] = Field(
        default_factory=dict,
        description="各指標相較前一次發布（前一日／前週／前月）之增減差值（正=增加、負=減少、None=無前值）",
    )
    delta_units: Dict[str, str] = Field(default_factory=dict, description="各指標前次對比週期標籤（如 較前日 / 較前月 / 較前週）")
    as_of_utc: str = Field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    regime_label: str = Field("常態基準環境", description="依 VIX、利率與信用利差歸類之市場狀態標籤")
    transmission_notes: List[str] = Field(default_factory=list, description="總經變數對股價、外匯與保證金之傳導機制說明")


class MacroStressEvent(BaseModel):
    """具經濟面傳導邏輯之真實歷史／事件壓力測試劇本。"""

    key: str
    name: str
    period: str
    spy_shock_pct: float = Field(..., description="對應大盤 (SPY) 跌幅 (%)，負數表示下跌")
    margin_hike_mult: float = Field(..., description="券商盤中臨時調升維持保證金倍數")
    fx_shock_pct: float = Field(..., description="非美抵押貨幣相對美元貶值幅度 (%)")
    rate_hike_bps: int = Field(0, description="基準利率變動幅度 (bps)，影響負美元借款年化利息")
    gap_atr_mult: float = Field(2.0, description="事件日隔夜跳空相對於平時 14 日 ATR 之倍數")
    macro_driver: str = Field(..., description="總經與市場觸發因子")
    transmission_chain: str = Field(..., description="經濟面 → 股價／匯率／利率 → IBKR 保證金衝擊傳導鏈")


class CalendarEvent(BaseModel):
    """未來重大總經會議、經濟數據或公司財報事件（事件跳空風險預警）。"""

    event_date: str = Field(..., description="事件日期 YYYY-MM-DD")
    title: str = Field(..., description="事件名稱，如 FOMC 利率決議、美國 CPI、NVDA 財報")
    category: str = Field(..., description="事件分類：FOMC 利率決議 / CPI 通膨數據 / 非農就業 NFP / PCE 通膨 / 公司財報 / 自訂事件")
    symbol: Optional[str] = Field(None, description="若為個股財報，標示對應標的代號（如 NVDA, AAPL）")
    expected_gap_atr_mult: float = Field(3.0, description="事件日歷史常見跳空倍數（相對於平時 14 日 ATR）")
    impact_note: str = Field(..., description="對股價、匯率或 IBKR 保證金之潛在影響說明")
    source: str = Field("schedule_ref", description="來源代碼：schedule_ref / nasdaq / demo / custom")
    local_time: Optional[str] = Field(
        None,
        description="官方當地發布時間（如 14:00、08:30、11:30-12:30、after_hours、pre_market；未知為 None）",
    )
    local_tz: str = Field("America/New_York", description="官方發布時區（America/New_York / Asia/Tokyo / Asia/Taipei）")
    taipei_time_label: str = Field("", description="換算後之台北時間 (UTC+8) 顯示標籤")
    days_until: Optional[int] = Field(None, description="距離今天尚餘天數")
    weekday_zh: str = Field("", description="中文星期幾（如 週四）")
    is_held_position: bool = Field(False, description="是否為目前帳上持有之標的")


HISTORICAL_MACRO_EVENTS: Dict[str, MacroStressEvent] = {
    "2022_fed_hike": MacroStressEvent(
        key="2022_fed_hike",
        name="2022 聯準會暴力升息（高利率殺估值＋強美元）",
        period="2022/01 ~ 2022/10",
        spy_shock_pct=-25.0,
        margin_hike_mult=1.4,
        fx_shock_pct=12.0,
        rate_hike_bps=425,
        gap_atr_mult=2.5,
        macro_driver="美國 CPI 飆破 9% → Fed 連續升息 +425 bps、10 年美債殖利率由 1.5% 升破 4.2%",
        transmission_chain=(
            "無風險利率急升壓縮高估值成長股（高 Beta、長久期）本益比；同時美元走強（DXY 漲逾 12%）"
            "使非美抵押現金（TWD／JPY）折合美元縮水，且 IBKR 美元融資利率同步上調，形成估值＋匯率＋利息三重擠壓。"
        ),
    ),
    "2024_yen_carry": MacroStressEvent(
        key="2024_yen_carry",
        name="2024/08 日圓套利平倉（VIX 急飆＋股匯劇震）",
        period="2024/07 ~ 2024/08",
        spy_shock_pct=-8.5,
        margin_hike_mult=1.6,
        fx_shock_pct=10.0,
        rate_hike_bps=0,
        gap_atr_mult=4.0,
        macro_driver="日本央行升息＋美國非農就業降溫 → 全球日圓套利平倉、VIX 盤中一度飆破 60",
        transmission_chain=(
            "跨市場去槓桿導致高 Beta 科技股與半導體短期急挫，盤中波動率驟升引發券商調高維持保證金倍數；"
            "同時匯率單週劇烈反轉，使跨幣別外匯保證金與美股融資帳戶同時面臨超額流動性快速收縮。"
        ),
    ),
    "cpi_earnings_gap": MacroStressEvent(
        key="cpi_earnings_gap",
        name="CPI／財報隔夜跳空穿價（事件波動放大）",
        period="單日宏觀／財報事件",
        spy_shock_pct=-5.0,
        margin_hike_mult=1.25,
        fx_shock_pct=3.0,
        rate_hike_bps=25,
        gap_atr_mult=4.5,
        macro_driver="核心通膨 CPI 高於預期或權值科技股財報展望下修 → 盤後／隔夜跳空 4.5x ATR",
        transmission_chain=(
            "事件日隔夜跳空幅度常遠超平時 14 日 ATR，導致預掛之保護性停損單以跳空價成交（滑價穿價），"
            "單筆實際損失顯著高於常態 2x ATR 試算值，高槓桿帳戶可能在開盤瞬間跌破維持率門檻。"
        ),
    ),
    "2020_liquidity_crunch": MacroStressEvent(
        key="2020_liquidity_crunch",
        name="2020/03 全球流動性緊縮（系統性衝擊）",
        period="2020/02 ~ 2020/03",
        spy_shock_pct=-34.0,
        margin_hike_mult=2.0,
        fx_shock_pct=8.0,
        rate_hike_bps=-150,
        gap_atr_mult=5.0,
        macro_driver="突發系統性衝擊引發美元流動性緊缺（Cash is King），VIX 收盤逾 82",
        transmission_chain=(
            "跨資產無差別拋售使各標的相關性趨近 1，盤口深度變薄、買賣價差擴大，券商大幅上調保證金要求；"
            "此時帳戶能否存活取決於超額流動性緩衝與是否具備可低滑價變現之高流動性部位。"
        ),
    ),
}


# 示範基準值（於 demo / 雲端公開模式明確標示為「示範資料」，絕不偽裝為即時報價）
DEMO_MACRO_BENCHMARKS: Dict[str, float] = {
    "vix": 18.5,
    "cpi_yoy_pct": 2.75,
    "fed_funds_rate_pct": 3.89,
    "unemployment_rate_pct": 4.0,
    "us10y_yield_pct": 4.25,
    "yield_spread_10y2y_pct": 0.22,
    "hy_credit_spread_pct": 3.55,
    "dxy_index": 105.2,
    "fed_balance_sheet_trillion": 6.74,
}

DEMO_MACRO_DELTAS: Dict[str, float] = {
    "vix": 0.6,
    "cpi_yoy_pct": -0.05,
    "fed_funds_rate_pct": 0.0,
    "unemployment_rate_pct": 0.1,
    "us10y_yield_pct": 0.04,
    "yield_spread_10y2y_pct": 0.02,
    "hy_credit_spread_pct": 0.08,
    "dxy_index": 0.3,
    "fed_balance_sheet_trillion": -0.012,  # -12B USD
}

MACRO_DELTA_PERIOD_LABELS: Dict[str, str] = {
    "vix": "較前日",
    "us10y_yield_pct": "較前日",
    "dxy_index": "較前日",
    "fed_funds_rate_pct": "較前日",
    "ibkr_usd_margin_apr_est": "較前日",
    "cpi_yoy_pct": "較前月",
    "unemployment_rate_pct": "較前月",
    "yield_spread_10y2y_pct": "較前日",
    "hy_credit_spread_pct": "較前日",
    "fed_balance_sheet_trillion": "較前週",
}


# 重大總經會議與經濟數據官方排程（依據 federalreserve.gov / bls.gov / bea.gov / boj.or.jp 官方公告）
DEFAULT_MACRO_CALENDAR: List[CalendarEvent] = [
    CalendarEvent(
        event_date="2026-12-09",
        title="聯準會 FOMC 利率決議與點陣圖公布",
        category="FOMC 利率決議",
        expected_gap_atr_mult=4.0,
        impact_note="直接影響聯邦基準利率與 IBKR 美元融資成本，記者會（台北 03:30）期間股匯波動顯著放大（12/8–9 會議）。",
        source="schedule_ref",
        local_time="14:00",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2026-12-10",
        title="美國 11 月 CPI 消費者物價指數公布 (BLS)",
        category="CPI 通膨數據",
        expected_gap_atr_mult=3.5,
        impact_note="通膨高於預期時美債殖利率急升、高 Beta 科技股與長債 TLT 易出現盤前跳空。",
        source="schedule_ref",
        local_time="08:30",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2026-12-18",
        title="日本央行 (BOJ) 利率決議會議",
        category="央行會議",
        expected_gap_atr_mult=3.0,
        impact_note="影響美日利差與日圓套利交易資金流向，關聯 USD.JPY 外匯部位與 JPY 抵押價值（12/17–18 會議，無固定分鐘）。",
        source="schedule_ref",
        local_time="11:30-12:30",
        local_tz="Asia/Tokyo",
    ),
    CalendarEvent(
        event_date="2026-12-23",
        title="美國核心 PCE 物價指數公布 (BEA)",
        category="PCE 通膨",
        expected_gap_atr_mult=2.5,
        impact_note="聯準會最重視的通膨指標，影響市場對後續降息／升息路徑定價。",
        source="schedule_ref",
        local_time="08:30",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-08",
        title="美國 12 月非農就業報告 (NFP) 與失業率 (BLS)",
        category="非農就業 NFP",
        expected_gap_atr_mult=3.5,
        impact_note="就業大幅轉弱易觸發景氣衰退定價，企業獲利預期下修將壓抑大盤與高槓桿部位。",
        source="schedule_ref",
        local_time="08:30",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-13",
        title="美國 12 月 CPI 消費者物價指數公布 (BLS)",
        category="CPI 通膨數據",
        expected_gap_atr_mult=3.5,
        impact_note="年初通膨數據影響美債殖利率與高估值成長股折現率。",
        source="schedule_ref",
        local_time="08:30",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-27",
        title="聯準會 FOMC 利率決議（2027 首次會議）",
        category="FOMC 利率決議",
        expected_gap_atr_mult=3.8,
        impact_note="決定年初基準利率與縮表 (QT) 節奏，記者會（台北 03:30）牽動市場總流動性與融資利率（1/26–27 會議）。",
        source="schedule_ref",
        local_time="14:00",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-02-05",
        title="美國 1 月非農就業報告 (NFP) 與失業率 (BLS)",
        category="非農就業 NFP",
        expected_gap_atr_mult=3.5,
        impact_note="含年度基準修訂之就業報告，數據意外常牽動美債殖利率與大盤盤前波動。",
        source="schedule_ref",
        local_time="08:30",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-02-11",
        title="美國 1 月 CPI 消費者物價指數公布 (BLS)",
        category="CPI 通膨數據",
        expected_gap_atr_mult=3.5,
        impact_note="年初 CPI 權重調整與季調更新，易對高估值成長股與長債造成跳空衝擊。",
        source="schedule_ref",
        local_time="08:30",
        local_tz="America/New_York",
    ),
]

# 重大國際高峰會與美中雙邊會晤（依據 G20 / WEF / MSC / G7 公開主辦日程）
DEFAULT_SUMMIT_CALENDAR: List[CalendarEvent] = [
    CalendarEvent(
        event_date="2026-12-15",
        title="美中「川習會」雙邊會晤（G20 邁阿密場邊工作晚宴）",
        category="國際高峰會",
        expected_gap_atr_mult=4.0,
        impact_note="川普與習近平於美國邁阿密 G20 場邊會晤，聚焦美中關稅休戰延期（2027/01/10 到期）、稀土供應鏈與 AI 半導體出口管制，消息面易引發費半、中概股與美元匯率急遽跳空。",
        source="schedule_ref",
        local_time="美東晚間（台北 12/16 清晨）",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-10",
        title="美中關稅休戰協議到期節點（川習會後續追蹤）",
        category="國際高峰會",
        expected_gap_atr_mult=3.5,
        impact_note="美中貿易關稅休戰協議原定到期日，若展延生變或加徵關稅，易對科技硬體供應鏈、大型 AI 股與離岸人民幣／美元匯率造成隔夜跳空。",
        source="schedule_ref",
        local_time="全天關注（協議到期日）",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-18",
        title="世界經濟論壇達沃斯年會（WEF Davos 2027，01/18–01/22）",
        category="國際高峰會",
        expected_gap_atr_mult=2.5,
        impact_note="瑞士達沃斯年會匯聚各國領袖、央行總裁與 AI 科技巨頭，場邊談話常牽動關稅政策、AI 監管與全球風險偏好。",
        source="schedule_ref",
        local_time="全天議程（瑞士 5 日年會）",
        local_tz="Europe/Zurich",
    ),
    CalendarEvent(
        event_date="2027-02-12",
        title="第 63 屆慕尼黑安全會議（MSC 2027，02/12–02/14）",
        category="國際高峰會",
        expected_gap_atr_mult=2.5,
        impact_note="全球重要地緣政治與安全高峰會，美歐中外交動向可能影響能源、軍工與避險資產（美債／黃金／美元）波動。",
        source="schedule_ref",
        local_time="全天議程（德國 3 日會議）",
        local_tz="Europe/Berlin",
    ),
    CalendarEvent(
        event_date="2027-06-12",
        title="G7 七大工業國領袖高峰會（2027 美國主辦，06/12–06/14）",
        category="國際高峰會",
        expected_gap_atr_mult=3.0,
        impact_note="美國主辦 G7 領袖高峰會，聚焦貿易關稅、能源安全、半導體供應鏈與外匯協調。",
        source="schedule_ref",
        local_time="全天議程（美國 3 日高峰會）",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-11-27",
        title="G20 二十國集團領袖高峰會（2027 英國曼徹斯特，11/27–11/28）",
        category="國際高峰會",
        expected_gap_atr_mult=3.0,
        impact_note="全球主要經濟體領袖高峰會，場邊雙邊會晤（含美中互動）與貿易公報牽動跨國股匯與大宗商品波動。",
        source="schedule_ref",
        local_time="全天議程（英國 2 日高峰會）",
        local_tz="Europe/London",
    ),
]

# 大型 AI 龍頭公司（即使未持有，其財報資本支出與指引亦牽動美股科技板塊與 SPY 波動，日曆預設追蹤）
MAJOR_AI_EARNINGS_SYMBOLS: List[str] = [
    "NVDA",
    "MSFT",
    "GOOGL",
    "META",
    "AMZN",
    "AMD",
    "TSM",
    "AVGO",
]

MAJOR_AI_IMPACT_NOTES: Dict[str, str] = {
    "NVDA": "AI 算力晶片與半導體景氣核心風向球，財報常連動科技權值股、TQQQ 與大盤大幅跳空。",
    "MSFT": "Azure AI 雲端營收與資本支出風向球，指引變動直接影響 AI 軟體與雲端基礎設施評價。",
    "GOOGL": "Google Cloud 與 Gemini AI 資本支出指標，牽動大型科技權值股與那斯達克波動。",
    "META": "AI 資料中心資本支出與廣告變現指標，資本支出上修或下修常連動 AI 硬體供應鏈跳空。",
    "AMZN": "AWS AI 算力需求與雲端毛利風向球，兼具大型科技權值與消費景氣雙重影響。",
    "AMD": "資料中心 AI GPU 成長指標，財報常與 NVDA 及費半成分股產生強烈同向波動。",
    "TSM": "全球 AI 晶片先進製程與 CoWoS 產能風向球，法說展望直接牽動整個美股半導體族群。",
    "AVGO": "客製化 AI ASIC 與資料中心網通晶片龍頭，指引牽動 AI 基礎設施供應鏈風險偏好。",
}

# 示範／離線模式專用之個股財報預估排程（明確標示「往年慣例預估・示範」；聯網模式改查 Nasdaq 公開日曆，不混入此清單）
DEMO_EARNINGS_CALENDAR: List[CalendarEvent] = [
    CalendarEvent(
        event_date="2027-01-14",
        title="TSM 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="TSM",
        expected_gap_atr_mult=4.0,
        impact_note=MAJOR_AI_IMPACT_NOTES["TSM"],
        source="demo",
        local_time="pre_market",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-27",
        title="MSFT 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="MSFT",
        expected_gap_atr_mult=3.5,
        impact_note=MAJOR_AI_IMPACT_NOTES["MSFT"],
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-27",
        title="META 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="META",
        expected_gap_atr_mult=4.0,
        impact_note=MAJOR_AI_IMPACT_NOTES["META"],
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-28",
        title="TSLA 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="TSLA",
        expected_gap_atr_mult=4.5,
        impact_note="TSLA 財報盤後跳空常達 4~5 倍 ATR，高槓桿或未設停損部位易產生穿價滑損。",
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-01-29",
        title="AAPL 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="AAPL",
        expected_gap_atr_mult=3.0,
        impact_note="權值龍頭財報指引牽動那斯達克與 SPY 整體風險偏好。",
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-02-02",
        title="PLTR 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="PLTR",
        expected_gap_atr_mult=5.0,
        impact_note="高 Beta 成長股財報隔夜波動劇烈，盤後停損不易以預期價成交。",
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-02-02",
        title="AMD 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="AMD",
        expected_gap_atr_mult=4.5,
        impact_note=MAJOR_AI_IMPACT_NOTES["AMD"],
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-02-03",
        title="GOOGL 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="GOOGL",
        expected_gap_atr_mult=3.5,
        impact_note=MAJOR_AI_IMPACT_NOTES["GOOGL"],
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-02-04",
        title="AMZN 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="AMZN",
        expected_gap_atr_mult=3.5,
        impact_note=MAJOR_AI_IMPACT_NOTES["AMZN"],
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-02-24",
        title="NVDA 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="NVDA",
        expected_gap_atr_mult=4.5,
        impact_note=MAJOR_AI_IMPACT_NOTES["NVDA"],
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
    CalendarEvent(
        event_date="2027-03-04",
        title="AVGO 季度財報（往年慣例預估・示範）",
        category="公司財報",
        symbol="AVGO",
        expected_gap_atr_mult=4.0,
        impact_note=MAJOR_AI_IMPACT_NOTES["AVGO"],
        source="demo",
        local_time="after_hours",
        local_tz="America/New_York",
    ),
]

# 向後相容別名（demo 預設完整清單）
DEFAULT_UPCOMING_CALENDAR: List[CalendarEvent] = (
    DEFAULT_MACRO_CALENDAR + DEFAULT_SUMMIT_CALENDAR + DEMO_EARNINGS_CALENDAR
)


class MacroContextProvider:
    """提供五大總經支柱快照與未來財報／會議事件日曆（支援 demo / live NYFed+FRED+Yahoo / custom）。"""

    def __init__(self) -> None:
        self._live_cache: Optional[
            tuple[str, Dict[str, Optional[float]], Dict[str, Optional[float]], Dict[str, str], Optional[str], str]
        ] = None
        # 每日快取各標的 Nasdaq 公開財報日：{SYMBOL: (utc_day, iso_date_or_None)}
        self._earnings_cache: Dict[str, Tuple[str, Optional[str]]] = {}
        self.custom_overrides: Dict[str, Optional[float]] = {}
        self.custom_calendar_events: List[CalendarEvent] = []

    def set_custom_macro(
        self,
        vix: Optional[float] = None,
        us10y_yield_pct: Optional[float] = None,
        dxy_index: Optional[float] = None,
        fed_funds_rate_pct: Optional[float] = None,
        cpi_yoy_pct: Optional[float] = None,
        unemployment_rate_pct: Optional[float] = None,
        yield_spread_10y2y_pct: Optional[float] = None,
        hy_credit_spread_pct: Optional[float] = None,
        fed_balance_sheet_trillion: Optional[float] = None,
    ) -> None:
        self.custom_overrides = {
            "vix": vix,
            "us10y_yield_pct": us10y_yield_pct,
            "dxy_index": dxy_index,
            "fed_funds_rate_pct": fed_funds_rate_pct,
            "cpi_yoy_pct": cpi_yoy_pct,
            "unemployment_rate_pct": unemployment_rate_pct,
            "yield_spread_10y2y_pct": yield_spread_10y2y_pct,
            "hy_credit_spread_pct": hy_credit_spread_pct,
            "fed_balance_sheet_trillion": fed_balance_sheet_trillion,
        }

    def add_custom_calendar_event(
        self,
        event_date: str,
        title: str,
        category: str = "公司財報",
        symbol: Optional[str] = None,
        expected_gap_atr_mult: float = 4.0,
        impact_note: str = "使用者自訂關注事件，建議留意事件前後保證金緩衝與跳空風險。",
        local_time: Optional[str] = None,
        local_tz: str = "America/New_York",
    ) -> None:
        clean_sym = symbol.strip().upper() if symbol and symbol.strip() else None
        self.custom_calendar_events.append(
            CalendarEvent(
                event_date=event_date.strip(),
                title=title.strip(),
                category=category,
                symbol=clean_sym,
                expected_gap_atr_mult=float(expected_gap_atr_mult),
                impact_note=impact_note.strip() or "自訂事件",
                source="custom",
                local_time=local_time,
                local_tz=local_tz,
            )
        )

    @staticmethod
    def parse_nasdaq_earnings_json(raw_text: str) -> Optional[str]:
        """解析 Nasdaq 公開 API `/api/analyst/{SYM}/earnings-date` JSON，回傳 YYYY-MM-DD；未公布或 ETF 回傳 None。"""
        try:
            payload = json.loads(raw_text)
        except Exception:
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        ann = data.get("announcement")
        if not isinstance(ann, str) or ":" not in ann:
            return None
        date_part = ann.rsplit(":", 1)[-1].strip()
        if not date_part:
            return None
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(date_part, fmt).date().isoformat()
            except ValueError:
                continue
        return None

    @staticmethod
    def parse_nasdaq_last_reported_json(raw_text: str) -> Optional[str]:
        """解析 Nasdaq `/api/company/{SYM}/earnings-surprise` 取得最近一次實際財報日 (YYYY-MM-DD)；ETF 回傳 None。"""
        try:
            payload = json.loads(raw_text)
        except Exception:
            return None
        rows = (((payload.get("data") or {}).get("earningsSurpriseTable") or {}).get("rows")) or []
        for row in rows:
            raw_d = str(row.get("dateReported") or "").strip()
            if not raw_d:
                continue
            for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%b %d, %Y"):
                try:
                    return datetime.strptime(raw_d, fmt).date().isoformat()
                except ValueError:
                    continue
        return None

    @staticmethod
    def estimate_next_earnings_from_last(last_reported_iso: str, ref_today: Optional[date] = None) -> Optional[str]:
        """依最近一次實際財報日以 91 天（13 週）季報週期推算下次參考日（遇週末順延至週一），明確作為非官方參考。"""
        try:
            d = date.fromisoformat(last_reported_iso)
        except ValueError:
            return None
        base_today = ref_today or datetime.now(_TAIPEI_TZ).date()
        # 避免極端舊資料無限迴圈，最多推進 8 季
        for _ in range(8):
            d = d + timedelta(days=91)
            if d >= base_today:
                break
        if d.weekday() == 5:  # Saturday -> Monday
            d += timedelta(days=2)
        elif d.weekday() == 6:  # Sunday -> Monday
            d += timedelta(days=1)
        return d.isoformat()

    def _fetch_nasdaq_earnings_info(self, symbol: str) -> Tuple[Optional[str], str, Optional[str]]:
        """向 Nasdaq 查詢財報日：(1) 優先官方預告端點；(2) 未公布則依前季實際財報日 +91 天推算；ETF 回傳 None。"""
        sym = symbol.strip().upper()
        if not sym or "." in sym or "/" in sym:
            return None, "missing", None
        utc_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cached = self._earnings_cache.get(sym)
        if cached is not None and cached[0] == utc_day:
            if len(cached) == 2:
                return cached[1], ("nasdaq" if cached[1] else "missing"), None
            return cached[1], cached[2], cached[3]

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.nasdaq.com",
            "Referer": "https://www.nasdaq.com/",
        }
        iso_date: Optional[str] = None
        src_code = "missing"
        last_rep: Optional[str] = None

        # 1. 優先查詢 Nasdaq 官方預告日曆
        try:
            req1 = urllib.request.Request(f"https://api.nasdaq.com/api/analyst/{sym}/earnings-date", headers=headers)
            with urllib.request.urlopen(req1, timeout=5) as resp:
                raw1 = resp.read().decode("utf-8", errors="ignore")
            iso_date = self.parse_nasdaq_earnings_json(raw1)
            if iso_date:
                src_code = "nasdaq"
        except Exception:
            iso_date = None

        # 2. 若尚未正式公告下次財報日，改查最近一次實際財報日做 91 天週期推算（ETF 會自然回傳 None）
        if not iso_date:
            try:
                req2 = urllib.request.Request(f"https://api.nasdaq.com/api/company/{sym}/earnings-surprise", headers=headers)
                with urllib.request.urlopen(req2, timeout=5) as resp:
                    raw2 = resp.read().decode("utf-8", errors="ignore")
                last_rep = self.parse_nasdaq_last_reported_json(raw2)
                if last_rep:
                    est = self.estimate_next_earnings_from_last(last_rep)
                    if est:
                        iso_date = est
                        src_code = "estimated_cycle"
            except Exception:
                pass

        self._earnings_cache[sym] = (utc_day, iso_date, src_code, last_rep)  # type: ignore[assignment]
        return iso_date, src_code, last_rep

    def fetch_live_earnings_events(self, symbols: List[str]) -> List[CalendarEvent]:
        """於聯網模式並發查詢目前持倉與大型 AI 指標個股財報日（官方公告優先，未公告個股依前季財報日推算並誠實標註）。"""
        clean_syms = sorted({s.strip().upper() for s in symbols if s and s.strip() and "." not in s and "/" not in s})
        if not clean_syms:
            return []
        results: Dict[str, Tuple[Optional[str], str, Optional[str]]] = {}
        with ThreadPoolExecutor(max_workers=min(8, len(clean_syms))) as ex:
            futs = {sym: ex.submit(self._fetch_nasdaq_earnings_info, sym) for sym in clean_syms}
            for sym, fut in futs.items():
                try:
                    results[sym] = fut.result()
                except Exception:
                    results[sym] = (None, "missing", None)
        events: List[CalendarEvent] = []
        for sym in clean_syms:
            ev_date, src_code, last_rep = results.get(sym, (None, "missing", None))
            if not ev_date:
                continue
            ai_note = MAJOR_AI_IMPACT_NOTES.get(sym)
            if src_code == "estimated_cycle":
                base_note = f"因 {sym} 尚未正式公告下次財報日，依前季實際財報日 ({last_rep}) + 91 天週期推算（實際日期以公司官方 IR 為準）。"
                events.append(
                    CalendarEvent(
                        event_date=ev_date,
                        title=f"{sym} 季度財報（依前季 {last_rep} 推算・非官方）",
                        category="公司財報",
                        symbol=sym,
                        expected_gap_atr_mult=4.0,
                        impact_note=f"{ai_note} {base_note}" if ai_note else base_note,
                        source="estimated_cycle",
                    )
                )
            else:
                events.append(
                    CalendarEvent(
                        event_date=ev_date,
                        title=f"{sym} 季度財報（Nasdaq 公開日曆）",
                        category="公司財報",
                        symbol=sym,
                        expected_gap_atr_mult=4.0,
                        impact_note=ai_note or f"{sym} 財報公布前後隔夜波動常放大至 3~5x ATR（實際時點以公司官方 IR 公告為準）。",
                        source="nasdaq",
                    )
                )
        return events

    def get_upcoming_events(
        self,
        held_symbols: Optional[List[str]] = None,
        days_ahead: int = 90,
        today: Optional[date] = None,
        data_mode: str = "demo",
        include_major_ai: bool = True,
    ) -> List[CalendarEvent]:
        ref_day = today or datetime.now(_TAIPEI_TZ).date()
        held_list = list(held_symbols or [])
        held_set = {s.upper() for s in held_list}

        if data_mode == "live":
            query_syms = list(held_list) + (list(MAJOR_AI_EARNINGS_SYMBOLS) if include_major_ai else [])
            live_earnings = self.fetch_live_earnings_events(query_syms)
            all_events = (
                list(DEFAULT_MACRO_CALENDAR)
                + list(DEFAULT_SUMMIT_CALENDAR)
                + live_earnings
                + list(self.custom_calendar_events)
            )
        else:
            all_events = (
                list(DEFAULT_MACRO_CALENDAR)
                + list(DEFAULT_SUMMIT_CALENDAR)
                + list(DEMO_EARNINGS_CALENDAR)
                + list(self.custom_calendar_events)
            )

        upcoming: List[CalendarEvent] = []
        for ev in all_events:
            try:
                ev_d = date.fromisoformat(ev.event_date)
            except ValueError:
                continue
            delta = (ev_d - ref_day).days
            if 0 <= delta <= days_ahead:
                wd_zh = _WEEKDAYS_ZH[ev_d.weekday()]
                tpe_lbl = compute_taipei_time_label(
                    ev.event_date,
                    ev.local_time,
                    ev.local_tz,
                    ev.category,
                )
                copy_ev = ev.model_copy(
                    update={
                        "days_until": delta,
                        "weekday_zh": wd_zh,
                        "taipei_time_label": tpe_lbl,
                        "is_held_position": bool(ev.symbol and ev.symbol.upper() in held_set),
                    }
                )
                upcoming.append(copy_ev)
        upcoming.sort(key=lambda e: (e.days_until if e.days_until is not None else 999, e.title))
        return upcoming

    # ------------------------------------------------------------------
    # 官方公開端點解析器（純標準庫，可獨立做單元測試）
    # ------------------------------------------------------------------
    @staticmethod
    def parse_nyfed_effr_json(raw_text: str) -> Tuple[Optional[float], Optional[str], Optional[float]]:
        """解析紐約聯準會官方 Markets Data API 回傳之 EFFR JSON（支援 last/1 或 last/2 以計算前次差值）。"""
        payload = json.loads(raw_text)
        rates = payload.get("refRates", [])
        if not rates:
            return None, None, None
        first = rates[0]
        rate = first.get("percentRate")
        eff_date = first.get("effectiveDate")
        if rate is None:
            return None, None, None
        cur_val = round(float(rate), 3)
        delta: Optional[float] = None
        if len(rates) >= 2 and rates[1].get("percentRate") is not None:
            delta = round(cur_val - float(rates[1]["percentRate"]), 3)
        return cur_val, (str(eff_date) if eff_date else None), delta

    @staticmethod
    def parse_fred_effr_csv(raw_text: str) -> Tuple[Optional[float], Optional[str], Optional[float]]:
        """解析 FRED 公開 CSV（observation_date,VALUE），回傳（最新值, 日期, 較前次差值）。"""
        valid: List[Tuple[str, float]] = []
        for ln in raw_text.splitlines()[1:]:
            parts = ln.strip().split(",")
            if len(parts) >= 2 and parts[1] not in ("", "."):
                try:
                    valid.append((parts[0], float(parts[1])))
                except ValueError:
                    continue
        if not valid:
            return None, None, None
        cur_d, cur_v = valid[-1]
        delta = round(cur_v - valid[-2][1], 4) if len(valid) >= 2 else None
        return round(cur_v, 3), cur_d, delta

    @staticmethod
    def parse_fred_yoy_csv(raw_text: str) -> Tuple[Optional[float], Optional[str], Optional[float]]:
        """解析月頻指數 FRED CSV（如 CPIAUCSL），計算最新 YoY (%) 與較前月 YoY 差值 (百分點)。"""
        valid: List[Tuple[str, float]] = []
        for ln in raw_text.splitlines()[1:]:
            parts = ln.strip().split(",")
            if len(parts) >= 2 and parts[1] not in ("", "."):
                try:
                    valid.append((parts[0], float(parts[1])))
                except ValueError:
                    continue
        if len(valid) < 13:
            return None, None, None
        latest_d, latest_v = valid[-1]
        _, prev_yr_v = valid[-13]
        if prev_yr_v <= 0:
            return None, None, None
        yoy = round((latest_v / prev_yr_v - 1.0) * 100.0, 2)
        yoy_delta: Optional[float] = None
        if len(valid) >= 14 and valid[-14][1] > 0:
            prev_yoy = (valid[-2][1] / valid[-14][1] - 1.0) * 100.0
            yoy_delta = round(yoy - prev_yoy, 2)
        return yoy, latest_d, yoy_delta

    @staticmethod
    def parse_fred_walcl_csv(raw_text: str) -> Tuple[Optional[float], str, Optional[float]]:
        """解析週頻聯準會資產負債表 WALCL（百萬美元），回傳（兆美元, 近 13 週 QT/QE 狀態, 較前週變化兆美元）。"""
        valid: List[float] = []
        for ln in raw_text.splitlines()[1:]:
            parts = ln.strip().split(",")
            if len(parts) >= 2 and parts[1] not in ("", "."):
                try:
                    valid.append(float(parts[1]))
                except ValueError:
                    continue
        if not valid:
            return None, "缺資料", None
        latest_tril = round(valid[-1] / 1_000_000.0, 2)
        wow_tril = round((valid[-1] - valid[-2]) / 1_000_000.0, 4) if len(valid) >= 2 else None
        if len(valid) >= 14:
            delta_bn = (valid[-1] - valid[-14]) / 1_000.0
            if delta_bn <= -25.0:
                status = f"縮表 QT (近季 {delta_bn:+.0f}B)"
            elif delta_bn >= 25.0:
                status = f"擴表 QE (近季 {delta_bn:+.0f}B)"
            else:
                status = f"大致持平 (近季 {delta_bn:+.0f}B)"
        else:
            status = "規模參考"
        return latest_tril, status, wow_tril

    def clear_live_cache(self) -> None:
        """清除總經與財報快取，方便官方 API 暫時逾時後立即重試。"""
        self._live_cache = None
        self._earnings_cache.clear()

    def _fetch_text(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 8) -> Optional[str]:
        req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8")
        except Exception:
            return None

    def _fetch_yahoo_last_close_with_delta(self, yahoo_symbol: str) -> Tuple[Optional[float], Optional[float]]:
        raw = self._fetch_text(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}?interval=1d&range=5d"
        )
        if not raw:
            return None, None
        try:
            payload = json.loads(raw)
            res = payload.get("chart", {}).get("result", [])
            if not res:
                return None, None
            closes = res[0].get("indicators", {}).get("quote", [{}])[0].get("close", [])
            valid = [float(c) for c in closes if c is not None and c > 0]
            if not valid:
                return None, None
            cur = round(valid[-1], 3)
            delta = round(valid[-1] - valid[-2], 3) if len(valid) >= 2 else None
            return cur, delta
        except Exception:
            return None, None

    def _fetch_official_effr(self) -> Tuple[Optional[float], Optional[str], str, Optional[float]]:
        raw_ny = self._fetch_text(
            "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/2.json",
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        if raw_ny:
            try:
                rate, eff_date, delta = self.parse_nyfed_effr_json(raw_ny)
                if rate is not None:
                    return rate, eff_date, "nyfed", delta
            except Exception:
                pass
        raw_fred = self._fetch_text("https://fred.stlouisfed.org/graph/fredgraph.csv?id=EFFR&cosd=2026-01-01")
        if raw_fred:
            rate, eff_date, delta = self.parse_fred_effr_csv(raw_fred)
            if rate is not None:
                return rate, eff_date, "fred", delta
        return None, None, "missing", None

    def _fetch_fred_latest_with_delta(self, series_id: str, cosd: str = "2025-06-01") -> Tuple[Optional[float], Optional[float]]:
        raw = self._fetch_text(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={cosd}")
        if not raw:
            return None, None
        val, _, delta = self.parse_fred_effr_csv(raw)
        return val, delta

    def _fetch_fred_cpi_yoy(self) -> Tuple[Optional[float], Optional[float]]:
        raw = self._fetch_text("https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCSL&cosd=2024-01-01")
        if not raw:
            return None, None
        yoy, _, delta = self.parse_fred_yoy_csv(raw)
        return yoy, delta

    def _fetch_fred_walcl(self) -> Tuple[Optional[float], str, Optional[float]]:
        raw = self._fetch_text("https://fred.stlouisfed.org/graph/fredgraph.csv?id=WALCL&cosd=2025-06-01")
        if not raw:
            return None, "缺資料", None
        return self.parse_fred_walcl_csv(raw)

    def _get_live_macro(
        self,
    ) -> Tuple[Dict[str, Optional[float]], Dict[str, Optional[float]], Dict[str, str], Optional[str], str]:
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._live_cache and self._live_cache[0] == today_utc:
            return self._live_cache[1], self._live_cache[2], self._live_cache[3], self._live_cache[4], self._live_cache[5]

        with ThreadPoolExecutor(max_workers=9) as pool:
            f_effr = pool.submit(self._fetch_official_effr)
            f_vix = pool.submit(self._fetch_yahoo_last_close_with_delta, "%5EVIX")
            f_10y = pool.submit(self._fetch_yahoo_last_close_with_delta, "%5ETNX")
            f_dxy = pool.submit(self._fetch_yahoo_last_close_with_delta, "DX-Y.NYB")
            f_cpi = pool.submit(self._fetch_fred_cpi_yoy)
            f_unrate = pool.submit(self._fetch_fred_latest_with_delta, "UNRATE", "2025-01-01")
            f_t10y2y = pool.submit(self._fetch_fred_latest_with_delta, "T10Y2Y", "2026-01-01")
            f_hy = pool.submit(self._fetch_fred_latest_with_delta, "BAMLH0A0HYM2", "2026-01-01")
            f_walcl = pool.submit(self._fetch_fred_walcl)

            effr_val, effr_date, effr_src, effr_d = f_effr.result()
            vix_val, vix_d = f_vix.result()
            us10y_val, us10y_d = f_10y.result()
            dxy_val, dxy_d = f_dxy.result()
            cpi_val, cpi_d = f_cpi.result()
            unrate_val, unrate_d = f_unrate.result()
            t10y2y_val, t10y2y_d = f_t10y2y.result()
            hy_val, hy_d = f_hy.result()
            walcl_tril, walcl_status, walcl_d = f_walcl.result()

        data: Dict[str, Optional[float]] = {
            "vix": vix_val,
            "cpi_yoy_pct": cpi_val,
            "fed_funds_rate_pct": effr_val,
            "unemployment_rate_pct": unrate_val,
            "us10y_yield_pct": us10y_val,
            "yield_spread_10y2y_pct": t10y2y_val,
            "hy_credit_spread_pct": hy_val,
            "dxy_index": dxy_val,
            "fed_balance_sheet_trillion": walcl_tril,
        }
        deltas: Dict[str, Optional[float]] = {
            "vix": vix_d,
            "cpi_yoy_pct": cpi_d,
            "fed_funds_rate_pct": effr_d,
            "unemployment_rate_pct": unrate_d,
            "us10y_yield_pct": us10y_d,
            "yield_spread_10y2y_pct": t10y2y_d,
            "hy_credit_spread_pct": hy_d,
            "dxy_index": dxy_d,
            "fed_balance_sheet_trillion": walcl_d,
        }
        src_map: Dict[str, str] = {
            "vix": "yahoo" if vix_val is not None else "missing",
            "cpi_yoy_pct": "fred" if cpi_val is not None else "missing",
            "fed_funds_rate_pct": effr_src,
            "unemployment_rate_pct": "fred" if unrate_val is not None else "missing",
            "us10y_yield_pct": "yahoo" if us10y_val is not None else "missing",
            "yield_spread_10y2y_pct": "fred" if t10y2y_val is not None else "missing",
            "hy_credit_spread_pct": "fred" if hy_val is not None else "missing",
            "dxy_index": "yahoo" if dxy_val is not None else "missing",
            "fed_balance_sheet_trillion": "fred" if walcl_tril is not None else "missing",
        }
        # 若所有 FRED 指標皆取得成功則全天快取；若部分端點暫時逾時，不永久鎖死缺資料，允許下次重試
        if all(data.get(k) is not None for k in ("cpi_yoy_pct", "unemployment_rate_pct", "yield_spread_10y2y_pct", "fed_balance_sheet_trillion")):
            self._live_cache = (today_utc, data, deltas, src_map, effr_date, walcl_status)
        else:
            self._live_cache = None
        return data, deltas, src_map, effr_date, walcl_status

    def get_snapshot(self, data_mode: str = "demo") -> MacroSnapshot:
        sources: Dict[str, str] = {}
        fed_eff_date: Optional[str] = None
        walcl_status = "示範基準"
        keys = list(DEMO_MACRO_BENCHMARKS.keys())
        vals: Dict[str, Optional[float]] = {k: None for k in keys}
        deltas: Dict[str, Optional[float]] = {k: None for k in keys}

        if data_mode == "custom":
            for k in keys:
                if k in self.custom_overrides and self.custom_overrides[k] is not None:
                    vals[k] = float(self.custom_overrides[k])  # type: ignore[arg-type]
                    sources[k] = "custom"
                    deltas[k] = None
                else:
                    vals[k] = DEMO_MACRO_BENCHMARKS[k]
                    sources[k] = "demo"
                    deltas[k] = DEMO_MACRO_DELTAS.get(k)
            walcl_status = "自訂基準" if "fed_balance_sheet_trillion" in self.custom_overrides else "示範基準"
        elif data_mode == "live":
            live_d, live_deltas, live_src, fed_eff_date, walcl_status = self._get_live_macro()
            for k in keys:
                if k in self.custom_overrides and self.custom_overrides[k] is not None:
                    vals[k] = float(self.custom_overrides[k])  # type: ignore[arg-type]
                    sources[k] = "custom"
                    deltas[k] = None
                elif live_d.get(k) is not None:
                    vals[k] = live_d[k]
                    sources[k] = live_src.get(k, "fred")
                    deltas[k] = live_deltas.get(k)
                else:
                    vals[k] = None
                    sources[k] = "missing"
                    deltas[k] = None
        else:
            for k in keys:
                vals[k] = DEMO_MACRO_BENCHMARKS[k]
                sources[k] = "demo"
                deltas[k] = DEMO_MACRO_DELTAS.get(k)

        fed_r = vals["fed_funds_rate_pct"]
        ibkr_apr = round(fed_r + 1.50, 2) if fed_r is not None else None
        sources["ibkr_usd_margin_apr_est"] = "assumption" if ibkr_apr is not None else "missing"
        deltas["ibkr_usd_margin_apr_est"] = deltas.get("fed_funds_rate_pct")

        vix = vals["vix"]
        us10y = vals["us10y_yield_pct"]
        dxy = vals["dxy_index"]
        cpi = vals["cpi_yoy_pct"]
        unrate = vals["unemployment_rate_pct"]
        t10y2y = vals["yield_spread_10y2y_pct"]
        hy = vals["hy_credit_spread_pct"]
        walcl = vals["fed_balance_sheet_trillion"]

        if (vix is not None and vix >= 30.0) or (hy is not None and hy >= 5.0):
            regime = "高波動／信用緊縮警戒"
        elif vix is not None and vix >= 20.0:
            regime = "波動升溫警戒狀態 (VIX 20~30)"
        elif t10y2y is not None and t10y2y < 0.0:
            regime = "殖利率曲線倒掛警戒"
        elif us10y is not None and us10y >= 4.0:
            regime = "高利率基準環境 (US10Y >= 4%)"
        elif vix is not None:
            regime = "常態低波動環境 (VIX < 20)"
        else:
            regime = "部分總經指標缺資料"

        notes: List[str] = []
        if cpi is not None or us10y is not None:
            cpi_part = f"CPI 年增率 {cpi:.2f}%、" if cpi is not None else ""
            y10_part = f"10 年美債殖利率 {us10y:.2f}%" if us10y is not None else ""
            apr_part = f"，估算 IBKR 美元融資利率約 {ibkr_apr:.2f}%（EFFR+1.50%）" if ibkr_apr is not None else ""
            notes.append(
                f"【① 通膨與貨幣政策】{cpi_part}{y10_part}{apr_part}；利率位於高位時壓抑高 Beta 成長股估值並拉高負美元借款成本。"
            )
        if unrate is not None:
            notes.append(
                f"【② 經濟成長與就業】美國官方失業率為 {unrate:.1f}%；若非農就業轉弱或失業率快速攀升，市場定價易由通膨轉向景氣衰退、下修企業獲利預期。"
            )
        if t10y2y is not None or hy is not None:
            curve_txt = f"10Y-2Y 利差 {t10y2y:+.2f}%（{'倒掛' if t10y2y < 0 else '正斜率'}）" if t10y2y is not None else ""
            hy_txt = f"高收益債信用利差 {hy:.2f}%" if hy is not None else ""
            sep = "、" if curve_txt and hy_txt else ""
            notes.append(
                f"【③ 債市與信用風險】{curve_txt}{sep}{hy_txt}；信用利差擴大代表企業違約風險定價升高、資金撤離風險資產。"
            )
        if dxy is not None:
            notes.append(
                f"【④ 匯率與跨國資金流】美元指數 DXY 為 {dxy:.1f}；強美元收緊全球美元流動性，並使非美抵押現金（TWD／JPY）折合美元縮水。"
            )
        if walcl is not None:
            notes.append(
                f"【⑤ 市場總流動性】聯準會資產負債表規模 ${walcl:.2f} 兆美元（{walcl_status}）；流動性收縮期間高槓桿、高 Beta 標的波動放大。"
            )

        return MacroSnapshot(
            vix=vix,
            cpi_yoy_pct=cpi,
            fed_funds_rate_pct=fed_r,
            fed_effective_date=fed_eff_date,
            ibkr_usd_margin_apr_est=ibkr_apr,
            unemployment_rate_pct=unrate,
            us10y_yield_pct=us10y,
            yield_spread_10y2y_pct=t10y2y,
            hy_credit_spread_pct=hy,
            dxy_index=dxy,
            fed_balance_sheet_trillion=walcl,
            fed_qt_qe_status=walcl_status,
            data_sources=sources,
            deltas=deltas,
            delta_units=dict(MACRO_DELTA_PERIOD_LABELS),
            regime_label=regime,
            transmission_notes=notes,
        )

    @staticmethod
    def list_events() -> List[MacroStressEvent]:
        return list(HISTORICAL_MACRO_EVENTS.values())

    @staticmethod
    def get_event(key: str) -> Optional[MacroStressEvent]:
        return HISTORICAL_MACRO_EVENTS.get(key)
