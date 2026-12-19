from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Callable, Optional

from utils import normalize_direction_upper


MIN_SL_DISTANCE_BEHAVIORS = {"skip", "widen"}


@dataclass(frozen=True)
class MinSlDistanceResult:
    """Result of applying the shared min-SL distance policy."""

    stop_loss: float
    take_profit: Optional[float]
    risk: float
    sl_distance_pct: float
    tp_r: float
    adjustment_type: str
    widened: bool
    should_skip: bool


def calculate_breakout_reclaim_margin(
    *,
    entry_price: float,
    broken_level: float,
    initial_risk: Optional[float] = None,
) -> float:
    """Return the minimum closed-bar distance required for reclaim invalidation."""
    entry = float(entry_price)
    level = float(broken_level)
    if not math.isfinite(entry) or not math.isfinite(level):
        return 0.0

    entry_to_level_margin = abs(entry - level) * 0.5
    risk_margin = 0.0
    if initial_risk is not None:
        try:
            risk = abs(float(initial_risk))
        except (TypeError, ValueError):
            risk = 0.0
        if math.isfinite(risk):
            risk_margin = risk * 0.5

    return max(entry_to_level_margin, risk_margin)


def normalize_min_sl_distance_behavior(value: str) -> str:
    behavior = str(value or "skip").strip().lower()
    if behavior not in MIN_SL_DISTANCE_BEHAVIORS:
        raise ValueError(
            "MIN_SL_DISTANCE_BEHAVIOR must be one of: skip, widen "
            f"(got {value!r})."
        )
    return behavior


def apply_min_sl_distance_behavior(
    *,
    entry_price: float,
    stop_loss: float,
    take_profit: Optional[float],
    direction: str,
    min_sl_distance_pct: float,
    behavior: str,
    round_stop_price: Optional[Callable[[float], Optional[float]]] = None,
) -> MinSlDistanceResult:
    """Apply the shared min-SL policy without owning exchange or state concerns."""
    behavior = normalize_min_sl_distance_behavior(behavior)
    entry = float(entry_price)
    stop = float(stop_loss)
    if entry <= 0 or stop <= 0:
        raise ValueError("entry_price and stop_loss must be positive.")

    risk = abs(entry - stop)
    if risk <= 0 or not math.isfinite(risk):
        raise ValueError("risk must be positive and finite.")

    sl_distance_pct = (risk / entry) * 100.0
    min_sl_pct = float(min_sl_distance_pct or 0.0)
    tp_r = 1.0
    normalized_take_profit = take_profit
    if take_profit is not None:
        normalized_take_profit = float(take_profit)
        if normalized_take_profit <= 0 or not math.isfinite(normalized_take_profit):
            raise ValueError("take_profit must be positive and finite.")
        tp_r = abs(normalized_take_profit - entry) / risk
        if tp_r <= 0 or not math.isfinite(tp_r):
            raise ValueError("tp_r must be positive and finite.")

    if min_sl_pct <= 0 or sl_distance_pct >= min_sl_pct:
        return MinSlDistanceResult(
            stop_loss=stop,
            take_profit=normalized_take_profit,
            risk=risk,
            sl_distance_pct=sl_distance_pct,
            tp_r=tp_r,
            adjustment_type="unchanged",
            widened=False,
            should_skip=False,
        )

    if behavior == "skip":
        return MinSlDistanceResult(
            stop_loss=stop,
            take_profit=normalized_take_profit,
            risk=risk,
            sl_distance_pct=sl_distance_pct,
            tp_r=tp_r,
            adjustment_type="skipped_min_sl",
            widened=False,
            should_skip=True,
        )

    direction_upper = normalize_direction_upper(direction)
    if direction_upper == "LONG":
        widened_stop = entry - (entry * min_sl_pct / 100.0)
    elif direction_upper == "SHORT":
        widened_stop = entry + (entry * min_sl_pct / 100.0)
    else:
        raise ValueError(f"Unsupported direction for min-SL policy: {direction!r}")

    if round_stop_price is not None:
        rounded_stop = round_stop_price(float(widened_stop))
        if rounded_stop is None:
            raise ValueError("rounded widened stop_loss is unavailable.")
        widened_stop = float(rounded_stop)

    if widened_stop <= 0 or not math.isfinite(widened_stop):
        raise ValueError("widened stop_loss must be positive and finite.")

    widened_risk = abs(entry - widened_stop)
    if widened_risk <= 0 or not math.isfinite(widened_risk):
        raise ValueError("widened risk must be positive and finite.")

    if direction_upper == "LONG":
        widened_tp = entry + (widened_risk * tp_r)
    else:
        widened_tp = entry - (widened_risk * tp_r)

    return MinSlDistanceResult(
        stop_loss=float(widened_stop),
        take_profit=float(widened_tp),
        risk=float(widened_risk),
        sl_distance_pct=(widened_risk / entry) * 100.0,
        tp_r=float(tp_r),
        adjustment_type="widened_to_min_sl",
        widened=True,
        should_skip=False,
    )
