"""Abstract base interface for Interactive Brokers (IBKR) adapters (Mock & Live TWS/Gateway)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Tuple

from core.models import AccountSummary, CurrencyBalance, OrderProposal, Position


class BrokerAdapter(ABC):
    """統一封裝 IBKR 帳戶資訊、多幣別餘額、持倉、What-If 保證金試算與委託下單"""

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
