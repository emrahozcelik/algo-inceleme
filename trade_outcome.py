from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class TradeOutcome(str, Enum):
    WIN = "WIN"
    LOSS = "LOSS"
    BE = "BE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class TradeOutcomeResult:
    outcome: TradeOutcome
    is_win: bool
    is_loss: bool
    is_be: bool


class TradeOutcomeClassifier:
    """Tek SSOT: trade outcome'u r_value + exit_reason'e göre sınıflandırır.

    Finansal PnL (pnl_usd) işlem sonucu metriği olarak kalır; outcome
    sınıflandırması için kullanılmaz. r_value > 0 ama pnl_usd <= 0 edge
    case'inde dahi outcome R bazlı tutarlı kalır.
    """

    @staticmethod
    def classify(
        *,
        r_value: Optional[float],
        exit_reason: Optional[str] = None,
    ) -> TradeOutcomeResult:
        normalized_exit_reason = str(exit_reason or "").upper().strip()

        if normalized_exit_reason == "BE_STOP":
            return TradeOutcomeResult(TradeOutcome.BE, False, False, True)

        if r_value is None:
            return TradeOutcomeResult(TradeOutcome.UNKNOWN, False, False, False)

        if not math.isfinite(float(r_value)):
            return TradeOutcomeResult(TradeOutcome.UNKNOWN, False, False, False)

        if float(r_value) > 0:
            return TradeOutcomeResult(TradeOutcome.WIN, True, False, False)

        if float(r_value) < 0:
            return TradeOutcomeResult(TradeOutcome.LOSS, False, True, False)

        return TradeOutcomeResult(TradeOutcome.BE, False, False, True)

    @staticmethod
    def result_emoji(*, r_value: Optional[float], exit_reason: Optional[str] = None) -> str:
        outcome = TradeOutcomeClassifier.classify(
            r_value=r_value, exit_reason=exit_reason
        )
        if outcome.is_win:
            return "✅"
        if outcome.is_loss:
            return "❌"
        if outcome.is_be:
            return "⚪"
        return "❓"
