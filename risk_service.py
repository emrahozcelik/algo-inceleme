from __future__ import annotations

import math
from typing import Any, Optional

from order_contracts import RiskSizingResult


def _coerce_int(value: Any, default: int) -> int:
    """Nullable config değerlerini int'e güvenli çevirir."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class RiskService:
    """Owns entry risk sizing and notional cap policy."""

    def __init__(self, trading_config: Any) -> None:
        self.trading_config = trading_config

    def calculate_entry_sizing(
        self,
        *,
        signal: Any,
        current_balance: float,
        entry_price: float,
        stop_loss: float,
        rounded_qty: Optional[float],
    ) -> RiskSizingResult:
        if current_balance is None or not math.isfinite(float(current_balance)) or current_balance <= 0:
            raise ValueError("current_balance pozitif ve sonlu olmalı.")
        if entry_price <= 0 or stop_loss <= 0:
            raise ValueError("entry_price ve stop_loss pozitif olmalı.")

        initial_risk = abs(float(entry_price) - float(stop_loss))
        if initial_risk <= 0 or not math.isfinite(initial_risk):
            raise ValueError("initial_risk pozitif ve sonlu olmalı.")

        risk_pct = float(getattr(self.trading_config, "risk_percentage_per_trade", 0.0) or 0.0)
        risk_usd_cfg = float(getattr(self.trading_config, "risk_per_trade_usd", 0.0) or 0.0)
        if risk_pct > 0:
            risk_usd = float(current_balance) * (risk_pct / 100.0)
        elif risk_usd_cfg > 0:
            risk_usd = risk_usd_cfg
        else:
            raise ValueError("Risk parametreleri tanımlı değil.")

        raw_default_risk_factor = getattr(
            self.trading_config, "default_risk_factor", None
        )
        default_risk_factor = (
            float(raw_default_risk_factor)
            if raw_default_risk_factor is not None
            else 1.0
        )
        if default_risk_factor <= 0 or not math.isfinite(default_risk_factor):
            raise ValueError("default_risk_factor pozitif ve sonlu olmalı.")
        risk_usd *= default_risk_factor

        raw_qty = risk_usd / initial_risk
        leverage = _coerce_int(getattr(self.trading_config, "leverage", 10) or 10, 10)
        max_notional_multiplier = float(
            getattr(self.trading_config, "max_notional_multiplier", 0.5) or 0.5
        )
        max_notional = float(current_balance) * leverage * max_notional_multiplier
        estimated_notional = raw_qty * float(entry_price)
        capped_qty = raw_qty
        if estimated_notional > max_notional:
            capped_qty = max_notional / float(entry_price)
            estimated_notional = max_notional

        final_qty = capped_qty if rounded_qty is None else float(rounded_qty)
        if final_qty <= 0 or not math.isfinite(final_qty):
            raise ValueError("final_qty pozitif ve sonlu olmalı.")

        rounded_notional = final_qty * float(entry_price)
        sl_distance_pct = initial_risk / float(entry_price) * 100.0

        return RiskSizingResult(
            risk_usd=risk_usd,
            initial_risk=initial_risk,
            raw_qty=raw_qty,
            capped_qty=capped_qty,
            rounded_qty=final_qty,
            estimated_notional=rounded_notional,
            max_notional=max_notional,
            sl_distance_pct=sl_distance_pct,
        )
