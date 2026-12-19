from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from execution_policy import apply_min_sl_distance_behavior
from order_contracts import OrderPlan
from risk_service import RiskService
from utils import normalize_direction_upper


class TradePlanner:
    """Builds deterministic entry order plans from signal + config + exchange rules."""

    def __init__(
        self,
        *,
        trading_config: Any,
        bybit_client: Any,
        risk_service: RiskService,
        limit_price_provider: Callable[[Any], Optional[float]],
        market_price_provider: Callable[[str, Any], Optional[float]],
        stop_loss_provider: Callable[[Any, Optional[float]], Optional[float]],
        silent: bool = False,
    ) -> None:
        self.trading_config = trading_config
        self.bybit_client = bybit_client
        self.risk_service = risk_service
        self._limit_price_provider = limit_price_provider
        self._market_price_provider = market_price_provider
        self._stop_loss_provider = stop_loss_provider
        # silent=True: backtest gibi yüksek hacimli bağlamlarda per-trade widen log'unu susturur.
        # Canlı (varsayılan False) widen log'unu INFO seviyesinde tutar.
        self.silent = bool(silent)

    def build_entry_order_plan(
        self,
        *,
        signal: Any,
        signal_id: str,
        current_balance: float,
    ) -> OrderPlan:
        order_type = str(getattr(signal, "order_type", "LIMIT") or "LIMIT").upper()
        if order_type == "LIMIT":
            execution_price = self._limit_price_provider(signal)
        else:
            execution_price = self._market_price_provider(signal.symbol, signal.direction)
        if not execution_price or execution_price <= 0:
            raise ValueError(f"{order_type} giriş fiyatı üretilemedi.")

        execution_price = self.bybit_client.round_price(
            signal.symbol,
            float(execution_price),
            direction=signal.direction,
        )
        if not execution_price or execution_price <= 0:
            raise ValueError("Yuvarlanmış giriş fiyatı geçersiz.")

        initial_sl_price = self._stop_loss_provider(signal, float(execution_price))
        sl_price = None
        if initial_sl_price is not None:
            sl_price = self.bybit_client.round_price(
                signal.symbol,
                float(initial_sl_price),
                direction=signal.direction,
            )
        if sl_price is None or sl_price <= 0:
            raise ValueError("Stop-loss fiyatı hesaplanamadı veya yuvarlanamadı.")

        # Min SL widen (Seçenek B): eşik altı stop'u minimum mesafeye genişlet,
        # TP'yi tp_r oranıyla yeniden hesapla. Sadece behavior="widen" iken uygulanır.
        # tp_r, signal üretiminde kullanılan oranı yansıtmak üzere signal.tp1'den türetilir.
        sl_price, sl_widened = self._apply_min_sl_widen(
            signal=signal,
            execution_price=float(execution_price),
            sl_price=float(sl_price),
        )

        preview_sizing = self.risk_service.calculate_entry_sizing(
            signal=signal,
            current_balance=float(current_balance),
            entry_price=float(execution_price),
            stop_loss=float(sl_price),
            rounded_qty=None,
        )

        rounded_qty = self.bybit_client.round_qty(signal.symbol, preview_sizing.capped_qty)
        if not rounded_qty or rounded_qty <= 0:
            raise ValueError("Yuvarlanmış miktar geçersiz.")

        sizing = self.risk_service.calculate_entry_sizing(
            signal=signal,
            current_balance=float(current_balance),
            entry_price=float(execution_price),
            stop_loss=float(sl_price),
            rounded_qty=float(rounded_qty),
        )

        side = "Buy" if normalize_direction_upper(signal.direction) == "LONG" else "Sell"
        position_mode = str(getattr(self.trading_config, "position_mode", "cross") or "cross").strip().lower()
        trade_mode = 1 if position_mode == "isolated" else 0
        order_link_id = self.bybit_client.build_order_link_id(
            prefix="entry",
            stable_key=signal_id,
        )

        return OrderPlan(
            symbol=str(signal.symbol),
            side=side,
            direction=normalize_direction_upper(signal.direction),
            order_type=order_type,
            qty=float(rounded_qty),
            price=float(execution_price),
            stop_loss=float(sl_price),
            trade_mode=trade_mode,
            post_only=bool(getattr(self.trading_config, "entry_post_only", True))
            if order_type == "LIMIT"
            else False,
            reduce_only=False,
            order_link_id=order_link_id,
            risk_usd=sizing.risk_usd,
            initial_risk=sizing.initial_risk,
            estimated_notional=sizing.estimated_notional,
            max_notional=sizing.max_notional,
            sl_distance_pct=sizing.sl_distance_pct,
            sl_widened=bool(sl_widened),
        )

    def build_entry_order_plan_from_values(
        self,
        *,
        signal: Any,
        signal_id: str,
        current_balance: float,
        execution_price: float,
        stop_loss: float,
        rounded_qty: float,
    ) -> OrderPlan:
        """Build the final plan after the tracked signal id is known."""
        sizing = self.risk_service.calculate_entry_sizing(
            signal=signal,
            current_balance=float(current_balance),
            entry_price=float(execution_price),
            stop_loss=float(stop_loss),
            rounded_qty=float(rounded_qty),
        )
        order_type = str(getattr(signal, "order_type", "LIMIT") or "LIMIT").upper()
        side = "Buy" if normalize_direction_upper(signal.direction) == "LONG" else "Sell"
        position_mode = str(getattr(self.trading_config, "position_mode", "cross") or "cross").strip().lower()
        trade_mode = 1 if position_mode == "isolated" else 0

        return OrderPlan(
            symbol=str(signal.symbol),
            side=side,
            direction=normalize_direction_upper(signal.direction),
            order_type=order_type,
            qty=float(rounded_qty),
            price=float(execution_price),
            stop_loss=float(stop_loss),
            trade_mode=trade_mode,
            post_only=bool(getattr(self.trading_config, "entry_post_only", True))
            if order_type == "LIMIT"
            else False,
            reduce_only=False,
            order_link_id=self.bybit_client.build_order_link_id(
                prefix="entry",
                stable_key=signal_id,
            ),
            risk_usd=sizing.risk_usd,
            initial_risk=sizing.initial_risk,
            estimated_notional=sizing.estimated_notional,
            max_notional=sizing.max_notional,
            sl_distance_pct=sizing.sl_distance_pct,
        )

    def _apply_min_sl_widen(
        self,
        *,
        signal: Any,
        execution_price: float,
        sl_price: float,
    ) -> tuple:
        """Eşik altı stop'u min_sl_distance_pct'ye genişlet (Seçenek B).

        behavior="widen" ve sl mesafesi eşiğin altındaysa:
          - stop'u entry ± (entry * min_sl_pct/100) olarak genişlet ve tick'e yuvarla,
          - TP'yi signal.tp1'den türetilen tp_r oranıyla yeniden hesapla ve signal'e yaz.

        tp_r, signal üretiminde kullanılan oranı yansıtır; analyzer'a bağımlılık yok (SSoT).
        Geri dönüş: (sl_price, widened) — widening uygulanmazsa (sl_price, False).
        """
        result = apply_min_sl_distance_behavior(
            entry_price=float(execution_price),
            stop_loss=float(sl_price),
            take_profit=getattr(signal, "tp1", None),
            direction=signal.direction,
            min_sl_distance_pct=float(
                getattr(self.trading_config, "min_sl_distance_pct", 0.0) or 0.0
            ),
            behavior=getattr(self.trading_config, "min_sl_distance_behavior", "skip"),
            round_stop_price=lambda price: self.bybit_client.round_price(
                signal.symbol,
                price,
                direction=signal.direction,
            ),
        )
        if result.should_skip:
            min_sl_pct = float(
                getattr(self.trading_config, "min_sl_distance_pct", 0.0) or 0.0
            )
            raise ValueError(
                "SL mesafesi minimumun altında: "
                f"%{result.sl_distance_pct:.3f} < %{min_sl_pct:.3f} "
                "behavior=skip"
            )

        if not result.widened:
            return float(result.stop_loss), False

        signal.tp1 = result.take_profit

        if not self.silent:
            logging.info(
                f"[{signal.symbol}] SL widen: %{result.sl_distance_pct:.3f}, "
                f"TP yeniden hesaplandı (tp_r={result.tp_r:.3f})"
            )
        return float(result.stop_loss), True
