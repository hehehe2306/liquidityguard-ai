"""Macroeconomic & market regime context provider (VIX, US10Y yield, DXY, Fed Funds -> IBKR margin transmission).

Provides transparent, source-tagged macro benchmarks (demo / live Yahoo / custom) and grounded historical
economic stress scenarios (2022 Fed Hike, 2024 Yen Carry Unwind, CPI/Earnings Gap, 2020 Liquidity Crunch)
to connect macroeconomic variables to stock valuation/Beta, FX collateral, and IBKR margin borrowing costs.
"""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel, Field


class MacroSnapshot(BaseModel):
    """總經與市場環境基準快照（逐欄位標明來源：demo / yahoo / custom / missing）。"""

    vix: Optional[float] = Field(None, description="CBOE VIX 恐慌指數（反映隱含年化波動率）")
    us10y_yield_pct: Optional[float] = Field(None, description="美國 10 年期公債殖利率 (%)")
    dxy_index: Optional[float] = Field(None, description="美元指數 (DXY)")
    fed_funds_rate_pct: Optional[float] = Field(None, description="聯邦基準利率 EFFR (%)")
    fed_effective_date: Optional[str] = Field(None, description="EFFR 官方生效日期 (YYYY-MM-DD)")
    ibkr_usd_margin_apr_est: Optional[float] = Field(
        None, description="估算 IBKR 美元融資利率 (EFFR + 1.50% Tier-1 參考加碼)"
    )
    data_sources: Dict[str, str] = Field(default_factory=dict)
    as_of_utc: str = Field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    regime_label: str = Field("常態基準環境", description="依 VIX 與利率水準歸類之市場狀態標籤")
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
    "us10y_yield_pct": 4.25,
    "dxy_index": 105.2,
    "fed_funds_rate_pct": 4.50,
}


class MacroContextProvider:
    """提供總經指標快照（支援 demo / live Yahoo+NYFed+FRED / custom 三模式，逐欄位標示來源）。"""

    def __init__(self) -> None:
        self._live_cache: Optional[tuple[str, Dict[str, Optional[float]], Dict[str, str], Optional[str]]] = None
        self.custom_overrides: Dict[str, Optional[float]] = {}

    def set_custom_macro(
        self,
        vix: Optional[float] = None,
        us10y_yield_pct: Optional[float] = None,
        dxy_index: Optional[float] = None,
        fed_funds_rate_pct: Optional[float] = None,
    ) -> None:
        self.custom_overrides = {
            "vix": vix,
            "us10y_yield_pct": us10y_yield_pct,
            "dxy_index": dxy_index,
            "fed_funds_rate_pct": fed_funds_rate_pct,
        }

    def _fetch_yahoo_last_close(self, yahoo_symbol: str) -> Optional[float]:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
            f"?interval=1d&range=5d"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            res = payload.get("chart", {}).get("result", [])
            if not res:
                return None
            closes = res[0].get("indicators", {}).get("quote", [{}])[0].get("close", [])
            valid = [float(c) for c in closes if c is not None and c > 0]
            return round(valid[-1], 3) if valid else None
        except Exception:
            return None

    @staticmethod
    def parse_nyfed_effr_json(raw_text: str) -> Tuple[Optional[float], Optional[str]]:
        """解析紐約聯準會官方 Markets Data API 回傳之 EFFR JSON。"""
        payload = json.loads(raw_text)
        rates = payload.get("refRates", [])
        if not rates:
            return None, None
        first = rates[0]
        rate = first.get("percentRate")
        eff_date = first.get("effectiveDate")
        if rate is None:
            return None, None
        return round(float(rate), 3), str(eff_date) if eff_date else None

    @staticmethod
    def parse_fred_effr_csv(raw_text: str) -> Tuple[Optional[float], Optional[str]]:
        """解析 FRED 公開 CSV（observation_date,EFFR），取最後一筆非空數值。"""
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        for ln in reversed(lines[1:]):
            parts = ln.split(",")
            if len(parts) >= 2 and parts[1] not in ("", "."):
                try:
                    return round(float(parts[1]), 3), parts[0]
                except ValueError:
                    continue
        return None, None

    def _fetch_official_effr(self) -> Tuple[Optional[float], Optional[str], str]:
        """優先抓取紐約聯準會官方 EFFR JSON，失敗時退回 FRED 官方公開 CSV（均免費免金鑰）。"""
        nyfed_url = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json"
        try:
            req = urllib.request.Request(
                nyfed_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                rate, eff_date = self.parse_nyfed_effr_json(resp.read().decode("utf-8"))
            if rate is not None:
                return rate, eff_date, "nyfed"
        except Exception:
            pass

        fred_url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=EFFR"
        try:
            req = urllib.request.Request(fred_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                rate, eff_date = self.parse_fred_effr_csv(resp.read().decode("utf-8"))
            if rate is not None:
                return rate, eff_date, "fred"
        except Exception:
            pass

        return None, None, "missing"

    def _get_live_macro(self) -> Tuple[Dict[str, Optional[float]], Dict[str, str], Optional[str]]:
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._live_cache and self._live_cache[0] == today_utc:
            return self._live_cache[1], self._live_cache[2], self._live_cache[3]
        effr_val, effr_date, effr_src = self._fetch_official_effr()
        data: Dict[str, Optional[float]] = {
            "vix": self._fetch_yahoo_last_close("%5EVIX"),
            "us10y_yield_pct": self._fetch_yahoo_last_close("%5ETNX"),
            "dxy_index": self._fetch_yahoo_last_close("DX-Y.NYB"),
            "fed_funds_rate_pct": effr_val,
        }
        src_map: Dict[str, str] = {
            "vix": "yahoo" if data["vix"] is not None else "missing",
            "us10y_yield_pct": "yahoo" if data["us10y_yield_pct"] is not None else "missing",
            "dxy_index": "yahoo" if data["dxy_index"] is not None else "missing",
            "fed_funds_rate_pct": effr_src,
        }
        self._live_cache = (today_utc, data, src_map, effr_date)
        return data, src_map, effr_date

    def get_snapshot(self, data_mode: str = "demo") -> MacroSnapshot:
        sources: Dict[str, str] = {}
        fed_eff_date: Optional[str] = None
        vals: Dict[str, Optional[float]] = {
            "vix": None,
            "us10y_yield_pct": None,
            "dxy_index": None,
            "fed_funds_rate_pct": None,
        }

        if data_mode == "custom":
            for k in vals:
                if k in self.custom_overrides and self.custom_overrides[k] is not None:
                    vals[k] = float(self.custom_overrides[k])  # type: ignore[arg-type]
                    sources[k] = "custom"
                else:
                    vals[k] = DEMO_MACRO_BENCHMARKS[k]
                    sources[k] = "demo"
        elif data_mode == "live":
            live_d, live_src, fed_eff_date = self._get_live_macro()
            for k in vals:
                if k in self.custom_overrides and self.custom_overrides[k] is not None:
                    vals[k] = float(self.custom_overrides[k])  # type: ignore[arg-type]
                    sources[k] = "custom"
                elif live_d.get(k) is not None:
                    vals[k] = live_d[k]
                    sources[k] = live_src.get(k, "yahoo")
                else:
                    vals[k] = None
                    sources[k] = "missing"
        else:
            for k in vals:
                vals[k] = DEMO_MACRO_BENCHMARKS[k]
                sources[k] = "demo"

        fed_r = vals["fed_funds_rate_pct"]
        # 依 IBKR Pro Tier 1 參考公式：Benchmark + 1.50%（僅在基準利率有值時換算）
        ibkr_apr = round(fed_r + 1.50, 2) if fed_r is not None else None
        sources["ibkr_usd_margin_apr_est"] = "assumption" if ibkr_apr is not None else "missing"

        vix = vals["vix"]
        us10y = vals["us10y_yield_pct"]
        dxy = vals["dxy_index"]

        if vix is not None and vix >= 30.0:
            regime = "高波動避險狀態 (VIX >= 30)"
        elif vix is not None and vix >= 20.0:
            regime = "波動升溫警戒狀態 (VIX 20~30)"
        elif us10y is not None and us10y >= 4.0:
            regime = "高利率緊縮基準環境 (US10Y >= 4%)"
        elif vix is not None:
            regime = "常態低波動環境 (VIX < 20)"
        else:
            regime = "部分總經指標缺資料"

        notes: List[str] = []
        if us10y is not None:
            if us10y >= 4.0:
                notes.append(
                    f"【利率 → 估值與融資成本】美國 10 年債殖利率為 {us10y:.2f}%（偏高區間），"
                    f"高 Beta 成長股對折現率變動較敏感"
                    + (f"；依基準利率估算 IBKR 美元融資年利率約 {ibkr_apr:.2f}%（BM+1.5%），負美元借款利息拖累顯著。" if ibkr_apr is not None else "。")
                )
            else:
                notes.append(
                    f"【利率 → 估值與融資成本】美國 10 年債殖利率為 {us10y:.2f}%，折現率壓力相對溫和"
                    + (f"；估算 IBKR 美元融資年利率約 {ibkr_apr:.2f}%。" if ibkr_apr is not None else "。")
                )

        if vix is not None:
            implied_daily_pct = vix / 15.8745  # sqrt(252)
            notes.append(
                f"【波動率 → 跳空與保證金】VIX 為 {vix:.1f}（對應大盤隱含日波動約 ±{implied_daily_pct:.2f}%）；"
                f"若遇 CPI／財報或 VIX 突破 30，隔夜跳空常達平時 14 日 ATR 的 3~5 倍且券商可能調高維持保證金。"
            )

        if dxy is not None:
            notes.append(
                f"【匯率 → 跨幣別抵押品】美元指數 DXY 為 {dxy:.1f}；強美元環境下，以台幣／日圓等非美現金抵押買進美股，"
                f"除承擔美元借款利息外，亦承受非美貨幣貶值造成之有效抵押價值縮水。"
            )

        return MacroSnapshot(
            vix=vix,
            us10y_yield_pct=us10y,
            dxy_index=dxy,
            fed_funds_rate_pct=fed_r,
            fed_effective_date=fed_eff_date,
            ibkr_usd_margin_apr_est=ibkr_apr,
            data_sources=sources,
            regime_label=regime,
            transmission_notes=notes,
        )

    @staticmethod
    def list_events() -> List[MacroStressEvent]:
        return list(HISTORICAL_MACRO_EVENTS.values())

    @staticmethod
    def get_event(key: str) -> Optional[MacroStressEvent]:
        return HISTORICAL_MACRO_EVENTS.get(key)
