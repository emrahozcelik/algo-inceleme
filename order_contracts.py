from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple


@dataclass(frozen=True)
class RiskSizingResult:
    """Order sizing contract shared by live planning and future backtest parity."""

    risk_usd: float
    initial_risk: float
    raw_qty: float
    capped_qty: float
    rounded_qty: float
    estimated_notional: float
    max_notional: float
    sl_distance_pct: float


@dataclass(frozen=True)
class OrderPlan:
    """Exchange-independent order plan approved before adapter execution."""

    symbol: str
    side: str
    direction: str
    order_type: str
    qty: float
    price: float
    stop_loss: float
    trade_mode: int
    post_only: bool
    reduce_only: bool
    order_link_id: str
    risk_usd: float
    initial_risk: float
    estimated_notional: float
    max_notional: float
    sl_distance_pct: float
    # Dar SL widen edildi mi (min_sl_distance_behavior="widen" ile stop min eşiğe genişletildi).
    # Telegram/snapshot için sinyal; canlı default skip → her zaman False.
    sl_widened: bool = False

    def snapshot(self) -> Dict[str, Any]:
        """Return a log/event-safe plan snapshot without secrets."""
        return {
            "symbol": self.symbol,
            "side": self.side,
            "direction": self.direction,
            "order_type": self.order_type,
            "qty": self.qty,
            "price": self.price,
            "stop_loss": self.stop_loss,
            "trade_mode": self.trade_mode,
            "post_only": self.post_only,
            "reduce_only": self.reduce_only,
            "order_link_id": self.order_link_id,
            "risk_usd": self.risk_usd,
            "initial_risk": self.initial_risk,
            "estimated_notional": self.estimated_notional,
            "max_notional": self.max_notional,
            "sl_distance_pct": self.sl_distance_pct,
            "sl_widened": self.sl_widened,
        }


@dataclass(frozen=True)
class ExecutionPreflightContext:
    """Final account/runtime context checked together with an OrderPlan."""

    active_trade_count: int
    max_concurrent_trades: int
    current_exposure_notional: float
    max_total_exposure_notional: float
    live_execution_unsafe: bool = False
    unsafe_reasons: Tuple[str, ...] = ()

    def snapshot(self) -> Dict[str, Any]:
        return {
            "active_trade_count": self.active_trade_count,
            "max_concurrent_trades": self.max_concurrent_trades,
            "current_exposure_notional": self.current_exposure_notional,
            "max_total_exposure_notional": self.max_total_exposure_notional,
            "live_execution_unsafe": self.live_execution_unsafe,
            "unsafe_reasons": list(self.unsafe_reasons),
        }


@dataclass(frozen=True)
class GuardDecision:
    """Final live execution gate result."""

    accepted: bool
    reason: str
    message: str
    details: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class RetryDecision:
    """PostOnly retry policy decision."""

    should_retry: bool
    attempt: int
    reason: str
    next_price: Optional[float] = None
    order_link_id: Optional[str] = None
