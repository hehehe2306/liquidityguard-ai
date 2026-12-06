"""Market data & asset risk/liquidity profile provider.

支援三種資料來源模式（皆明確標記每個欄位的來源，拿不到就是 None，絕不偷偷補捏造預設值）：
1. demo   : 內建示範資料（適合離線展示與雲端公開版；表外代號回傳 missing，不捏造 Beta=1.35）
2. live   : 本機聯網計算（Yahoo 已結束完整月份還原股價迴歸 Beta、樣本內參考上限 σ_i/σ_SPY、14 日簡單平均 ATR、20 日均成交額）
3. custom : 使用者自訂參數（可手動設定或覆寫任意標的與幣別之價格、Beta、ATR、ADV、價差、保證金率與外幣折減率/利率）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import json
import math
from typing import Dict, List, Optional, Tuple
import urllib.request

from core.models import AssetClass, Quote


@dataclass
class AssetRiskProfile:
    symbol: str
    name: str
    asset_class: AssetClass
    price: Optional[float]
    beta: Optional[float]
    atr_14: Optional[float]          # 14 日真實波幅簡單平均 (SMA of True Range，非 Wilder 平滑)
    adv_usd: Optional[float]         # 20 日平均日成交金額 (USD)
    spread_bps: Optional[float]      # 買賣價差基點 (1 bps = 0.01%)
    init_margin_rate: float          # 假設初始保證金率（IBKR 無單檔公開查詢 API，一律標為 assumption 或 custom）
    maint_margin_rate: float         # 假設維持保證金率（IBKR 無單檔公開查詢 API，一律標為 assumption 或 custom）
    beta_source: str = "demo"        # demo / yahoo / ibkr / custom / missing / not_applicable
    beta_conservative: Optional[float] = None  # 缺 Beta 時之樣本內參考上限 σ_i/σ_SPY（僅界住該段樣本，不足時退回自訂保守假設）
    beta_note: str = ""
    beta_r2: Optional[float] = None
    as_of: Optional[datetime] = None
    data_sources: Dict[str, str] = field(default_factory=dict)

    @property
    def effective_beta_neutral(self) -> float:
        """計算用基準 Beta：外匯為 0.0，有值用原值，缺值時區間下限以 0.0 計（假設不為負，不填 1.0 預設值）。"""
        if self.asset_class == AssetClass.CASH:
            return 0.0
        return self.beta if self.beta is not None else 0.0


def _demo_profile(
    symbol: str,
    name: str,
    asset_class: AssetClass,
    price: float,
    beta: float,
    atr_14: float,
    adv_usd: float,
    spread_bps: float,
    init_m: float,
    maint_m: float,
) -> AssetRiskProfile:
    is_fx = asset_class == AssetClass.CASH
    b_src = "not_applicable" if is_fx else "demo"
    return AssetRiskProfile(
        symbol=symbol,
        name=name,
        asset_class=asset_class,
        price=price,
        beta=0.0 if is_fx else beta,
        atr_14=atr_14,
        adv_usd=adv_usd,
        spread_bps=spread_bps,
        init_margin_rate=init_m,
        maint_margin_rate=maint_m,
        beta_source=b_src,
        beta_conservative=0.0 if is_fx else beta,
        beta_note="外匯部位走匯率衝擊" if is_fx else "內建示範資料",
        data_sources={
            "price": "demo",
            "beta": b_src,
            "atr_14": "demo",
            "adv_usd": "demo",
            "spread_bps": "demo",
            "init_margin_rate": "assumption",
            "maint_margin_rate": "assumption",
        },
    )


# 內建示範資料庫（僅在 data_mode == "demo" 時啟用，畫面與結構均明確標示來源為 demo / assumption）
DEFAULT_ASSET_CATALOG: Dict[str, AssetRiskProfile] = {
    "NVDA": _demo_profile("NVDA", "NVIDIA Corp.", AssetClass.STK, 138.50, 1.82, 5.40, 32_000_000_000, 1.2, 0.30, 0.25),
    "TSLA": _demo_profile("TSLA", "Tesla Inc.", AssetClass.STK, 335.00, 2.15, 16.80, 26_000_000_000, 1.8, 0.35, 0.30),
    "AAPL": _demo_profile("AAPL", "Apple Inc.", AssetClass.STK, 232.00, 1.15, 4.10, 11_500_000_000, 0.8, 0.25, 0.25),
    "MSFT": _demo_profile("MSFT", "Microsoft Corp.", AssetClass.STK, 425.00, 1.08, 7.20, 9_200_000_000, 0.9, 0.25, 0.25),
    "META": _demo_profile("META", "Meta Platforms", AssetClass.STK, 595.00, 1.38, 14.50, 8_500_000_000, 1.3, 0.25, 0.25),
    "AMD": _demo_profile("AMD", "Advanced Micro Devices", AssetClass.STK, 142.00, 1.74, 5.90, 7_800_000_000, 1.5, 0.30, 0.25),
    "AMZN": _demo_profile("AMZN", "Amazon.com Inc.", AssetClass.STK, 210.00, 1.22, 4.80, 8_900_000_000, 1.0, 0.25, 0.25),
    "GOOGL": _demo_profile("GOOGL", "Alphabet Inc.", AssetClass.STK, 182.00, 1.16, 3.90, 5_600_000_000, 1.0, 0.25, 0.25),
    "PLTR": _demo_profile("PLTR", "Palantir Technologies", AssetClass.STK, 68.50, 2.05, 3.85, 4_800_000_000, 2.2, 0.40, 0.35),
    "COIN": _demo_profile("COIN", "Coinbase Global", AssetClass.STK, 295.00, 2.65, 19.50, 3_900_000_000, 3.5, 0.50, 0.40),
    "SMCI": _demo_profile("SMCI", "Super Micro Computer", AssetClass.STK, 36.00, 2.45, 3.40, 1_900_000_000, 5.5, 0.55, 0.45),
    "ILLQ": _demo_profile("ILLQ", "MicroCap Illiquid BioTech (示範低流動性冷門股)", AssetClass.STK, 18.50, 1.65, 1.95, 850_000, 42.0, 0.65, 0.50),
    "SPY": _demo_profile("SPY", "SPDR S&P 500 ETF", AssetClass.STK, 602.00, 1.00, 6.10, 29_000_000_000, 0.4, 0.25, 0.25),
    "QQQ": _demo_profile("QQQ", "Invesco QQQ Trust", AssetClass.STK, 518.00, 1.22, 7.40, 18_500_000_000, 0.5, 0.25, 0.25),
    "TQQQ": _demo_profile("TQQQ", "ProShares UltraPro QQQ (3x 槓桿 ETF)", AssetClass.STK, 82.00, 3.60, 3.65, 4_200_000_000, 1.6, 0.75, 0.75),
    "SOXL": _demo_profile("SOXL", "Direxion Daily Semi Bull 3X (3x 槓桿 ETF)", AssetClass.STK, 31.50, 4.30, 2.40, 2_800_000_000, 2.8, 0.75, 0.75),
    "TLT": _demo_profile("TLT", "iShares 20+ Year Treasury Bond ETF", AssetClass.STK, 92.50, 0.18, 1.25, 3_400_000_000, 1.1, 0.15, 0.15),
    "SGOV": _demo_profile("SGOV", "iShares 0-3 Month Treasury Bond ETF", AssetClass.STK, 100.40, 0.01, 0.06, 1_200_000_000, 1.0, 0.10, 0.10),
    "USD.JPY": _demo_profile("USD.JPY", "美元 / 日圓現貨外匯", AssetClass.CASH, 151.80, 0.0, 1.45, 85_000_000_000, 0.6, 0.033, 0.025),
    "EUR.USD": _demo_profile("EUR.USD", "歐元 / 美元現貨外匯", AssetClass.CASH, 1.0580, 0.0, 0.0085, 110_000_000_000, 0.5, 0.033, 0.025),
    "GBP.USD": _demo_profile("GBP.USD", "英鎊 / 美元現貨外匯", AssetClass.CASH, 1.2720, 0.0, 0.0105, 60_000_000_000, 0.8, 0.035, 0.030),
}


def filter_completed_months(
    prices_by_ym: Dict[str, float],
    current_ym: Optional[str] = None,
) -> Dict[str, float]:
    """剔除尚未收盤結束的當月資料（例如 2026-12-06 執行時剔除 '2026-12'），只保留已完整結束的月底還原收盤價。"""
    cutoff = current_ym or datetime.now(timezone.utc).strftime("%Y-%m")
    return {ym: px for ym, px in prices_by_ym.items() if ym < cutoff}


def compute_volatility_ratio_upper_bound(
    asset_daily_closes: Dict[str, float],
    spy_daily_closes: Dict[str, float],
    min_days: int = 20,
    max_days: int = 60,
) -> Tuple[Optional[float], int]:
    """
    計算個股相對 SPY 的樣本內波動度比參考上限 σ_i / σ_SPY。
    在同一段樣本內 β = ρ · (σ_i / σ_SPY) 且 |ρ| <= 1，故 |β| <= σ_i / σ_SPY；
    注意：此值僅界住該段歷史樣本內的估計值，並非未來 Beta 的保證。
    """
    common_dates = sorted(set(asset_daily_closes.keys()) & set(spy_daily_closes.keys()))
    if len(common_dates) < min_days + 1:
        return None, max(0, len(common_dates) - 1)

    common_dates = common_dates[-(max_days + 1) :]
    r_asset: List[float] = []
    r_spy: List[float] = []
    for idx in range(1, len(common_dates)):
        d0, d1 = common_dates[idx - 1], common_dates[idx]
        p0, p1 = asset_daily_closes[d0], asset_daily_closes[d1]
        s0, s1 = spy_daily_closes[d0], spy_daily_closes[d1]
        if p0 > 0 and p1 > 0 and s0 > 0 and s1 > 0:
            r_asset.append(p1 / p0 - 1.0)
            r_spy.append(s1 / s0 - 1.0)

    n = len(r_asset)
    if n < min_days:
        return None, n

    mean_a = sum(r_asset) / n
    mean_s = sum(r_spy) / n
    var_a = sum((x - mean_a) ** 2 for x in r_asset) / (n - 1)
    var_s = sum((y - mean_s) ** 2 for y in r_spy) / (n - 1)
    if var_s <= 1e-12:
        return None, n

    vol_ratio = math.sqrt(var_a) / math.sqrt(var_s)
    return round(vol_ratio, 3), n


def compute_ols_beta(
    asset_prices_by_period: Dict[str, float],
    spy_prices_by_period: Dict[str, float],
    min_periods: int = 24,
    max_periods: int = 60,
) -> Tuple[Optional[float], Optional[float], int]:
    """以對齊期間之還原股價 (adjclose) 計算對 SPY 的 OLS 迴歸 Beta 與 R²。"""
    common_keys = sorted(set(asset_prices_by_period.keys()) & set(spy_prices_by_period.keys()))
    if len(common_keys) < min_periods + 1:
        return None, None, max(0, len(common_keys) - 1)

    common_keys = common_keys[-(max_periods + 1) :]
    r_a: List[float] = []
    r_s: List[float] = []
    for idx in range(1, len(common_keys)):
        k0, k1 = common_keys[idx - 1], common_keys[idx]
        a0, a1 = asset_prices_by_period[k0], asset_prices_by_period[k1]
        s0, s1 = spy_prices_by_period[k0], spy_prices_by_period[k1]
        if a0 > 0 and a1 > 0 and s0 > 0 and s1 > 0:
            r_a.append(a1 / a0 - 1.0)
            r_s.append(s1 / s0 - 1.0)

    n = len(r_a)
    if n < min_periods:
        return None, None, n

    mean_a = sum(r_a) / n
    mean_s = sum(r_s) / n
    cov = sum((r_a[i] - mean_a) * (r_s[i] - mean_s) for i in range(n)) / (n - 1)
    var_s = sum((r_s[i] - mean_s) ** 2 for i in range(n)) / (n - 1)
    var_a = sum((r_a[i] - mean_a) ** 2 for i in range(n)) / (n - 1)
    if var_s <= 1e-12:
        return None, None, n

    beta = cov / var_s
    r2 = (cov ** 2) / (var_a * var_s) if var_a > 1e-12 else 0.0
    return round(beta, 3), round(max(0.0, min(1.0, r2)), 3), n


class MarketDataProvider:
    """提供資產報價、Beta、ATR 與 ADV（支援 demo / live / custom 三種模式，嚴格標記資料來源）。"""

    def __init__(
        self,
        use_live_yfinance: bool = False,
        data_mode: Optional[str] = None,
        default_conservative_beta: float = 2.0,
    ) -> None:
        if data_mode in ("demo", "live", "custom"):
            self._data_mode = data_mode
        else:
            self._data_mode = "live" if use_live_yfinance else "demo"
        self.default_conservative_beta = default_conservative_beta
        self._demo_catalog: Dict[str, AssetRiskProfile] = {
            k: AssetRiskProfile(**{**vars(v), "data_sources": dict(v.data_sources)})
            for k, v in DEFAULT_ASSET_CATALOG.items()
        }
        self._custom_profiles: Dict[str, AssetRiskProfile] = {}
        self._custom_fx_params: Dict[str, Dict[str, Optional[float]]] = {}
        # 每日記憶體快取：(抓取日期, AssetRiskProfile) 與 SPY 日/月序列快取
        self._live_cache: Dict[str, Tuple[date, AssetRiskProfile]] = {}
        self._spy_daily_cache: Optional[Tuple[date, Dict[str, float]]] = None
        self._spy_monthly_cache: Optional[Tuple[date, Dict[str, float]]] = None

    @property
    def data_mode(self) -> str:
        return self._data_mode

    @data_mode.setter
    def data_mode(self, mode: str) -> None:
        if mode not in ("demo", "live", "custom"):
            raise ValueError(f"不支援的 data_mode: {mode}")
        self._data_mode = mode

    @property
    def use_live_yfinance(self) -> bool:
        return self._data_mode == "live"

    @use_live_yfinance.setter
    def use_live_yfinance(self, val: bool) -> None:
        if val:
            self._data_mode = "live"
        elif self._data_mode == "live":
            self._data_mode = "demo"

    # ------------------------------------------------------------------
    # 使用者自訂資產參數與外幣折減率/利率管理
    # ------------------------------------------------------------------
    def set_custom_profile(
        self,
        symbol: str,
        price: Optional[float] = None,
        beta: Optional[float] = None,
        atr_14: Optional[float] = None,
        adv_usd: Optional[float] = None,
        spread_bps: Optional[float] = None,
        init_margin_rate: float = 0.25,
        maint_margin_rate: float = 0.25,
        name: Optional[str] = None,
    ) -> AssetRiskProfile:
        sym = symbol.strip().upper().replace("/", ".")
        is_fx = "." in sym and len(sym) == 7
        ac = AssetClass.CASH if is_fx else AssetClass.STK
        base_name = name or (self._demo_catalog[sym].name if sym in self._demo_catalog else sym)
        now = datetime.now(timezone.utc)

        if is_fx:
            b_val = 0.0
            b_src = "not_applicable"
            b_cons = 0.0
            b_note = "外匯部位走匯率衝擊"
        elif beta is not None:
            b_val = float(beta)
            b_src = "custom"
            b_cons = float(beta)
            b_note = "使用者自訂 Beta"
        else:
            b_val = None
            b_src = "missing"
            b_cons = self.default_conservative_beta
            b_note = f"未填 Beta（保守值採自訂假設 {self.default_conservative_beta:.2f}）"

        prof = AssetRiskProfile(
            symbol=sym,
            name=base_name,
            asset_class=ac,
            price=float(price) if (price is not None and price > 0) else None,
            beta=b_val,
            atr_14=float(atr_14) if (atr_14 is not None and atr_14 > 0) else None,
            adv_usd=float(adv_usd) if (adv_usd is not None and adv_usd > 0) else None,
            spread_bps=float(spread_bps) if (spread_bps is not None and spread_bps >= 0) else None,
            init_margin_rate=float(init_margin_rate),
            maint_margin_rate=float(maint_margin_rate),
            beta_source=b_src,
            beta_conservative=b_cons,
            beta_note=b_note,
            as_of=now,
            data_sources={
                "price": "custom" if (price is not None and price > 0) else "missing",
                "beta": b_src,
                "atr_14": "custom" if (atr_14 is not None and atr_14 > 0) else "missing",
                "adv_usd": "custom" if (adv_usd is not None and adv_usd > 0) else "missing",
                "spread_bps": "custom" if (spread_bps is not None and spread_bps >= 0) else "missing",
                "init_margin_rate": "custom",
                "maint_margin_rate": "custom",
            },
        )
        self._custom_profiles[sym] = prof
        return prof

    def remove_custom_profile(self, symbol: str) -> None:
        sym = symbol.strip().upper().replace("/", ".")
        self._custom_profiles.pop(sym, None)

    @property
    def custom_profiles(self) -> Dict[str, AssetRiskProfile]:
        return dict(self._custom_profiles)

    def seed_custom_from_demo(self) -> None:
        """一鍵將內建示範清單載入自訂表，方便使用者直接修改個別欄位（所有載入項目來源標記為 custom）。"""
        for sym, d in self._demo_catalog.items():
            if sym not in self._custom_profiles:
                self.set_custom_profile(
                    symbol=sym,
                    price=d.price,
                    beta=None if d.asset_class == AssetClass.CASH else d.beta,
                    atr_14=d.atr_14,
                    adv_usd=d.adv_usd,
                    spread_bps=d.spread_bps,
                    init_margin_rate=d.init_margin_rate,
                    maint_margin_rate=d.maint_margin_rate,
                    name=d.name,
                )

    def set_custom_fx_params(
        self,
        currency: str,
        fx_rate_to_usd: Optional[float] = None,
        collateral_haircut: Optional[float] = None,
        borrow_apr: Optional[float] = None,
        credit_apr: Optional[float] = None,
    ) -> None:
        ccy = currency.strip().upper()
        self._custom_fx_params[ccy] = {
            "fx_rate_to_usd": fx_rate_to_usd,
            "collateral_haircut": collateral_haircut,
            "borrow_apr": borrow_apr,
            "credit_apr": credit_apr,
        }

    def get_custom_fx_params(self, currency: str) -> Dict[str, Optional[float]]:
        return dict(self._custom_fx_params.get(currency.strip().upper(), {}))

    @property
    def custom_fx_params(self) -> Dict[str, Dict[str, Optional[float]]]:
        return dict(self._custom_fx_params)

    # ------------------------------------------------------------------
    # 核心查詢：取得資產風險檔與報價快照
    # ------------------------------------------------------------------
    def _missing_profile(self, sym: str) -> AssetRiskProfile:
        is_fx = "." in sym and len(sym) == 7
        ac = AssetClass.CASH if is_fx else AssetClass.STK
        init_m = 0.04 if is_fx else 0.25
        maint_m = 0.03 if is_fx else 0.25
        b_src = "not_applicable" if is_fx else "missing"
        return AssetRiskProfile(
            symbol=sym,
            name=sym,
            asset_class=ac,
            price=None,
            beta=0.0 if is_fx else None,
            atr_14=None,
            adv_usd=None,
            spread_bps=None,
            init_margin_rate=init_m,
            maint_margin_rate=maint_m,
            beta_source=b_src,
            beta_conservative=0.0 if is_fx else self.default_conservative_beta,
            beta_note="外匯部位走匯率衝擊" if is_fx else f"無歷史資料（保守值採自訂假設 {self.default_conservative_beta:.2f}）",
            data_sources={
                "price": "missing",
                "beta": b_src,
                "atr_14": "missing",
                "adv_usd": "missing",
                "spread_bps": "missing",
                "init_margin_rate": "assumption",
                "maint_margin_rate": "assumption",
            },
        )

    def get_profile(self, symbol: str) -> AssetRiskProfile:
        sym = symbol.strip().upper().replace("/", ".")

        # 若使用者已為此標的設定自訂參數，優先採用自訂值
        if sym in self._custom_profiles:
            return self._custom_profiles[sym]

        if self._data_mode == "custom":
            return self._missing_profile(sym)

        if self._data_mode == "live":
            today = datetime.now(timezone.utc).date()
            cached = self._live_cache.get(sym)
            if cached is not None and cached[0] == today:
                return cached[1]
            live_prof = self._fetch_live_profile(sym)
            self._live_cache[sym] = (today, live_prof)
            return live_prof

        # demo 模式：僅回傳內建示範清單內有的代號；表外代號一律回傳 missing，不捏造 Beta=1.35 或價格=100
        if sym in self._demo_catalog:
            return self._demo_catalog[sym]
        return self._missing_profile(sym)

    def get_quote(self, symbol: str, broker=None) -> Optional[Quote]:
        """取得單一標的報價快照（真實連線時轉呼叫 IBKR get_quote，否則依目前 data_mode 回傳）。"""
        sym = symbol.strip().upper().replace("/", ".")
        if broker is not None and getattr(broker, "is_connected", False):
            return broker.get_quote(sym)

        now = datetime.now(timezone.utc)
        if sym in self._custom_profiles:
            cp = self._custom_profiles[sym]
            if cp.price is None:
                return None
            half_sp = (cp.price * (cp.spread_bps / 20_000.0)) if cp.spread_bps is not None else 0.0
            return Quote(
                symbol=sym,
                last=cp.price,
                bid=round(cp.price - half_sp, 4) if cp.spread_bps is not None else None,
                ask=round(cp.price + half_sp, 4) if cp.spread_bps is not None else None,
                close=cp.price,
                source="custom",
                received_at=cp.as_of or now,
            )

        prof = self.get_profile(sym)
        if prof.price is None:
            return None

        src = prof.data_sources.get("price", self._data_mode)
        half_sp = (prof.price * (prof.spread_bps / 20_000.0)) if prof.spread_bps is not None else 0.0
        return Quote(
            symbol=sym,
            last=prof.price,
            bid=round(prof.price - half_sp, 4) if prof.spread_bps is not None else None,
            ask=round(prof.price + half_sp, 4) if prof.spread_bps is not None else None,
            close=prof.price,
            source=src,
            received_at=prof.as_of or now,
        )

    # ------------------------------------------------------------------
    # Yahoo Finance 純標準庫抓取（僅本機 live 模式使用，絕不混入寫死備援）
    # ------------------------------------------------------------------
    def _fetch_yahoo_chart(self, yf_sym: str, range_str: str, interval: str) -> Optional[dict]:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?range={range_str}&interval={interval}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        res_list = data.get("chart", {}).get("result")
        if not res_list:
            return None
        return res_list[0]

    def _get_spy_daily_closes(self) -> Dict[str, float]:
        today = datetime.now(timezone.utc).date()
        if self._spy_daily_cache is not None and self._spy_daily_cache[0] == today:
            return self._spy_daily_cache[1]
        out: Dict[str, float] = {}
        try:
            res = self._fetch_yahoo_chart("SPY", "3mo", "1d")
            if res:
                ts_list = res.get("timestamp") or []
                closes = (res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
                for ts, c in zip(ts_list, closes):
                    if ts is not None and c is not None and float(c) > 0:
                        d_key = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
                        out[d_key] = float(c)
        except Exception:
            pass
        if out:
            self._spy_daily_cache = (today, out)
        return out

    def _get_spy_monthly_adjcloses(self) -> Dict[str, float]:
        today = datetime.now(timezone.utc).date()
        if self._spy_monthly_cache is not None and self._spy_monthly_cache[0] == today:
            return self._spy_monthly_cache[1]
        out = self._extract_monthly_adjcloses("SPY")
        if out:
            self._spy_monthly_cache = (today, out)
        return out

    def _extract_monthly_adjcloses(self, yf_sym: str) -> Dict[str, float]:
        out: Dict[str, float] = {}
        try:
            res = self._fetch_yahoo_chart(yf_sym, "5y", "1mo")
            if not res:
                return out
            ts_list = res.get("timestamp") or []
            adj_blocks = res.get("indicators", {}).get("adjclose") or []
            if not adj_blocks:
                return out
            adjs = adj_blocks[0].get("adjclose") or []
            for ts, ac in zip(ts_list, adjs):
                if ts is not None and ac is not None and float(ac) > 0:
                    m_key = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m")
                    out[m_key] = float(ac)
        except Exception:
            pass
        return filter_completed_months(out)

    def _fetch_live_profile(self, sym: str) -> AssetRiskProfile:
        is_fx = "." in sym and len(sym) == 7
        yf_sym = f"{sym[:3]}{sym[4:]}=X" if is_fx else sym
        now = datetime.now(timezone.utc)

        price: Optional[float] = None
        atr_14: Optional[float] = None
        adv_usd: Optional[float] = None
        daily_by_date: Dict[str, float] = {}

        try:
            res = self._fetch_yahoo_chart(yf_sym, "3mo", "1d")
            if res:
                ts_list = res.get("timestamp") or []
                q0 = (res.get("indicators", {}).get("quote") or [{}])[0]
                raw_c = q0.get("close") or []
                raw_h = q0.get("high") or []
                raw_l = q0.get("low") or []
                raw_v = q0.get("volume") or []

                bars: List[Tuple[str, float, float, float, Optional[float]]] = []
                for idx in range(min(len(ts_list), len(raw_c), len(raw_h), len(raw_l))):
                    c_i, h_i, l_i = raw_c[idx], raw_h[idx], raw_l[idx]
                    if c_i is None or h_i is None or l_i is None or float(c_i) <= 0:
                        continue
                    d_key = datetime.fromtimestamp(int(ts_list[idx]), tz=timezone.utc).strftime("%Y-%m-%d")
                    v_i = float(raw_v[idx]) if (idx < len(raw_v) and raw_v[idx] is not None) else None
                    bars.append((d_key, float(c_i), float(h_i), float(l_i), v_i))
                    daily_by_date[d_key] = float(c_i)

                if bars:
                    price = round(bars[-1][1], 4 if is_fx else 2)
                if len(bars) >= 15:
                    trs = []
                    for i in range(len(bars) - 14, len(bars)):
                        _, _, h, lw, _ = bars[i]
                        pc = bars[i - 1][1]
                        trs.append(max(h - lw, abs(h - pc), abs(lw - pc)))
                    raw_atr = sum(trs) / len(trs)
                    if not math.isnan(raw_atr) and raw_atr > 0:
                        atr_14 = round(raw_atr, 4 if is_fx else 2)

                if not is_fx:
                    valid_dvs = [c * v for (_, c, _, _, v) in bars[-20:] if v is not None and v > 0]
                    if len(valid_dvs) >= 15:
                        adv_usd = round(sum(valid_dvs) / len(valid_dvs), 0)
        except Exception:
            pass

        if is_fx:
            return AssetRiskProfile(
                symbol=sym,
                name=self._demo_catalog[sym].name if sym in self._demo_catalog else sym,
                asset_class=AssetClass.CASH,
                price=price,
                beta=0.0,
                atr_14=atr_14,
                adv_usd=None,
                spread_bps=None,
                init_margin_rate=0.033,
                maint_margin_rate=0.025,
                beta_source="not_applicable",
                beta_conservative=0.0,
                beta_note="外匯部位走匯率衝擊",
                as_of=now if price is not None else None,
                data_sources={
                    "price": "yahoo" if price is not None else "missing",
                    "beta": "not_applicable",
                    "atr_14": "yahoo" if atr_14 is not None else "missing",
                    "adv_usd": "missing",
                    "spread_bps": "missing",
                    "init_margin_rate": "assumption",
                    "maint_margin_rate": "assumption",
                },
            )

        # 計算 Beta：先取已結束完整月份還原股價對 SPY 迴歸（>=24 個月）；
        # 不足 24 個月時設為 missing，若滿 12 個月優先算月線樣本內參考上限（頻率一致），否則算 20~60 日樣本內參考上限
        beta_val: Optional[float] = None
        beta_src = "missing"
        beta_cons: float = self.default_conservative_beta
        beta_note = f"資料不足 20 日（參考上限採自訂假設 {self.default_conservative_beta:.2f}）"
        beta_r2: Optional[float] = None

        if sym == "SPY":
            beta_val = 1.0
            beta_src = "yahoo"
            beta_cons = 1.0
            beta_note = "SPY 基準指數 (Beta = 1.0)"
            beta_r2 = 1.0
        else:
            spy_monthly = self._get_spy_monthly_adjcloses()
            sym_monthly = self._extract_monthly_adjcloses(yf_sym) if spy_monthly else {}
            if spy_monthly and sym_monthly:
                ols_b, r2, n_m = compute_ols_beta(sym_monthly, spy_monthly, min_periods=24, max_periods=60)
                if ols_b is not None:
                    beta_val = ols_b
                    beta_src = "yahoo"
                    beta_cons = ols_b
                    beta_r2 = r2
                    beta_note = f"已結束完整月還原股價對 SPY ({n_m} 個月, R²={r2:.2f})"
                else:
                    # 若有 12~23 個完整月份，優先以同頻率月報酬標準差比作為樣本內參考上限
                    m_ub, n_m_ub = compute_volatility_ratio_upper_bound(sym_monthly, spy_monthly, min_days=12, max_days=24)
                    if m_ub is not None:
                        beta_cons = m_ub
                        beta_note = f"不滿 24 個月；樣本內參考上限 σ_i/σ_SPY = {m_ub:.2f} (月報酬 {n_m_ub} 個月，非未來保證)"

            if beta_val is None and "月報酬" not in beta_note and daily_by_date:
                spy_daily = self._get_spy_daily_closes()
                if spy_daily:
                    vol_ub, n_d = compute_volatility_ratio_upper_bound(daily_by_date, spy_daily, min_days=20, max_days=60)
                    if vol_ub is not None:
                        beta_cons = vol_ub
                        beta_note = f"缺長期月資料；樣本內參考上限 σ_i/σ_SPY = {vol_ub:.2f} (日報酬 {n_d} 日，非未來保證)"

        init_m = self._demo_catalog[sym].init_margin_rate if sym in self._demo_catalog else 0.25
        maint_m = self._demo_catalog[sym].maint_margin_rate if sym in self._demo_catalog else 0.25

        return AssetRiskProfile(
            symbol=sym,
            name=self._demo_catalog[sym].name if sym in self._demo_catalog else sym,
            asset_class=AssetClass.STK,
            price=price,
            beta=beta_val,
            atr_14=atr_14,
            adv_usd=adv_usd,
            spread_bps=None,  # 價差一律由即時 bid/ask 計算或由使用者自訂，不再依成交量分三級猜測
            init_margin_rate=init_m,
            maint_margin_rate=maint_m,
            beta_source=beta_src,
            beta_conservative=beta_cons,
            beta_note=beta_note,
            beta_r2=beta_r2,
            as_of=now if price is not None else None,
            data_sources={
                "price": "yahoo" if price is not None else "missing",
                "beta": beta_src,
                "atr_14": "yahoo" if atr_14 is not None else "missing",
                "adv_usd": "yahoo" if adv_usd is not None else "missing",
                "spread_bps": "missing",
                "init_margin_rate": "assumption",
                "maint_margin_rate": "assumption",
            },
        )
