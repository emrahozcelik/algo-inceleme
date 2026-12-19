from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from order_contracts import ExecutionPreflightContext, GuardDecision, OrderPlan


class LiveExecutionGuard:
    """Final runtime gate before a live exchange order can be sent."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"

    def __init__(self, trading_config: Any) -> None:
        self.trading_config = trading_config

    def validate_entry_order(
        self,
        plan: OrderPlan,
        context: Optional[ExecutionPreflightContext] = None,
    ) -> GuardDecision:
        errors: List[str] = []
        cfg = self.trading_config

        if not bool(getattr(cfg, "trade_execution_enabled", False)):
            errors.append("TRADE_EXECUTION_ENABLED=false.")
        if not bool(getattr(cfg, "allow_live_trading", False)):
            errors.append("ALLOW_LIVE_TRADING=true değil.")
        if not bool(getattr(cfg, "api_key_present", False)):
            errors.append("API_KEY eksik.")
        if not bool(getattr(cfg, "api_secret_present", False)):
            errors.append("API_SECRET eksik.")

        base_url = str(getattr(cfg, "bybit_base_url", "") or "").strip()
        if not base_url.startswith("https://"):
            errors.append("BYBIT_BASE_URL https değil.")

        allowed_symbols = {
            str(symbol).strip().upper()
            for symbol in (getattr(cfg, "symbols", []) or [])
            if str(symbol).strip()
        }
        if not allowed_symbols:
            errors.append("SYMBOLS whitelist boş.")
        elif plan.symbol.upper() not in allowed_symbols:
            errors.append(f"{plan.symbol} SYMBOLS whitelist içinde değil.")

        if plan.order_type not in {"LIMIT", "MARKET"}:
            errors.append(f"Geçersiz order_type={plan.order_type}.")
        if plan.side not in {"Buy", "Sell"}:
            errors.append(f"Geçersiz side={plan.side}.")
        if not plan.order_link_id:
            errors.append("orderLinkId boş.")

        numeric_fields: Dict[str, float] = {
            "qty": plan.qty,
            "price": plan.price,
            "stop_loss": plan.stop_loss,
            "risk_usd": plan.risk_usd,
            "initial_risk": plan.initial_risk,
            "estimated_notional": plan.estimated_notional,
            "max_notional": plan.max_notional,
            "sl_distance_pct": plan.sl_distance_pct,
        }
        for name, value in numeric_fields.items():
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) <= 0:
                errors.append(f"{name} pozitif ve sonlu değil.")

        min_sl_distance_pct = float(getattr(cfg, "min_sl_distance_pct", 0.0) or 0.0)
        max_sl_distance_pct = float(getattr(cfg, "max_signal_sl_distance_pct", 0.0) or 0.0)
        min_sl_behavior = str(
            getattr(cfg, "min_sl_distance_behavior", "skip")
        ).strip().lower()
        if min_sl_distance_pct > 0 and plan.sl_distance_pct < min_sl_distance_pct:
            # widen modunda tick yuvarlaması sl mesafesini eşiğin hafif altına düşürebilir;
            # görece %0.5'ten küçük sapma toleranslı kabul edilir.
            tolerance_ok = (
                min_sl_behavior == "widen"
                and plan.sl_distance_pct >= min_sl_distance_pct * 0.995
            )
            if not tolerance_ok:
                errors.append(
                    f"SL mesafesi minimumun altında: {plan.sl_distance_pct:.3f}% < "
                    f"{min_sl_distance_pct:.3f}% (behavior={min_sl_behavior})."
                )
        if max_sl_distance_pct > 0 and plan.sl_distance_pct > max_sl_distance_pct:
            errors.append(
                f"SL mesafesi maksimumun üstünde: {plan.sl_distance_pct:.3f}% > {max_sl_distance_pct:.3f}%."
            )

        if plan.estimated_notional > plan.max_notional * 1.000001:
            errors.append(
                f"Notional limit aşıldı: {plan.estimated_notional:.4f} > {plan.max_notional:.4f}."
            )

        details: Dict[str, Any] = {"plan": plan.snapshot()}
        if context is not None:
            details["context"] = context.snapshot()
            if context.live_execution_unsafe:
                reasons = ", ".join(context.unsafe_reasons) or "unknown"
                errors.append(f"Live execution unsafe reconciliation state: {reasons}.")
            if context.max_concurrent_trades > 0 and context.active_trade_count >= context.max_concurrent_trades:
                errors.append(
                    f"Max concurrent trade limiti dolu: "
                    f"{context.active_trade_count}/{context.max_concurrent_trades}."
                )
            projected_exposure = (
                context.current_exposure_notional + plan.estimated_notional
            )
            if (
                context.max_total_exposure_notional > 0
                and projected_exposure > context.max_total_exposure_notional * 1.000001
            ):
                errors.append(
                    f"Toplam exposure limiti aşıldı: "
                    f"{projected_exposure:.4f} > {context.max_total_exposure_notional:.4f}."
                )

        if errors:
            return GuardDecision(
                accepted=False,
                reason=self.REJECTED,
                message=" ".join(errors),
                details=details,
            )

        return GuardDecision(
            accepted=True,
            reason=self.ACCEPTED,
            message=f"[{plan.symbol}] LiveExecutionGuard onayladı.",
            details=details,
        )
