"""Abstract base interface for Interactive Brokers (IBKR) adapters (Mock & Live TWS/Gateway)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import os
from typing import Any, Dict, List, Optional, Tuple

from core.models import AccountSummary, CurrencyBalance, OrderProposal, Position, Quote


def is_paper_account_id(account_id: str) -> bool:
    """IBKR 模擬帳戶 (Paper Trading) 帳號固定以 D 開頭（例如 DU..., DF..., DUR...）。"""
    cleaned = (account_id or "").strip().upper()
    return cleaned.startswith("D")


def is_real_trading_blocked(account_id: str, is_live_ib: bool) -> bool:
    """
    實盤下單保護閘門：
    若目前已連線真實 TWS/Gateway，且帳號不是 D 開頭（代表為真實資金帳戶），
    除非環境變數明確設定 ALLOW_REAL_TRADING=true，否則一律鎖定所有送單與換匯功能。
    """
    if not is_live_ib:
        return False
    if is_paper_account_id(account_id):
        return False
    allow_env = os.getenv("ALLOW_REAL_TRADING", "").strip().lower() in ("1", "true", "yes")
    return not allow_env


class BrokerAdapter(ABC):
    """統一封裝 IBKR 帳戶資訊、多幣別餘額、持倉、即時報價、What-If 保證金試算與委託下單"""

    @abstractmethod
    def get_account_summary(self) -> AccountSummary:
        """取得最新 IB 帳戶資金流動性與保證金指標"""

    @abstractmethod
    def get_positions(self) -> List[Position]:
        """取得目前所有持倉明細"""

    @abstractmethod
    def get_currency_balances(self) -> List[CurrencyBalance]:
        """取得多幣別現金與融資餘額"""

    @abstractmethod
    def get_quote(self, symbol: str) -> Optional[Quote]:
        """取得指定標的之報價快照（含來源、IBKR 報價類型與交易時段狀態）"""

    @abstractmethod
    def what_if_margin_impact(self, proposal: OrderProposal) -> Optional[Tuple[float, float, float]]:
        """
        回傳 (post_equity_with_loan, post_init_margin_req, post_maint_margin_req)。
        若為 Live IBKR 模式可呼叫 TWS whatIfOrder API；若回傳 None 則由本地量化引擎依 Reg-T 模型精算。
        """

    @abstractmethod
    def execute_order(self, proposal: OrderProposal) -> Dict[str, str | float]:
        """送出經風控守門員審核通過並由使用者確認之委託單"""

    @abstractmethod
    def execute_fx_conversion(self, from_currency: str, to_currency: str, to_amount: float) -> Dict[str, str | float]:
        """執行跨幣別換匯平帳（例如賣出 TWD/JPY 補平負 USD 融資餘額）"""

    @abstractmethod
    def attach_stop_loss(self, symbol: str, stop_price: float) -> Dict[str, str | float]:
        """針對既有未設停損之持倉補掛獨立保護性停損單 (STP)；真實帳戶依實盤安全鎖保護。"""

    @abstractmethod
    def get_open_orders(self) -> List[Dict[str, Any]]:
        """取得目前所有未成交之活躍委託單（order_id, symbol, side, order_type, quantity, price, status）。"""

    @abstractmethod
    def cancel_order(self, order_id: int) -> Dict[str, Any]:
        """依委託編號撤銷未成交委託單；真實帳戶依實盤安全鎖保護。"""
