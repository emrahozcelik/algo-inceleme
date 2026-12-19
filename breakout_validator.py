from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import math
import pandas as pd


@dataclass
class BreakoutQuality:
    is_valid: bool
    score: float
    grade: str
    entry_mode: str
    direction: str
    broken_level: float
    event_bar_index: int
    event_timestamp: Any

    body_ratio: float
    range_atr: float
    close_beyond_atr: float
    close_beyond_pct: float
    close_location: float
    opposite_wick_ratio: float

    approach_strength: Optional[float]
    escape_strength: Optional[float]
    follow_through_score: Optional[float]
    reclaim_risk: bool

    reject_reason: Optional[str]


@dataclass
class BreakoutValidationConfig:
    enabled: bool = True
    entry_mode: str = "balanced"
    min_score: float = 50.0
    a_score: float = 75.0
    b_score: float = 60.0
    c_score: float = 45.0
    min_body_ratio: float = 0.55
    min_range_atr: float = 0.80
    strong_range_atr: float = 1.20
    min_close_beyond_atr: float = 0.05
    strong_close_beyond_atr: float = 0.10
    max_opposite_wick_ratio: float = 0.35
    min_close_location: float = 0.65
    confirmation_bars: int = 1
    reclaim_exit_enabled: bool = True
    reclaim_exit_bars: int = 2
    max_candle_range_atr: float = 2.50
    max_stop_distance_pct: float = 1.20
    approach_bars: int = 10


class BreakoutValidator:
    def __init__(self, config: Optional[BreakoutValidationConfig] = None) -> None:
        self.config = config or BreakoutValidationConfig()

    def evaluate(
        self,
        candles: pd.DataFrame,
        direction: str,
        broken_level: float,
        event_bar_index: int,
        atr_column: str = "atr",
    ) -> BreakoutQuality:
        """Kapanmış event mumunu kullanarak breakout kalitesini skorlar."""
        normalized_direction = self._normalize_direction(direction)
        if candles is None or candles.empty:
            return self._empty_result(
                normalized_direction,
                broken_level,
                event_bar_index,
                "missing_candles",
            )

        if event_bar_index < 0 or event_bar_index >= len(candles):
            return self._empty_result(
                normalized_direction,
                broken_level,
                event_bar_index,
                "event_bar_out_of_range",
            )

        row = candles.iloc[event_bar_index]
        open_price = self._safe_float(row.get("open"))
        high = self._safe_float(row.get("high"))
        low = self._safe_float(row.get("low"))
        close = self._safe_float(row.get("close"))
        atr = self._safe_float(row.get(atr_column))
        timestamp = row.get("timestamp", candles.index[event_bar_index])

        if min(open_price, high, low, close, broken_level) <= 0:
            return self._empty_result(
                normalized_direction,
                broken_level,
                event_bar_index,
                "invalid_price_data",
                timestamp,
            )

        full_range = high - low
        if full_range <= 0:
            return self._empty_result(
                normalized_direction,
                broken_level,
                event_bar_index,
                "zero_range_candle",
                timestamp,
            )

        atr = atr if atr > 0 else full_range
        body_ratio = abs(close - open_price) / full_range
        range_atr = full_range / atr
        if normalized_direction == "long":
            close_beyond = close - broken_level
            close_location = (close - low) / full_range
            lower_body = min(open_price, close)
            opposite_wick_ratio = max(0.0, lower_body - low) / full_range
        else:
            close_beyond = broken_level - close
            close_location = (high - close) / full_range
            upper_body = max(open_price, close)
            opposite_wick_ratio = max(0.0, high - upper_body) / full_range

        close_beyond_atr = close_beyond / atr
        close_beyond_pct = close_beyond / broken_level * 100.0
        approach_strength = self._approach_strength(
            candles,
            normalized_direction,
            event_bar_index,
            atr,
        )
        escape_strength = max(0.0, close_beyond_atr) + min(range_atr, 2.0) * 0.25

        reclaim_risk = (
            close_beyond_atr < self.config.min_close_beyond_atr
            or opposite_wick_ratio > self.config.max_opposite_wick_ratio
            or close_location < self.config.min_close_location
        )
        score = self._score(
            body_ratio=body_ratio,
            range_atr=range_atr,
            close_beyond_atr=close_beyond_atr,
            close_location=close_location,
            opposite_wick_ratio=opposite_wick_ratio,
            approach_strength=approach_strength,
        )
        reject_reason = self._reject_reason(
            score=score,
            body_ratio=body_ratio,
            range_atr=range_atr,
            close_beyond_atr=close_beyond_atr,
            close_location=close_location,
            opposite_wick_ratio=opposite_wick_ratio,
        )
        grade = self._grade(score)
        entry_mode = self._entry_mode_for_grade(grade)
        is_valid = reject_reason is None and score >= self.config.min_score
        if not is_valid and reject_reason is None:
            reject_reason = "grade_too_low"

        return BreakoutQuality(
            is_valid=is_valid,
            score=float(max(0.0, min(score, 100.0))),
            grade=grade,
            entry_mode=entry_mode if is_valid else "skip",
            direction=normalized_direction,
            broken_level=float(broken_level),
            event_bar_index=int(event_bar_index),
            event_timestamp=timestamp,
            body_ratio=float(body_ratio),
            range_atr=float(range_atr),
            close_beyond_atr=float(close_beyond_atr),
            close_beyond_pct=float(close_beyond_pct),
            close_location=float(close_location),
            opposite_wick_ratio=float(opposite_wick_ratio),
            approach_strength=approach_strength,
            escape_strength=float(escape_strength),
            follow_through_score=None,
            reclaim_risk=bool(reclaim_risk),
            reject_reason=reject_reason,
        )

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        try:
            result = float(value)
        except (TypeError, ValueError):
            return default
        return result if math.isfinite(result) else default

    @staticmethod
    def _normalize_direction(direction: str) -> str:
        raw = str(direction or "").strip().lower()
        if raw in {"bullish", "long", "buy"}:
            return "long"
        if raw in {"bearish", "short", "sell"}:
            return "short"
        return raw

    def _empty_result(
        self,
        direction: str,
        broken_level: float,
        event_bar_index: int,
        reason: str,
        timestamp: Any = None,
    ) -> BreakoutQuality:
        return BreakoutQuality(
            is_valid=False,
            score=0.0,
            grade="F",
            entry_mode="skip",
            direction=direction,
            broken_level=float(broken_level or 0.0),
            event_bar_index=int(event_bar_index),
            event_timestamp=timestamp,
            body_ratio=0.0,
            range_atr=0.0,
            close_beyond_atr=0.0,
            close_beyond_pct=0.0,
            close_location=0.0,
            opposite_wick_ratio=0.0,
            approach_strength=None,
            escape_strength=None,
            follow_through_score=None,
            reclaim_risk=True,
            reject_reason=reason,
        )

    def _approach_strength(
        self,
        candles: pd.DataFrame,
        direction: str,
        event_bar_index: int,
        atr: float,
    ) -> Optional[float]:
        if event_bar_index <= 0 or atr <= 0:
            return None
        start = max(0, event_bar_index - max(1, self.config.approach_bars))
        prior = candles.iloc[start:event_bar_index]
        if prior.empty:
            return None
        closes = pd.to_numeric(prior["close"], errors="coerce").dropna()
        opens = pd.to_numeric(prior["open"], errors="coerce").dropna()
        if closes.empty or opens.empty:
            return None
        net_move = closes.iloc[-1] - opens.iloc[0]
        if direction == "short":
            net_move = -net_move
        body_sum = (closes - opens).abs().sum()
        return float(max(0.0, net_move / atr) + min(float(body_sum / atr), 5.0) * 0.05)

    def _score(
        self,
        *,
        body_ratio: float,
        range_atr: float,
        close_beyond_atr: float,
        close_location: float,
        opposite_wick_ratio: float,
        approach_strength: Optional[float],
    ) -> float:
        score = 0.0
        score += min(body_ratio / max(self.config.min_body_ratio, 1e-9), 1.5) * 20.0
        score += min(range_atr / max(self.config.strong_range_atr, 1e-9), 1.5) * 20.0
        score += min(max(close_beyond_atr, 0.0) / max(self.config.strong_close_beyond_atr, 1e-9), 1.5) * 25.0
        score += min(close_location / max(self.config.min_close_location, 1e-9), 1.2) * 15.0
        score += max(0.0, 1.0 - opposite_wick_ratio / max(self.config.max_opposite_wick_ratio, 1e-9)) * 10.0
        if approach_strength is not None:
            score += min(approach_strength, 2.0) * 2.5
        return float(score)

    def _reject_reason(
        self,
        *,
        score: float,
        body_ratio: float,
        range_atr: float,
        close_beyond_atr: float,
        close_location: float,
        opposite_wick_ratio: float,
    ) -> Optional[str]:
        if range_atr > self.config.max_candle_range_atr:
            return "breaker_candle_too_large"
        if close_beyond_atr < self.config.min_close_beyond_atr:
            return "close_beyond_too_small"
        if body_ratio < self.config.min_body_ratio:
            return "body_ratio_too_low"
        if range_atr < self.config.min_range_atr:
            return "range_atr_too_low"
        if close_location < self.config.min_close_location:
            return "close_location_too_weak"
        if opposite_wick_ratio > self.config.max_opposite_wick_ratio:
            return "opposite_wick_too_large"
        if score < self.config.min_score:
            return "grade_too_low"
        return None

    def _grade(self, score: float) -> str:
        if score >= self.config.a_score:
            return "A"
        if score >= self.config.b_score:
            return "B"
        if score >= self.config.c_score:
            return "C"
        return "F"

    def _entry_mode_for_grade(self, grade: str) -> str:
        mode = str(self.config.entry_mode or "balanced").strip().lower()
        if mode == "aggressive":
            return {
                "A": "immediate",
                "B": "immediate",
                "C": "confirm_next_close",
            }.get(grade, "skip")
        if mode == "conservative":
            return "confirm_next_close" if grade == "A" else "skip"
        return {
            "A": "immediate",
            "B": "confirm_next_close",
            "C": "limit_retest",
        }.get(grade, "skip")
