from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from loguru import logger

from schemas import ExchangePositionModel, TrackedSignalModel
from utils import normalize_direction, utcnow, is_long


class ExchangeStateReconciler:
    """Owns live exchange state reconciliation for StatsTracker state."""

    def __init__(self, tracker: Any) -> None:
        self.tracker = tracker

    def _mark_live_execution_unsafe(self, reason: str) -> None:
        if hasattr(self.tracker, "mark_live_execution_unsafe"):
            self.tracker.mark_live_execution_unsafe(reason)

    def recover_orphan_entry_orders(
        self,
        symbols: Optional[List[str]] = None,
    ) -> None:
        """Restart sonrası aktif sinyale bağlı olmayan bot entry emirlerini güvenli yönetir."""
        tracker = self.tracker
        if not tracker.bybit_client:
            return

        configured_symbols = list(getattr(tracker.trading_config, "symbols", []) or [])
        active_symbols = [sig.symbol for sig in tracker.active_signals.values() if sig.symbol]
        scan_symbols = sorted(set(symbols or []) | set(configured_symbols) | set(active_symbols))
        if not scan_symbols:
            return

        expected_link_ids, expected_order_ids = tracker._active_entry_order_identity()
        cancel_orphans = bool(
            getattr(tracker.trading_config, "cancel_orphan_entry_orders", True)
            if tracker.trading_config
            else True
        )

        for symbol in scan_symbols:
            if tracker._should_throttle_event(
                symbol,
                "ORPHAN_ENTRY_ORDER_CHECK",
                cooldown_seconds=tracker._orphan_entry_order_check_seconds,
            ):
                continue

            try:
                open_orders = tracker.bybit_client.get_open_orders(symbol)
                tracker._mark_event(symbol, "ORPHAN_ENTRY_ORDER_CHECK")
                if open_orders is None:
                    logger.debug(f"[{symbol}] Sahipsiz entry emir taraması atlandı: açık emir alınamadı.")
                    continue

                for order in open_orders:
                    if not tracker._is_bot_entry_order(order):
                        continue

                    order_link_id = str(order.get("orderLinkId", "") or "").strip()
                    order_id = str(order.get("orderId", "") or "").strip()
                    if order_link_id in expected_link_ids or order_id in expected_order_ids:
                        continue

                    details = {
                        "symbol": symbol,
                        "order_id": order_id,
                        "order_link_id": order_link_id,
                        "order_status": order.get("orderStatus"),
                        "action": "cancel" if cancel_orphans else "report_only",
                    }

                    if cancel_orphans:
                        cancelled = tracker.bybit_client.cancel_order(
                            symbol=symbol,
                            order_id=order_id or None,
                            order_link_id=order_link_id if not order_id else None,
                        )
                        details["cancelled"] = bool(cancelled)
                        event_type = (
                            "ORPHAN_ENTRY_ORDER_CANCELLED"
                            if cancelled
                            else "ORPHAN_ENTRY_ORDER_CANCEL_FAILED"
                        )
                        tracker.record_trade_event("", event_type, details)
                        if cancelled:
                            logger.warning(
                                f"[{symbol}] Sahipsiz bot entry emri iptal edildi: {order_link_id or order_id}"
                            )
                        else:
                            logger.error(
                                f"[{symbol}] Sahipsiz bot entry emri iptal edilemedi: {order_link_id or order_id}"
                            )
                            self._mark_live_execution_unsafe(
                                f"{symbol}: orphan entry order cancel failed ({order_link_id or order_id})"
                            )
                    else:
                        tracker.record_trade_event("", "ORPHAN_ENTRY_ORDER_DETECTED", details)
                        logger.warning(
                            f"[{symbol}] Sahipsiz bot entry emri bulundu, config gereği iptal edilmedi: "
                            f"{order_link_id or order_id}"
                        )
                        self._mark_live_execution_unsafe(
                            f"{symbol}: orphan entry order detected while cleanup disabled ({order_link_id or order_id})"
                        )
            except Exception as exc:
                logger.error(f"[{symbol}] Sahipsiz entry emir taraması hatası: {exc}")

    def reconcile_with_exchange(
        self,
        bybit_client: Any,
        current_prices: Optional[Dict[str, float]] = None,
        trade_executor: Optional[Any] = None,
    ) -> None:
        """
        Borsadaki gerçek pozisyonlarla aktif sinyalleri çift yönlü uzlaştırır.

        Veri sözleşmesi:
        - bybit_client.get_all_open_positions() -> Optional[List[ExchangePositionModel]]
        - Sahipsiz pozisyon sahiplenme sadece adopt_external_positions=True ise yapılır.
        """
        tracker = self.tracker
        if tracker.trading_config and not getattr(tracker.trading_config, "trade_execution_enabled", False):
            logger.debug("Trade execution disabled; reconcile_with_exchange atlanıyor (paper trading modu).")
            return

        try:
            exchange_positions: Optional[List[ExchangePositionModel]] = (
                bybit_client.get_all_open_positions()
            )
            if exchange_positions is None:
                logger.warning("Borsa pozisyonları alınamadı (API hatası), reconcile işlemi atlanıyor.")
                self._mark_live_execution_unsafe(
                    "exchange positions unavailable during reconciliation"
                )
                return

            if trade_executor and hasattr(trade_executor, "_position_cache"):
                current_ts = time.time()
                for pos in exchange_positions:
                    trade_executor._position_cache[pos.symbol] = {
                        "size": pos.size,
                        "side": pos.side,
                        "avgPrice": pos.avgPrice,
                        "stopLoss": pos.stopLoss,
                        "last_update_ts": current_ts,
                    }
                logger.debug(f"Pozisyon cache güncellendi: {len(exchange_positions)} sembol")

            tracked_symbols = {s.symbol for s in tracker.active_signals.values()}
            exchange_symbols = {pos.symbol for pos in exchange_positions}

            self._close_missing_exchange_positions(
                tracked_symbols=tracked_symbols,
                exchange_symbols=exchange_symbols,
                current_prices=current_prices,
            )
            self._handle_untracked_exchange_positions(
                exchange_positions=exchange_positions,
                tracked_symbols=tracked_symbols,
                exchange_symbols=exchange_symbols,
            )
            self._sync_common_positions(
                exchange_positions=exchange_positions,
                tracked_symbols=tracked_symbols,
                exchange_symbols=exchange_symbols,
                current_prices=current_prices,
            )

            tracker._update_signals_csv()
            tracker._save_positions_state()

        except Exception as exc:
            logger.error(f"Borsa uzlaşması sırasında ana hata: {exc}", exc_info=True)

    def _close_missing_exchange_positions(
        self,
        *,
        tracked_symbols: set,
        exchange_symbols: set,
        current_prices: Optional[Dict[str, float]],
    ) -> None:
        tracker = self.tracker
        for symbol in tracked_symbols - exchange_symbols:
            signal_id, signal = next(
                (
                    (sid, sig)
                    for sid, sig in tracker.active_signals.items()
                    if sig.symbol == symbol
                ),
                (None, None),
            )
            if signal_id is None or not signal or signal.status == "PENDING_ENTRY":
                continue

            old_status = signal.status
            fallback_price = self._resolve_missing_position_close_price(
                symbol=symbol,
                signal=signal,
                old_status=old_status,
                current_prices=current_prices,
            )
            ws_compare = self._build_missing_position_ws_comparison(
                symbol=symbol,
                signal=signal,
                old_status=old_status,
                rest_close_price=fallback_price,
            )
            ws_close_fill = self._resolve_ws_close_fill(ws_compare)
            price = (
                ws_close_fill["price"]
                if ws_close_fill
                else fallback_price
            )
            price_source = "ws_execution" if ws_close_fill else "fallback"
            if ws_compare:
                ws_compare["final_close_price"] = price
                ws_compare["close_price_source"] = price_source
                if ws_close_fill:
                    ws_compare["ws_close_fill"] = ws_close_fill
            logger.warning(f"[{symbol}] Pozisyon borsada kapalı, içeride 'EXTERNAL_CLOSE' olarak işaretleniyor.")
            signal.status = "EXTERNAL_CLOSE"
            external_close_details = {
                "old_status": old_status,
                "price": price,
                "price_source": price_source,
            }
            if ws_close_fill:
                external_close_details["ws_close_fill"] = ws_close_fill
            if ws_compare:
                external_close_details["ws_compare"] = ws_compare
            tracker.record_trade_event(
                signal_id,
                "EXTERNAL_CLOSE",
                external_close_details,
            )
            if ws_compare:
                tracker.record_trade_event(
                    signal_id,
                    "EXTERNAL_CLOSE_WS_COMPARE",
                    ws_compare,
                )
            tracker._handle_trade_completion(signal, price)
            tracker.active_signals.pop(signal_id, None)

    def _resolve_missing_position_close_price(
        self,
        *,
        symbol: str,
        signal: TrackedSignalModel,
        old_status: str,
        current_prices: Optional[Dict[str, float]],
    ) -> float:
        entry_price = float(signal.entry_price)
        is_breakeven_close = (
            bool(getattr(signal, "is_breakeven", False))
            or str(old_status).upper() == "BREAKEVEN"
        )
        if is_breakeven_close:
            return entry_price

        price = current_prices.get(symbol) if current_prices else None
        if price is None:
            return entry_price

        try:
            if is_long(signal.direction):
                return min(float(price), float(signal.sl_price))
            return max(float(price), float(signal.sl_price))
        except Exception:
            return entry_price

    def _build_missing_position_ws_comparison(
        self,
        *,
        symbol: str,
        signal: TrackedSignalModel,
        old_status: str,
        rest_close_price: float,
    ) -> Dict[str, Any]:
        tracker = self.tracker
        if not hasattr(tracker, "get_recent_exchange_events"):
            return {}

        order_id = str(getattr(signal, "order_id", "") or "").strip()
        order_link_id = str(getattr(signal, "order_link_id", "") or "").strip()
        try:
            events = tracker.get_recent_exchange_events(
                symbol=symbol,
                max_age_seconds=900,
                limit=120,
            )
        except Exception as exc:
            logger.debug(f"[{symbol}] WS karşılaştırma eventleri alınamadı: {exc}")
            return {}

        execution_events = [
            event for event in events
            if str(event.get("topic") or "").startswith("execution")
        ]
        order_events = [
            event for event in events
            if str(event.get("topic") or "").startswith("order")
        ]
        position_events = [
            event for event in events
            if str(event.get("topic") or "").startswith("position")
        ]
        matched_order_events = [
            event for event in events
            if (
                order_id
                and str(event.get("order_id") or "").strip() == order_id
            ) or (
                order_link_id
                and str(event.get("order_link_id") or "").strip() == order_link_id
            )
        ]

        close_side = "Sell" if is_long(signal.direction) else "Buy"
        close_execution_events = [
            event for event in execution_events
            if self._exchange_event_data(event).get("side") == close_side
        ]

        comparison = {
            "symbol": symbol,
            "signal_id": getattr(signal, "signal_id", ""),
            "old_status": old_status,
            "direction": getattr(signal, "direction", ""),
            "entry_price": getattr(signal, "entry_price", None),
            "rest_close_price": rest_close_price,
            "window_seconds": 900,
            "events_found": len(events),
            "execution_count": len(execution_events),
            "order_count": len(order_events),
            "position_count": len(position_events),
            "matched_entry_order_event_count": len(matched_order_events),
            "position_empty_seen": any(
                self._is_position_empty_event(event)
                for event in position_events
            ),
            "latest_execution": self._summarize_exchange_event(
                execution_events[-1] if execution_events else None
            ),
            "latest_close_execution": self._summarize_exchange_event(
                close_execution_events[-1] if close_execution_events else None
            ),
            "latest_order": self._summarize_exchange_event(
                order_events[-1] if order_events else None
            ),
            "latest_position": self._summarize_exchange_event(
                position_events[-1] if position_events else None
            ),
        }
        logger.debug(
            f"[{symbol}] EXTERNAL_CLOSE WS karşılaştırma hazır: "
            f"events={comparison['events_found']}, executions={comparison['execution_count']}, "
            f"position_empty={comparison['position_empty_seen']}"
        )
        return comparison

    def _resolve_ws_close_fill(
        self,
        ws_compare: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        close_execution = ws_compare.get("latest_close_execution") if ws_compare else None
        if not isinstance(close_execution, dict):
            return None

        data = close_execution.get("data")
        if not isinstance(data, dict):
            return None

        price = self._coerce_positive_float(
            data.get("execPrice")
            or data.get("avgPrice")
        )
        if price is None:
            return None

        qty = self._coerce_positive_float(
            data.get("execQty")
            or data.get("closedSize")
            or data.get("cumExecQty")
        )
        return {
            "price": price,
            "qty": qty,
            "exec_id": close_execution.get("exec_id") or data.get("execId"),
            "order_id": close_execution.get("order_id") or data.get("orderId"),
            "order_link_id": close_execution.get("order_link_id") or data.get("orderLinkId"),
            "event_time": close_execution.get("event_time") or data.get("execTime"),
            "exec_type": data.get("execType"),
            "create_type": data.get("createType"),
            "order_type": data.get("orderType"),
            "stop_order_type": data.get("stopOrderType"),
            "reduce_only": data.get("reduceOnly"),
            "fee": self._coerce_optional_float(data.get("execFee")),
            "fee_rate": self._coerce_optional_float(data.get("feeRate")),
            "closed_pnl": self._coerce_optional_float(data.get("closedPnl")),
        }

    @staticmethod
    def _coerce_positive_float(value: Any) -> Optional[float]:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number <= 0:
            return None
        return number

    @staticmethod
    def _coerce_optional_float(value: Any) -> Optional[float]:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _exchange_event_data(event: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not event:
            return {}
        payload = event.get("raw_payload")
        if not isinstance(payload, dict):
            return {}
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def _summarize_exchange_event(
        self,
        event: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if not event:
            return None
        data = self._exchange_event_data(event)
        fields = [
            "symbol",
            "side",
            "orderId",
            "orderLinkId",
            "execId",
            "execType",
            "createType",
            "orderStatus",
            "orderType",
            "stopOrderType",
            "reduceOnly",
            "execPrice",
            "execQty",
            "execValue",
            "execFee",
            "feeRate",
            "closedSize",
            "closedPnl",
            "avgPrice",
            "cumExecQty",
            "leavesQty",
            "cancelType",
            "rejectReason",
            "size",
            "stopLoss",
            "updatedTime",
            "execTime",
        ]
        compact_data = {
            field: data.get(field)
            for field in fields
            if data.get(field) not in (None, "")
        }
        return {
            "timestamp": event.get("timestamp"),
            "topic": event.get("topic"),
            "event_type": event.get("event_type"),
            "event_id": event.get("event_id"),
            "order_id": event.get("order_id"),
            "order_link_id": event.get("order_link_id"),
            "exec_id": event.get("exec_id"),
            "creation_time": event.get("creation_time"),
            "event_time": event.get("event_time"),
            "data": compact_data,
        }

    def _is_position_empty_event(self, event: Dict[str, Any]) -> bool:
        if str(event.get("event_type") or "") == "POSITION_EMPTY":
            return True
        data = self._exchange_event_data(event)
        size = str(data.get("size") or "").strip()
        return size in {"", "0", "0.0"}

    def _handle_untracked_exchange_positions(
        self,
        *,
        exchange_positions: List[ExchangePositionModel],
        tracked_symbols: set,
        exchange_symbols: set,
    ) -> None:
        tracker = self.tracker
        adopt_external = getattr(tracker.trading_config, "adopt_external_positions", False)
        untracked_symbols = exchange_symbols - tracked_symbols

        if untracked_symbols and not adopt_external:
            logger.warning(
                f"⚠️ Borsada {len(untracked_symbols)} sahipsiz pozisyon tespit edildi: {untracked_symbols}. "
                "ADOPT_EXTERNAL_POSITIONS=False olduğu için yoksayılıyor (hibrit hesap koruması)."
            )
            self._mark_live_execution_unsafe(
                "external positions detected while ADOPT_EXTERNAL_POSITIONS=False: "
                + ", ".join(sorted(untracked_symbols))
            )
            return

        if not untracked_symbols or not adopt_external:
            return

        for symbol in untracked_symbols:
            pos = next((p for p in exchange_positions if p.symbol == symbol), None)
            if not pos:
                continue

            logger.warning(f"[{symbol}] Borsada 'sahipsiz' pozisyon bulundu. Sisteme dahil ediliyor...")
            try:
                direction = "long" if pos.side.lower() == "buy" else "short"
                entry_price = pos.avgPrice
                sl_price = pos.stopLoss if pos.stopLoss else entry_price * (0.9 if direction == "long" else 1.1)

                if entry_price <= 0:
                    logger.error(f"[{symbol}] Sahipsiz pozisyon için giriş fiyatı geçersiz, atlanıyor.")
                    continue

                position_qty = abs(float(pos.size)) if pos.size else 0.0
                adopted_timeframe = tracker.main_timeframe
                if tracker._data_loader:
                    test_candles = tracker._data_loader.get_candles(
                        symbol,
                        timeframe=tracker.main_timeframe,
                        limit=20,
                        enforce_min_bars=False,
                    )
                    if test_candles is None or len(test_candles) < 10:
                        logger.warning(
                            f"[{symbol}] Sahipsiz pozisyon için {tracker.main_timeframe} timeframe verisi "
                            "zayıf; yine de ana timeframe ile kayıt açılacak."
                        )

                new_signal = TrackedSignalModel(
                    signal_id=tracker.generate_signal_id(symbol, direction),
                    symbol=symbol,
                    timeframe=adopted_timeframe,
                    entry_time=utcnow(),
                    entry_price=entry_price,
                    direction=direction,
                    status="ACTIVE",
                    sl_price=sl_price,
                    initial_risk=abs(entry_price - sl_price),
                    is_breakeven=False,
                    qty=position_qty,
                )
                tracker.active_signals[new_signal.signal_id] = new_signal
                tracker.record_trade_event(
                    new_signal.signal_id,
                    "EXTERNAL_OPEN",
                    {
                        "reason": "untracked_position_adopted",
                        "size": pos.size,
                        "entry": entry_price,
                        "timeframe": adopted_timeframe,
                        "qty": position_qty,
                    },
                )
                logger.success(
                    f"[{symbol}] Sahipsiz pozisyon başarıyla evlat edinildi. "
                    f"Signal ID: {new_signal.signal_id}, Timeframe: {adopted_timeframe}, Qty: {position_qty}"
                )
            except Exception as exc:
                logger.error(f"[{symbol}] Sahipsiz pozisyon evlat edinilirken hata: {exc}")

    def _sync_common_positions(
        self,
        *,
        exchange_positions: List[ExchangePositionModel],
        tracked_symbols: set,
        exchange_symbols: set,
        current_prices: Optional[Dict[str, float]],
    ) -> None:
        tracker = self.tracker
        for symbol in tracked_symbols.intersection(exchange_symbols):
            signal_id, signal = next(
                (
                    (sid, sig)
                    for sid, sig in tracker.active_signals.items()
                    if sig.symbol == symbol
                ),
                (None, None),
            )
            pos = next((p for p in exchange_positions if p.symbol == symbol), None)
            if signal_id is None or not signal or not pos:
                continue

            if signal.status == "PENDING_ENTRY" and pos.size > 0:
                planned_entry_price = signal.entry_price
                avg_price = pos.avgPrice or signal.entry_price
                old_status = signal.status
                signal.status = "ACTIVE"
                signal.entry_price = avg_price
                signal.order_status = "Filled"
                signal.qty = pos.size
                tracker.record_trade_event(
                    signal_id,
                    "EXTERNAL_OPEN",
                    {
                        "old_status": old_status,
                        "size": pos.size,
                        "entry": avg_price,
                    },
                )
                if hasattr(tracker, "notify_entry_filled"):
                    tracker.notify_entry_filled(
                        signal,
                        avg_price,
                        source="exchange_reconcile",
                        planned_entry_price=planned_entry_price,
                    )
            elif signal.status == "ACTIVE" and pos.size > 0:
                old_order_status = str(getattr(signal, "order_status", "") or "")
                if old_order_status in ("", "New", "PartiallyFilled"):
                    planned_entry_price = signal.entry_price
                    avg_price = pos.avgPrice or signal.entry_price
                    signal.order_status = "Filled"
                    signal.entry_price = avg_price
                    signal.qty = pos.size
                    tracker.record_trade_event(
                        signal_id,
                        "ENTRY_FILL_NOTIFICATION_RECOVERED",
                        {
                            "old_order_status": old_order_status,
                            "size": pos.size,
                            "entry": avg_price,
                        },
                    )
                    if hasattr(tracker, "notify_entry_filled"):
                        tracker.notify_entry_filled(
                            signal,
                            avg_price,
                            source="exchange_reconcile_recovery",
                            planned_entry_price=planned_entry_price,
                        )

            pos_side = normalize_direction(pos.side)
            sig_dir = normalize_direction(signal.direction)
            if (sig_dir == "long" and pos_side == "short") or (sig_dir == "short" and pos_side == "long"):
                price = (current_prices.get(symbol) if current_prices else None) or signal.entry_price
                tracker.record_trade_event(
                    signal_id,
                    "EXTERNAL_REVERSE",
                    {"price": price, "pos_side": pos_side},
                )
                tracker._handle_trade_completion(signal, price)
                tracker.active_signals.pop(signal_id, None)
                continue

            exchange_sl = pos.stopLoss
            if exchange_sl and not tracker._prices_equivalent(symbol, signal.sl_price, exchange_sl):
                if not signal.is_breakeven:
                    if not tracker._should_throttle_event(symbol, "SL_UPDATE"):
                        old_sl = signal.sl_price
                        signal.sl_price = exchange_sl
                        tracker.record_trade_event(
                            signal_id,
                            "SL_UPDATE",
                            {
                                "old_sl": old_sl,
                                "new_sl": exchange_sl,
                                "reason": "Exchange SL sync",
                            },
                        )
                        tracker._mark_event(symbol, "SL_UPDATE")
                        logger.info(f"[{symbol}] SL, borsa ile senkronize edildi: {old_sl} -> {exchange_sl}")
                else:
                    logger.warning(
                        f"[{symbol}] Pozisyon BE modunda olduğu için borsa SL senkronizasyonu atlandı "
                        f"(Borsa: {exchange_sl}, Bot: {signal.sl_price})."
                    )
