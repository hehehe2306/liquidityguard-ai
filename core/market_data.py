"""Market data & asset risk/liquidity profile provider (supports live yfinance + offline resilient catalog)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional
import math

from core.models import AssetClass


@dataclass
class AssetRiskProfile:
    symbol: str
    name: str
    asset_class: AssetClass
    price: float
    beta: float
    atr_14: float
    adv_usd: float          # 20-day Average Daily Dollar Volume (USD)
    spread_bps: float       # Typical Bid-Ask spread in basis points (1 bps = 0.01%)
    init_margin_rate: float # IBKR Reg-T / Risk-adjusted Initial Margin Rate
    maint_margin_rate: float # IBKR Maintenance Margin Rate


# 內建高擬真美股、ETF 與外匯風險流動性資料庫（反映 IBKR 對高波動/槓桿標的之差異化保證金實務）
DEFAULT_ASSET_CATALOG: Dict[str, AssetRiskProfile] = {
    "NVDA": AssetRiskProfile("NVDA", "NVIDIA Corp.", AssetClass.STK, 138.50, 1.82, 5.40, 32_000_000_000, 1.2, 0.30, 0.25),
    "TSLA": AssetRiskProfile("TSLA", "Tesla Inc.", AssetClass.STK, 335.00, 2.15, 16.80, 26_000_000_000, 1.8, 0.35, 0.30),
    "AAPL": AssetRiskProfile("AAPL", "Apple Inc.", AssetClass.STK, 232.00, 1.15, 4.10, 11_500_000_000, 0.8, 0.25, 0.25),
    "MSFT": AssetRiskProfile("MSFT", "Microsoft Corp.", AssetClass.STK, 425.00, 1.08, 7.20, 9_200_000_000, 0.9, 0.25, 0.25),
    "META": AssetRiskProfile("META", "Meta Platforms", AssetClass.STK, 595.00, 1.38, 14.50, 8_500_000_000, 1.3, 0.25, 0.25),
    "AMD": AssetRiskProfile("AMD", "Advanced Micro Devices", AssetClass.STK, 142.00, 1.74, 5.90, 7_800_000_000, 1.5, 0.30, 0.25),
    "AMZN": AssetRiskProfile("AMZN", "Amazon.com Inc.", AssetClass.STK, 210.00, 1.22, 4.80, 8_900_000_000, 1.0, 0.25, 0.25),
    "GOOGL": AssetRiskProfile("GOOGL", "Alphabet Inc.", AssetClass.STK, 182.00, 1.16, 3.90, 5_600_000_000, 1.0, 0.25, 0.25),
    "PLTR": AssetRiskProfile("PLTR", "Palantir Technologies", AssetClass.STK, 68.50, 2.05, 3.85, 4_800_000_000, 2.2, 0.40, 0.35),
    "COIN": AssetRiskProfile("COIN", "Coinbase Global", AssetClass.STK, 295.00, 2.65, 19.50, 3_900_000_000, 3.5, 0.50, 0.40),
    "SMCI": AssetRiskProfile("SMCI", "Super Micro Computer", AssetClass.STK, 36.00, 2.45, 3.40, 1_900_000_000, 5.5, 0.55, 0.45),
    "ILLQ": AssetRiskProfile("ILLQ", "MicroCap Illiquid BioTech (示範低流動性冷門股)", AssetClass.STK, 18.50, 1.65, 1.95, 850_000, 42.0, 0.65, 0.50),
    "SPY": AssetRiskProfile("SPY", "SPDR S&P 500 ETF", AssetClass.STK, 602.00, 1.00, 6.10, 29_000_000_000, 0.4, 0.25, 0.25),
    "QQQ": AssetRiskProfile("QQQ", "Invesco QQQ Trust", AssetClass.STK, 518.00, 1.22, 7.40, 18_500_000_000, 0.5, 0.25, 0.25),
    "TQQQ": AssetRiskProfile("TQQQ", "ProShares UltraPro QQQ (3x 槓桿 ETF)", AssetClass.STK, 82.00, 3.60, 3.65, 4_200_000_000, 1.6, 0.75, 0.75),
    "SOXL": AssetRiskProfile("SOXL", "Direxion Daily Semi Bull 3X (3x 槓桿 ETF)", AssetClass.STK, 31.50, 4.30, 2.40, 2_800_000_000, 2.8, 0.75, 0.75),
    "TLT": AssetRiskProfile("TLT", "iShares 20+ Year Treasury Bond ETF", AssetClass.STK, 92.50, 0.18, 1.25, 3_400_000_000, 1.1, 0.15, 0.15),
    "SGOV": AssetRiskProfile("SGOV", "iShares 0-3 Month Treasury Bond ETF", AssetClass.STK, 100.40, 0.01, 0.06, 1_200_000_000, 1.0, 0.10, 0.10),
    # 外匯保證金貨幣對 (IBKR FX Margin 約 2.5% ~ 5%)
    "USD.JPY": AssetRiskProfile("USD.JPY", "美元 / 日圓現貨外匯", AssetClass.CASH, 151.80, 0.15, 1.45, 85_000_000_000, 0.6, 0.033, 0.025),
    "EUR.USD": AssetRiskProfile("EUR.USD", "歐元 / 美元現貨外匯", AssetClass.CASH, 1.0580, 0.22, 0.0085, 110_000_000_000, 0.5, 0.033, 0.025),
    "GBP.USD": AssetRiskProfile("GBP.USD", "英鎊 / 美元現貨外匯", AssetClass.CASH, 1.2720, 0.25, 0.0105, 60_000_000_000, 0.8, 0.035, 0.030),
}


class MarketDataProvider:
    """提供資產報價、Beta 風險係數、ATR 波幅與 ADV 流動性數據（支援即時聯網更新與離線備援）"""

    def __init__(self, use_live_yfinance: bool = False) -> None:
        self.use_live_yfinance = use_live_yfinance
        self._cache: Dict[str, AssetRiskProfile] = {
            k: AssetRiskProfile(**vars(v)) for k, v in DEFAULT_ASSET_CATALOG.items()
        }

    def get_profile(self, symbol: str) -> AssetRiskProfile:
        sym = symbol.strip().upper().replace("/", ".")
        if self.use_live_yfinance:
            live = self._try_fetch_yfinance(sym)
            if live is not None:
                self._cache[sym] = live
                return live

        if sym in self._cache:
            return self._cache[sym]

        # 若使用者輸入未列在預設清單的美股代號，給出保守的風險與保證金預設參數
        is_fx = "." in sym and len(sym) == 7
        if is_fx:
            fallback = AssetRiskProfile(
                symbol=sym,
                name=f"{sym} FX Pair",
                asset_class=AssetClass.CASH,
                price=1.0,
                beta=0.20,
                atr_14=0.012,
                adv_usd=25_000_000_000,
                spread_bps=1.5,
                init_margin_rate=0.04,
                maint_margin_rate=0.03,
            )
        else:
            fallback = AssetRiskProfile(
                symbol=sym,
                name=f"{sym} US Equity",
                asset_class=AssetClass.STK,
                price=100.0,
                beta=1.35,
                atr_14=3.80,
                adv_usd=250_000_000,
                spread_bps=4.5,
                init_margin_rate=0.35,
                maint_margin_rate=0.30,
            )
        self._cache[sym] = fallback
        return fallback

    def update_override_price(self, symbol: str, new_price: float) -> None:
        sym = symbol.strip().upper().replace("/", ".")
        prof = self.get_profile(sym)
        prof.price = new_price

    def _try_fetch_yfinance(self, sym: str) -> Optional[AssetRiskProfile]:
        # 優先使用純標準庫 Yahoo Finance Chart JSON API 計算最新報價、14 日 ATR 與 20 日均成交額（不受 Windows DLL 原則限制）
        try:
            import json
            import urllib.request

            yf_sym = f"{sym[:3]}{sym[4:]}=X" if ("." in sym and len(sym) == 7) else sym
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?range=3mo&interval=1d"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            result = data["chart"]["result"][0]
            quote = result["indicators"]["quote"][0]
            closes = [c for c in quote.get("close", []) if c is not None]
            highs = [h for h in quote.get("high", []) if h is not None]
            lows = [l for l in quote.get("low", []) if l is not None]
            vols = [v for v in quote.get("volume", []) if v is not None]

            n = min(len(closes), len(highs), len(lows))
            if n < 15:
                return None

            close = float(closes[-1])
            trs = []
            for i in range(n - 14, n):
                h, lw, pc = float(highs[i]), float(lows[i]), float(closes[i - 1])
                trs.append(max(h - lw, abs(h - pc), abs(lw - pc)))
            atr_14 = sum(trs) / len(trs) if trs else close * 0.025
            if math.isnan(atr_14) or atr_14 <= 0:
                atr_14 = close * 0.025

            base = self._cache.get(sym)
            if "." in sym and len(sym) == 7:
                return AssetRiskProfile(
                    symbol=sym,
                    name=base.name if base else sym,
                    asset_class=AssetClass.CASH,
                    price=round(close, 4),
                    beta=base.beta if base else 0.2,
                    atr_14=round(atr_14, 4),
                    adv_usd=base.adv_usd if base else 50_000_000_000,
                    spread_bps=base.spread_bps if base else 0.8,
                    init_margin_rate=base.init_margin_rate if base else 0.033,
                    maint_margin_rate=base.maint_margin_rate if base else 0.025,
                )

            if len(vols) >= 20:
                recent_dv = [float(vols[-k]) * float(closes[-k]) for k in range(1, 21)]
                vol_20 = sum(recent_dv) / len(recent_dv)
            else:
                vol_20 = 0.0
            adv_usd = vol_20 if vol_20 > 0 else (base.adv_usd if base else 100_000_000)
            beta = base.beta if base else 1.25
            spread_bps = 1.0 if adv_usd > 5_000_000_000 else (3.5 if adv_usd > 200_000_000 else 18.0)
            atr_pct = atr_14 / close
            init_m = base.init_margin_rate if base else (0.40 if atr_pct > 0.045 else 0.25)
            maint_m = base.maint_margin_rate if base else (0.35 if atr_pct > 0.045 else 0.25)
            return AssetRiskProfile(
                symbol=sym,
                name=base.name if base else sym,
                asset_class=AssetClass.STK,
                price=round(close, 2),
                beta=round(beta, 2),
                atr_14=round(atr_14, 2),
                adv_usd=round(adv_usd, 0),
                spread_bps=spread_bps,
                init_margin_rate=init_m,
                maint_margin_rate=maint_m,
            )
        except Exception:
            return None
