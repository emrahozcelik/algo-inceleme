from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

from schemas import DirectionEnum, FinalSignalModel
from signal_compat import build_legacy_fts_compat_payload


class SignalContractError(ValueError):
    """Analyzer ile execution arasındaki sinyal veri sözleşmesi ihlali."""


def require_attr(source: Any, name: str) -> Any:
    """Domain-critical alanlar için fail-fast kontrat okuması yapar."""
    value = getattr(source, name, None)
    if value is None:
        raise SignalContractError(f"Data contract violation: missing {name}")
    return value


def _require_text(source: Any, name: str) -> str:
    value = str(require_attr(source, name)).strip()
    if not value:
        raise SignalContractError(f"Data contract violation: empty {name}")
    return value


def _require_positive_number(source: Any, name: str) -> float:
    raw_value = require_attr(source, name)
    try:
        value = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise SignalContractError(
            f"Data contract violation: {name} must be numeric"
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise SignalContractError(
            f"Data contract violation: {name} must be positive and finite"
        )
    return value


def _require_int(source: Any, name: str) -> int:
    raw_value = require_attr(source, name)
    try:
        return int(raw_value)
    except (TypeError, ValueError) as exc:
        raise SignalContractError(
            f"Data contract violation: {name} must be an integer"
        ) from exc


def _require_datetime(source: Any, name: str) -> datetime:
    value = require_attr(source, name)
    if not isinstance(value, datetime):
        raise SignalContractError(
            f"Data contract violation: {name} must be datetime"
        )
    return value


def _optional_attr(source: Any, name: str) -> Optional[Any]:
    return getattr(source, name, None)


def _require_choice(source: Any, name: str, choices: set[str]) -> str:
    value = _require_text(source, name).upper()
    if value not in choices:
        raise SignalContractError(
            f"Data contract violation: {name} must be one of {sorted(choices)}"
        )
    return value


def _build_positive_factors(signal: Any, event_type: str, entry_type: str) -> list[str]:
    trigger_reason = str(_optional_attr(signal, "trigger_reason") or "")
    event_price = _require_positive_number(signal, "event_price")
    bars_waited = _require_int(signal, "bars_waited")
    stop_mode = _require_text(signal, "stop_mode")

    if event_type == "BOS":
        if "HIGHER_HIGH" in trigger_reason:
            leading_factor = "BOS: Higher High"
        elif "LOWER_LOW" in trigger_reason:
            leading_factor = "BOS: Lower Low"
        else:
            leading_factor = "BOS: Break of Structure"
    else:
        leading_factor = f"MSS @ {event_price:.4f}"

    return [
        leading_factor,
        f"Entry Type: {entry_type}",
        f"Bars Waited: {bars_waited}",
        f"Stop Mode: {stop_mode}",
    ]


def _breakout_fields(signal: Any) -> Dict[str, Any]:
    return {
        "broken_level": _optional_attr(signal, "broken_level"),
        "entry_distance_from_broken_level_pct": _optional_attr(
            signal,
            "entry_distance_from_broken_level_pct",
        ),
        "base_entry_distance_from_broken_level_pct": _optional_attr(
            signal,
            "base_entry_distance_from_broken_level_pct",
        ),
        "base_vs_aggressive_entry_delta_pct": _optional_attr(
            signal,
            "base_vs_aggressive_entry_delta_pct",
        ),
        "breakout_score": _optional_attr(signal, "breakout_score"),
        "breakout_grade": _optional_attr(signal, "breakout_grade"),
        "breakout_entry_mode": _optional_attr(signal, "breakout_entry_mode"),
        "breakout_is_valid": _optional_attr(signal, "breakout_is_valid"),
        "breakout_reject_reason": _optional_attr(signal, "breakout_reject_reason"),
        "effective_entry_timeout_bars": _optional_attr(signal, "effective_entry_timeout_bars"),
        "bars_waited_index": _optional_attr(signal, "bars_waited_index"),
        "bars_waited_time": _optional_attr(signal, "bars_waited_time"),
        "effective_bars_waited": _optional_attr(signal, "effective_bars_waited"),
        "latest_closed_timestamp": _optional_attr(signal, "latest_closed_timestamp"),
        "event_close_distance_pct": _optional_attr(signal, "event_close_distance_pct"),
        "limit_retest_guard_reason": _optional_attr(signal, "limit_retest_guard_reason"),
        "body_ratio": _optional_attr(signal, "body_ratio"),
        "range_atr": _optional_attr(signal, "range_atr"),
        "close_beyond_atr": _optional_attr(signal, "close_beyond_atr"),
        "close_beyond_pct": _optional_attr(signal, "close_beyond_pct"),
        "close_location": _optional_attr(signal, "close_location"),
        "opposite_wick_ratio": _optional_attr(signal, "opposite_wick_ratio"),
        "approach_strength": _optional_attr(signal, "approach_strength"),
        "escape_strength": _optional_attr(signal, "escape_strength"),
        "follow_through_score": _optional_attr(signal, "follow_through_score"),
        "reclaim_risk": _optional_attr(signal, "reclaim_risk"),
        "confirmation_status": _optional_attr(signal, "confirmation_status"),
        "confirmation_bars_waited": _optional_attr(signal, "confirmation_bars_waited"),
        "reclaim_exit_triggered": _optional_attr(signal, "reclaim_exit_triggered"),
        "structure_bias": _optional_attr(signal, "structure_bias"),
        "weak_level_type": _optional_attr(signal, "weak_level_type"),
        "weak_level": _optional_attr(signal, "weak_level"),
        "strong_level_type": _optional_attr(signal, "strong_level_type"),
        "strong_level": _optional_attr(signal, "strong_level"),
        "event_level_role": _optional_attr(signal, "event_level_role"),
        "event_broke": _optional_attr(signal, "event_broke"),
        "event_trade_role": _optional_attr(signal, "event_trade_role"),
    }


def map_smc_to_final_signal(signal: Any) -> FinalSignalModel:
    """
    SMC analyzer sinyalini execution katmanının FinalSignalModel kontratına taşır.

    Data contract:
    - `event_type` canonical MSS/BOS alanıdır.
    - `source_mode` sadece legacy alias olarak doldurulur.
    - Domain-critical alanlar eksik/geçersizse fallback yapılmaz.
    """
    symbol = _require_text(signal, "symbol")
    direction = _require_text(signal, "direction")
    timeframe = _require_text(signal, "timeframe")
    entry_price = _require_positive_number(signal, "entry_price")
    stop_level = _require_positive_number(signal, "stop_level")
    tp_price = _require_positive_number(signal, "tp_price")
    event_price = _require_positive_number(signal, "event_price")
    event_timestamp = _require_datetime(signal, "event_timestamp")
    entry_timestamp = _require_datetime(signal, "entry_timestamp")
    stop_mode = _require_text(signal, "stop_mode")
    structure_type = _require_choice(signal, "structure_type", {"INTERNAL", "SWING"})
    event_type = _require_choice(signal, "event_type", {"MSS", "BOS"})
    order_type = _require_choice(signal, "order_type", {"LIMIT", "MARKET"})
    entry_type = _require_text(signal, "entry_type").upper()
    pivot_high = _require_positive_number(signal, "pivot_high")
    pivot_low = _require_positive_number(signal, "pivot_low")
    risk = abs(entry_price - stop_level)
    if risk <= 0:
        raise SignalContractError("Data contract violation: initial risk must be positive")
    reward = abs(tp_price - entry_price)
    risk_reward_ratio = reward / risk if risk > 0 else 0.0
    source_mode = str(_optional_attr(signal, "source_mode") or event_type).upper()
    if source_mode not in {"MSS", "BOS"}:
        source_mode = event_type

    final_signal = FinalSignalModel(
        symbol=symbol,
        direction=DirectionEnum(direction.lower()),
        timeframe=timeframe,
        primary_entry=entry_price,
        stop_loss=stop_level,
        tp1=tp_price,
        initial_risk=risk,
        positive_factors=_build_positive_factors(signal, event_type, entry_type),
        timestamp=entry_timestamp,
        signal_type="smc_momentum",
        entry_policy_used="momentum",
        stop_mode=stop_mode,
        order_type=order_type,
        event_price=event_price,
        event_timestamp=event_timestamp,
        **build_legacy_fts_compat_payload(signal),
        source_mode=source_mode,
        trigger_reason=str(_optional_attr(signal, "trigger_reason") or ""),
        structure_type=structure_type,
        event_type=event_type,
        pivot_high=pivot_high,
        pivot_low=pivot_low,
        has_displacement=bool(_optional_attr(signal, "has_displacement")),
        entry_type=entry_type,
        stop_pct=(risk / entry_price * 100),
        stop_anchor_high=_optional_attr(signal, "stop_anchor_high"),
        stop_anchor_low=_optional_attr(signal, "stop_anchor_low"),
        stop_floor_mode=_optional_attr(signal, "stop_floor_mode"),
        stop_floor_atr_period=_optional_attr(signal, "stop_floor_atr_period"),
        stop_floor_atr_mult=_optional_attr(signal, "stop_floor_atr_mult"),
        stop_floor_range_cap_mult=_optional_attr(signal, "stop_floor_range_cap_mult"),
        atr_value=_optional_attr(signal, "atr_value"),
        base_entry_price=_optional_attr(signal, "base_entry_price"),
        entry_buffer_pct_used=_optional_attr(signal, "entry_buffer_pct_used"),
        entry_touch_tolerance_pct_used=_optional_attr(signal, "entry_touch_tolerance_pct_used"),
        displacement_entry_applied=_optional_attr(signal, "displacement_entry_applied"),
        event_candle_range=_optional_attr(signal, "event_candle_range"),
        event_candle_range_pct=_optional_attr(signal, "event_candle_range_pct"),
        event_volume_ratio=_optional_attr(signal, "event_volume_ratio"),
        raw_atr_floor_distance=_optional_attr(signal, "raw_atr_floor_distance"),
        effective_atr_floor_distance=_optional_attr(signal, "effective_atr_floor_distance"),
        atr_floor_capped=_optional_attr(signal, "atr_floor_capped"),
        wick_stop=_optional_attr(signal, "wick_stop"),
        atr_floor_stop=_optional_attr(signal, "atr_floor_stop"),
        final_stop_source=_optional_attr(signal, "final_stop_source"),
        initial_risk_pct=_optional_attr(signal, "initial_risk_pct"),
        **_breakout_fields(signal),
    )

    logger.info(
        f"[{symbol}] SMC sinyal dönüştürüldü: "
        f"Event={event_type}, Entry={final_signal.primary_entry:.4f}, "
        f"SL={final_signal.stop_loss:.4f}, TP={final_signal.tp1:.4f}, "
        f"R:R={risk_reward_ratio:.2f}"
    )
    return final_signal
