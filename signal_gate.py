from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class SignalGateDecision:
    """Sinyal kabul/işlem açma kapısı sonucu."""
    accepted: bool
    reason: str
    message: str
    existing_status: Optional[str] = None


class SignalGate:
    """
    Orchestration/execution sinyal kapısı.

    Veri kontratı:
    - StatsTracker aktif sinyal ve cooldown state'inin SSoT'sidir.
    - Gate karar verir; duplicate rezervasyonu gibi state mutasyonlarını
      yalnız StatsTracker SSoT üzerinden yaptırır.
    """

    ACCEPTED = "accepted"
    ACTIVE_SIGNAL_EXISTS = "active_signal_exists"
    COOLDOWN_ACTIVE = "cooldown_active"
    MAX_CONCURRENT_REACHED = "max_concurrent_reached"
    DUPLICATE_PATTERN = "duplicate_pattern"

    def __init__(self, stats_tracker: Any):
        if stats_tracker is None:
            raise ValueError("SignalGate için StatsTracker dependency sağlanmalıdır.")
        self.stats_tracker = stats_tracker

    def can_accept_signal_for_symbol(self, symbol: str) -> SignalGateDecision:
        """Yeni analiz sinyalinin execution kuyruğuna kabul edilip edilmeyeceğini söyler."""
        existing_signal = self.stats_tracker.get_active_signal_for_symbol(symbol)
        if existing_signal:
            existing_status = str(getattr(existing_signal, "status", "") or "").upper()
            return SignalGateDecision(
                accepted=False,
                reason=self.ACTIVE_SIGNAL_EXISTS,
                existing_status=existing_status,
                message=(
                    f"[{symbol}] Aktif sinyal mevcut ({existing_status}), "
                    "yeni sinyal işleme alınmıyor (State güncellendi)."
                ),
            )

        if self.stats_tracker.is_on_cooldown(symbol):
            return SignalGateDecision(
                accepted=False,
                reason=self.COOLDOWN_ACTIVE,
                message=(
                    f"[{symbol}] Soğuma periyodu (cooldown), "
                    "yeni sinyal işleme alınmıyor (State güncellendi)."
                ),
            )

        return SignalGateDecision(
            accepted=True,
            reason=self.ACCEPTED,
            message=f"[{symbol}] Sinyal execution kapısından geçti.",
        )

    def reserve_signal_pattern(self, final_signal: Any) -> SignalGateDecision:
        """Pattern duplicate guard rezervasyonunu StatsTracker SSoT üzerinden yapar."""
        accepted, message = self.stats_tracker.reserve_signal_pattern(final_signal)
        if not accepted:
            return SignalGateDecision(
                accepted=False,
                reason=self.DUPLICATE_PATTERN,
                message=message,
            )
        return SignalGateDecision(
            accepted=True,
            reason=self.ACCEPTED,
            message=message,
        )

    def can_open_new_trade(
        self,
        symbol: str,
        active_trade_count: int,
        max_concurrent_trades: int,
    ) -> SignalGateDecision:
        """Yeni trade açma limitinin uygun olup olmadığını söyler."""
        if max_concurrent_trades > 0 and active_trade_count >= max_concurrent_trades:
            return SignalGateDecision(
                accepted=False,
                reason=self.MAX_CONCURRENT_REACHED,
                message=(
                    f"[{symbol}] Maksimum işlem limitine ({max_concurrent_trades}) "
                    "ulaşıldı. Yeni işlem açılmıyor."
                ),
            )

        return SignalGateDecision(
            accepted=True,
            reason=self.ACCEPTED,
            message=f"[{symbol}] Max concurrent gate uygun.",
        )
