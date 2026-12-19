from __future__ import annotations

from typing import Any, Optional

from order_contracts import RetryDecision


class OrderLifecycleService:
    """Owns maker-only retry decisions before the exchange adapter is retried."""

    POST_ONLY_REJECT_CODE = 170136

    def __init__(self, bybit_client: Any) -> None:
        self.bybit_client = bybit_client

    def build_post_only_retry_decision(
        self,
        *,
        symbol: str,
        direction: str,
        original_price: float,
        signal_id: str,
        attempt: int,
        max_retries: int,
    ) -> RetryDecision:
        if attempt > max_retries:
            return RetryDecision(
                should_retry=False,
                attempt=attempt,
                reason="retry_limit_reached",
            )

        instrument_info = self.bybit_client.get_instrument_info(symbol)
        tick_size = float(instrument_info.get("tickSize", 0)) if instrument_info else 0.0
        if tick_size <= 0:
            return RetryDecision(
                should_retry=False,
                attempt=attempt,
                reason="missing_tick_size",
            )

        normalized_direction = str(direction or "").strip().lower()
        if normalized_direction == "long":
            retry_price = float(original_price) - (tick_size * attempt)
        else:
            retry_price = float(original_price) + (tick_size * attempt)

        retry_price = self.bybit_client.round_price(
            symbol,
            retry_price,
            direction=normalized_direction,
        )
        if retry_price is None or retry_price <= 0:
            return RetryDecision(
                should_retry=False,
                attempt=attempt,
                reason="invalid_retry_price",
            )

        return RetryDecision(
            should_retry=True,
            attempt=attempt,
            reason="post_only_rejected",
            next_price=float(retry_price),
            order_link_id=self.bybit_client.build_order_link_id(
                prefix="entryretry",
                stable_key=signal_id,
                attempt=attempt,
            ),
        )
