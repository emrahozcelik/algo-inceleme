import time
import random
import pandas as pd
from loguru import logger
from typing import Optional, Dict, Any
from decimal import Decimal, ROUND_HALF_UP


def round_price_to_tick(price: float, tick: float) -> float:
    """Fiyatı, ondalık sayı hassasiyetini koruyarak verilen tick boyutuna yuvarlar."""
    if tick is None or tick <= 0:
        return price
    try:
        price_decimal = Decimal(str(price))
        tick_decimal = Decimal(str(tick))
        rounded = (price_decimal / tick_decimal).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * tick_decimal
        return float(rounded)
    except Exception:
        # Hata durumunda, basit float yuvarlamasına geri dön
        return round(price / tick) * tick


def _extract_response_payload(result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Bybit sonuç sözleşmesinden güvenli response payload'ını döndürür."""
    if not isinstance(result, dict):
        return {}
    response = result.get("response")
    return response if isinstance(response, dict) else {}


def _coerce_int(value: Any, default: int) -> int:
    """Nullable config değerlerini int'e güvenli çevirir."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

from bybit_client import BybitClient, CopyTradeManager
from stats_tracker import StatsTracker
from schemas import FinalSignalModel, TradingConfig
from exceptions import ConfigurationError
from data_loader import DataLoader
from live_execution_guard import LiveExecutionGuard
from order_contracts import ExecutionPreflightContext, OrderPlan
from order_lifecycle_service import OrderLifecycleService
from risk_service import RiskService
from signal_gate import SignalGate
from trade_planner import TradePlanner
from utils import (
    ensure_aware_utc,
    format_price_standard,
    get_profit_ratchet_levels,
    normalize_direction_upper,
    resolve_mss_stop_level,
    select_profit_ratchet_target,
)

class TradeExecutor:
    """
    Sinyalleri alır, pozisyon büyüklüğünü hesaplar ve API üzerinden işlem yapar.
    Yeni risk yönetimi ve işlem limiti kurallarını uygular.

    SSoT: ATRService ve DecisionEngine ile entegre, merkezi risk hesaplaması.
    Copy Trade: CopyTradeManager ile follower hesaplara işlem kopyalama.
    """
    MAKER_EXIT_STATE_KEY = "__active_maker_exits"
    INSUFFICIENT_AVAILABLE_BALANCE_RET_CODES = {110007}
    ENTRY_MARGIN_BUFFER_MULTIPLIER = 1.05

    def __init__(self, bybit_client: BybitClient, stats_tracker: StatsTracker,
                 trading_config: Optional[TradingConfig] = None,
                 data_loader: Optional[DataLoader] = None,
                 signal_gate: Optional[SignalGate] = None,
                 copy_trade_manager: Optional[CopyTradeManager] = None):
        """
        TradeExecutor'ı başlatır ve .env'den ayarları okur.
        
        Args:
            bybit_client: Master hesap için BybitClient
            stats_tracker: Sinyal takip modülü
            trading_config: Trading konfigürasyonu
            data_loader: Mum verisi erişim modülü (DI)
            signal_gate: Sinyal/trade kabul kapısı (DI)
            copy_trade_manager: Copy trade yöneticisi (opsiyonel, DI)
        """
        self.bybit_client = bybit_client
        self.stats_tracker = stats_tracker
        if data_loader is None:
            raise ValueError("TradeExecutor için DataLoader dependency sağlanmalıdır.")
        self._data_loader = data_loader
        self.signal_gate = signal_gate or SignalGate(stats_tracker=stats_tracker)
        self.copy_trade_manager = copy_trade_manager

        # Maker-exit tracking (symbol-based, tek pozisyon mantığı)
        # Key: symbol → Value: {order_id, exit_type, qty, price, timestamp, orig_qty}
        self.active_maker_exits: Dict[str, Dict[str, Any]] = {}
        
        # SSoT: Maker-exit runtime ayarları TradingConfig üzerinden gelir.
        config = trading_config or TradingConfig()
        self.trading_config: TradingConfig = config
        self.maker_exit_update_interval_ms = int(
            getattr(config, "maker_exit_update_interval_ms", 500) or 0
        )
        self.maker_exit_max_retries = int(
            getattr(config, "maker_exit_max_retries", 3) or 0
        )
        self.paper_maker_exit_fill_policy = str(
            getattr(
                config,
                "paper_maker_exit_fill_policy",
                "immediate",
            )
            or "immediate"
        ).strip().lower()
        self.paper_maker_exit_fill_delay_seconds = max(
            0,
            int(
                getattr(
                    config,
                    "paper_maker_exit_fill_delay_seconds",
                    0,
                )
                or 0
            ),
        )
        self._paper_manual_maker_exit_summary_interval_seconds = 60.0
        self._last_paper_manual_maker_exit_summary_at = 0.0
        self._api_key_expired_alert_cooldown_seconds = 15 * 60
        self._last_api_key_expired_alert_ts = 0.0
        
        # ===== PERFORMANS OPTİMİZASYONU: Cache yapıları =====
        # ATR cache: Her sembol için son hesaplanan ATR ve mum timestamp'i
        # Key: symbol → Value: {atr: float, last_candle_ts: pd.Timestamp, timeframe: str}
        self._atr_cache: Dict[str, Dict[str, Any]] = {}
        
        # Pozisyon cache: reconcile_with_exchange'den gelen pozisyon bilgileri
        # Key: symbol → Value: {size: float, side: str, last_update_ts: float}
        self._position_cache: Dict[str, Dict[str, Any]] = {}
        
        # Maker-exit retry state: PostOnly reject durumunda state'li retry
        # Key: symbol → Value: {retry_count: int, last_price: float, exit_type: str}
        self._maker_exit_retry_state: Dict[str, Dict[str, Any]] = {}

        # SSoT: TradingConfig'ten çalışma zamanı risk/işlem parametreleri
        self.risk_percentage = float(getattr(config, 'risk_percentage_per_trade', 0.0))
        self.risk_per_trade_usd = float(getattr(config, 'risk_per_trade_usd', 0.0))
        self.max_concurrent_trades = _coerce_int(
            getattr(config, 'max_concurrent_trades', None),
            1,
        )
        self.execution_enabled = bool(getattr(config, 'trade_execution_enabled', False))
        self.slippage_pct = float(getattr(config, 'slippage_pct', 0.0005))
        self.leverage = _coerce_int(getattr(config, 'leverage', None), 10)
        self.min_sl_distance_pct = float(getattr(config, 'min_sl_distance_pct', 0.5))
        self.max_notional_multiplier = float(getattr(config, 'max_notional_multiplier', 0.5))
        self.risk_service = RiskService(config)
        self.trade_planner = TradePlanner(
            trading_config=config,
            bybit_client=bybit_client,
            risk_service=self.risk_service,
            limit_price_provider=self._get_smart_limit_price,
            market_price_provider=self._get_smart_entry_price,
            stop_loss_provider=self._determine_initial_stop_loss,
        )
        self.live_execution_guard = LiveExecutionGuard(config)
        self.order_lifecycle_service = OrderLifecycleService(bybit_client)

        if self.execution_enabled:
            logger.warning(f"!!! TİCARET MODÜLÜ AKTİF. Maksimum {self.max_concurrent_trades} işlem açılacak. Risk Modeli: {'Yüzdesel' if self.risk_percentage > 0 else 'Sabit USD'}. !!!")
        else:
            logger.info("Ticaret modülü kapalı. Sadece sinyal takibi yapılacak.")

        self._validate_config()
        self._restore_persisted_maker_exit_state()
        self._maker_exit_open_order_recovery_done = False

    @staticmethod
    def _is_api_key_expired_error(error: Optional[Dict[str, Any]]) -> bool:
        """Bybit kimlik hatasını bakiye hata sözleşmesinden tespit eder."""
        if not isinstance(error, dict):
            return False

        ret_code = error.get("retCode")
        ret_msg = str(error.get("retMsg") or "").lower()
        return str(ret_code) == "33004" or "api key has expired" in ret_msg

    @classmethod
    def _is_insufficient_available_balance_error(
        cls,
        ret_code: Any,
        ret_msg: Any,
    ) -> bool:
        """Bybit available balance yetersizliğini ayırt eder."""
        try:
            if int(ret_code) in cls.INSUFFICIENT_AVAILABLE_BALANCE_RET_CODES:
                return True
        except (TypeError, ValueError):
            pass

        msg = str(ret_msg or "").lower()
        return "not enough" in msg and "new order" in msg

    def _required_entry_margin(self, notional: float) -> float:
        """Entry emri için yaklaşık başlangıç marjinini döndürür."""
        leverage = max(float(self.leverage or 1), 1.0)
        return (
            (float(notional or 0.0) / leverage)
            * self.ENTRY_MARGIN_BUFFER_MULTIPLIER
        )

    def _get_wallet_balance_snapshot(self) -> Optional[Dict[str, Optional[float]]]:
        """BybitClient snapshot metodunu kullanır, eski istemciyle geriye uyumlu kalır."""
        if hasattr(self.bybit_client, "get_wallet_balance_snapshot"):
            return self.bybit_client.get_wallet_balance_snapshot()

        wallet_balance = self.bybit_client.get_wallet_balance()
        if wallet_balance is None:
            return None
        return {
            "wallet_balance": wallet_balance,
            "available_balance": None,
        }

    def _reject_entry_for_margin(
        self,
        *,
        signal_id: str,
        symbol: str,
        order_plan: OrderPlan,
        reason: str,
        ret_code: Optional[Any] = None,
        available_balance: Optional[float] = None,
    ) -> None:
        """Marjin yetersizliğinde sinyali pozisyon açılmadan missed tamamlar."""
        required_margin = self._required_entry_margin(order_plan.estimated_notional)
        details = {
            "order_type": order_plan.order_type,
            "plan": order_plan.snapshot(),
            "available_balance": available_balance,
            "required_margin": required_margin,
        }
        logger.warning(
            f"[{symbol}] Entry emri marjin yetersizliği nedeniyle açılmadı: "
            f"available={available_balance}, required≈{required_margin:.4f}, "
            f"reason={reason}"
        )
        self.stats_tracker.mark_signal_as_missed_entry_margin(
            signal_id,
            reason=reason,
            ret_code=ret_code,
            details=details,
        )

    def _has_enough_available_balance(
        self,
        order_plan: OrderPlan,
        available_balance: Optional[float],
    ) -> bool:
        """Available balance yoksa preflight'i engellemez, retCode fallback çalışır."""
        if available_balance is None:
            return True
        return float(available_balance) >= self._required_entry_margin(
            order_plan.estimated_notional
        )

    def _send_api_key_expired_alert(
        self,
        symbol: str,
        error: Optional[Dict[str, Any]],
    ) -> None:
        """API key süresi dolduğunda Telegram'a kritik uyarı gönderir."""
        if not self._is_api_key_expired_error(error):
            return

        now_ts = time.time()
        elapsed = now_ts - self._last_api_key_expired_alert_ts
        if elapsed < self._api_key_expired_alert_cooldown_seconds:
            logger.warning(
                f"[{symbol}] API key expired alarmı cooldown nedeniyle "
                f"tekrar gönderilmedi ({elapsed:.0f}s)."
            )
            return

        alert_manager = getattr(self.stats_tracker, "alert_manager", None)
        if alert_manager is None:
            logger.warning(f"[{symbol}] API key expired alarmı için AlertManager yok.")
            return

        ret_code = error.get("retCode") if isinstance(error, dict) else "N/A"
        ret_msg = error.get("retMsg") if isinstance(error, dict) else "N/A"
        message = (
            "🚨 **BYBIT API KEY SÜRESİ DOLDU**\n\n"
            f"Sembol: `{symbol}`\n"
            f"Hata Kodu: `{ret_code}`\n"
            f"Mesaj: `{ret_msg}`\n\n"
            "Canlı emir gönderimi durdu. Bybit API anahtarını yenileyip "
            ".env içindeki API bilgilerini güncelleyin."
        )

        if alert_manager.send_alert(message, "critical_api_key_expired"):
            self._last_api_key_expired_alert_ts = now_ts

    def _record_signal(self, signal: FinalSignalModel, discard_reason: Optional[str] = None) -> Optional[str]:
        """SignalGate duplicate kararından sonra StatsTracker kaydı yapar."""
        gate_decision = self.signal_gate.reserve_signal_pattern(signal)
        if not gate_decision.accepted:
            self.stats_tracker.record_trade_event(
                "",
                "SIGNAL_GATE_REJECTED",
                {
                    "symbol": signal.symbol,
                    "reason": gate_decision.reason,
                    "message": gate_decision.message,
                    "stage": "duplicate_pattern",
                },
            )
            logger.info(gate_decision.message)
            return None
        return self.stats_tracker.record_signal(
            signal,
            discard_reason=discard_reason,
            duplicate_guard_reserved=True,
        )

    def _build_execution_preflight_context(
        self,
        *,
        signal_id: str,
        order_plan: OrderPlan,
    ) -> ExecutionPreflightContext:
        active_signals = {
            sid: sig
            for sid, sig in self.stats_tracker.active_signals.items()
            if sid != signal_id
        }
        current_exposure = 0.0
        for tracked_signal in active_signals.values():
            try:
                qty = float(getattr(tracked_signal, "qty", 0.0) or 0.0)
                entry_price = float(getattr(tracked_signal, "entry_price", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if qty > 0 and entry_price > 0:
                current_exposure += qty * entry_price

        max_concurrent = int(self.max_concurrent_trades or 0)
        max_total_exposure = (
            order_plan.max_notional * max_concurrent
            if max_concurrent > 0
            else order_plan.max_notional
        )
        unsafe_reasons = tuple(
            self.stats_tracker.get_live_execution_unsafe_reasons()
            if hasattr(self.stats_tracker, "get_live_execution_unsafe_reasons")
            else []
        )
        return ExecutionPreflightContext(
            active_trade_count=len(active_signals),
            max_concurrent_trades=max_concurrent,
            current_exposure_notional=current_exposure,
            max_total_exposure_notional=max_total_exposure,
            live_execution_unsafe=bool(
                getattr(self.stats_tracker, "live_execution_unsafe", False)
            ),
            unsafe_reasons=unsafe_reasons,
        )

    def _compute_directional_r(self, signal_summary: Dict[str, Any], current_price: float) -> float:
        """İşlem yönüne göre anlık R değerini hesaplar."""
        try:
            initial_risk = float(signal_summary.get('initial_risk', 0))
            if initial_risk <= 0:
                return 0.0
            
            direction = normalize_direction_upper(signal_summary.get('direction', ''))
            entry_price = float(signal_summary.get('entry_price', 0))

            if direction == 'LONG':
                return (current_price - entry_price) / initial_risk
            elif direction == 'SHORT':
                return (entry_price - current_price) / initial_risk
            return 0.0
        except Exception:
            return 0.0

    def apply_profit_management(self, signal_id: str):
        """
        Bir sinyal için merkezi Breakeven ve High R Profit Ratchet mantığını uygular.
        Bu fonksiyon, ana döngü tarafından her aktif sinyal için çağrılır.
        
        GUARD: PENDING_ENTRY durumundaki sinyaller için çalışmaz (henüz pozisyon yok).
        """
        try:
            signal_summary = self.stats_tracker.get_tracked_signal_summary(signal_id)
            if not signal_summary:
                logger.debug(f"[{signal_id}] Profit management atlandı: signal_summary bulunamadı")
                return
            
            symbol = signal_summary['symbol']
            
            # GUARD: PENDING_ENTRY durumundaki sinyaller için profit management yapma
            status = signal_summary.get('status', '')
            if status == 'PENDING_ENTRY':
                logger.debug(f"[{symbol}] Profit management atlandı: PENDING_ENTRY durumunda")
                return
            
            # Canlı modda: Borsada gerçek pozisyon var mı kontrol et
            if self.execution_enabled:
                position = self.bybit_client.get_position(symbol)
                if not position or float(position.get('size', 0)) <= 0:
                    logger.debug(f"[{symbol}] Profit management atlandı: Borsada pozisyon bulunamadı")
                    return

            # --- Gerekli verileri al ---
            cfg = self.trading_config.risk_management
            if not getattr(cfg, 'enabled', True):
                logger.debug(f"[{symbol}] Profit management atlandı: risk management devre dışı")
                return

            breakeven_enabled = bool(getattr(cfg, 'breakeven_enabled', True))
            is_breakeven = signal_summary.get('is_breakeven', False)
            ratchet_levels = get_profit_ratchet_levels(cfg)
            super_r_threshold = ratchet_levels[-1][2] if ratchet_levels else float(getattr(cfg, 'super_r_threshold', 4.0))

            # Güncel fiyatı al
            current_price = self.bybit_client.get_current_price(symbol)
            if not current_price:
                logger.debug(f"[{symbol}] Profit management atlandı: Güncel fiyat alınamadı")
                return

            # Anlık R değerini hesapla
            directional_r = self._compute_directional_r(signal_summary, current_price)
            logger.debug(f"[{symbol}] Profit management: R={directional_r:.2f}, BE={is_breakeven}, Price={current_price}")

            # --- 1) Breakeven Kuralı ---
            if breakeven_enabled and not is_breakeven and directional_r >= cfg.be_trigger_r:
                logger.info(f"[{symbol}] BREAKEVEN tetiklendi: R={directional_r:.2f} >= {cfg.be_trigger_r}")
                
                # Ücretleri ve kaymayı içeren yeni SL'yi hesapla
                new_sl = self.stats_tracker._compute_fee_inclusive_breakeven_sl(
                    self.stats_tracker.active_signals[signal_id]
                )
                # Yönle yuvarla (long: yukarı, short: aşağı)
                new_sl_rounded = self.bybit_client.round_price(symbol, new_sl, direction=signal_summary['direction'])
                if new_sl_rounded is None:
                    logger.warning(f"[{symbol}] BE için yuvarlanmış SL üretilemedi, kural atlandı.")
                    return

                # Paper trade modunda borsaya istek gönderme
                update_result = None
                if self.execution_enabled:
                    update_result = self.bybit_client.set_trading_stop(symbol=symbol, stop_loss=new_sl_rounded)
                    
                    # === COPY TRADE: BE SL güncellemesini follower'lara kopyala ===
                    if self.copy_trade_manager and self.copy_trade_manager.is_enabled:
                        try:
                            copy_results = self.copy_trade_manager.copy_set_trading_stop(
                                symbol=symbol,
                                stop_loss=new_sl_rounded
                            )
                            success_count = sum(1 for r in copy_results if r.get('status') == 'success')
                            logger.info(f"[{symbol}] 🔄 COPY BE: {success_count}/{len(copy_results)} follower güncellendi")
                        except Exception as copy_err:
                            logger.error(f"[{symbol}] Copy BE hatası: {copy_err}")
                    # === COPY TRADE SONU ===
                else:
                    # Paper trade: simüle et
                    update_result = {'status': 'success', 'response': {'retCode': 0}}
                    logger.info(f"[{symbol}] 📝 PAPER TRADE: BE simüle edildi, SL={new_sl_rounded}")

                if update_result and update_result.get('status') == 'success':
                    # 0 veya 34040 (not modified) için BE’yi işaretle
                    self.stats_tracker.mark_signal_as_breakeven(signal_id, new_sl_rounded, current_price)
                    is_breakeven = True
                    signal = self.stats_tracker.active_signals.get(signal_id)
                    if signal:
                        peak_r = float(getattr(signal, 'peak_r_after_be', 0.0) or 0.0)
                        signal.peak_r_after_be = max(peak_r, directional_r)
                    response_payload = _extract_response_payload(update_result)
                    logger.success(
                        f"[{symbol}] BE kuralı uygulandı "
                        f"(retCode={response_payload.get('retCode', 0)}). "
                        f"SL {new_sl_rounded} seviyesinde."
                    )
                    
                    if cfg.be_maker_exit_enabled:
                        logger.warning(
                            f"[{symbol}] BE_MAKER_EXIT_ENABLED yok sayıldı: "
                            "BE sadece stop-loss günceller; partial/ratchet için pozisyon açık bırakılır."
                        )
                    
                    if self.stats_tracker.alert_manager:
                        self.stats_tracker.alert_manager.send_breakeven_alert(
                            symbol=symbol, direction=signal_summary['direction'], new_sl_price=new_sl_rounded
                        )
                else:
                    # Eski sürümlerde 34040 'error' dönebilir; yine de BE’yi senkronla
                    resp = _extract_response_payload(update_result)
                    if resp.get('retCode') == 34040:
                        pos = self.bybit_client.get_position(symbol)
                        ex_sl = float(pos.get('stopLoss', 0)) if pos and pos.get('stopLoss') else None
                        effective_sl = (
                            self.bybit_client.round_price(
                                symbol,
                                ex_sl,
                                direction=signal_summary['direction'],
                            )
                            if ex_sl
                            else new_sl_rounded
                        )
                        if effective_sl is None:
                            effective_sl = new_sl_rounded
                        self.stats_tracker.mark_signal_as_breakeven(signal_id, effective_sl, current_price)
                        is_breakeven = True
                        signal = self.stats_tracker.active_signals.get(signal_id)
                        if signal:
                            peak_r = float(getattr(signal, 'peak_r_after_be', 0.0) or 0.0)
                            signal.peak_r_after_be = max(peak_r, directional_r)
                        logger.info(f"[{symbol}] BE kuralı (not modified) — mevcut SL zaten {effective_sl}. BE durumu işaretlendi.")
                        
                        if cfg.be_maker_exit_enabled:
                            logger.warning(
                                f"[{symbol}] BE_MAKER_EXIT_ENABLED yok sayıldı: "
                                "BE sadece stop-loss günceller; partial/ratchet için pozisyon açık bırakılır."
                            )
                        
                        if self.stats_tracker.alert_manager:
                            self.stats_tracker.alert_manager.send_breakeven_alert(
                                symbol=symbol, direction=signal_summary['direction'], new_sl_price=effective_sl
                            )
                    else:
                        logger.error(f"[{symbol}] BE için SL güncellemesi başarısız: {update_result}")

            # ================================================================
            # --- 2) KISMİ KAR ALMA (Partial Profit) ---
            # ================================================================
            # BE'den sonra fiyat GERİ ÇEKİLDİĞİNDE pozisyonun bir kısmını kapat
            # Mantık: BE tetiklendikten sonra fiyat peak'ten geri çekilip
            # PARTIAL_PROFIT_AFTER_BE_R seviyesine düştüğünde %50 kapat
            # Örnek: BE 0.9R'da tetiklendi, fiyat 1.2R'a çıktı, sonra 0.5R'a düştü → %50 kapat
            
            is_partial_profit_hit = signal_summary.get('is_partial_profit_hit', False)
            partial_profit_enabled = getattr(cfg, 'partial_profit_enabled', True)
            
            if partial_profit_enabled and is_breakeven and not is_partial_profit_hit:
                partial_profit_after_be_r = float(getattr(cfg, 'partial_profit_after_be_r', 0.5))
                partial_profit_fraction = float(getattr(cfg, 'partial_profit_fraction', 0.5))
                
                # Peak R değerini takip et (sinyal üzerinde saklanır)
                signal = self.stats_tracker.active_signals.get(signal_id)
                if signal:
                    # Peak R değerini güncelle (None kontrolü ile)
                    current_peak_r = getattr(signal, 'peak_r_after_be', None)
                    if current_peak_r is None:
                        current_peak_r = 0.0
                    
                    if directional_r > current_peak_r:
                        signal.peak_r_after_be = directional_r
                        current_peak_r = directional_r
                    
                    # Kısmi kar alma koşulu: 
                    # 1. Peak R, BE trigger'dan yüksek olmalı (fiyat ilerlemiş olmalı)
                    # 2. Şu anki R, peak'ten geri çekilmiş olmalı
                    # 3. Şu anki R, partial_profit_after_be_r seviyesine düşmüş olmalı
                    be_trigger_r = float(getattr(cfg, 'be_trigger_r', 0.9))
                    
                    # Geri çekilme kontrolü: Peak en az BE trigger kadar olmalı ve 
                    # şu anki R, partial_profit seviyesine düşmüş olmalı
                    has_peaked = current_peak_r >= be_trigger_r
                    has_pulled_back = directional_r <= partial_profit_after_be_r
                    
                    if has_peaked and has_pulled_back:
                        logger.info(f"[{symbol}] KISMİ KAR ALMA tetiklendi: Peak R={current_peak_r:.2f}, Şu anki R={directional_r:.2f} <= {partial_profit_after_be_r}")
                        if self.execution_enabled:
                            # Maker-exit ile kapat (market yerine)
                            success = self._place_or_update_maker_exit(
                                signal_id,
                                signal_summary,
                                exit_type='PARTIAL',
                                qty=None  # Qty hesabı _place_or_update_maker_exit içinde yapılacak (fraction ile)
                            )
                            
                            if success:
                                # PENDING state (fill olunca gerçek state güncellenecek)
                                # Event kaydet
                                self.stats_tracker.record_trade_event(
                                    signal_id,
                                    "PARTIAL_PROFIT_PENDING",
                                    {
                                        "peak_r": current_peak_r,
                                        "exit_r": directional_r,
                                        "fraction": partial_profit_fraction
                                    }
                                )
                                
                                logger.info(f"[{symbol}] Kısmi kar alma maker-exit açıldı (pending fill)")
                        else:
                            # Paper mod: rastgele fill yerine deterministik ve anlık partial uygulama
                            self.stats_tracker.mark_signal_as_pp_hit(signal_id, current_price)
                            self.stats_tracker.record_trade_event(
                                signal_id,
                                "PARTIAL_PROFIT_TAKEN",
                                {
                                    "price": current_price,
                                    "peak_r": current_peak_r,
                                    "exit_r": directional_r,
                                    "fraction": partial_profit_fraction
                                }
                            )
                            logger.info(f"[{symbol}] 📝 PAPER: Kısmi kar alma uygulandı @ {current_price}")
            # ================================================================

            # ================================================================
            # --- 3) YÜKSEK R KORUMASI (Profit Ratchet / Spike Guard) ---
            # ================================================================
            # Amaç: Fiyat aniden yüksek R seviyelerine çıkarsa, ATR'yi beklemeden
            # stopu agresif bir şekilde yukarı çek (Karı kilitle).
            # 7 Seviyeli Sistem: 1.5R→1.0R, 2R→1.5R, 2.5R→2.0R, 3R→2.5R,
            #                    3.5R→3.0R, 4R→3.5R, SUPER seviyesinde extra lock
            
            level_name, _, target_lock_r = select_profit_ratchet_target(directional_r, cfg)
            if is_breakeven and level_name and target_lock_r is not None:
                # Bu R değerine denk gelen fiyatı hesapla
                entry_price = float(signal_summary['entry_price'])
                initial_risk = float(signal_summary['initial_risk'])
                
                # KULLANICI MÜDAHALESİ KORUMASI: Güncel SL'yi signal'den al (snapshot değil)
                signal = self.stats_tracker.active_signals.get(signal_id)
                if not signal:
                    return
                current_sl = float(signal.sl_price)
                
                if normalize_direction_upper(signal_summary['direction']) == 'LONG':
                    # Entry + (Risk * Lock_R)
                    candidate_sl = entry_price + (initial_risk * target_lock_r)
                    # Mevcut SL'den daha yukarıdaysa güncelle
                    if candidate_sl > current_sl:
                        self._update_sl_hard(signal_id, signal_summary, candidate_sl, f"High R Lock {level_name} ({directional_r:.2f}R→{target_lock_r}R)")
                else: # SHORT
                    # Entry - (Risk * Lock_R)
                    candidate_sl = entry_price - (initial_risk * target_lock_r)
                    # Mevcut SL'den daha aşağıdaysa güncelle
                    if candidate_sl < current_sl:
                        self._update_sl_hard(signal_id, signal_summary, candidate_sl, f"High R Lock {level_name} ({directional_r:.2f}R→{target_lock_r}R)")
            # ================================================================

            # --- 4) ATR Trailing Stop Kuralı ---
            # BE'den sonra ATR trailing aktif olur
            # 
            # SIRAYLI ÇALIŞMA MANTIĞI:
            # - 0.9R - 1.5R: Sadece BE (ATR beklemede)
            # - 1.5R - SUPER_R_THRESHOLD: Sadece High-R Lock (ATR kapalı, lock seviyeleri çalışır)
            # - SUPER_R_THRESHOLD+: High-R Lock son seviyeyi kilitler, ardından ATR devreye girer
            # 
            # Örnek: 9R'a çıktı → High-R Lock SL'yi 3.5R'a kilitledi (4R threshold'da)
            #        → Şimdi ATR trailing devreye girer, fiyat 12R'a çıkarsa SL'yi daha da yukarı çeker
            # 
            # KULLANICI MÜDAHALESİ KORUMASI:
            # - ATR trailing içinde borsa SL kontrolü var
            # - Kullanıcı manuel SL iyileştirdiyse ona saygı duyulur
            if is_breakeven and cfg.atr_trailing_enabled and directional_r >= super_r_threshold:
                self._apply_atr_trailing_stop(signal_id, signal_summary, current_price, directional_r)

        except Exception as e:
            logger.error(f"[{signal_id}] Kâr yönetimi uygulanırken hata: {e}", exc_info=True)

    def _update_sl_hard(self, signal_id: str, signal_summary: Dict[str, Any], new_sl_raw: float, reason: str):
        """Yardımcı fonksiyon: Stop Loss'u doğrudan belirtilen fiyata günceller (paper trade uyumlu)."""
        from utils import format_price_standard
        
        symbol = signal_summary['symbol']
        direction = signal_summary['direction']
        direction_upper = normalize_direction_upper(direction)

        signal = self.stats_tracker.active_signals.get(signal_id)
        if not signal:
            logger.debug(f"[{symbol}] SL hard update atlandı: aktif sinyal bulunamadı ({signal_id})")
            return
        old_sl = float(getattr(signal, 'sl_price', 0.0) or 0.0)
        if old_sl <= 0:
            logger.debug(f"[{symbol}] SL hard update atlandı: mevcut SL geçersiz ({old_sl})")
            return
        
        # Fiyatı yuvarla
        new_sl = self.bybit_client.round_price(symbol, new_sl_raw, direction=direction)
        if new_sl is None:
            return

        try:
            new_sl = float(new_sl)
        except (TypeError, ValueError):
            logger.debug(f"[{symbol}] SL hard update atlandı: yeni SL sayısal değil ({new_sl})")
            return

        # Tick-size açısından eşitse güncelleme/mesaj gönderme (spam önleme)
        if self.stats_tracker._prices_equivalent(symbol, old_sl, new_sl):
            logger.debug(
                f"[{symbol}] {reason}: yeni SL mevcut SL ile eşdeğer "
                f"({format_price_standard(old_sl)}), güncelleme atlandı"
            )
            return

        # Monotonik kural: LONG'da SL düşmez, SHORT'ta SL yükselmez
        if direction_upper == 'LONG' and new_sl <= old_sl:
            logger.debug(
                f"[{symbol}] {reason}: LONG için gerileyen/eşit SL engellendi "
                f"({format_price_standard(old_sl)} -> {format_price_standard(new_sl)})"
            )
            return
        if direction_upper == 'SHORT' and new_sl >= old_sl:
            logger.debug(
                f"[{symbol}] {reason}: SHORT için gerileyen/eşit SL engellendi "
                f"({format_price_standard(old_sl)} -> {format_price_standard(new_sl)})"
            )
            return
        
        # Paper trade modunda borsaya istek gönderme
        update_result = None
        if self.execution_enabled:
            update_result = self.bybit_client.set_trading_stop(symbol=symbol, stop_loss=new_sl)
            
            # === COPY TRADE: SL güncellemesini follower'lara kopyala ===
            if self.copy_trade_manager and self.copy_trade_manager.is_enabled:
                try:
                    copy_results = self.copy_trade_manager.copy_set_trading_stop(
                        symbol=symbol,
                        stop_loss=new_sl
                    )
                    success_count = sum(1 for r in copy_results if r.get('status') == 'success')
                    logger.debug(f"[{symbol}] 🔄 COPY SL: {success_count}/{len(copy_results)} follower güncellendi")
                except Exception as copy_err:
                    logger.error(f"[{symbol}] Copy SL hatası: {copy_err}")
            # === COPY TRADE SONU ===
        else:
            # Paper trade: simüle et
            update_result = {'status': 'success', 'response': {'retCode': 0}}
            logger.info(f"[{symbol}] 📝 PAPER TRADE: SL güncelleme simüle edildi ({reason}), SL={new_sl}")
        
        if update_result and update_result.get('status') == 'success':
            # Local state güncelle
            self.stats_tracker.active_signals[signal_id].sl_price = new_sl
            
            logger.success(f"🔒 {reason}: {symbol} SL güncellendi {format_price_standard(old_sl)} -> {format_price_standard(new_sl)}")
            
            # Kayıtlar
            self.stats_tracker.record_trade_event(
                signal_id, "SL_UPDATE", 
                {"old_sl": old_sl, "new_sl": new_sl, "reason": reason}
            )
            
            # Dosyaya yaz
            self.stats_tracker._update_signals_csv()
            self.stats_tracker._save_positions_state()
            
            # Telegram bildirimi (Alert Manager varsa) - Throttle ile spam önleme
            if self.stats_tracker.alert_manager:
                if not self.stats_tracker._should_throttle_event(symbol, "SL_UPDATE_TELEGRAM"):
                    self.stats_tracker.alert_manager.send_sl_update_alert(
                        symbol=symbol, direction=direction, old_sl=old_sl, new_sl=new_sl, reason=reason
                    )
                    self.stats_tracker._mark_event(symbol, "SL_UPDATE_TELEGRAM")
                else:
                    logger.debug(f"[{symbol}] {reason} Telegram bildirimi throttled (son 3 dakika içinde gönderildi)")

    def _apply_atr_trailing_stop(self, signal_id: str, signal_summary: Dict[str, Any], current_price: float, directional_r: float):
        """
        ATR tabanlı trailing stop mekanizmasını uygular.
        BE'den sonra aktif olur ve fiyat yeni zirvelere ulaştıkça SL'yi sıkılaştırır.
        
        KULLANICI MÜDAHALESİ KORUMASI:
        - Kullanıcı borsadan manuel SL güncellemesi yaparsa, ATR trailing bunu bozmaz
        - Sadece ATR hesaplanan SL, mevcut SL'den daha iyi (kar koruyucu) ise günceller
        - High R Lock devreye girince (directional_r >= high_r_threshold) bu fonksiyon çağrılmaz
        
        PERFORMANS OPTİMİZASYONU:
        - ATR sadece yeni mum kapandığında hesaplanır (aynı mum içinde cache kullanılır)
        - Bu, her döngüde get_candles() çağrısını önler (20 sn → ~5 sn kazanç)
        """
        try:
            cfg = self.trading_config.risk_management
            symbol = signal_summary['symbol']
            direction = signal_summary['direction']
            timeframe = signal_summary['timeframe']
            
            # ===== PERFORMANS OPTİMİZASYONU: ATR Cache =====
            # Yeni mum kapanışını kontrol et - sadece yeni mumda ATR hesapla
            cache_entry = self._atr_cache.get(symbol)
            needs_recalc = True
            atr = None
            
            if cache_entry:
                # Cache'de var - aynı timeframe mi?
                cached_tf = cache_entry.get('timeframe')
                cached_ts = cache_entry.get('last_candle_ts')
                
                if cached_tf == timeframe and cached_ts:
                    # GÜVENLE KONTROL: Minimum veri gereksinimi olmadan timestamp kontrolü
                    # Son mum timestamp'ini al (enforce_min_bars=False ile güvenli)
                    try:
                        candles_check = self._data_loader.get_candles(
                            symbol, 
                            timeframe=timeframe, 
                            limit=5,  # 2 yerine 5 (daha güvenli)
                            enforce_min_bars=False  # Minimum bar kontrolünü devre dışı bırak
                        )
                        if candles_check is not None and not candles_check.empty:
                            latest_ts = candles_check.iloc[-1]['timestamp']
                            
                            # Aynı mum içindeysek cache'i kullan
                            if latest_ts == cached_ts:
                                atr = cache_entry.get('atr')
                                needs_recalc = False
                                logger.debug(f"[{symbol}] ATR cache kullanıldı (aynı mum: {latest_ts})")
                    except Exception as check_err:
                        # Kontrol başarısız - yeniden hesapla
                        logger.debug(f"[{symbol}] ATR cache kontrolü başarısız, yeniden hesaplanacak: {check_err}")
                        needs_recalc = True
            
            # Yeni mum kapandıysa veya cache yoksa ATR hesapla
            if needs_recalc:
                candles = self._data_loader.get_candles(
                    symbol, 
                    timeframe=timeframe, 
                    limit=max(100, cfg.atr_period + 20),
                    enforce_min_bars=False  # Yeni listing sembollerde hata önleme
                )
                
                if candles is None or candles.empty:
                    logger.debug(f"[{symbol}] ATR trailing için mum verisi alınamadı")
                    return
                
                # Yeterli veri var mı kontrol et (ATR hesabı için minimum period gerekli)
                if len(candles) < cfg.atr_period:
                    logger.debug(f"[{symbol}] ATR hesabı için yetersiz veri: {len(candles)} < {cfg.atr_period}")
                    return
                
                # ATR hesapla (merkezi fonksiyon kullan)
                from utils import calculate_atr
                atr = calculate_atr(candles, period=cfg.atr_period)
                
                if not atr or atr <= 0:
                    logger.debug(f"[{symbol}] ATR değeri hesaplanamadı veya sıfır")
                    return
                
                # Cache'e kaydet
                latest_ts = candles.iloc[-1]['timestamp']
                self._atr_cache[symbol] = {
                    'atr': atr,
                    'last_candle_ts': latest_ts,
                    'timeframe': timeframe
                }
                logger.debug(f"[{symbol}] ATR yeniden hesaplandı ve cache'lendi: {atr:.5f} (mum: {latest_ts})")
            
            # ATR değeri artık hazır (cache veya yeni hesaplama)
            # Son güvenlik kontrolü
            if not atr or atr <= 0:
                logger.debug(f"[{symbol}] ATR değeri geçersiz, trailing atlanıyor")
                return
            
            # Peak fiyatı güncelle (highest_price_in_trail)
            signal = self.stats_tracker.active_signals.get(signal_id)
            if not signal:
                return
            
            from utils import is_long
            peak = getattr(signal, 'highest_price_in_trail', current_price)
            
            if is_long(direction):
                if current_price > peak:
                    peak = current_price
                    signal.highest_price_in_trail = peak
            else:  # short
                if current_price < peak:
                    peak = current_price
                    signal.highest_price_in_trail = peak
            
            # Yeni trailing SL hesapla
            mult = cfg.atr_trailing_multiplier
            if is_long(direction):
                candidate_sl = peak - (mult * atr)
            else:
                candidate_sl = peak + (mult * atr)
            
            # Mevcut SL'yi al (local state'ten)
            local_sl = float(signal.sl_price)
            
            # KULLANICI MÜDAHALESİ KONTROLÜ (Canlı modda)
            # Borsadaki gerçek SL ile local SL'yi karşılaştır
            # Kullanıcı manuel olarak SL'yi daha iyi bir seviyeye çektiyse, ona saygı duy
            # PERFORMANS OPTİMİZASYONU: Önce cache'den dene (30s tazelik)
            current_sl = local_sl
            if self.execution_enabled:
                try:
                    exchange_sl = None
                    
                    # Cache kontrolü
                    if symbol in self._position_cache:
                        cache_entry = self._position_cache[symbol]
                        cache_age = time.time() - cache_entry.get('last_update_ts', 0)
                        
                        if cache_age < 30:  # 30 saniyeden yeni
                            cached_sl = cache_entry.get('stopLoss')
                            if cached_sl:
                                exchange_sl = float(cached_sl)
                                logger.debug(f"[{symbol}] ATR trailing: SL cache'den alındı (cache age: {cache_age:.1f}s)")
                    
                    # Cache yoksa veya eski ise API'den al
                    if exchange_sl is None:
                        position = self.bybit_client.get_position(symbol)
                        if position and position.get('stopLoss'):
                            exchange_sl = float(position['stopLoss'])
                            
                            # Cache'e kaydet
                            if symbol not in self._position_cache:
                                self._position_cache[symbol] = {}
                            self._position_cache[symbol].update({
                                'stopLoss': exchange_sl,
                                'last_update_ts': time.time()
                            })
                    
                    # Kullanıcı SL'yi daha iyi bir seviyeye çekmiş mi?
                    if exchange_sl:
                        user_improved = (is_long(direction) and exchange_sl > local_sl) or \
                                       (not is_long(direction) and exchange_sl < local_sl)
                        if user_improved:
                            # Kullanıcının SL'sini kabul et ve local state'i güncelle
                            signal.sl_price = exchange_sl
                            current_sl = exchange_sl
                            logger.info(f"[{symbol}] 👤 Kullanıcı müdahalesi algılandı: SL {local_sl:.5f} → {exchange_sl:.5f} (R={directional_r:.2f})")
                except Exception as e:
                    logger.debug(f"[{symbol}] Borsa SL kontrolü başarısız: {e}")
            
            # SL iyileştirme kontrolü (sadece daha iyi yönde güncelle)
            improve_dir = (is_long(direction) and candidate_sl > current_sl) or \
                         (not is_long(direction) and candidate_sl < current_sl)
            
            if not improve_dir:
                return
            
            # Tick size kontrolü
            try:
                instrument_info = self.bybit_client.get_instrument_info(symbol)
                tick_size = float(instrument_info.get('tickSize', 0)) if instrument_info else 0
            except Exception:
                tick_size = 0
            
            # Minimum değişim kontrolü
            if tick_size > 0 and abs(candidate_sl - current_sl) < tick_size:
                return
            
            # SL'yi yuvarla
            new_sl_rounded = self.bybit_client.round_price(symbol, candidate_sl, direction=direction)
            if new_sl_rounded is None:
                return
            
            # Yuvarlanmış değer mevcut SL ile aynıysa hiçbir şey yapma
            if abs(new_sl_rounded - current_sl) < 1e-8:
                logger.debug(f"[{symbol}] ATR Trailing: Yuvarlanmış SL mevcut SL ile aynı ({new_sl_rounded}), güncelleme atlanıyor")
                return
            
            # Anlamlı değişim kontrolü (bildirim spam'ini önlemek için)
            # En az 2 tick veya %0.1 değişim olmalı
            min_change_pct = 0.1  # %0.1
            change_pct = abs(new_sl_rounded - current_sl) / current_sl * 100
            min_ticks = 2
            
            # tickSize yoksa sadece yüzdeye göre karar ver (inf yerine 0)
            if tick_size > 0:
                change_in_ticks = abs(new_sl_rounded - current_sl) / tick_size
            else:
                change_in_ticks = 0.0  # API hatası durumunda sadece yüzde kontrolü
            
            is_significant_change = (change_pct >= min_change_pct) or (change_in_ticks >= min_ticks)
            
            # Paper trade modunda borsaya istek gönderme
            update_result = None
            if self.execution_enabled:
                update_result = self.bybit_client.set_trading_stop(symbol=symbol, stop_loss=new_sl_rounded)
                
                # === COPY TRADE: ATR Trailing SL güncellemesini follower'lara kopyala ===
                if is_significant_change and self.copy_trade_manager and self.copy_trade_manager.is_enabled:
                    try:
                        copy_results = self.copy_trade_manager.copy_set_trading_stop(
                            symbol=symbol,
                            stop_loss=new_sl_rounded
                        )
                        success_count = sum(1 for r in copy_results if r.get('status') == 'success')
                        logger.debug(f"[{symbol}] 🔄 COPY ATR SL: {success_count}/{len(copy_results)} follower güncellendi")
                    except Exception as copy_err:
                        logger.error(f"[{symbol}] Copy ATR SL hatası: {copy_err}")
                # === COPY TRADE SONU ===
            else:
                # Paper trade: simüle et
                update_result = {'status': 'success', 'response': {'retCode': 0}}
                if is_significant_change:
                    logger.info(f"[{symbol}] 📝 PAPER TRADE: ATR Trailing simüle edildi, SL={new_sl_rounded}")
                else:
                    logger.debug(f"[{symbol}] 📝 PAPER TRADE: ATR Trailing (küçük değişim), SL={new_sl_rounded}")
            
            if update_result and update_result.get('status') == 'success':
                old_sl = signal.sl_price
                signal.sl_price = new_sl_rounded
                
                logger.info(
                    f"📈 ATR TRAILING: {signal_id} SL güncellendi: "
                    f"{old_sl:.5f} → {new_sl_rounded:.5f} "
                    f"(Peak={peak:.5f}, ATR={atr:.5f}, Mult={mult}, Δ={change_pct:.3f}%)"
                )
                
                # Maker-exit güncelle (pullback'te kapat)
                if cfg.atr_maker_exit_enabled and is_significant_change and self.execution_enabled:
                    self._place_or_update_maker_exit(
                        signal_id,
                        signal_summary,
                        exit_type='TRAILING',
                        qty=None  # Full position
                    )
                
                self.stats_tracker.record_trade_event(
                    signal_id, 
                    "SL_UPDATE", 
                    {
                        "old_sl": old_sl, 
                        "new_sl": new_sl_rounded, 
                        "reason": "ATR Trailing Stop",
                        "atr": atr,
                        "multiplier": mult,
                        "peak": peak
                    }
                )
                
                # Sadece anlamlı değişimler için Telegram bildirimi gönder
                # Throttle kontrolü ile spam önleme
                if is_significant_change and self.stats_tracker.alert_manager:
                    if not self.stats_tracker._should_throttle_event(symbol, "SL_UPDATE_TELEGRAM"):
                        self.stats_tracker.alert_manager.send_sl_update_alert(
                            symbol=symbol,
                            direction=direction,
                            old_sl=old_sl,
                            new_sl=new_sl_rounded,
                            reason=f"ATR Trailing (x{mult})"
                        )
                        self.stats_tracker._mark_event(symbol, "SL_UPDATE_TELEGRAM")
                    else:
                        logger.debug(f"[{symbol}] ATR Trailing Telegram bildirimi throttled (son 3 dakika içinde gönderildi)")
                elif not is_significant_change:
                    logger.debug(f"[{symbol}] ATR Trailing güncelleme çok küçük (Δ={change_pct:.3f}%, {change_in_ticks:.1f} tick), bildirim gönderilmedi")
                
                # CSV'yi güncelle
                try:
                    self.stats_tracker._update_signals_csv()
                    self.stats_tracker._save_positions_state()
                except Exception as persist_err:
                    logger.warning(f"ATR Trailing SL kalıcı dosyalara yazılamadı: {persist_err}")
            else:
                logger.debug(f"[{symbol}] ATR Trailing SL Bybit'e iletilemedi: {update_result}")
                
        except Exception as e:
            logger.error(f"[{signal_id}] ATR trailing stop hatası: {e}", exc_info=True)

    def _apply_live_entry_policy(self, signal: FinalSignalModel) -> None:
        """
        LEGACY: FTS stratejisi için giriş politikası - artık kullanılmıyor.
        SMC sinyalleri zaten doğru entry fiyatı ile geliyor.
        Geriye dönük uyumluluk için korunuyor.
        """
        pass

    def _format_event_price(self, symbol: str, price: Optional[float]) -> str:
        """Event anahtarında kullanmak icin fiyati tick-size'a hizali formatlar."""
        if price is None:
            return "na"

        try:
            value = float(price)
        except (TypeError, ValueError):
            return "na"

        try:
            rounded = self.bybit_client.round_price(symbol, value)
            if rounded is not None:
                value = float(rounded)
        except Exception as e:
            logger.debug(f"[{symbol}] Event key price round fallback: {e}")

        return format(value, ".12g")

    def _build_paper_entry_telegram_event_type(
        self, signal: FinalSignalModel, order_type: str
    ) -> str:
        """
        Paper entry Telegram throttling icin setup'a ozgu event anahtari uretir.
        Boylesiyle farkli setup'lar engellenmez, ayni setup spam'i engellenir.
        """
        direction = normalize_direction_upper(getattr(signal, "direction", "UNKNOWN"))
        structure_type = str(
            getattr(signal, "structure_type", "INTERNAL") or "INTERNAL"
        ).upper()
        source_mode = str(
            getattr(signal, "event_type", None)
            or getattr(signal, "source_mode", "BOS")
            or "BOS"
        ).upper()
        entry_price = self._format_event_price(
            signal.symbol, getattr(signal, "primary_entry", None)
        )
        stop_price = self._format_event_price(
            signal.symbol, getattr(signal, "stop_loss", None)
        )

        return (
            f"PAPER_TG_ENTRY_{order_type}_{direction}_{structure_type}_{source_mode}_"
            f"{entry_price}_{stop_price}"
        )

    def execute_signal(self, signal: FinalSignalModel) -> bool:
        """
        Nihai sinyali, işlem limiti ve risk kurallarına göre işleme dönüştürür.
        MARKET ve LIMIT emir tiplerini destekler.
        """
        # 0. Canlı giriş politikasını uygula (entry/initial_risk/tp güncelle)
        try:
            self._apply_live_entry_policy(signal)
        except Exception as e:
            logger.debug(f"[{signal.symbol}] Live entry policy uygulanamadı: {e}")
        
        active_trades_count = len(self.stats_tracker.active_signals)
        gate_decision = self.signal_gate.can_open_new_trade(
            symbol=signal.symbol,
            active_trade_count=active_trades_count,
            max_concurrent_trades=self.max_concurrent_trades,
        )
        if not gate_decision.accepted:
            self.stats_tracker.record_trade_event(
                "",
                "SIGNAL_GATE_REJECTED",
                {
                    "symbol": signal.symbol,
                    "reason": gate_decision.reason,
                    "message": gate_decision.message,
                    "stage": "max_concurrent",
                    "active_trade_count": active_trades_count,
                    "max_concurrent_trades": self.max_concurrent_trades,
                },
            )
            logger.info(gate_decision.message)
            return False

        # Eğer ticaret modülü kapalıysa, paper trade modunda çalış
        if not self.execution_enabled:
            order_type = getattr(signal, 'order_type', 'MARKET').upper()
            logger.info(f"[{signal.symbol}] 📝 PAPER TRADE ({order_type}): Sinyal kaydediliyor ve takip edilecek.")

            current_balance = 1000.0  # Paper trade için varsayılan bakiye
            signal_id = self._record_signal(signal)
            
            if signal_id:
                try:
                    order_plan = self.trade_planner.build_entry_order_plan(
                        signal=signal,
                        signal_id=signal_id,
                        current_balance=current_balance,
                    )
                except ValueError as e:
                    logger.warning(
                        f"[{signal.symbol}] 📝 PAPER: OrderPlan üretilemedi, "
                        f"sinyal iptal ediliyor: {e}"
                    )
                    self.stats_tracker.cancel_signal_due_to_order_failure(
                        signal_id,
                        reason=f"PAPER_ORDER_PLAN_FAILED: {e}",
                        ret_code=None,
                    )
                    return False

                signal.primary_entry = order_plan.price
                signal.stop_loss = order_plan.stop_loss
                signal.stop_level = order_plan.stop_loss
                signal.initial_risk = order_plan.initial_risk
                if order_plan.price > 0:
                    signal.stop_pct = order_plan.sl_distance_pct

                if signal_id in self.stats_tracker.active_signals:
                    tracked_signal = self.stats_tracker.active_signals[signal_id]
                    # MARKET emirleri direkt ACTIVE, LIMIT emirleri PENDING_ENTRY'de kalır
                    if order_plan.order_type == 'MARKET':
                        tracked_signal.status = 'ACTIVE'
                        logger.info(f"[{signal.symbol}] 📝 MARKET emri simüle edildi, direkt ACTIVE")
                    else:
                        # LIMIT emri - PENDING_ENTRY'de kal, StatsTracker fiyat kontrolü yapacak
                        tracked_signal.status = 'PENDING_ENTRY'
                        logger.info(f"[{signal.symbol}] 📝 LIMIT emri ({order_plan.price}) PENDING_ENTRY'de bekliyor")
                    
                    tracked_signal.entry_price = order_plan.price
                    tracked_signal.sl_price = order_plan.stop_loss
                    tracked_signal.initial_stop_price = order_plan.stop_loss
                    tracked_signal.initial_risk = order_plan.initial_risk
                    tracked_signal.risk_usd = order_plan.risk_usd
                    tracked_signal.qty = order_plan.qty
                    tracked_signal.order_type = order_plan.order_type
                    tracked_signal.tp1_price = signal.tp1
                    tracked_signal.tp_price = signal.tp1
                    logger.debug(
                        f"[{signal.symbol}] 📝 PAPER: OrderPlan kaydedildi: "
                        f"risk_usd={order_plan.risk_usd:.2f}, qty={order_plan.qty}"
                    )
                    
                    # CSV'yi güncelle
                    self.stats_tracker._update_signals_csv()
                    self.stats_tracker._save_positions_state()
                    
                    logger.success(f"[{signal.symbol}] ✅ Paper trade sinyali aktif takibe alındı: {signal_id}")

                    paper_tg_event_type = self._build_paper_entry_telegram_event_type(
                        signal, order_type
                    )
                    is_paper_tg_throttled = self.stats_tracker._should_throttle_event(
                        signal.symbol, paper_tg_event_type
                    )

                    if is_paper_tg_throttled:
                        logger.debug(
                            f"[{signal.symbol}] 🔇 Paper entry Telegram throttled: "
                            f"{paper_tg_event_type}"
                        )
                    else:
                        # Telegram bildirimi: PAPER TRADE sinyali
                        sent_any_telegram = False
                        try:
                            if (
                                hasattr(self.stats_tracker, 'alert_manager')
                                and self.stats_tracker.alert_manager
                            ):
                                structure_type = (
                                    getattr(signal, 'structure_type', 'INTERNAL')
                                    or 'INTERNAL'
                                )
                                event_type = (
                                    getattr(signal, 'event_type', 'BOS') or 'BOS'
                                )
                                pivot_high = getattr(signal, 'pivot_high', None) or 0.0
                                pivot_low = getattr(signal, 'pivot_low', None) or 0.0
                                has_displacement = (
                                    getattr(signal, 'has_displacement', False) or False
                                )
                                entry_type = (
                                    getattr(signal, 'entry_type', 'MOMENTUM')
                                    or 'MOMENTUM'
                                )
                                stop_pct = getattr(signal, 'stop_pct', 0.3) or 0.3

                                # 1. Sinyal bildirimi (Limit emir gönderiliyor...)
                                signal_alert_sent = self.stats_tracker.alert_manager.send_smc_signal_alert(
                                    symbol=signal.symbol,
                                    direction=signal.direction,
                                    structure_type=structure_type,
                                    event_type=event_type,
                                    entry_price=signal.primary_entry,
                                    stop_level=signal.stop_loss,
                                    tp_price=signal.tp1,
                                    pivot_high=pivot_high,
                                    pivot_low=pivot_low,
                                    has_displacement=has_displacement,
                                    entry_type=entry_type,
                                    stop_pct=stop_pct,
                                    risk_usd=order_plan.risk_usd,
                                    qty=order_plan.qty,
                                    order_type=order_plan.order_type,
                                    sl_widened=bool(getattr(order_plan, "sl_widened", False)),
                                )
                                sent_any_telegram = bool(signal_alert_sent)

                                # 2. Pozisyon açıldı bildirimi
                                # LIMIT emir paper modda PENDING_ENTRY'de beklediği için
                                # "doldu" mesajı gönderilmez. MARKET emirde anlık doldurulmuş kabul edilir.
                                if order_plan.order_type == 'MARKET':
                                    entry_alert_sent = self.stats_tracker.alert_manager.send_smc_entry_filled_alert(
                                        symbol=signal.symbol,
                                        direction=signal.direction,
                                        entry_price=order_plan.price,
                                        filled_price=order_plan.price,  # Paper trade'de slippage yok
                                        stop_level=order_plan.stop_loss,
                                        tp_price=signal.tp1,
                                        structure_type=structure_type,
                                        event_type=event_type
                                    )
                                    sent_any_telegram = bool(sent_any_telegram or entry_alert_sent)
                            if sent_any_telegram:
                                self.stats_tracker._mark_event(
                                    signal.symbol, paper_tg_event_type
                                )
                                logger.info(
                                    f"[{signal.symbol}] 📱 Paper trade Telegram "
                                    f"bildirimleri gönderildi"
                                )
                        except Exception as e:
                            if sent_any_telegram:
                                self.stats_tracker._mark_event(
                                    signal.symbol, paper_tg_event_type
                                )
                            logger.error(
                                f"[{signal.symbol}] Paper trade Telegram "
                                f"bildirimi gönderilirken hata: {e}"
                            )
                    
                    # Trade event kaydet
                    self.stats_tracker.record_trade_event(
                        signal_id,
                        "PAPER_TRADE_ENTRY",
                        {
                            "entry_price": order_plan.price,
                            "stop_loss": order_plan.stop_loss,
                            "take_profit": signal.tp1,
                            "risk_usd": order_plan.risk_usd,
                            "qty": order_plan.qty,
                            "plan": order_plan.snapshot(),
                        }
                    )
                    return True
            
            logger.warning(f"[{signal.symbol}] PAPER: Sinyal kaydedilemedi; aktif takip başlatılmadı.")
            return False

        logger.info(f"[{signal.symbol}] Yeni sinyal işlem için alındı: {signal.direction} ({getattr(signal, 'order_type', 'MARKET')})")

        # ✅ CANLI GÜVENLİK: Exchange mode preflight
        if self.bybit_client._position_mode == 'HEDGE':
            logger.critical(f"[{signal.symbol}] ⚠️ HEDGE MOD TESPİT EDİLDİ: Güvenlik nedeniyle trade iptal edildi")
            logger.critical("Lütfen Bybit hesabınızı ONE-WAY moda geçirin veya .env'de BYBIT_POSITION_MODE=ONE-WAY ayarlayın")
            signal_id = self._record_signal(signal)
            if signal_id:
                self.stats_tracker.mark_signal_as_failed(signal_id, "HEDGE_MODE_NOT_SUPPORTED")
            return False

        # 3. Pozisyon büyüklüğü için güncel bakiyeyi çek.
        # Fiyat, SL, risk, qty ve notional hesaplarının sahibi TradePlanner/RiskService'tir.
        balance_snapshot = self._get_wallet_balance_snapshot()
        if not balance_snapshot or balance_snapshot.get("wallet_balance") is None:
            self._send_api_key_expired_alert(
                signal.symbol,
                getattr(self.bybit_client, "last_wallet_balance_error", None),
            )
            logger.error(f"[{signal.symbol}] Güncel bakiye alınamadı, işlem iptal.")
            return False
        current_balance = float(balance_snapshot["wallet_balance"])
        available_balance = balance_snapshot.get("available_balance")

        # 4. Sinyali kaydet; stable signal_id, OrderPlan orderLinkId üretiminde kullanılır.
        signal_id: Optional[str] = self._record_signal(signal)
        if not signal_id:
            logger.error(f"[{signal.symbol}] Sinyal kaydedilemedi, emir gönderilmeyecek.")
            return False

        try:
            order_plan = self.trade_planner.build_entry_order_plan(
                signal=signal,
                signal_id=signal_id,
                current_balance=current_balance,
            )
        except ValueError as e:
            logger.error(f"[{signal.symbol}] OrderPlan üretilemedi: {e}")
            self.stats_tracker.cancel_signal_due_to_order_failure(
                signal_id,
                reason=f"OrderPlan üretilemedi: {e}",
                ret_code=None,
            )
            return False

        signal.primary_entry = order_plan.price
        signal.stop_loss = order_plan.stop_loss
        signal.stop_level = order_plan.stop_loss
        signal.initial_risk = order_plan.initial_risk
        if order_plan.price > 0:
            signal.stop_pct = order_plan.sl_distance_pct
        order_type = order_plan.order_type

        logger.info(
            f"[{signal.symbol}] TradePlanner OrderPlan üretti: "
            f"entry={order_plan.price:.6f}, sl={order_plan.stop_loss:.6f}, "
            f"risk={order_plan.initial_risk:.6f}, qty={order_plan.qty}, "
            f"notional=${order_plan.estimated_notional:.2f} "
            f"(max=${order_plan.max_notional:.2f})"
        )

        preflight_context = self._build_execution_preflight_context(
            signal_id=signal_id,
            order_plan=order_plan,
        )
        guard_decision = self.live_execution_guard.validate_entry_order(
            order_plan,
            context=preflight_context,
        )
        if not guard_decision.accepted:
            logger.critical(
                f"[{signal.symbol}] LiveExecutionGuard reddetti: "
                f"{guard_decision.message}"
            )
            self.stats_tracker.record_trade_event(
                signal_id,
                "ORDER_PREFLIGHT_REJECTED",
                {
                    "reason": guard_decision.message,
                    "plan": order_plan.snapshot(),
                    "context": preflight_context.snapshot(),
                },
            )
            self.stats_tracker.cancel_signal_due_to_order_failure(
                signal_id,
                reason=f"LiveExecutionGuard: {guard_decision.message}",
                ret_code=None,
            )
            return False
        logger.info(
            f"[{signal.symbol}] Final OrderPlan onaylandı: "
            f"{order_plan.snapshot()}"
        )

        try:
            leverage_to_set = self.trading_config.leverage
            if leverage_to_set > 0:
                logger.info(
                    f"[{signal.symbol}] ✅ PREFLIGHT: Kaldıraç "
                    f"{leverage_to_set}x ayarlanıyor..."
                )
                success = self.bybit_client.set_leverage(signal.symbol, leverage_to_set)
                if not success:
                    logger.error(
                        f"[{signal.symbol}] ❌ PREFLIGHT FAILED: "
                        "Kaldıraç ayarlanamadı. İşlem iptal."
                    )
                    self.stats_tracker.cancel_signal_due_to_order_failure(
                        signal_id,
                        reason="LEVERAGE_FAILED",
                        ret_code=None,
                    )
                    return False
                logger.success(
                    f"[{signal.symbol}] ✅ PREFLIGHT: Kaldıraç başarıyla ayarlandı"
                )
        except Exception as e:
            logger.error(
                f"[{signal.symbol}] ❌ PREFLIGHT FAILED: "
                f"Kaldıraç ayarlanırken kritik hata: {e}. İşlem iptal."
            )
            self.stats_tracker.cancel_signal_due_to_order_failure(
                signal_id,
                reason=f"LEVERAGE_ERROR: {str(e)}",
                ret_code=None,
            )
            return False

        # Risk ve miktar bilgilerini sinyale ekle
        if signal_id in self.stats_tracker.active_signals:
            tracked_signal = self.stats_tracker.active_signals[signal_id]
            tracked_signal.entry_price = order_plan.price
            tracked_signal.sl_price = order_plan.stop_loss
            tracked_signal.initial_stop_price = order_plan.stop_loss
            tracked_signal.initial_risk = order_plan.initial_risk
            tracked_signal.risk_usd = order_plan.risk_usd
            tracked_signal.qty = order_plan.qty
            tracked_signal.order_type = order_plan.order_type
            tracked_signal.tp1_price = signal.tp1
            tracked_signal.tp_price = signal.tp1
            logger.debug(
                f"[{signal.symbol}] OrderPlan bilgileri aktif sinyale yazıldı: "
                f"entry={order_plan.price}, sl={order_plan.stop_loss}, "
                f"risk_usd={order_plan.risk_usd:.2f}, qty={order_plan.qty}"
            )

        if not self._has_enough_available_balance(order_plan, available_balance):
            self._reject_entry_for_margin(
                signal_id=signal_id,
                symbol=signal.symbol,
                order_plan=order_plan,
                reason="Available balance yeni emir marjini için yetersiz",
                ret_code=110007,
                available_balance=available_balance,
            )
            return False

        # 14. ÖZET LOG (Tek satırda tüm bilgi)
        fee_mode = "PostOnly" if (order_type == 'LIMIT' and getattr(self.trading_config, 'entry_post_only', True)) else order_type
        logger.info(
            f"📊 [{signal.symbol}] ENTRY ÖZET: "
            f"Yön={signal.direction.upper()}, "
            f"Fiyat={order_plan.price:.6f}, "
            f"SL={order_plan.stop_loss:.6f}, "
            f"Risk={order_plan.initial_risk:.6f} ({order_plan.sl_distance_pct:.2f}%), "
            f"Qty={order_plan.qty}, "
            f"Notional=${order_plan.estimated_notional:.2f}, "
            f"Risk_USD=${order_plan.risk_usd:.2f}, "
            f"Fee_Mode={fee_mode}"
        )

        # 15. Emri API'ye Gönder (Order Type'a göre)
        order_result = None
        try:
            if order_type == 'LIMIT':
                order_result = self.bybit_client.place_limit_order(
                    symbol=order_plan.symbol,
                    side=order_plan.side,
                    qty=order_plan.qty,
                    price=order_plan.price,
                    trade_mode=order_plan.trade_mode,
                    stop_loss=order_plan.stop_loss,
                    post_only=order_plan.post_only,
                    order_link_id=order_plan.order_link_id,
                )
                
                if order_plan.post_only:
                    logger.debug(f"[{signal.symbol}] PostOnly LIMIT emri gönderildi (maker-only, taker fee yok) | OrderLinkId: {order_plan.order_link_id}")
                else:
                    logger.debug(f"[{signal.symbol}] Normal GTC LIMIT emri gönderildi | OrderLinkId: {order_plan.order_link_id}")
            else: # MARKET
                order_result = self.bybit_client.place_market_order(
                    symbol=order_plan.symbol,
                    side=order_plan.side,
                    qty=order_plan.qty,
                    reduce_only=order_plan.reduce_only,
                    trade_mode=order_plan.trade_mode,
                    stop_loss=order_plan.stop_loss,
                    order_link_id=order_plan.order_link_id,
                )

            if order_result and order_result.get('status') == 'success':
                order_id = (
                    order_result.get("orderId")
                    or order_result.get("response", {}).get("result", {}).get("orderId")
                )
                logger.success(f"[{signal.symbol}] {order_type} emri başarıyla gönderildi. Order ID: {order_id} | OrderLinkId: {order_plan.order_link_id}")
                if signal_id in self.stats_tracker.active_signals:
                    tracked_signal = self.stats_tracker.active_signals[signal_id]
                    tracked_signal.order_id = order_id
                    tracked_signal.order_link_id = order_plan.order_link_id
                    tracked_signal.order_status = "New"
                    self.stats_tracker._update_signals_csv()
                
                # === COPY TRADE: Master emir başarılı, follower'lara kopyala ===
                if self.copy_trade_manager and self.copy_trade_manager.is_enabled:
                    try:
                        if order_type == 'LIMIT':
                            copy_results = self.copy_trade_manager.copy_limit_order(
                                symbol=signal.symbol,
                                side=order_plan.side,
                                master_qty=order_plan.qty,
                                price=order_plan.price,
                                master_risk_usd=order_plan.risk_usd,
                                stop_loss=order_plan.stop_loss,
                                post_only=getattr(self.trading_config, 'entry_post_only', True),
                                copy_group_id=order_plan.order_link_id,
                            )
                        else:  # MARKET
                            copy_results = self.copy_trade_manager.copy_market_order(
                                symbol=signal.symbol,
                                side=order_plan.side,
                                master_qty=order_plan.qty,
                                master_risk_usd=order_plan.risk_usd,
                                stop_loss=order_plan.stop_loss,
                                copy_group_id=order_plan.order_link_id,
                            )
                        
                        # Copy sonuçlarını logla
                        success_count = sum(1 for r in copy_results if r.get('status') == 'success')
                        logger.info(f"[{signal.symbol}] 🔄 COPY TRADE: {success_count}/{len(copy_results)} follower'a kopyalandı")
                        
                        # Event kaydet
                        self.stats_tracker.record_trade_event(
                            signal_id,
                            "COPY_TRADE_EXECUTED",
                            {"results": copy_results, "success_count": success_count}
                        )
                    except Exception as copy_err:
                        logger.error(f"[{signal.symbol}] Copy trade hatası: {copy_err}")
                # === COPY TRADE SONU ===
                
                # Order ID'yi sinyale kaydet (tracking için)
                if signal_id and signal_id in self.stats_tracker.active_signals:
                    # Order ID'yi event olarak kaydet
                    self.stats_tracker.record_trade_event(
                        signal_id,
                            "ORDER_PLACED",
                            {
                                "order_id": order_id,
                                "order_link_id": order_plan.order_link_id,
                                "result": order_result,
                                "order_type": order_type,
                                "plan": order_plan.snapshot(),
                            }
                        )
                    
                    # Telegram bildirimi: ORDER_PLACED (emir borsaya iletildi)
                    try:
                        if hasattr(self.stats_tracker, 'alert_manager') and self.stats_tracker.alert_manager:
                            # Sinyal tipine göre doğru mesajı gönder
                            signal_type = getattr(signal, 'signal_type', 'smc')
                            
                            # SMC sinyal detaylarını al (hem LIMIT hem MARKET için aynı)
                            structure_type = getattr(signal, 'structure_type', 'INTERNAL')
                            event_type = getattr(signal, 'event_type', 'BOS')
                            pivot_high = getattr(signal, 'pivot_high', 0.0)
                            pivot_low = getattr(signal, 'pivot_low', 0.0)
                            has_displacement = getattr(signal, 'has_displacement', False)
                            entry_type = getattr(signal, 'entry_type', 'MOMENTUM')
                            stop_pct = getattr(signal, 'stop_pct', 0.3)
                            
                            # 1. Önce SMC sinyal detayını gönder (🎯 SİNYAL BULUNDU)
                            self.stats_tracker.alert_manager.send_smc_signal_alert(
                                symbol=signal.symbol,
                                direction=signal.direction,
                                structure_type=structure_type,
                                event_type=event_type,
                                entry_price=order_plan.price,
                                stop_level=order_plan.stop_loss,
                                tp_price=signal.tp1,
                                pivot_high=pivot_high,
                                pivot_low=pivot_low,
                                has_displacement=has_displacement,
                                entry_type=entry_type,
                                stop_pct=stop_pct,
                                risk_usd=order_plan.risk_usd,
                                qty=order_plan.qty,
                                order_type=order_type,
                                sl_widened=bool(getattr(order_plan, "sl_widened", False)),
                            )

                            # 2. LIMIT emri için ek "beklemede" mesajı gönder
                            if order_type == 'LIMIT':
                                # Smart price vs sinyal entry farkını göster
                                signal_entry = float(signal.primary_entry)
                                price_diff_pct = abs(order_plan.price - signal_entry) / signal_entry * 100
                                direction_upper = normalize_direction_upper(signal.direction)
                                direction_icon = "🟢 LONG" if direction_upper == "LONG" else "🔴 SHORT"
                                order_id_text = str(order_id or "")
                                if len(order_id_text) > 12:
                                    order_id_text = f"{order_id_text[:6]}...{order_id_text[-4:]}"

                                alert_message = (
                                    f"📋 *BEKLEYEN LIMIT EMİR*\n\n"
                                    f"🪙 *{signal.symbol}* | {direction_icon}\n"
                                    f"💰 Entry: `{format_price_standard(order_plan.price)}`\n"
                                    f"🛡️ Stop: `{format_price_standard(signal.stop_loss)}`\n"
                                )
                                
                                # Eğer smart price sinyal entry'den farklıysa göster
                                if price_diff_pct > 0.01:  # %0.01'den fazla fark varsa
                                    alert_message += (
                                        f"📍 Sinyal Entry: `{format_price_standard(signal_entry)}` "
                                        f"(fark: {price_diff_pct:.2f}%)\n"
                                    )
                                
                                alert_message += (
                                    f"📦 Qty: `{order_plan.qty}` | Risk: `${order_plan.risk_usd:.2f}`\n"
                                    f"🆔 Order: `{order_id_text}`\n\n"
                                    f"⏳ Dolum bekleniyor"
                                )
                                self.stats_tracker.alert_manager.send_alert(alert_message, "order_pending")
                    except Exception as e:
                        logger.error(f"[{signal.symbol}] ORDER_PLACED Telegram bildirimi gönderilirken hata: {e}")
                    
                    # LIMIT emirleri için: 3 saniye sonra order status kontrol et
                    if order_type == 'LIMIT' and self.execution_enabled:
                        time.sleep(3)  # Bybit'in emri işlemesi için kısa bekleme
                        
                        order_status = self.bybit_client.get_order_status(signal.symbol, order_id)
                        if order_status:
                            status = order_status.get('orderStatus', '')
                            reject_reason = order_status.get('rejectReason', '')
                            
                            # PostOnly Rejection kontrolü
                            if status == 'Rejected':
                                logger.warning(
                                    f"[{signal.symbol}] ⚠️ LIMIT emri reddedildi! "
                                    f"Sebep: {reject_reason} (Muhtemelen PostOnly - spread'i geçti)"
                                )
                                
                                # Sinyali iptal et
                                self.stats_tracker.record_trade_event(
                                    signal_id,
                                    "ORDER_REJECTED_POSTONLY",
                                    {"order_id": order_id, "reason": reject_reason, "status": status}
                                )
                                
                                # Telegram bildirimi
                                if self.stats_tracker.alert_manager:
                                    self.stats_tracker.alert_manager.send_alert(
                                        f"⚠️ PostOnly Emir Reddedildi\n"
                                        f"Sembol: {signal.symbol}\n"
                                        f"Yön: {signal.direction.upper()}\n"
                                        f"Fiyat: {order_plan.price}\n"
                                        f"Sebep: {reject_reason}\n"
                                        f"(Emir spread'i geçti, maker-only kuralı ihlal edildi)",
                                        "order_rejected"
                                    )
                                if signal_id:
                                    self.stats_tracker.cancel_signal_due_to_order_failure(
                                        signal_id,
                                        reason=f"LIMIT order Rejected: {reject_reason}",
                                        ret_code=None
                                    )
                                
                                return False
                            
                            elif status in ['New', 'PartiallyFilled']:
                                # Detaylı order bilgisi logla
                                avg_price = order_status.get('avgPrice', '0')
                                cum_exec_qty = order_status.get('cumExecQty', '0')
                                order_qty = order_status.get('qty', '0')
                                
                                logger.info(
                                    f"[{signal.symbol}] ✅ LIMIT emri aktif: {status} | "
                                    f"Limit={order_plan.price}, Dolum={cum_exec_qty}/{order_qty}, "
                                    f"AvgPrice={avg_price}"
                                )
                            
                            elif status == 'Filled':
                                avg_price = order_status.get('avgPrice', order_plan.price)
                                logger.success(
                                    f"[{signal.symbol}] 🎯 LIMIT emri hemen doldu! "
                                    f"AvgPrice={avg_price}"
                                )
            else:
                response_data = _extract_response_payload(order_result)
                ret_code = response_data.get('retCode')
                ret_msg = response_data.get('retMsg', "No response")
                
                # PostOnly rejection (Bybit retCode: 170136)
                if ret_code == 170136:
                    logger.warning(
                        f"[{signal.symbol}] ⚠️ PostOnly emri reddedildi (retCode: 170136): {ret_msg}"
                    )
                    
                    # RETRY MEKANİZMASI: 2-3 kez dene, her seferinde fiyatı 1 tick daha pasif yap
                    max_retries = 3
                    retry_count = 0
                    direction_str = normalize_direction_upper(signal.direction).lower()

                    while retry_count < max_retries:
                        retry_count += 1
                        retry_decision = (
                            self.order_lifecycle_service.build_post_only_retry_decision(
                                symbol=signal.symbol,
                                direction=direction_str,
                                original_price=order_plan.price,
                                signal_id=signal_id,
                                attempt=retry_count,
                                max_retries=max_retries,
                            )
                        )
                        if (
                            not retry_decision.should_retry
                            or retry_decision.next_price is None
                            or not retry_decision.order_link_id
                        ):
                            logger.warning(
                                f"[{signal.symbol}] PostOnly retry durduruldu: "
                                f"{retry_decision.reason}"
                            )
                            break

                        retry_price = retry_decision.next_price
                        retry_order_link_id = retry_decision.order_link_id

                        # Random jitter (300-800ms) - orderbook yarışını azaltır
                        jitter = random.uniform(0.3, 0.8)
                        time.sleep(jitter)

                        logger.info(
                            f"[{signal.symbol}] 🔄 PostOnly retry {retry_count}/{max_retries}: "
                            f"Fiyat {order_plan.price} → {retry_price} ({direction_str})"
                        )

                        # Yeniden dene
                        retry_result = self.bybit_client.place_limit_order(
                            symbol=signal.symbol,
                            side=order_plan.side,
                            qty=order_plan.qty,
                            price=retry_price,
                            trade_mode=order_plan.trade_mode,
                            stop_loss=order_plan.stop_loss,
                            post_only=True,
                            order_link_id=retry_order_link_id
                        )
                            
                        if retry_result and retry_result.get('status') == 'success':
                            retry_order_id = retry_result.get('orderId')
                            retry_order_link_id = retry_result.get('orderLinkId', retry_order_link_id)
                            logger.success(
                                f"[{signal.symbol}] ✅ PostOnly retry başarılı! "
                                f"Deneme: {retry_count}, Fiyat: {retry_price}"
                            )
                            if signal_id in self.stats_tracker.active_signals:
                                tracked_signal = self.stats_tracker.active_signals[signal_id]
                                tracked_signal.order_id = retry_order_id
                                tracked_signal.order_link_id = retry_order_link_id
                                tracked_signal.order_status = "New"
                                tracked_signal.entry_price = retry_price
                                self.stats_tracker._update_signals_csv()
                                self.stats_tracker._save_positions_state()

                            # Event kaydet
                            if signal_id:
                                self.stats_tracker.record_trade_event(
                                    signal_id,
                                    "ORDER_RETRY_SUCCESS",
                                    {
                                        "retry_count": retry_count,
                                        "original_price": order_plan.price,
                                        "final_price": retry_price,
                                        "order_id": retry_order_id,
                                        "order_link_id": retry_order_link_id
                                    }
                                )

                            # Başarılı, devam et
                            return True

                        # Retry da başarısız
                        retry_response = _extract_response_payload(retry_result)
                        retry_ret_code = retry_response.get('retCode')
                        retry_ret_msg = retry_response.get('retMsg', "No response")
                        if self._is_insufficient_available_balance_error(
                            retry_ret_code,
                            retry_ret_msg,
                        ):
                            self._reject_entry_for_margin(
                                signal_id=signal_id,
                                symbol=signal.symbol,
                                order_plan=order_plan,
                                reason=retry_ret_msg or "Available balance yetersiz",
                                ret_code=retry_ret_code,
                                available_balance=available_balance,
                            )
                            return False
                        if retry_ret_code != 170136:
                            # Farklı bir hata, retry'ı durdur
                            logger.error(
                                f"[{signal.symbol}] Retry sırasında farklı hata: {retry_ret_code}"
                            )
                            break

                    # Tüm retry'lar başarısız
                    logger.error(
                        f"[{signal.symbol}] ❌ PostOnly retry başarısız! "
                        f"{max_retries} deneme sonrası vazgeçildi."
                    )
                    
                    # Event kaydet
                    if signal_id:
                        self.stats_tracker.record_trade_event(
                            signal_id,
                            "ORDER_REJECTED_POSTONLY",
                            {"error": ret_msg, "ret_code": ret_code, "order_type": order_type, "retries": retry_count}
                        )
                    
                    # Telegram bildirimi
                    if self.stats_tracker.alert_manager:
                        self.stats_tracker.alert_manager.send_alert(
                            f"⚠️ PostOnly Emir Reddedildi (API)\n"
                            f"Sembol: {signal.symbol}\n"
                            f"Yön: {signal.direction.upper()}\n"
                            f"Fiyat: {order_plan.price}\n"
                            f"Retry: {retry_count}/{max_retries}\n"
                            f"Mesaj: {ret_msg}",
                            "order_rejected"
                        )
                    
                    # Emir gönderilemediyse sinyali sonlandır (beklemede kalmasın)
                    if signal_id:
                        self.stats_tracker.cancel_signal_due_to_order_failure(
                            signal_id,
                            reason=f"PostOnly reddedildi: {ret_msg}",
                            ret_code=ret_code
                        )
                else:
                    logger.error(f"[{signal.symbol}] {order_type} emri gönderilemedi: {ret_msg}")
                    if signal_id:
                        if self._is_insufficient_available_balance_error(ret_code, ret_msg):
                            self._reject_entry_for_margin(
                                signal_id=signal_id,
                                symbol=signal.symbol,
                                order_plan=order_plan,
                                reason=ret_msg or "Available balance yetersiz",
                                ret_code=ret_code,
                                available_balance=available_balance,
                            )
                            return False
                        self.stats_tracker.record_trade_event(
                            signal_id,
                            "ORDER_FAILED",
                            {"error": ret_msg, "ret_code": ret_code, "order_type": order_type}
                        )
                        # Sinyali temizle ki PENDING_ENTRY'de asılı kalmasın
                        failure_reason = ret_msg or "Unknown order error"
                        self.stats_tracker.cancel_signal_due_to_order_failure(
                            signal_id,
                            reason=failure_reason,
                            ret_code=ret_code
                        )
                
                return False

        except Exception as e:
            logger.error(f"[{signal.symbol}] Emir gönderme sırasında kritik hata: {e}", exc_info=True)
            if signal_id:
                self.stats_tracker.record_trade_event(
                    signal_id,
                    "ORDER_EXCEPTION",
                    {"error": str(e)}
                )
            return False

        return True

    def _determine_initial_stop_loss(
        self,
        signal: FinalSignalModel,
        execution_price: Optional[float] = None,
    ) -> Optional[float]:
        """
        Başlangıç SL seviyesini belirler.
        MSS-only modelde wick anchor + ATR floor, gerçek entry fiyatına göre burada finalize edilir.
        """
        try:
            actual_entry = float(execution_price) if execution_price is not None else None
            if actual_entry is not None and actual_entry > 0:
                stop_mode = str(getattr(signal, 'stop_mode', '') or '').strip().lower()
                if stop_mode == 'mss_event_candle':
                    resolved_stop = resolve_mss_stop_level(
                        entry_price=actual_entry,
                        direction=signal.direction,
                        stop_anchor_high=getattr(signal, 'stop_anchor_high', None),
                        stop_anchor_low=getattr(signal, 'stop_anchor_low', None),
                        atr_value=getattr(signal, 'atr_value', None),
                        stop_floor_mode=getattr(signal, 'stop_floor_mode', 'atr'),
                        stop_floor_atr_mult=getattr(signal, 'stop_floor_atr_mult', 0.35),
                        event_candle_range=getattr(signal, 'event_candle_range', None),
                        stop_floor_range_cap_mult=getattr(signal, 'stop_floor_range_cap_mult', 2.0),
                    )
                    if resolved_stop is not None:
                        return float(resolved_stop)

            # Decision engine'den gelen stop_loss'u kullan (SSoT)
            stop_loss = getattr(signal, 'stop_loss', None)
            if stop_loss is not None:
                return float(stop_loss)
            
            # Fallback: stop_loss yoksa hata
            logger.error(f"[{signal.symbol}] Fix the Source: signal.stop_loss None, decision_engine stop_loss hesaplamalıydı.")
            return None
                
        except Exception as e:
            logger.error(f"[{signal.symbol}] Initial SL belirleme hatası: {e}")
            return None


    def _validate_config(self) -> None:
        """
        Konfigürasyonu doğrular. Hatalı durumda ConfigurationError fırlatır.
        """
        errors = []
        if self.risk_percentage <= 0 and self.risk_per_trade_usd <= 0:
            errors.append("RISK_PERCENTAGE_PER_TRADE veya RISK_PER_TRADE_USD değerlerinden en az biri > 0 olmalı.")
        if self.max_concurrent_trades < 1:
            errors.append("MAX_CONCURRENT_TRADES >= 1 olmalı.")
        if self.slippage_pct < 0 or self.slippage_pct > 0.01:
            errors.append("SLIPPAGE_PCT 0 ile 0.01 arasında olmalı (örn. 0.0005).")
        if errors:
            msg = "; ".join(errors)
            logger.error(f"Konfigürasyon hatası: {msg}")
            raise ConfigurationError(msg)


    def _get_smart_entry_price(self, symbol: str, direction: Any) -> Optional[float]:
        """Orderbook ve slippage_pct'e göre akıllı giriş fiyatı hesaplar.
        Politika:
        - LONG: best_ask * (1 + slippage_pct)
        - SHORT: best_bid * (1 - slippage_pct)
        - Orderbook yoksa current_price ile aynı politika
        - Sonuç fiyatı tickSize'a yuvarlanır (uyum değilse delta loglanır)
        """
        try:
            dir_str = normalize_direction_upper(direction).lower().strip()
            slip = float(getattr(self, 'slippage_pct', 0.0) or 0.0)

            price: Optional[float] = None
            ob = self.bybit_client.get_orderbook(symbol)
            if ob and isinstance(ob, dict) and 'best_ask' in ob and 'best_bid' in ob:
                if dir_str == 'long':
                    base = float(ob['best_ask'])
                    price = base * (1.0 + slip)
                else:
                    base = float(ob['best_bid'])
                    price = base * (1.0 - slip)
            else:
                cp = self.bybit_client.get_current_price(symbol)
                if cp:
                    if dir_str == 'long':
                        price = float(cp) * (1.0 + slip)
                    else:
                        price = float(cp) * (1.0 - slip)

            if not price or price <= 0:
                return None

            # Tick uyumu kontrolü ve yuvarlama delta logu
            try:
                aligned = self.bybit_client.is_price_aligned(symbol, float(price))
            except Exception:
                aligned = True  # is_price_aligned başarısız olursa direkt yuvarlayalım

            if not aligned:
                # Direction-aware rounding: Entry için daha iyi fiyat
                rounded = self.bybit_client.round_price(symbol, float(price), direction=direction)
                if rounded is None:
                    logger.warning(f"[{symbol}] Tick uyumlu giriş fiyatı üretilemedi.")
                    return None
                try:
                    info = self.bybit_client.get_instrument_info(symbol)
                    tick = float(info.get('tickSize', 0)) if info else 0.0
                except Exception:
                    tick = 0.0
                delta = abs(rounded - float(price))
                if tick and delta > tick:
                    logger.warning(f"[{symbol}] Yuvarlama delta tickSize'dan büyük: Δ={delta:.8f}, tickSize={tick:.8f} (price={price}, rounded={rounded})")
                price = rounded

            return float(price)
        except Exception as e:
            logger.error(f"[{symbol}] Akıllı giriş fiyatı hesaplanamadı: {e}", exc_info=True)
            return None

    def _get_smart_limit_price(self, signal: FinalSignalModel) -> Optional[float]:
        """
        Canlı sistem için akıllı LIMIT emir fiyatı hesaplar.
        
        Strateji (Maker-Optimized Entry):
        - Orderbook'tan best_bid ve best_ask al (daha güncel ve doğru)
        - 1-tick safety buffer ekle (PostOnly güvenliği)
        - LONG: best_bid - 1 tick (maker garantisi, spread'i geçme)
        - SHORT: best_ask + 1 tick (maker garantisi, spread'i geçme)
        - Sinyal entry fiyatı ile karşılaştır, daha iyi olanı seç
        
        Neden 1-tick buffer?
        - PostOnly reject riskini minimuma indirir (retCode: 170136)
        - Spread'i geçme garantisi (maker fee avantajı)
        - Orderbook yarışında güvenli pozisyon
        
        Retry Mekanizması:
        - PostOnly reject olursa 3 kez dene
        - Her retry'da fiyatı 1 tick daha pasif yap
        - 300-800ms random jitter (orderbook yarışını azaltır)
        
        Bu yaklaşım:
        - Market emri fee'sinden kaçınır (maker fee < taker fee)
        - Fiyat pullback seviyesinin ötesine geçtiyse, daha iyi fiyattan giriş sağlar
        - PostOnly emir reddilme riskini minimuma indirir
        """
        try:
            symbol = signal.symbol
            signal_entry = float(signal.primary_entry)
            direction = normalize_direction_upper(signal.direction).lower().strip()
            
            # 1. Orderbook'tan best_bid ve best_ask al (daha güvenilir)
            orderbook = self.bybit_client.get_orderbook(symbol)
            
            # Tick size'ı al (1-tick buffer için)
            instrument_info = self.bybit_client.get_instrument_info(symbol)
            tick_size = float(instrument_info.get('tickSize', 0)) if instrument_info else 0
            
            market_price = None
            price_source = "unknown"
            
            if orderbook and 'best_bid' in orderbook and 'best_ask' in orderbook:
                best_bid = float(orderbook['best_bid'])
                best_ask = float(orderbook['best_ask'])
                
                if direction == 'long':
                    # LONG için: best_bid - 1 tick (maker garantisi, PostOnly güvenliği)
                    market_price = best_bid - tick_size if tick_size > 0 else best_bid
                    price_source = "orderbook_best_bid_minus_1tick"
                else:
                    # SHORT için: best_ask + 1 tick (maker garantisi, PostOnly güvenliği)
                    market_price = best_ask + tick_size if tick_size > 0 else best_ask
                    price_source = "orderbook_best_ask_plus_1tick"
                    
                logger.debug(f"[{symbol}] Orderbook: best_bid={best_bid}, best_ask={best_ask}, tick={tick_size}")
            else:
                # Fallback: Last price kullan
                last_price = self.bybit_client.get_current_price(symbol)
                if last_price and last_price > 0:
                    market_price = float(last_price)
                    price_source = "last_price"
                else:
                    logger.warning(f"[{symbol}] Piyasa fiyatı alınamadı, sinyal fiyatı kullanılacak")
                    return signal_entry
            
            # 2. Akıllı fiyat belirleme - Strateji hedefinden daha iyi veya eşit
            if direction == 'long':
                # LONG: Daha düşük fiyattan almak istiyoruz
                # Eğer piyasa, signal entry cap'in altına düştüyse,
                # piyasa fiyatından al (daha iyi fiyat!)
                smart_price = min(market_price, signal_entry)
                improvement = signal_entry - smart_price
                improvement_pct = (improvement / signal_entry) * 100 if signal_entry > 0 else 0
                
                if improvement > 0:
                    logger.info(
                        f"[{symbol}] 🎯 LONG akıllı fiyat: {market_price:.6f} (piyasa-1tick) < {signal_entry:.6f} (hedef) | "
                        f"Fiyat iyileştirmesi: {improvement:.6f} (%{improvement_pct:.3f})"
                    )
                else:
                    logger.debug(f"[{symbol}] LONG akıllı fiyat: {smart_price:.6f} ({price_source})")
            else:
                # SHORT: Daha yüksek fiyattan satmak istiyoruz
                # Eğer piyasa, signal entry cap'in üstüne çıktıysa,
                # piyasa fiyatından sat (daha iyi fiyat!)
                smart_price = max(market_price, signal_entry)
                improvement = smart_price - signal_entry
                improvement_pct = (improvement / signal_entry) * 100 if signal_entry > 0 else 0
                
                if improvement > 0:
                    logger.info(
                        f"[{symbol}] 🎯 SHORT akıllı fiyat: {market_price:.6f} (piyasa+1tick) > {signal_entry:.6f} (hedef) | "
                        f"Fiyat iyileştirmesi: {improvement:.6f} (%{improvement_pct:.3f})"
                    )
                else:
                    logger.debug(f"[{symbol}] SHORT akıllı fiyat: {smart_price:.6f} ({price_source})")
            
            # 3. Tick uyumu kontrolü ve yuvarlama (direction-aware: LONG=FLOOR, SHORT=CEILING)
            try:
                aligned = self.bybit_client.is_price_aligned(symbol, smart_price)
            except Exception:
                aligned = True
            
            if not aligned:
                # Direction-aware rounding: LONG=FLOOR (aşağı), SHORT=CEILING (yukarı)
                rounded = self.bybit_client.round_price(symbol, smart_price, direction=direction)
                if rounded and rounded > 0:
                    smart_price = rounded
            
            return float(smart_price)
            
        except Exception as e:
            logger.error(f"[{signal.symbol}] Akıllı LIMIT fiyatı hesaplanamadı: {e}", exc_info=True)
            # Fallback: sinyal fiyatını kullan
            return float(signal.primary_entry) if signal.primary_entry else None

    def _log_signal_execution_details(self, signal: FinalSignalModel) -> None:
        """
        Sinyal işleme detaylarını loglar.
        
        Risk faktörü ve diğer önemli bilgileri kaydeder.
        """
        try:
            symbol = signal.symbol
            direction = getattr(signal, 'direction', 'unknown')
            risk_factor = float(
                getattr(self.trading_config, 'default_risk_factor', 1.0) or 1.0
            )
            
            # Pozitif faktörler
            positive_factors = getattr(signal, 'positive_factors', [])
            factors_str = ", ".join(positive_factors) if positive_factors else "N/A"
            
            logger.info(f"[{symbol}] SIGNAL_EXECUTION | Direction: {direction} | Risk Factor: {risk_factor:.3f} | Factors: {factors_str}")
            
        except Exception as e:
            logger.debug(f"Signal execution details loglama hatası: {e}")

    def close_position_on_completion(self, signal: Any) -> Optional[Dict[str, Any]]:
        """Canlı bir sinyal tamamlandığında borsada kalan emir ve pozisyonu temizler.

        İki adım — her ikisi de idempotent, hata halinde diğerini engellemez:

        Adım 1 — Pending entry iptali:
            Partial fill durumunda borsada bekleyen giriş emrinin kalan kısmını iptal eder.
            (SL/BE_STOP'ta emir zaten yok, cancel_order "not found" → güvenle atlanır.)

        Adım 2 — Açık pozisyon kapatma:
            BREAK_RECLAIM_EXIT stratejik invalidation olduğu için reduce-only market emirle
            kapatılır ve gerçek fill fiyatı çağırana döndürülür.
            Diğer completion statüleri mevcut maker-first cleanup davranışını korur.

        SoC: Borsa emir/pozisyon yönetimi tamamen TradeExecutor'a aittir.
             StatsTracker sadece tamamlanma anında bu metodu çağırır.

        Kullanım: check_active_signals completion kolunda _handle_trade_completion öncesi.
        """
        if not self.execution_enabled or not self.bybit_client:
            return None

        symbol = getattr(signal, "symbol", None)
        if not symbol:
            logger.warning("close_position_on_completion: signal.symbol eksik, atlandı.")
            return {"status": "error", "error": "missing symbol"}

        status = str(getattr(signal, "status", "") or "").upper()

        # --- Adım 1: Pending entry emrini iptal et ---
        order_id = str(getattr(signal, "order_id", "") or "").strip()
        order_link_id = str(getattr(signal, "order_link_id", "") or "").strip()
        if order_id or order_link_id:
            try:
                logger.info(
                    f"[{symbol}] Completion: pending entry emri iptal ediliyor "
                    f"(status={status}, order_id={order_id or '-'}, order_link_id={order_link_id or '-'})"
                )
                cancelled = self.bybit_client.cancel_order(
                    symbol=symbol,
                    order_id=order_id or None,
                    order_link_id=order_link_id if not order_id else None,
                )
                if cancelled:
                    logger.success(f"[{symbol}] Pending entry emri iptal edildi (completion)")
                else:
                    logger.debug(
                        f"[{symbol}] Pending entry iptali 'False' döndü "
                        "(emir zaten dolmuş/iptal edilmiş olabilir — devam ediliyor)"
                    )
            except Exception as e:
                logger.error(f"[{symbol}] Pending entry iptali sırasında hata: {e}")
        else:
            logger.debug(
                f"[{symbol}] order_id/order_link_id yok — entry iptali atlandı "
                "(PENDING_ENTRY öncesi tamamlama veya tam fill olabilir)"
            )

        if status == "BREAK_RECLAIM_EXIT":
            return self._close_break_reclaim_exit_market(signal, symbol)

        # --- Adım 2: Dolmuş pozisyonu maker exit ile kapat ---
        qty = float(getattr(signal, "qty", 0) or 0)
        if qty <= 0:
            logger.debug(
                f"[{symbol}] signal.qty={qty} — kapatılacak pozisyon yok (dolmamış veya zaten kapalı)"
            )
            return {"status": "skipped", "reason": "non_positive_signal_qty"}

        try:
            logger.info(
                f"[{symbol}] Completion: açık pozisyon kapatılıyor "
                f"(status={status}, qty={qty}, maker exit)"
            )
            result = self.bybit_client.place_maker_exit_order(
                symbol=symbol,
                qty=qty,
                exit_type="COMPLETION_EXIT",
            )
            if result is None:
                logger.error(f"[{symbol}] Maker exit None döndü — native SL son güvence olarak bırakıldı")
                return {"status": "error", "error": "maker exit returned None"}
            elif result.get("status") == "success":
                logger.success(
                    f"[{symbol}] Pozisyon kapatma emri açıldı "
                    f"(order_id={result.get('orderId')}, price={result.get('price')}, qty={result.get('qty')})"
                )
                return result
            elif result.get("status") == "retry_needed":
                # Completion anında retry mekanizması çalışmaz — sinyal silinecek.
                # Native SL son güvence; bir sonraki reconcile döngüsü sahipsiz pozisyonu yakalar.
                logger.warning(
                    f"[{symbol}] Maker exit PostOnly reject (retry_needed) — "
                    "native SL son güvence olarak bırakıldı; reconciler sahipsiz pozisyonu izleyecek"
                )
                return result
            else:
                logger.error(
                    f"[{symbol}] Maker exit başarısız: status={result.get('status')}, "
                    f"error={result.get('error')} — native SL son güvence olarak bırakıldı"
                )
                return result
        except Exception as e:
            logger.error(
                f"[{symbol}] Maker exit sırasında hata: {e} — native SL son güvence olarak bırakıldı"
            )
            return {"status": "error", "error": str(e)}

    def _close_break_reclaim_exit_market(
        self,
        signal: Any,
        symbol: str,
    ) -> Dict[str, Any]:
        """BREAK_RECLAIM_EXIT için canlı pozisyonu reduce-only market emirle kapatır."""
        try:
            position = self.bybit_client.get_position(symbol)
        except Exception as e:
            logger.error(f"[{symbol}] BREAK_RECLAIM_EXIT pozisyon sorgusu başarısız: {e}")
            return {"status": "error", "error": str(e)}

        try:
            position_size = abs(float(position.get("size", 0) or 0)) if position else 0.0
        except (TypeError, ValueError):
            position_size = 0.0

        if position_size <= 0:
            logger.warning(
                f"[{symbol}] BREAK_RECLAIM_EXIT: borsada açık pozisyon yok; "
                "completion sadece lokal state'i kapatacak."
            )
            return {"status": "success", "already_closed": True}

        signal_id = str(getattr(signal, "signal_id", "") or symbol)
        order_link_id = f"BRX_{symbol}_{signal_id[-16:]}"[:36]
        logger.info(
            f"[{symbol}] BREAK_RECLAIM_EXIT: reduce-only market close gönderiliyor "
            f"(qty={position_size}, order_link_id={order_link_id})"
        )
        result = self.bybit_client.close_partial_position(
            symbol=symbol,
            qty=position_size,
            order_link_id=order_link_id,
        )
        if not isinstance(result, dict):
            logger.error(f"[{symbol}] BREAK_RECLAIM_EXIT market close sonuçsuz döndü.")
            return {"status": "error", "error": "market close returned None"}

        if result.get("status") != "success":
            logger.error(
                f"[{symbol}] BREAK_RECLAIM_EXIT market close başarısız: "
                f"{result.get('error')}"
            )
            return result

        filled_qty = float(result.get("filledQty", 0.0) or 0.0)
        avg_price = float(result.get("avgPrice", 0.0) or 0.0)
        logger.success(
            f"[{symbol}] BREAK_RECLAIM_EXIT market close gönderildi: "
            f"filled_qty={filled_qty}, avg_price={avg_price}"
        )
        self.stats_tracker.record_trade_event(
            signal_id,
            "COMPLETION_MARKET_EXIT",
            {
                "exit_reason": "BREAK_RECLAIM_EXIT",
                "order_id": result.get("orderId"),
                "order_link_id": order_link_id,
                "filled_qty": filled_qty,
                "avg_price": avg_price,
            },
        )
        return result

    def _place_or_update_maker_exit(
        self, 
        signal_id: str, 
        signal_summary: Dict[str, Any],
        exit_type: str,
        qty: Optional[float] = None
    ) -> bool:
        """
        Maker-exit emrini aç veya güncelle (cancel/replace pattern).
        
        Kritik özellikler:
        - Symbol-based tracking (tek pozisyon mantığı)
        - Update interval kontrolü (rate limit koruması)
        - Oversize reddi önleme (live position size kontrolü)
        - PostOnly retry mekanizması (BybitClient'ta)
        
        Args:
            signal_id: Sinyal ID'si
            signal_summary: Sinyal özet bilgileri
            exit_type: 'TRAILING' | 'PARTIAL'
            qty: Kapatılacak miktar (None = full position)
            
        Returns:
            bool: İşlem başarılıysa True
        """
        try:
            symbol = signal_summary['symbol']
            
            # 1. Mevcut pozisyon miktarını al (oversize reddi önleme)
            # PERFORMANS OPTİMİZASYONU: Önce cache'den dene (30s tazelik)
            current_qty = None
            
            if self.execution_enabled:
                # Cache kontrolü
                if symbol in self._position_cache:
                    cache_entry = self._position_cache[symbol]
                    cache_age = time.time() - cache_entry.get('last_update_ts', 0)
                    
                    if cache_age < 30:  # 30 saniyeden yeni
                        current_qty = abs(float(cache_entry.get('size', 0)))
                        logger.debug(f"[{symbol}] Pozisyon qty cache'den alındı: {current_qty} (cache age: {cache_age:.1f}s)")
                
                # Cache yoksa veya eski ise API'den al
                if current_qty is None or current_qty <= 0:
                    position = self.bybit_client.get_position(symbol)
                    if not position or float(position.get('size', 0)) <= 0:
                        logger.warning(f"[{symbol}] Maker-exit için pozisyon bulunamadı")
                        return False
                    current_qty = abs(float(position['size']))
                    
                    # Cache'e kaydet (sonraki çağrılar için)
                    self._position_cache[symbol] = {
                        'size': position.get('size'),
                        'side': position.get('side'),
                        'avgPrice': position.get('avgPrice'),
                        'stopLoss': position.get('stopLoss'),
                        'last_update_ts': time.time()
                    }
                    logger.debug(f"[{symbol}] Pozisyon qty API'den alındı ve cache'lendi: {current_qty}")
            else:
                # Paper trade
                current_qty = abs(float(signal_summary.get('qty', 0)))
            
            # Dust pozisyon kontrolü (paper trade için önemli)
            if current_qty <= 0:
                logger.debug(f"[{symbol}] Maker-exit atlandı: Pozisyon qty sıfır (dust veya kapalı)")
                return False
            
            # 2. Kapatılacak miktarı belirle (oversize önleme)
            if exit_type == 'PARTIAL':
                # Partial için: qty verilmişse onu kullan, yoksa fraction uygula
                if qty is not None and qty > 0:
                    close_qty = min(abs(qty), current_qty)
                else:
                    # Config'ten fraction al
                    cfg = self.trading_config.risk_management
                    partial_fraction = float(getattr(cfg, 'partial_profit_fraction', 0.5))
                    close_qty = min(current_qty * partial_fraction, current_qty)
            else:
                # TRAILING için full veya belirtilen qty
                close_qty = min(abs(qty) if qty else current_qty, current_qty)
            
            # Debug: Yuvarlamadan önce qty'yi logla
            logger.debug(f"[{symbol}] Maker-exit qty hesaplandı: close_qty={close_qty}, current_qty={current_qty}, exit_type={exit_type}")
            
            close_qty_rounded = self.bybit_client.round_qty(symbol, close_qty)
            
            if not close_qty_rounded or close_qty_rounded <= 0:
                # Detaylı hata logu
                instrument_info = self.bybit_client.get_instrument_info(symbol)
                min_order_qty = instrument_info.get('minOrderQty', 0) if instrument_info else 0
                qty_step = instrument_info.get('qtyStep', 0) if instrument_info else 0
                
                # Paper trade'de dust pozisyon warning, canlı modda error
                log_level = logger.warning if not self.execution_enabled else logger.error
                log_level(
                    f"[{symbol}] Maker-exit qty minOrderQty altında (dust pozisyon): "
                    f"close_qty={close_qty:.6f}, rounded={close_qty_rounded}, "
                    f"minOrderQty={min_order_qty}, qtyStep={qty_step}, "
                    f"current_qty={current_qty:.6f}"
                )
                return False
            
            # 3. Aktif maker-exit var mı kontrol et
            existing_exit = self.active_maker_exits.get(symbol)
            
            if existing_exit:
                # Update interval kontrolü (rate limit koruması)
                time_since_last = (pd.Timestamp.now(tz='UTC') - existing_exit['timestamp']).total_seconds() * 1000
                
                if time_since_last < self.maker_exit_update_interval_ms:
                    logger.debug(
                        f"[{symbol}] Maker-exit update throttled: "
                        f"{time_since_last:.0f}ms < {self.maker_exit_update_interval_ms}ms"
                    )
                    # Throttle: Aktif maker-exit zaten var, sadece update ertelendi
                    return True  # Başarılı (zaten aktif)
                
                # Cancel/Replace
                logger.info(
                    f"[{symbol}] Maker-exit güncelleniyor: "
                    f"{existing_exit['exit_type']} → {exit_type}, "
                    f"qty: {existing_exit['qty']} → {close_qty_rounded}"
                )
                
                # Eski emri iptal et
                if self.execution_enabled:
                    cancel_success = self.bybit_client.cancel_maker_exit_order(symbol, existing_exit['order_id'])
                    if not cancel_success:
                        logger.warning(f"[{symbol}] Eski maker-exit iptal edilemedi, yine de yeni emir açılacak")
            
            # 4. Yeni maker-exit emri aç
            if self.execution_enabled:
                # Retry state kontrolü (önceki PostOnly reject varsa)
                retry_state = self._maker_exit_retry_state.get(symbol)
                
                # PERFORMANS: Pozisyon cache'den bilgi ekle (get_position çağrısını önler)
                if not retry_state and symbol in self._position_cache:
                    cache_entry = self._position_cache[symbol]
                    # Cache 30 saniyeden yeniyse kullan
                    if time.time() - cache_entry.get('last_update_ts', 0) < 30:
                        retry_state = {
                            'retry_count': 0,
                            'position_info': {
                                'side': cache_entry.get('side'),
                                'size': cache_entry.get('size'),
                                'avgPrice': cache_entry.get('avgPrice'),
                                'stopLoss': cache_entry.get('stopLoss')
                            },
                            'last_price': None
                        }
                        logger.debug(f"[{symbol}] Pozisyon cache kullanıldı (maker-exit için)")
                
                result = self.bybit_client.place_maker_exit_order(
                    symbol=symbol,
                    qty=close_qty_rounded,
                    exit_type=exit_type,
                    max_retries=self.maker_exit_max_retries,
                    retry_state=retry_state
                )
                
                if result and result.get('status') == 'success':
                    order_id = result.get('orderId')
                    price = result.get('price')
                    
                    # Retry state temizle (başarılı oldu)
                    if symbol in self._maker_exit_retry_state:
                        del self._maker_exit_retry_state[symbol]
                    
                    # Tracking'e ekle/güncelle
                    self.active_maker_exits[symbol] = {
                        'order_id': order_id,
                        'order_link_id': result.get('orderLinkId'),
                        'exit_type': exit_type,
                        'qty': close_qty_rounded,
                        'orig_qty': close_qty_rounded,  # Kısmi dolum takibi için
                        'price': price,
                        'timestamp': pd.Timestamp.now(tz='UTC'),
                        'signal_id': signal_id
                    }
                    self._persist_maker_exit_state()
                    
                    logger.success(
                        f"[{symbol}] Maker-exit açıldı: {exit_type}, "
                        f"qty={close_qty_rounded}, price={price}, order_id={order_id}"
                    )
                    
                    # Event kaydet
                    self.stats_tracker.record_trade_event(
                        signal_id,
                        "MAKER_EXIT_PLACED",
                        {
                            "exit_type": exit_type,
                            "order_id": order_id,
                            "order_link_id": result.get('orderLinkId'),
                            "qty": close_qty_rounded,
                            "price": price
                        }
                    )
                    
                    return True
                elif result and result.get('status') == 'retry_needed':
                    # PostOnly reject - retry state kaydet (sonraki döngüde denenecek)
                    retry_state_data = result.get('retry_state')
                    if not isinstance(retry_state_data, dict):
                        logger.warning(f"[{symbol}] Maker-exit retry state geçersiz, kayıt atlandı.")
                        return False
                    self._maker_exit_retry_state[symbol] = retry_state_data
                    self._persist_maker_exit_state()
                    logger.info(
                        f"[{symbol}] Maker-exit retry state kaydedildi, "
                        f"sonraki döngüde denenecek (retry {retry_state_data.get('retry_count', 0)})"
                    )
                    return False
                else:
                    # Hata - retry state temizle
                    if symbol in self._maker_exit_retry_state:
                        del self._maker_exit_retry_state[symbol]
                        self._persist_maker_exit_state()
                    logger.error(f"[{symbol}] Maker-exit açılamadı: {result}")
                    return False
            else:
                # Paper trade: simüle et
                paper_exit_price = self._resolve_paper_maker_exit_price(
                    exit_type,
                    signal_summary,
                )
                self.active_maker_exits[symbol] = {
                    'order_id': f'PAPER_{symbol}_{exit_type}',
                    'order_link_id': f'PAPER_{symbol}_{exit_type}',
                    'exit_type': exit_type,
                    'qty': close_qty_rounded,
                    'orig_qty': close_qty_rounded,
                    'price': paper_exit_price,
                    'fill_policy': self.paper_maker_exit_fill_policy,
                    'fill_delay_seconds': self.paper_maker_exit_fill_delay_seconds,
                    'timestamp': pd.Timestamp.now(tz='UTC'),
                    'signal_id': signal_id
                }
                self._persist_maker_exit_state()
                
                logger.info(
                    f"[{symbol}] 📝 PAPER: Maker-exit simüle edildi ({exit_type}), qty={close_qty_rounded}"
                )
                
                # Event kaydet
                self.stats_tracker.record_trade_event(
                    signal_id,
                    "MAKER_EXIT_PLACED_PAPER",
                    {
                        "exit_type": exit_type,
                        "qty": close_qty_rounded,
                        "price": paper_exit_price,
                        "fill_policy": self.paper_maker_exit_fill_policy,
                        "fill_delay_seconds": self.paper_maker_exit_fill_delay_seconds,
                    }
                )
                
                return True
                
        except Exception as e:
            logger.error(f"[{signal_summary.get('symbol', 'UNKNOWN')}] Maker-exit hatası: {e}", exc_info=True)
            return False

    @staticmethod
    def _coerce_maker_exit_timestamp(value: Any) -> pd.Timestamp:
        """Maker-exit state timestamp alanını aware UTC Timestamp'e çevirir."""
        try:
            ts = pd.Timestamp(value)
            if ts.tzinfo is None:
                return ts.tz_localize("UTC")
            return ts.tz_convert("UTC")
        except Exception:
            return pd.Timestamp.now(tz="UTC")

    def _serialize_maker_exit_info(self, exit_info: Dict[str, Any]) -> Dict[str, Any]:
        """positions_state için maker-exit kaydını JSON güvenli forma çevirir."""
        serialized = dict(exit_info)
        serialized["timestamp"] = self._coerce_maker_exit_timestamp(
            serialized.get("timestamp")
        ).isoformat()
        return serialized

    def _persist_maker_exit_state(self) -> None:
        """Aktif maker-exit ve retry state'i restart recovery için kalıcı state'e yazar."""
        try:
            active_payload = {
                symbol: self._serialize_maker_exit_info(exit_info)
                for symbol, exit_info in self.active_maker_exits.items()
            }
            self.stats_tracker.positions_state[self.MAKER_EXIT_STATE_KEY] = {
                "active": active_payload,
                "retry": dict(self._maker_exit_retry_state),
                "ts": pd.Timestamp.now(tz="UTC").isoformat(),
            }
            self.stats_tracker._save_positions_state()
        except Exception as exc:
            logger.debug(f"Maker-exit state kaydedilemedi: {exc}")

    def _restore_persisted_maker_exit_state(self) -> None:
        """Restart sonrası positions_state içindeki maker-exit takibini geri yükler."""
        try:
            raw_state = self.stats_tracker.positions_state.get(self.MAKER_EXIT_STATE_KEY, {})
            if not isinstance(raw_state, dict):
                return

            active_payload = raw_state.get("active", {})
            if isinstance(active_payload, dict):
                restored: Dict[str, Dict[str, Any]] = {}
                active_signal_ids = set(self.stats_tracker.active_signals.keys())
                for symbol, raw_exit in active_payload.items():
                    if not isinstance(raw_exit, dict):
                        continue
                    signal_id = str(raw_exit.get("signal_id", "") or "")
                    if signal_id and signal_id not in active_signal_ids:
                        continue
                    exit_info = dict(raw_exit)
                    exit_info["timestamp"] = self._coerce_maker_exit_timestamp(
                        exit_info.get("timestamp")
                    )
                    restored[str(symbol)] = exit_info
                self.active_maker_exits.update(restored)

            retry_payload = raw_state.get("retry", {})
            if isinstance(retry_payload, dict):
                self._maker_exit_retry_state.update(
                    {
                        str(symbol): dict(retry_state)
                        for symbol, retry_state in retry_payload.items()
                        if isinstance(retry_state, dict)
                    }
                )

            if self.active_maker_exits or self._maker_exit_retry_state:
                logger.info(
                    "Maker-exit restart state yüklendi: "
                    f"active={len(self.active_maker_exits)}, "
                    f"retry={len(self._maker_exit_retry_state)}"
                )
        except Exception as exc:
            logger.debug(f"Maker-exit state geri yüklenemedi: {exc}")

    @staticmethod
    def _infer_maker_exit_type(order_link_id: str) -> str:
        """Maker-exit orderLinkId içinden exit tipini türetir."""
        normalized = f"_{str(order_link_id or '').upper()}_"
        for exit_type in ("TRAILING", "PARTIAL"):
            if f"_{exit_type}_" in normalized:
                return exit_type
        return "UNKNOWN"

    def _recover_live_maker_exits_from_open_orders(self) -> None:
        """
        Restart sonrası açık reduceOnly maker-exit emirlerini bot state'ine bağlar.

        Veri kontratı:
        - Yalnız `MX_` orderLinkId taşıyan açık emirler maker-exit kabul edilir.
        - Emir, aynı semboldeki aktif sinyale bağlanır.
        """
        if self._maker_exit_open_order_recovery_done:
            return
        self._maker_exit_open_order_recovery_done = True
        if not self.execution_enabled or not self.bybit_client:
            return

        recovered = 0
        symbols = sorted(
            {
                signal.symbol
                for signal in self.stats_tracker.active_signals.values()
                if getattr(signal, "symbol", None)
            }
        )
        for symbol in symbols:
            if symbol in self.active_maker_exits:
                continue
            try:
                open_orders = self.bybit_client.get_open_orders(symbol)
            except Exception as exc:
                logger.debug(f"[{symbol}] Maker-exit recovery açık emir sorgusu hata: {exc}")
                continue
            if not open_orders:
                continue

            signal_id = next(
                (
                    sid
                    for sid, signal in self.stats_tracker.active_signals.items()
                    if signal.symbol == symbol
                ),
                "",
            )
            for order in open_orders:
                order_link_id = str(order.get("orderLinkId", "") or "")
                if not order_link_id.startswith("MX_"):
                    continue
                try:
                    qty = float(order.get("leavesQty") or order.get("qty") or 0.0)
                    filled_qty = float(order.get("cumExecQty") or 0.0)
                    orig_qty = max(qty + filled_qty, qty)
                    price = float(order.get("price") or 0.0)
                except (TypeError, ValueError):
                    continue
                if qty <= 0 or orig_qty <= 0:
                    continue

                created_timestamp_ms = _coerce_int(order.get("createdTime"), -1)
                try:
                    if created_timestamp_ms < 0:
                        raise ValueError("createdTime eksik")
                    timestamp = pd.to_datetime(created_timestamp_ms, unit="ms", utc=True)
                except Exception:
                    timestamp = pd.Timestamp.now(tz="UTC")

                self.active_maker_exits[symbol] = {
                    "order_id": order.get("orderId"),
                    "order_link_id": order_link_id,
                    "exit_type": self._infer_maker_exit_type(order_link_id),
                    "qty": qty,
                    "orig_qty": orig_qty,
                    "price": price,
                    "timestamp": timestamp,
                    "signal_id": signal_id,
                }
                recovered += 1
                logger.warning(
                    f"[{symbol}] Açık maker-exit emri restart recovery ile bağlandı: "
                    f"order_id={order.get('orderId')}, orderLinkId={order_link_id}"
                )
                break

        if recovered:
            self._persist_maker_exit_state()

    def check_maker_exit_fills(self) -> None:
        """
        Aktif maker-exit emirlerinin fill durumunu kontrol eder.
        
        Fill olduysa:
        - Pozisyonu günceller
        - Stop-market qty'sini günceller (kısmi dolum için)
        - Tracking'den çıkarır
        
        Ana döngüden periyodik olarak çağrılmalı (rate limit koruması için 1-2 saniyede bir).
        """
        self._recover_live_maker_exits_from_open_orders()
        if not self.active_maker_exits:
            return

        self._log_paper_manual_maker_exit_summary()
        
        for symbol, exit_info in list(self.active_maker_exits.items()):
            try:
                order_id = exit_info['order_id']
                signal_id = exit_info.get('signal_id', '')
                
                # Paper trade kontrolü
                if order_id.startswith('PAPER_'):
                    policy = str(
                        exit_info.get('fill_policy')
                        or self.paper_maker_exit_fill_policy
                        or "immediate"
                    ).strip().lower()
                    time_since_placed = (pd.Timestamp.now(tz='UTC') - exit_info['timestamp']).total_seconds()
                    delay_seconds = max(
                        0.0,
                        float(
                            exit_info.get(
                                'fill_delay_seconds',
                                self.paper_maker_exit_fill_delay_seconds,
                            )
                            or 0.0
                        ),
                    )

                    if policy == "manual":
                        logger.debug(
                            f"[{symbol}] PAPER maker-exit manual bekliyor "
                            f"({exit_info['exit_type']}, {time_since_placed:.0f}s)."
                        )
                        continue
                    if policy not in {"immediate", "delayed"}:
                        logger.warning(
                            f"[{symbol}] Geçersiz PAPER_MAKER_EXIT_FILL_POLICY='{policy}', "
                            "immediate kabul edildi."
                        )
                        policy = "immediate"

                    if policy == "delayed" and time_since_placed < delay_seconds:
                        logger.debug(
                            f"[{symbol}] PAPER maker-exit delayed bekliyor: "
                            f"{time_since_placed:.0f}s/{delay_seconds:.0f}s"
                        )
                        continue

                    logger.info(
                        f"[{symbol}] 📝 PAPER: Maker-exit deterministik fill "
                        f"({exit_info['exit_type']}, policy={policy}, {time_since_placed:.0f}s sonra)"
                    )
                    self._handle_maker_exit_fill(
                        symbol,
                        exit_info,
                        exit_info['qty'],
                        fill_price=float(exit_info.get('price', 0) or 0.0),
                    )
                    del self.active_maker_exits[symbol]
                    self._persist_maker_exit_state()
                    continue
                
                # Canlı mod: Order status kontrol et
                order_status = self.bybit_client.get_order_status(
                    symbol,
                    order_id=order_id,
                    order_link_id=exit_info.get('order_link_id'),
                )
                
                if not order_status:
                    logger.debug(f"[{symbol}] Maker-exit order status alınamadı: {order_id}")
                    continue
                
                status = order_status.get('orderStatus', '')
                cum_exec_qty = float(order_status.get('cumExecQty', 0))
                
                # Filled kontrolü (qty-based, status'a kör güvenme)
                eps = 1e-8
                is_fully_filled = cum_exec_qty >= (exit_info['orig_qty'] - eps)
                
                if status == 'Filled' or is_fully_filled:
                    # Tam dolmuş
                    logger.success(
                        f"[{symbol}] Maker-exit FILLED: {exit_info['exit_type']}, "
                        f"qty={cum_exec_qty}/{exit_info['orig_qty']}"
                    )
                    avg_fill_price = float(order_status.get('avgPrice', 0) or 0.0)
                    if avg_fill_price <= 0:
                        avg_fill_price = float(exit_info.get('price', 0) or 0.0)
                    
                    # Pozisyonu kapat/güncelle
                    self._handle_maker_exit_fill(
                        symbol,
                        exit_info,
                        cum_exec_qty,
                        fill_price=avg_fill_price,
                    )
                    
                    # Tracking'den çıkar
                    del self.active_maker_exits[symbol]
                    self._persist_maker_exit_state()
                    
                elif status == 'PartiallyFilled':
                    # Kısmi dolmuş - qty'yi güncelle
                    remaining_qty = max(0.0, exit_info['orig_qty'] - cum_exec_qty)
                    self.active_maker_exits[symbol]['qty'] = remaining_qty
                    self._persist_maker_exit_state()
                    
                    logger.info(
                        f"[{symbol}] Maker-exit PARTIALLY FILLED: "
                        f"{cum_exec_qty}/{exit_info['orig_qty']} (kalan: {remaining_qty})"
                    )
                    
                    # Kısmi dolum event'i
                    if signal_id:
                        self.stats_tracker.record_trade_event(
                            signal_id,
                            "MAKER_EXIT_PARTIAL_FILL",
                            {
                                "exit_type": exit_info['exit_type'],
                                "filled_qty": cum_exec_qty,
                                "remaining_qty": remaining_qty
                            }
                        )
                    
                    # Stop-market qty'sini güncelle (kalan pozisyon için)
                    self._update_stop_for_partial_fill(symbol, cum_exec_qty)
                    
                elif status in ['Cancelled', 'Rejected']:
                    # İptal/Reddedilmiş
                    logger.warning(
                        f"[{symbol}] Maker-exit {status}: {exit_info['exit_type']}, "
                        f"order_id={order_id}"
                    )
                    
                    # Event kaydet
                    if signal_id:
                        self.stats_tracker.record_trade_event(
                            signal_id,
                            f"MAKER_EXIT_{status.upper()}",
                            {"exit_type": exit_info['exit_type'], "order_id": order_id}
                        )
                    
                    # Tracking'den çıkar
                    del self.active_maker_exits[symbol]
                    self._persist_maker_exit_state()
                    
            except Exception as e:
                logger.error(f"[{symbol}] Maker-exit fill kontrolü hatası: {e}", exc_info=True)

    def _log_paper_manual_maker_exit_summary(self) -> None:
        """Manual paper maker-exit bekleyenlerini operasyonel özet olarak loglar."""
        now = time.time()
        elapsed = now - self._last_paper_manual_maker_exit_summary_at
        if elapsed < self._paper_manual_maker_exit_summary_interval_seconds:
            return

        pending_symbols = []
        for symbol, exit_info in self.active_maker_exits.items():
            order_id = str(exit_info.get("order_id", ""))
            policy = str(
                exit_info.get("fill_policy")
                or self.paper_maker_exit_fill_policy
                or "immediate"
            ).strip().lower()
            if order_id.startswith("PAPER_") and policy == "manual":
                pending_symbols.append(symbol)

        if not pending_symbols:
            return

        self._last_paper_manual_maker_exit_summary_at = now
        pending_symbol_text = ",".join(sorted(pending_symbols))
        logger.info(
            f"PAPER maker-exit manual pending count: {len(pending_symbols)} | "
            f"symbols={pending_symbol_text}"
        )

    def _handle_maker_exit_fill(
        self,
        symbol: str,
        exit_info: Dict[str, Any],
        filled_qty: float,
        fill_price: Optional[float] = None,
    ) -> None:
        """
        Maker-exit fill olduğunda pozisyonu günceller.
        
        Args:
            symbol: Sembol adı
            exit_info: Exit bilgileri
            filled_qty: Dolmuş miktar
            fill_price: Ortalama dolum fiyatı (varsa)
        """
        try:
            signal_id = exit_info.get('signal_id', '')
            exit_type = exit_info['exit_type']
            effective_fill_price = float(fill_price or 0.0) if fill_price is not None else 0.0
            if effective_fill_price <= 0:
                effective_fill_price = float(exit_info.get('price', 0) or 0.0)
            
            # Event kaydet
            if signal_id:
                self.stats_tracker.record_trade_event(
                    signal_id,
                    "MAKER_EXIT_FILLED",
                    {
                        "exit_type": exit_type,
                        "filled_qty": filled_qty,
                        "price": effective_fill_price
                    }
                )
            
            # Telegram bildirimi - İyileştirilmiş format
            if self.stats_tracker.alert_manager and signal_id:
                signal_summary = self.stats_tracker.get_tracked_signal_summary(signal_id)
                if signal_summary:
                    # Yüzde hesapla
                    position_size = float(
                        signal_summary.get('position_size')
                        or signal_summary.get('qty', 0)
                        or 0
                    )
                    if position_size > 0:
                        closed_pct = (filled_qty / position_size * 100)
                        remaining_pct = 100 - closed_pct
                        remaining_qty = position_size - filled_qty
                    else:
                        closed_pct = 0
                        remaining_pct = 0
                        remaining_qty = 0
                    
                    # R değeri hesapla
                    current_price = effective_fill_price
                    directional_r = self._compute_directional_r(signal_summary, current_price) if current_price > 0 else 0
                    realized_r = directional_r * (filled_qty / position_size) if position_size > 0 else 0
                    
                    self.stats_tracker.alert_manager.send_alert(
                        f"✅ *MAKER EXIT FILLED*\n\n"
                        f"🪙 Sembol: `{signal_summary['symbol']}`\n"
                        f"📊 Tip: `{exit_type}`\n"
                        f"💰 Kapatılan: `{filled_qty}` ({closed_pct:.1f}%)\n"
                        f"📦 Kalan: `{remaining_qty}` ({remaining_pct:.1f}%)\n"
                        f"💵 Fiyat: `{current_price}`\n"
                        f"📈 Anlık R: `{directional_r:+.2f}R`\n"
                        f"💎 Realize Edilen R: `{realized_r:+.2f}R`",
                        "maker_exit_filled"
                    )
                else:
                    # Fallback - signal bulunamadı
                    self.stats_tracker.alert_manager.send_alert(
                        f"✅ *MAKER EXIT FILLED*\n\n"
                        f"🪙 Sembol: `{symbol}`\n"
                        f"📊 Tip: `{exit_type}`\n"
                        f"💰 Miktar: `{filled_qty}`\n"
                        f"💵 Fiyat: `{effective_fill_price}`",
                        "maker_exit_filled"
                    )
            elif self.stats_tracker.alert_manager:
                # signal_id yok - basit mesaj
                self.stats_tracker.alert_manager.send_alert(
                    f"✅ *MAKER EXIT FILLED*\n\n"
                    f"🪙 Sembol: `{symbol}`\n"
                    f"📊 Tip: `{exit_type}`\n"
                    f"💰 Miktar: `{filled_qty}`\n"
                    f"💵 Fiyat: `{effective_fill_price}`",
                    "maker_exit_filled"
                )
            
            # Partial exit ise state güncelle
            if exit_type == 'PARTIAL' and signal_id:
                # Şimdi gerçekten partial profit alındı
                signal = self.stats_tracker.active_signals.get(signal_id)
                if signal:
                    base_qty_raw = getattr(signal, "remaining_qty_after_partial", None)
                    if base_qty_raw is None:
                        base_qty_raw = getattr(signal, "qty", 0.0)
                    try:
                        base_qty = max(0.0, float(base_qty_raw or 0.0))
                    except (TypeError, ValueError):
                        base_qty = 0.0
                    partial_qty = max(0.0, float(filled_qty or 0.0))
                    remaining_qty = max(0.0, base_qty - partial_qty)
                    self.stats_tracker.mark_signal_as_pp_hit(
                        signal_id,
                        effective_fill_price,
                        partial_profit_qty=partial_qty,
                        remaining_qty=remaining_qty,
                    )
                    self._update_stop_for_partial_fill(symbol, filled_qty)
            
            logger.success(f"[{symbol}] Maker-exit fill işlendi: {exit_type}, qty={filled_qty}")
            
        except Exception as e:
            logger.error(f"[{symbol}] Maker-exit fill handling hatası: {e}", exc_info=True)

    @staticmethod
    def _resolve_paper_maker_exit_price(
        exit_type: str,
        signal_summary: Dict[str, Any],
    ) -> float:
        """Paper maker-exit için deterministik ve izlenebilir fill fiyatı seçer."""
        normalized_exit_type = str(exit_type or "").strip().upper()
        if normalized_exit_type == "TRAILING":
            for key in ("sl_price", "entry_price"):
                try:
                    price = float(signal_summary.get(key, 0.0) or 0.0)
                    if price > 0:
                        return price
                except (TypeError, ValueError):
                    continue

        for key in ("current_price", "partial_profit_price", "entry_price"):
            try:
                price = float(signal_summary.get(key, 0.0) or 0.0)
                if price > 0:
                    return price
            except (TypeError, ValueError):
                continue
        return 0.0

    def _update_stop_for_partial_fill(self, symbol: str, filled_qty: float) -> None:
        """
        Kısmi dolum sonrası stop-market durumunu kontrol eder.
        
        Bybit'te stop-loss genelde pozisyona bağlı çalışır (otomatik güncellenir).
        Bu fonksiyon sadece kontrol ve loglama yapar.
        
        Args:
            symbol: Sembol adı
            filled_qty: Dolmuş miktar
        """
        try:
            # Bybit'te stop-loss pozisyona bağlı, genelde otomatik güncellenir
            # Ama güvenlik için kontrol edelim
            position = self.bybit_client.get_position(symbol)
            if position:
                remaining_size = abs(float(position.get('size', 0)))
                logger.debug(
                    f"[{symbol}] Kısmi dolum sonrası kalan pozisyon: {remaining_size} "
                    f"(filled: {filled_qty})"
                )
            
        except Exception as e:
            logger.debug(f"[{symbol}] Stop güncelleme kontrolü hatası: {e}")
