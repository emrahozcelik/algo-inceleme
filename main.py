
# Automaton_SMC/main.py
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple, cast

from dotenv import load_dotenv
from loguru import logger
import pandas as pd

# --- Gerekli Modül Importları ---
from bybit_client import BybitClient, CopyTradeManager
from bybit_private_ws_recorder import BybitPrivateWebSocketRecorder
from data_loader import DataLoader
from exceptions import InvalidDataError
from schemas import FinalSignalModel
from alert_manager import AlertManager
from stats_tracker import StatsTracker
from trade_executor import TradeExecutor
from utils import (
    ensure_aware_utc,
    normalize_timeframe,
    parse_timeframe_minutes,
)
from smc_analyzer import SMCAnalyzer
from signal_mapper import map_smc_to_final_signal
from signal_gate import SignalGate
from paper_reporting import PaperReportingService
from config_provider import (
    DEFAULT_MAIN_TIMEFRAME,
    build_app_runtime_config,
    build_bybit_runtime_config,
    build_copy_trade_config,
    build_data_loader_config,
    build_trading_config,
    build_smc_config,
    describe_config_sources,
    env_bool,
    format_config_source_summary,
    validate_live_execution_config,
)


SUPPORTED_MAIN_TIMEFRAMES = {"1", "3", "5", "15", "30", "60", "120", "240", "360", "720", "D"}
PRIMARY_MAIN_TIMEFRAME = DEFAULT_MAIN_TIMEFRAME
ACTIVE_SUMMARY_INTERVAL_SECONDS = 3600
STATUS_SUMMARY_INTERVAL_SECONDS = 3 * 3600
PERFORMANCE_SUMMARY_INTERVAL_SECONDS = 6 * 3600


def validate_config(config: Dict[str, Any]) -> None:
    """Yapılandırma dosyasındaki temel parametreleri doğrular."""
    required_keys = ['symbols', 'main_timeframe', 'analysis_interval']
    for key in required_keys:
        if not config.get(key):
            raise ValueError(f"Zorunlu config parametresi eksik: {key}")

    # MAIN_TIMEFRAME .env değerini kanonik forma çek (örn: 1D -> D)
    raw_main_timeframe = config.get('main_timeframe')
    if raw_main_timeframe is None:
        raise ValueError("Zorunlu config parametresi eksik: main_timeframe")

    normalized_main_timeframe = normalize_timeframe(raw_main_timeframe)
    if normalized_main_timeframe not in SUPPORTED_MAIN_TIMEFRAMES:
        raise ValueError(
            f"Geçersiz ana zaman aralığı (main_timeframe): {config.get('main_timeframe')} "
            f"(normalize={normalized_main_timeframe})"
        )
    config['main_timeframe'] = normalized_main_timeframe

    logger.info("Yapılandırma başarıyla doğrulandı.")

def setup_logging(bot_instance: "SimpleTradingBot", log_level: str = "INFO") -> None:
    """Loguru için log kurulumunu yapar."""
    logger.remove()
    log_format = "{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}"
    logger.add(sys.stderr, level=log_level.upper(), format=log_format)
    logger.add(
        "logs/automaton_smc_{time:YYYY-MM-DD_HH-mm-ss}.log",
        rotation=bot_instance.should_rotate_log,
        retention=3,
        level=log_level.upper(),
        format=log_format,
        encoding='utf-8'
    )
    logger.info("Loglama kurulumu tamamlandı.")


def build_runtime_config() -> Dict[str, Any]:
    """
    Çalışma zamanı yapılandırmasını ortam değişkenlerinden üretir.

    Veri kontratı:
    - Dönen sözlük validate_config tarafından tüketilmeye hazır olmalıdır.
    - MAIN_TIMEFRAME kanonik forma normalize edilir.
    """
    return asdict(build_app_runtime_config(context="live"))


def main() -> None:
    """Canlı SMC botunu başlatır."""
    load_dotenv(dotenv_path=".env")
    config = build_runtime_config()

    try:
        validate_config(config)
    except ValueError as exc:
        logger.critical(f"Yapılandırma hatası: {exc}")
        sys.exit(1)

    bot = SimpleTradingBot(config)
    setup_logging(bot, config.get("log_level", "INFO"))

    try:
        logger.info("--- Basit Trading Bot Başlatılıyor ---")
        bot.initialize_services()
        bot.warmup_system()
        logger.info("--- Ana Analiz Döngüsü Başlatılıyor ---")
        bot.run_analysis_cycle()
    except Exception as exc:
        logger.critical(f"Uygulama başlatılamadı: {exc}", exc_info=True)
        sys.exit(1)
    finally:
        bot.stop_background_services()


class SimpleTradingBot:
    """
    SMC (Smart Money Concepts) stratejisini kullanan ticaret botu.
    """
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.services: Dict[str, Any] = {}
        self.analyzers: Dict[str, Any] = {}
        self.last_analysis_times: Dict[str, float] = {}
        self._last_processed_closed_bar_ts: Dict[str, datetime] = {}
        self._active_trade_heartbeat_seconds = max(
            1,
            int(config.get("active_trade_heartbeat_seconds", 10) or 10),
        )
        self._candle_close_aligned_scan = self._coerce_config_bool(
            config.get("candle_close_aligned_scan", False),
            default=False,
        )
        self._candle_close_scan_grace_seconds = max(
            0,
            int(config.get("candle_close_scan_grace_seconds", 5) or 0),
        )
        self._telegram_active_summary_interval_seconds = max(
            60,
            int(
                config.get(
                    "telegram_active_summary_interval_seconds",
                    ACTIVE_SUMMARY_INTERVAL_SECONDS,
                )
                or ACTIVE_SUMMARY_INTERVAL_SECONDS
            ),
        )
        self._telegram_active_summary_align_to_interval = self._coerce_config_bool(
            config.get("telegram_active_summary_align_to_interval", True),
            default=True,
        )
        self._telegram_status_summary_interval_seconds = max(
            0,
            int(
                config.get(
                    "telegram_status_summary_interval_seconds",
                    STATUS_SUMMARY_INTERVAL_SECONDS,
                )
                or 0
            ),
        )
        self._telegram_status_summary_interval_cycles = max(
            0,
            int(config.get("telegram_status_summary_interval_cycles", 0) or 0),
        )
        self._telegram_decision_summary_reset_seconds = max(
            60,
            int(
                config.get(
                    "telegram_decision_summary_reset_seconds",
                    4 * 3600,
                )
                or 4 * 3600
            ),
        )
        self._telegram_decision_window_started_ts = time.time()
        self._telegram_filtered_decisions: Dict[str, Dict[str, Any]] = {}
        self._telegram_unprocessed_decisions: Dict[str, Dict[str, Any]] = {}
        self._telegram_performance_summary_interval_seconds = max(
            0,
            int(
                config.get(
                    "telegram_performance_summary_interval_seconds",
                    PERFORMANCE_SUMMARY_INTERVAL_SECONDS,
                )
                or 0
            ),
        )
        self._telegram_performance_summary_interval_cycles = max(
            0,
            int(config.get("telegram_performance_summary_interval_cycles", 0) or 0),
        )
        self._next_full_scan_ts: Optional[float] = None
        self._preserve_latest_closed_bar_for_warmup = False
        self._cycle_count = 0
        self.log_rotation_threshold = 120
        # SMC stratejisi aktif
        self.strategy_mode = 'smc'
        
        # Circuit Breaker: Ardışık hata sayacı (API çökmesi koruması)
        self._consecutive_errors: Dict[str, int] = {}  # symbol -> error count
        self._circuit_breaker_threshold = int(config.get("circuit_breaker_threshold", 5))
        self._circuit_breaker_cooldown = int(config.get("circuit_breaker_cooldown_seconds", 300))
        self._circuit_open_until: Dict[str, float] = {}  # symbol -> timestamp
        logger.info("🎯 Strateji Modu: SMC (Smart Money Concepts - MSS/BOS)")

    @staticmethod
    def _coerce_config_bool(value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}

    @staticmethod
    def _short_decision_reason(reason: Any, fallback: str = "unknown") -> str:
        reason_text = str(reason or fallback or "unknown").strip()
        reason_map = {
            "active_signal_exists": "Aktif sinyal var",
            "cooldown_active": "Cooldown",
            "max_concurrent_reached": "Max işlem limiti",
            "duplicate_pattern": "Duplicate pattern",
            "executor_rejected": "Executor reddi",
            "signal_mapping_failed": "Mapper hatası",
            "rejected_structure_disabled": "Mod kapalı",
            "rejected_entry_disabled": "Entry kapalı",
            "rejected_duplicate_event": "Duplicate event",
            "rejected_invalid_pivot_range": "Pivot range",
            "rejected_stale_event": "Eski event",
            "rejected_breakout_quality": "Breakout kalite",
            "rejected_breakout_entry_mode_skip": "Breakout skip",
            "rejected_limit_retest_guard": "Limit retest guard",
            "rejected_signal_build_failed": "Signal build",
            "rejected_internal_confluence": "Internal confluence",
        }
        mapped = reason_map.get(reason_text)
        if mapped:
            return mapped
        return reason_text.replace("_", " ")[:48]

    @staticmethod
    def _decision_reason_description(
        reason: Any,
        status: Any = None,
    ) -> str:
        reason_text = str(reason or status or "unknown").strip()
        detail_map = {
            "active_signal_exists": "Sembolde zaten aktif/pending sinyal var.",
            "cooldown_active": "Sembol cooldown penceresinde.",
            "max_concurrent_reached": "Maksimum eş zamanlı işlem limiti dolu.",
            "duplicate_pattern": "Aynı setup yakın zamanda kaydedildi.",
            "executor_rejected": "TradeExecutor emir kabulüne geçirmedi.",
            "signal_mapping_failed": "SMC sinyali execution kontratına çevrilemedi.",
            "internal_mss_disabled": "Internal MSS yapı tespiti config'de kapalı.",
            "internal_bos_disabled": "Internal BOS yapı tespiti config'de kapalı.",
            "swing_mss_disabled": "Swing MSS yapı tespiti config'de kapalı.",
            "swing_bos_disabled": "Swing BOS yapı tespiti config'de kapalı.",
            "internal_mss_momentum_entry_disabled": "Internal MSS entry üretimi kapalı.",
            "internal_bos_momentum_entry_disabled": "Internal BOS entry üretimi kapalı.",
            "swing_mss_momentum_entry_disabled": "Swing MSS entry üretimi kapalı.",
            "swing_bos_momentum_entry_disabled": "Swing BOS entry üretimi kapalı.",
            "unsupported_structure_event": "Bu yapı/event kombinasyonu desteklenmiyor.",
            "pivot_range_missing_or_inverted": "Pivot high/low aralığı eksik veya ters.",
            "body_ratio_too_low": "Breakout mum gövdesi minimum oranı karşılamadı.",
            "range_atr_too_low": "Breakout mum range'i ATR eşiğinin altında.",
            "breaker_candle_too_large": "Breakout mumu maksimum ATR range sınırını aştı.",
            "close_beyond_too_small": "Kapanış kırılan seviyenin yeterince ötesinde değil.",
            "close_location_too_weak": "Kapanış mumun güçlü tarafında değil.",
            "opposite_wick_too_large": "Ters fitil oranı izin verilen sınırı aştı.",
            "grade_too_low": "Breakout kalite skoru minimum sınıf/eşik altında.",
            "entry_mode_skip": "Breakout sınıfı mevcut entry modunda işlem üretmiyor.",
            "confirmation_reclaimed": "Teyit beklerken fiyat kırılan seviyeyi geri aldı.",
            "c_limit_retest_stale_event": "C kalite limit retest sadece taze event için kabul ediliyor.",
            "c_close_beyond_too_large": "C kalite kırılım retest için fazla uzak kapandı.",
            "stop_level_unavailable": "MSS stop seviyesi üretilemedi.",
            "invalid_risk": "Entry ve stop ilişkisi pozitif risk üretmedi.",
            "stop_distance_too_wide": "Stop mesafesi maksimum breakout sınırını aştı.",
            "momentum_signal_build_failed": "Momentum sinyal modeli oluşturulamadı.",
            "unsupported_event_type": "Event tipi MSS/BOS dışında.",
            "internal_confluence_filter": "Internal kırılım swing confluence filtresine takıldı.",
        }
        detail = detail_map.get(reason_text)
        if detail:
            return detail
        if "event_timestamp_already_processed" in reason_text:
            return "Aynı MSS/BOS event zamanı daha önce işlendi."
        if ">" in reason_text:
            return "Event yaşı izin verilen maksimum bar sayısını aştı."
        return ""

    def _reset_telegram_decision_window_if_needed(
        self,
        now_ts: Optional[float] = None,
    ) -> None:
        ts = time.time() if now_ts is None else now_ts
        elapsed = ts - self._telegram_decision_window_started_ts
        if elapsed < self._telegram_decision_summary_reset_seconds:
            return
        self._telegram_decision_window_started_ts = ts
        self._telegram_filtered_decisions.clear()
        self._telegram_unprocessed_decisions.clear()

    def _record_telegram_decision(
        self,
        *,
        category: str,
        symbol: Any,
        reason: Any,
        source: str,
        status: Any = None,
        structure_type: Any = None,
        event_type: Any = None,
    ) -> None:
        self._reset_telegram_decision_window_if_needed()
        symbol_text = str(symbol or "N/A").strip().upper() or "N/A"
        structure_text = str(structure_type or "").strip().upper()
        event_text = str(event_type or "").strip().upper()
        mode_text = ""
        if structure_text or event_text:
            mode_prefix = structure_text[:1] if structure_text else "?"
            mode_text = f"{mode_prefix}-{event_text or '?'}"
        reason_text = self._short_decision_reason(reason, fallback=str(status or "unknown"))
        description = self._decision_reason_description(reason, status=status)
        key = "|".join([symbol_text, mode_text, reason_text, source])
        bucket = (
            self._telegram_filtered_decisions
            if category == "filtered"
            else self._telegram_unprocessed_decisions
        )
        entry = bucket.setdefault(
            key,
            {
                "symbol": symbol_text,
                "mode": mode_text,
                "reason": reason_text,
                "description": description,
                "source": source,
                "count": 0,
            },
        )
        if description and not entry.get("description"):
            entry["description"] = description
        entry["count"] = int(entry.get("count", 0)) + 1

    def _collect_smc_analysis_decisions(
        self,
        records: List[Dict[str, Any]],
        *,
        warmup: bool,
    ) -> None:
        if warmup:
            return
        for record in records:
            status = str(
                record.get("lifecycle_status")
                or record.get("analyzer_status")
                or ""
            ).strip()
            if not status or status in {"signal_generated", "detected"}:
                continue
            if status == "pending_breakout_confirmation":
                continue
            if not (
                status.startswith("rejected_")
                or status.startswith("signal_skipped_")
                or status.startswith("trade_skipped_")
                or "filtered" in status
            ):
                continue
            if self._should_skip_telegram_swing_decision(record):
                continue
            self._record_telegram_decision(
                category="filtered",
                symbol=record.get("symbol"),
                reason=record.get("analyzer_reason") or status,
                status=status,
                source="analyzer",
                structure_type=record.get("structure_type"),
                event_type=record.get("event_type") or record.get("source_mode"),
            )

    def _should_skip_telegram_swing_decision(self, record: Dict[str, Any]) -> bool:
        """Kapalı swing sinyal tiplerini Telegram karar özetinden gizler."""
        structure_type = str(record.get("structure_type") or "").strip().upper()
        if structure_type != "SWING":
            return False

        event_type = str(
            record.get("event_type") or record.get("source_mode") or ""
        ).strip().upper()
        reason = str(record.get("analyzer_reason") or "").strip().lower()

        if event_type == "MSS":
            return not (
                self._coerce_config_bool(self.config.get("swing_mss_enabled"), False)
                and self._coerce_config_bool(
                    self.config.get("swing_mss_momentum_entry"),
                    False,
                )
            )
        if event_type == "BOS":
            return not (
                self._coerce_config_bool(self.config.get("swing_bos_enabled"), False)
                and self._coerce_config_bool(
                    self.config.get("swing_bos_momentum_entry"),
                    False,
                )
            )

        return reason.startswith("swing_") and reason.endswith("_disabled")

    @staticmethod
    def _decision_bucket_summary(bucket: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        total = sum(int(item.get("count", 0)) for item in bucket.values())
        entries = sorted(
            bucket.values(),
            key=lambda item: (-int(item.get("count", 0)), str(item.get("symbol", ""))),
        )
        return {"total": total, "items": entries[:6]}

    def _telegram_decision_summary(self) -> Dict[str, Any]:
        self._reset_telegram_decision_window_if_needed()
        return {
            "window_hours": self._telegram_decision_summary_reset_seconds / 3600,
            "filtered": self._decision_bucket_summary(self._telegram_filtered_decisions),
            "unprocessed": self._decision_bucket_summary(self._telegram_unprocessed_decisions),
        }

    def _normalize_dt_utc(self, value: Any) -> Optional[datetime]:
        """Datetime alanlarını aware UTC formuna normalize eder."""
        if not isinstance(value, datetime):
            return None
        try:
            return ensure_aware_utc(value)
        except Exception:
            return None

    @staticmethod
    def _resolve_closed_bar_ts(raw_ts: Any, timeframe: str) -> Any:
        """
        OHLC kaynağındaki bar timestamp'ini kapalı bar zamanına çevirir.
        Bybit mum timestamp'i open time olduğundan timeout/fill hesapları için
        close time (open + timeframe) kullanılır.
        """
        if raw_ts is None:
            return None
        try:
            tf_minutes = max(1, int(parse_timeframe_minutes(str(timeframe))))
        except Exception:
            return raw_ts
        try:
            normalized_raw_ts = ensure_aware_utc(raw_ts)
            if normalized_raw_ts is None:
                return raw_ts
            return normalized_raw_ts + timedelta(minutes=tf_minutes)
        except Exception:
            return raw_ts

    def _extract_latest_closed_bar_ts(
        self,
        candles: Optional[pd.DataFrame],
        include_forming_candle: bool,
        timeframe: str,
    ) -> Optional[datetime]:
        """
        Candle setinden son kapalı mumun close timestamp'ini döndürür.
        Veri kontratı:
        - include_forming_candle=False ise son bar kapalı kabul edilir.
        - include_forming_candle=True ise son kapalı bar bir önceki bardır.
        """
        if candles is None or candles.empty:
            return None

        target_index = -2 if include_forming_candle else -1
        if include_forming_candle and len(candles) < 2:
            return None

        try:
            candle_row = candles.iloc[target_index]
        except Exception:
            return None

        raw_ts = candle_row.get("timestamp", None)
        if raw_ts is None and hasattr(candle_row, "name"):
            raw_ts = candle_row.name
        resolved_ts = self._resolve_closed_bar_ts(raw_ts, timeframe)
        return self._normalize_dt_utc(resolved_ts)

    def _has_new_closed_bar(
        self,
        symbol: str,
        closed_bar_ts: Optional[datetime],
    ) -> bool:
        """
        Aynı kapalı mum üzerinde tekrar sinyal analizini engeller.
        """
        if closed_bar_ts is None:
            return True
        previous_ts = self._last_processed_closed_bar_ts.get(symbol)
        if previous_ts is None:
            return True
        return closed_bar_ts > previous_ts

    def _next_active_summary_timestamp(self, from_timestamp: Optional[float] = None) -> float:
        """
        Bir sonraki aktif sinyal özeti zamanının UNIX timestamp değerini döndürür.
        """
        ts = time.time() if from_timestamp is None else from_timestamp
        interval = self._telegram_active_summary_interval_seconds
        if not self._telegram_active_summary_align_to_interval:
            return ts + interval
        return ((int(ts) // interval) + 1) * interval

    def _main_timeframe_seconds(self) -> int:
        """Ana timeframe'i saniyeye çevirir."""
        timeframe = self.config.get('main_timeframe', DEFAULT_MAIN_TIMEFRAME)
        try:
            return max(60, int(parse_timeframe_minutes(str(timeframe))) * 60)
        except Exception:
            return 15 * 60

    def _next_candle_scan_timestamp(self, from_timestamp: Optional[float] = None) -> float:
        """
        Bir sonraki kapalı mumun hemen ardından çalışacak full scan zamanını döndürür.
        Bybit/crypto candle boundary'leri UTC epoch'a hizalı kabul edilir.
        """
        ts = time.time() if from_timestamp is None else from_timestamp
        timeframe_seconds = self._main_timeframe_seconds()
        grace = float(self._candle_close_scan_grace_seconds)
        current_boundary = (int(ts) // timeframe_seconds) * timeframe_seconds
        current_scan_ts = current_boundary + grace
        if ts < current_scan_ts:
            return current_scan_ts
        return current_boundary + timeframe_seconds + grace

    def _is_inside_candle_close_scan_grace(
        self,
        from_timestamp: Optional[float] = None,
    ) -> bool:
        """Startup/warmup anı candle close + grace penceresinin içindeyse True."""
        if not self._candle_close_aligned_scan:
            return False
        grace = float(self._candle_close_scan_grace_seconds)
        if grace <= 0:
            return False
        ts = time.time() if from_timestamp is None else from_timestamp
        timeframe_seconds = self._main_timeframe_seconds()
        current_boundary = (int(ts) // timeframe_seconds) * timeframe_seconds
        return current_boundary <= ts < current_boundary + grace

    def _warmup_candles_excluding_latest_closed(
        self,
        candles: Optional[pd.DataFrame],
        include_forming_candle: bool,
        timeframe: str,
    ) -> Tuple[pd.DataFrame, Optional[datetime]]:
        """
        Candle-aligned startup grace sırasında son kapalı mumu canlı scan'e bırakır.
        Warmup yine tarihsel trend state'i kurar, fakat yeni kapanmış barı processed
        olarak işaretlemez.
        """
        if candles is None:
            return pd.DataFrame(), None
        if candles.empty:
            return candles, None

        if include_forming_candle:
            if len(candles) <= 2:
                return cast(pd.DataFrame, candles.iloc[0:0].copy()), None
            warmup_candles = cast(pd.DataFrame, candles.iloc[:-2].copy())
        else:
            if len(candles) <= 1:
                return cast(pd.DataFrame, candles.iloc[0:0].copy()), None
            warmup_candles = cast(pd.DataFrame, candles.iloc[:-1].copy())

        processed_closed_bar_ts = self._extract_latest_closed_bar_ts(
            warmup_candles,
            include_forming_candle=False,
            timeframe=timeframe,
        )
        return warmup_candles, processed_closed_bar_ts

    def _ensure_next_full_scan_timestamp(self, now_ts: Optional[float] = None) -> None:
        if not self._candle_close_aligned_scan:
            return
        if self._next_full_scan_ts is None:
            self._next_full_scan_ts = self._next_candle_scan_timestamp(now_ts)

    def _full_scan_due(self, now_ts: float) -> bool:
        if not self._candle_close_aligned_scan:
            return True
        self._ensure_next_full_scan_timestamp(now_ts)
        return self._next_full_scan_ts is not None and now_ts >= self._next_full_scan_ts

    def _advance_full_scan_schedule(self, now_ts: Optional[float] = None) -> None:
        if not self._candle_close_aligned_scan:
            return
        ts = time.time() if now_ts is None else now_ts
        self._ensure_next_full_scan_timestamp(ts)
        timeframe_seconds = self._main_timeframe_seconds()
        while self._next_full_scan_ts is not None and self._next_full_scan_ts <= ts:
            self._next_full_scan_ts += timeframe_seconds

    def _seconds_until_full_scan(self, now_ts: Optional[float] = None) -> float:
        if not self._candle_close_aligned_scan:
            return 0.0
        ts = time.time() if now_ts is None else now_ts
        self._ensure_next_full_scan_timestamp(ts)
        if self._next_full_scan_ts is None:
            return 0.0
        return max(0.0, self._next_full_scan_ts - ts)

    def _active_signal_count(self) -> int:
        stats_tracker = self.services.get('stats_tracker')
        if not stats_tracker:
            return 0
        return len(getattr(stats_tracker, 'active_signals', {}) or {})

    def _loop_sleep_duration(
        self,
        *,
        loop_duration: float,
        active_signal_count: int,
    ) -> float:
        idle_interval = max(1.0, float(self.config.get('analysis_interval', 6) or 6))
        if not self._candle_close_aligned_scan:
            return max(0.0, idle_interval - loop_duration)

        cadence = (
            float(self._active_trade_heartbeat_seconds)
            if active_signal_count > 0
            else idle_interval
        )
        seconds_until_scan = self._seconds_until_full_scan()
        if seconds_until_scan <= 0:
            return 0.0
        return max(0.0, min(cadence, seconds_until_scan))

    def _get_log_file_size_mb(self, file_path: str) -> float:
        """Log dosyasının boyutunu MB cinsinden döndürür."""
        try:
            if os.path.exists(file_path):
                size_bytes = os.path.getsize(file_path)
                return size_bytes / (1024 * 1024)  # MB'ye çevir
            return 0.0
        except Exception:
            return 0.0

    def should_rotate_log(self, message: Any, file: Any) -> bool:
        """Döngü sayısı veya dosya boyutu bazında log rotasyonu yapar."""
        # Boyut bazlı kontrol (15 MB üzerinde)
        if hasattr(file, 'name') and file.name:
            file_size_mb = self._get_log_file_size_mb(file.name)
            if file_size_mb > 15.0:
                logger.info(f"Log dosyası boyut sınırını aştı: {file_size_mb:.2f} MB")
                return True
        
        # Döngü bazlı kontrol (mevcut mantık)
        if self._cycle_count > 0 and self._cycle_count % self.log_rotation_threshold == 0:
            if not getattr(self, '_log_rotated_for_cycle', False):
                self._log_rotated_for_cycle = True
                return True
        elif self._cycle_count % self.log_rotation_threshold != 0:
            self._log_rotated_for_cycle = False
        return False

    def initialize_services(self):
        """Gerekli servisleri ve analizörleri başlatır."""
        logger.info("Servisler ve analizörler başlatılıyor...")
        try:
            # TradingConfig
            self.services['trading_config'] = build_trading_config(context="live")
            tc = self.services['trading_config']
            if tc.trade_execution_enabled:
                validate_live_execution_config(
                    trading_config=tc,
                    symbols=tc.symbols or self.config.get("symbols", []),
                )

            bybit_runtime_config = build_bybit_runtime_config(context="live")
            base_url = bybit_runtime_config.base_url
                
            live_bybit_client = BybitClient(
                runtime_config=bybit_runtime_config,
            )
            logger.info(f"BYBIT BASE_URL={base_url}")
            self.services['bybit_client'] = live_bybit_client
            data_loader_config = build_data_loader_config(context="live")
            self.services['data_loader_config'] = data_loader_config
            self.services['data_loader'] = DataLoader(
                bybit_client=live_bybit_client,
                config=data_loader_config,
            )
            self.services['alert_manager'] = AlertManager(config=self.config)
            logger.info(
                f"CFG | Exec={tc.trade_execution_enabled} | Leverage={tc.leverage} | "
                f"Risk/Trade=${tc.risk_per_trade_usd} | MaxSL=%{tc.max_signal_sl_distance_pct}"
            )

            # SMC Analyzer (Smart Money Concepts)
            # Tick size provider (DI)
            def _smc_tick_size_provider(symbol: str) -> Optional[float]:
                try:
                    instrument_info = live_bybit_client.get_instrument_info(symbol)
                    if instrument_info and instrument_info.get('tickSize', 0) > 0:
                        return instrument_info['tickSize']
                except Exception as e:
                    logger.warning(f"SMC tick size alınırken hata ({symbol}): {e}")
                return None
            
            # SMC Config (SSoT)
            smc_config = build_smc_config(context="live")
            config_source_rows = describe_config_sources(
                context="live",
                trading_config=tc,
                smc_config=smc_config,
            )
            logger.info(
                "Live config kaynak özeti:\n"
                f"{format_config_source_summary(config_source_rows)}"
            )
            
            self.analyzers['smc'] = SMCAnalyzer(
                config=smc_config,
                tick_size_provider=_smc_tick_size_provider,
                alert_manager=self.services['alert_manager'],
            )
            
            # Aktif modları belirle (loglama için)
            active_modes = []
            if smc_config.mss_bos_mode_enabled:
                mode_info = (
                    f"MSS-only ({len(smc_config.mss_bos_symbols)} sembol)"
                    if smc_config.mss_bos_symbols
                    else "MSS-only (tüm semboller)"
                )
                active_modes.append(mode_info)
            mode_str = " + ".join(active_modes) if active_modes else "HİÇBİRİ"
            
            logger.info(f"✅ SMC Analyzer başlatıldı | Mod: {mode_str}")
            if smc_config.mss_bos_symbols:
                logger.info(f"   └─ MSS sembolleri: {', '.join(smc_config.mss_bos_symbols)}")
            logger.info(f"   └─ Pivot: Internal L=5, Swing L={smc_config.pivot_left}")

            # StatsTracker
            self.services['stats_tracker'] = StatsTracker(
                stats_dir=self.config.get('stats_dir', 'stats'),
                main_timeframe=self.config.get('main_timeframe', DEFAULT_MAIN_TIMEFRAME),
                alert_manager=self.services['alert_manager'],
                trading_config=self.services['trading_config'],
                bybit_client=live_bybit_client,
                data_loader=self.services['data_loader'],
            )
            self.services['signal_gate'] = SignalGate(
                stats_tracker=self.services['stats_tracker'],
            )
            paper_reporter = PaperReportingService(
                stats_tracker=self.services['stats_tracker'],
                app_config=self.config,
                trading_config=tc,
                smc_config=smc_config,
                config_source_rows=config_source_rows,
            )
            self.services['paper_reporter'] = paper_reporter
            if not tc.trade_execution_enabled:
                paper_reporter.write_config_snapshot()
                paper_reporter.write_daily_outputs()

            # CopyTradeManager (DI - opsiyonel)
            copy_trade_config = build_copy_trade_config(context="live")
            copy_trade_manager = CopyTradeManager(
                master_client=live_bybit_client,
                copy_config=copy_trade_config,
                trading_config=self.services['trading_config'],
            )
            if copy_trade_manager.is_enabled:
                self.services['copy_trade_manager'] = copy_trade_manager
                logger.info("🔄 Copy Trade Manager aktif")
                
                # Bağlantıları doğrula
                if not copy_trade_manager.validate_connections():
                    logger.error("❌ Copy Trade bağlantı doğrulaması başarısız!")
                    # Kritik hata olarak değerlendirme - uyarı ver ama devam et
                    logger.warning("⚠️ Copy Trade devre dışı bırakılıyor (bağlantı hatası)")
                    copy_trade_manager = None
                    self.services.pop('copy_trade_manager', None)
            else:
                copy_trade_manager = None
                logger.debug("Copy Trade devre dışı")

            # TradeExecutor (CopyTradeManager enjekte edildi)
            trade_executor = TradeExecutor(
                bybit_client=live_bybit_client,
                stats_tracker=self.services['stats_tracker'],
                trading_config=self.services['trading_config'],
                data_loader=self.services['data_loader'],
                signal_gate=self.services['signal_gate'],
                copy_trade_manager=copy_trade_manager,
            )
            self.services['trade_executor'] = trade_executor
            self._start_private_ws_recorder(
                bybit_runtime_config=bybit_runtime_config,
                trading_config=tc,
            )

            logger.info("SMC Trading Bot servisleri başarıyla başlatıldı.")
            
            # Sistem başlangıç mesajı gönder
            self.send_startup_message()
            
            # --- ÇÖZÜM: Başlangıçta Borsa ile Güçlü Uzlaştırma ---
            # Analiz döngüsüne başlamadan önce, CSV'den yüklenen aktif sinyalleri
            # borsadaki gerçek pozisyonlarla karşılaştırarak takılı kalmış kayıtları temizle.
            try:
                tc = self.services['trading_config']
                if tc.trade_execution_enabled:
                    logger.info("🔧 Başlangıç: Borsa ile aktif sinyaller uzlaştırılıyor...")
                    stats_tracker: Optional[StatsTracker] = self.services.get(
                        'stats_tracker'
                    )
                    exchange_client: Optional[BybitClient] = self.services.get(
                        'bybit_client'
                    )
                    if stats_tracker and exchange_client:
                        # Bu çağrı, bellekteki aktif sinyalleri borsadaki gerçek durumla karşılaştırır
                        # ve tutarsızlıkları (örn. kapanmış ama CSV'de aktif görünen) temizler.
                        # PERFORMANS: trade_executor parametresi ile pozisyon cache güncellenir
                        stats_tracker.reconcile_with_exchange(
                            exchange_client,
                            trade_executor=trade_executor,
                        )
                        logger.info("✅ Başlangıç uzlaştırması tamamlandı.")
                    else:
                        logger.warning("StatsTracker veya BybitClient bulunamadığı için başlangıç uzlaştırması atlandı.")
                else:
                    logger.info("🔧 Trade execution kapalı; başlangıçta borsa uzlaştırması yapılmayacak (paper trading).")
            except Exception as recon_e:
                logger.error(f"❌ Başlangıç uzlaştırması sırasında kritik hata: {recon_e}", exc_info=True)
            # --- Bitiş ---

            # Başlangıçta aktif sinyalleri kontrol et ve bildir (uzlaştırma sonrası)
            self.check_and_report_initial_active_signals()

            
        except Exception as e:
            logger.critical(f"Başlatma sırasında kritik hata: {e}", exc_info=True)
            raise

    def _start_private_ws_recorder(
        self,
        *,
        bybit_runtime_config: Any,
        trading_config: Any,
    ) -> None:
        if not getattr(trading_config, "trade_execution_enabled", False):
            logger.info("Bybit private WS recorder atlandı: trade execution kapalı.")
            return

        enabled = env_bool("BYBIT_PRIVATE_WS_ENABLED", True, context="live")
        if not enabled:
            logger.info("Bybit private WS recorder config ile kapalı.")
            return

        stats_tracker = self.services.get('stats_tracker')
        if not stats_tracker:
            logger.warning("Bybit private WS recorder atlandı: StatsTracker hazır değil.")
            return

        topics_raw = (
            os.getenv("LIVE_BYBIT_PRIVATE_WS_TOPICS")
            or os.getenv("BYBIT_PRIVATE_WS_TOPICS", "")
        )
        topics = [
            topic.strip()
            for topic in topics_raw.split(",")
            if topic.strip()
        ] or None
        ws_url = (
            os.getenv("LIVE_BYBIT_PRIVATE_WS_URL")
            or os.getenv("BYBIT_PRIVATE_WS_URL", "")
        ).strip() or None

        recorder = BybitPrivateWebSocketRecorder(
            runtime_config=bybit_runtime_config,
            stats_tracker=stats_tracker,
            topics=topics,
            ws_url=ws_url,
        )
        self.services['bybit_private_ws_recorder'] = recorder
        recorder.start()

    def stop_background_services(self) -> None:
        recorder = self.services.get('bybit_private_ws_recorder')
        if recorder and hasattr(recorder, "stop"):
            try:
                recorder.stop()
            except Exception as exc:
                logger.debug(f"Bybit private WS recorder durdurulurken hata: {exc}")

    def warmup_system(self):
        """Sistem başlangıcında ısınma turu atar (eski sinyalleri temizlemek için)."""
        logger.info("🔥 Sistem ısınması başlatılıyor... (Eski sinyaller taranıyor)")
        previous_preserve_flag = self._preserve_latest_closed_bar_for_warmup
        self._preserve_latest_closed_bar_for_warmup = self._is_inside_candle_close_scan_grace()
        if self._preserve_latest_closed_bar_for_warmup:
            logger.info(
                "Warmup candle-close grace penceresinde başladı; "
                "son kapalı mum ilk canlı full scan'e bırakılacak."
            )
        try:
            symbols = self.config.get('symbols', [])
            warmup_fetch_limit = int(self.config.get("warmup_fetch_limit", 300))
            logger.info(f"🔥 Warmup fetch limiti: {warmup_fetch_limit}")
            for symbol in symbols:
                # Isınma modunda analiz yap (sinyal üretmez, sadece state günceller)
                self.analyze_symbol(symbol, warmup=True)
            
            logger.info("✅ Sistem ısınması tamamlandı.")
        except Exception as e:
            logger.error(f"Sistem ısınması sırasında hata: {e}")
        finally:
            self._preserve_latest_closed_bar_for_warmup = previous_preserve_flag

    def send_startup_message(self):
        """Sistem başlangıcında telegram mesajı gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            if alert_manager and hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                symbols = self.config.get('symbols', [])
                timeframe = self.config.get('main_timeframe', DEFAULT_MAIN_TIMEFRAME)
                analysis_interval = self.config.get('analysis_interval', 6)
                
                # Copy Trade bilgilerini topla
                copy_trade_manager = self.services.get('copy_trade_manager')
                copy_trade_enabled = copy_trade_manager is not None and copy_trade_manager.is_enabled
                copy_trade_info = None
                
                if copy_trade_enabled and copy_trade_manager is not None:
                    try:
                        if not copy_trade_manager.follower_clients:
                            raise ValueError("Follower client listesi boş.")
                        # İlk follower'ın bilgilerini al
                        follower = copy_trade_manager.follower_clients[0]
                        copy_trade_info = {
                            'risk': follower.get('risk_per_trade_usd'),
                            'leverage': follower.get('leverage'),
                            'position_mode': follower.get('position_mode'),
                            'max_trades': follower.get('max_concurrent_trades'),
                        }
                        
                        # Bakiye ve açık pozisyon bilgisi
                        client = follower['client']
                        balance = client.get_wallet_balance()
                        if balance:
                            copy_trade_info['balance'] = balance
                        
                        open_positions = client.get_all_open_positions()
                        copy_trade_info['open_positions'] = len(open_positions) if open_positions else 0
                        
                    except Exception as copy_err:
                        logger.warning(f"Copy trade bilgileri alınırken hata: {copy_err}")
                
                alert_manager.telegram_notifier.send_system_startup_message(
                    symbols=symbols,
                    timeframe=timeframe,
                    analysis_interval=analysis_interval,
                    copy_trade_enabled=copy_trade_enabled,
                    copy_trade_info=copy_trade_info
                )
                logger.info("Sistem başlangıç mesajı Telegram'a gönderildi.")
            else:
                logger.warning("Telegram bildirici mevcut değil, başlangıç mesajı gönderilemedi.")
        except Exception as e:
            logger.error(f"Başlangıç mesajı gönderilirken hata: {e}")

    def send_cycle_summary(self, cycle_count: int, symbols: list, duration: float):
        """Döngü özeti mesajı gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            stats_tracker = self.services.get('stats_tracker')
            
            if alert_manager and hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                active_signals_count = len(stats_tracker.active_signals) if stats_tracker else 0
                active_signals_summary = (
                    stats_tracker.get_active_signals_summary()
                    if stats_tracker
                    else []
                )
                
                alert_manager.telegram_notifier.send_analysis_cycle_summary(
                    cycle_count=cycle_count,
                    symbols_analyzed=symbols,
                    active_signals_count=active_signals_count,
                    duration=duration,
                    active_signals=active_signals_summary,
                    decision_summary=self._telegram_decision_summary(),
                )
                logger.debug(f"Döngü #{cycle_count} özeti Telegram'a gönderildi.")
        except Exception as e:
            logger.error(f"Döngü özeti gönderilirken hata: {e}")

    def check_and_report_initial_active_signals(self):
        """Sistem başlangıcında mevcut aktif sinyalleri kontrol eder ve bildirir."""
        try:
            stats_tracker = self.services.get('stats_tracker')
            if not stats_tracker or not stats_tracker.active_signals:
                logger.info("Sistem başlangıcında aktif sinyal bulunamadı.")
                return
                
            logger.info(f"Sistem başlangıcında {len(stats_tracker.active_signals)} aktif sinyal tespit edildi.")
            
            # Aktif sinyaller için güncel fiyatları al
            data_loader: Optional[DataLoader] = self.services.get('data_loader')
            if data_loader is None:
                logger.warning("Başlangıç aktif sinyal kontrolü atlandı: DataLoader servisi hazır değil.")
                return
            active_symbols = list(set(signal.symbol for signal in stats_tracker.active_signals.values() if signal.symbol))
            
            current_prices = {}
            timeframe = self.config.get('main_timeframe', DEFAULT_MAIN_TIMEFRAME)
            for symbol in active_symbols:
                try:
                    latest_candle = data_loader.get_latest_candle(symbol, timeframe=timeframe)
                    if latest_candle:
                        current_prices[symbol] = float(latest_candle.get('close', 0))
                        logger.debug(f"Başlangıç fiyatı - {symbol}: {current_prices[symbol]}")
                except Exception as e:
                    logger.warning(f"Başlangıç fiyatı alınamadı - {symbol}: {e}")
            
            # Aktif sinyallerin özetini hemen gönder
            active_signals_summary = stats_tracker.get_active_signals_summary(current_prices=current_prices)
            if active_signals_summary:
                self.send_active_signals_summary(active_signals_summary)
                logger.info("Başlangıç aktif sinyal özeti gönderildi.")
                
        except Exception as e:
            logger.error(f"Başlangıç aktif sinyal kontrolü sırasında hata: {e}")

    def send_shutdown_message(self, reason: str):
        """Sistem kapatılma mesajı gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            if alert_manager and hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                alert_manager.telegram_notifier.send_system_shutdown_message(reason)
                logger.info("Sistem kapatılma mesajı Telegram'a gönderildi.")
        except Exception as e:
            logger.error(f"Kapatılma mesajı gönderilirken hata: {e}")

    def send_symbol_status(self, symbol: str, status: str, details: str = ""):
        """Sembol analiz durumu mesajı gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            if alert_manager and hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                alert_manager.telegram_notifier.send_symbol_analysis_status(symbol, status, details)
        except Exception as e:
            logger.error(f"Sembol durum mesajı gönderilirken hata: {e}")

    def send_active_signals_summary(self, active_signals: list):
        """Aktif sinyaller özeti gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            if alert_manager and hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                alert_manager.telegram_notifier.send_active_signals_summary(active_signals)
                logger.debug("Aktif sinyaller özeti Telegram'a gönderildi.")
        except Exception as e:
            logger.error(f"Aktif sinyaller özeti gönderilirken hata: {e}")

    def send_performance_summary(
        self,
        uptime_hours: float,
        total_cycles: int,
        signals_generated: int,
        active_signals: int,
        metrics: Optional[Dict[str, Any]] = None
    ):
        """Sistem performans özeti gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            if alert_manager and hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                alert_manager.telegram_notifier.send_system_performance_summary(
                    uptime_hours,
                    total_cycles,
                    signals_generated,
                    active_signals,
                    metrics=metrics
                )
                logger.info("Sistem performans özeti Telegram'a gönderildi.")
        except Exception as e:
            logger.error(f"Performans özeti gönderilirken hata: {e}")

    def send_detailed_performance_report(self):
        """StatsTracker metriklerinden detaylı performans raporu gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            stats_tracker = self.services.get('stats_tracker')
            if not alert_manager or not stats_tracker:
                return
            if hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                metrics = stats_tracker.get_performance_metrics()
                alert_manager.send_detailed_performance_report(metrics)
                logger.info("Detaylı performans raporu Telegram'a gönderildi.")
        except Exception as e:
            logger.error(f"Detaylı performans raporu gönderilirken hata: {e}")

    def send_error_alert(
        self,
        error_type: str,
        error_message: str,
        symbol: Optional[str] = None,
    ):
        """Sistem hatası bildirimi gönderir."""
        try:
            alert_manager = self.services.get('alert_manager')
            if alert_manager and hasattr(alert_manager, 'telegram_notifier') and alert_manager.telegram_notifier:
                alert_manager.telegram_notifier.send_error_alert(error_type, error_message, symbol)
                logger.debug("Hata bildirimi Telegram'a gönderildi.")
        except Exception as e:
            logger.error(f"Hata bildirimi gönderilirken hata: {e}")

    def run_analysis_cycle(self):
        """Ana analiz döngüsünü çalıştırır."""
        cycle_count = 0
        self._cycle_count = 0
        start_time = time.time()
        self._signals_generated_count = 0
        self._next_active_summary_ts = self._next_active_summary_timestamp(start_time)
        next_status_summary_ts = (
            start_time + self._telegram_status_summary_interval_seconds
            if self._telegram_status_summary_interval_seconds > 0
            else None
        )
        next_performance_summary_ts = (
            start_time + self._telegram_performance_summary_interval_seconds
            if self._telegram_performance_summary_interval_seconds > 0
            else None
        )
        if self._candle_close_aligned_scan:
            self._ensure_next_full_scan_timestamp(start_time)
            logger.info(
                "Adaptive cadence aktif: full scan candle close + "
                f"{self._candle_close_scan_grace_seconds}s grace'e hizalı; "
                f"aktif heartbeat={self._active_trade_heartbeat_seconds}s; "
                f"boşta uyanma üst sınırı={self.config.get('analysis_interval', 6)}s."
            )
        
        while True:
            try:
                cycle_count += 1
                self._cycle_count = cycle_count
                
                # Log rotasyon bayrağını her döngü başında sıfırla
                if self._cycle_count % self.log_rotation_threshold != 1:
                    self._log_rotated_for_cycle = False

                loop_start_time = time.time()
                symbols = self.config.get('symbols', [])
                cycle_market_data = {}
                full_scan_due = self._full_scan_due(loop_start_time)
                active_count_before = self._active_signal_count()
                
                if full_scan_due:
                    logger.info(f"--- Full SMC Scan #{cycle_count} Başladı ---")
                    for symbol in symbols:
                        candle_data = self.analyze_symbol(symbol)
                        if candle_data:
                            cycle_market_data[symbol] = candle_data
                    self._advance_full_scan_schedule(time.time())
                    if self._candle_close_aligned_scan and self._next_full_scan_ts:
                        next_scan_dt = datetime.fromtimestamp(self._next_full_scan_ts)
                        logger.info(
                            "Bir sonraki full scan: "
                            f"{next_scan_dt.strftime('%Y-%m-%d %H:%M:%S')} "
                            f"(local, timeframe={self.config.get('main_timeframe', DEFAULT_MAIN_TIMEFRAME)})"
                        )
                else:
                    wait_to_scan = self._seconds_until_full_scan(loop_start_time)
                    if active_count_before > 0:
                        logger.debug(
                            f"Full scan beklemede ({wait_to_scan:.1f}s); "
                            f"{active_count_before} aktif/pending sinyal için heartbeat çalışacak."
                        )
                    else:
                        logger.debug(
                            f"Full scan beklemede ({wait_to_scan:.1f}s); aktif sinyal yok."
                        )

                # Full scan yeni sinyal üretebilir; bu yüzden aktif sayıyı tekrar oku.
                active_count_after_scan = self._active_signal_count()
                should_check_active = active_count_after_scan > 0
                if full_scan_due or should_check_active:
                    self.check_active_signals(
                        preloaded_data=cycle_market_data if full_scan_due else None
                    )
                else:
                    logger.debug("Aktif heartbeat atlandı: takip edilen sinyal yok.")

                paper_reporter = self.services.get('paper_reporter')
                trading_config = self.services.get('trading_config')
                if (
                    paper_reporter
                    and trading_config
                    and not getattr(trading_config, 'trade_execution_enabled', False)
                    and (full_scan_due or should_check_active)
                ):
                    paper_reporter.write_daily_outputs()
                
                loop_duration = time.time() - loop_start_time
                
                now_ts = time.time()

                status_time_due = (
                    next_status_summary_ts is not None
                    and now_ts >= next_status_summary_ts
                )
                status_cycle_due = (
                    self._telegram_status_summary_interval_cycles > 0
                    and cycle_count % self._telegram_status_summary_interval_cycles == 0
                )
                if status_time_due or status_cycle_due:
                    self.send_cycle_summary(cycle_count, symbols, loop_duration)
                    if next_status_summary_ts is not None:
                        while next_status_summary_ts <= now_ts:
                            next_status_summary_ts += self._telegram_status_summary_interval_seconds

                performance_time_due = (
                    next_performance_summary_ts is not None
                    and now_ts >= next_performance_summary_ts
                )
                performance_cycle_due = (
                    self._telegram_performance_summary_interval_cycles > 0
                    and cycle_count % self._telegram_performance_summary_interval_cycles == 0
                )
                if performance_time_due or performance_cycle_due:
                    uptime_hours = (now_ts - start_time) / 3600
                    stats_tracker = self.services.get('stats_tracker')
                    active_count = len(stats_tracker.active_signals) if stats_tracker else 0
                    metrics = stats_tracker.get_performance_metrics() if stats_tracker else {}
                    self.send_performance_summary(
                        uptime_hours,
                        cycle_count,
                        self._signals_generated_count,
                        active_count,
                        metrics=metrics,
                    )
                    if next_performance_summary_ts is not None:
                        while next_performance_summary_ts <= now_ts:
                            next_performance_summary_ts += (
                                self._telegram_performance_summary_interval_seconds
                            )

                active_count_after_loop = self._active_signal_count()
                sleep_duration = self._loop_sleep_duration(
                    loop_duration=loop_duration,
                    active_signal_count=active_count_after_loop,
                )
                logger.info(
                    f"--- Döngü #{cycle_count} Tamamlandı. "
                    f"FullScan={'evet' if full_scan_due else 'hayır'}, "
                    f"Aktif={active_count_after_loop}, "
                    f"Süre: {loop_duration:.2f}s, Bekleme: {sleep_duration:.2f}s ---"
                )
                time.sleep(sleep_duration)

            except KeyboardInterrupt:
                logger.warning("Kullanıcı tarafından durduruldu. Sistem kapatılıyor...")
                paper_reporter = self.services.get('paper_reporter')
                if paper_reporter:
                    paper_reporter.write_daily_outputs()
                self.send_shutdown_message("Kullanıcı tarafından manuel durdurma")
                break
            except Exception as e:
                logger.error(f"Ana döngüde beklenmedik hata: {e}", exc_info=True)
                self.services['alert_manager'].send_alert(f"Trading Bot KRİTİK HATA: {e}", "error")
                time.sleep(60)

    def check_active_signals(self, preloaded_data: Optional[Dict[str, Dict]] = None):
        """Aktif sinyallerin durumunu kontrol eder."""
        stats_tracker = self.services.get('stats_tracker')
        if not stats_tracker or not stats_tracker.active_signals:
            next_summary_ts = getattr(self, '_next_active_summary_ts', None)
            if next_summary_ts is not None:
                now_ts = time.time()
                while next_summary_ts <= now_ts:
                    next_summary_ts += self._telegram_active_summary_interval_seconds
                self._next_active_summary_ts = next_summary_ts
            logger.debug("Takip edilen aktif sinyal bulunmuyor.")
            return

        logger.debug(f"🔍 Aktif sinyaller kontrol ediliyor... ({len(stats_tracker.active_signals)} sinyal)")
        data_loader: Optional[DataLoader] = self.services.get('data_loader')
        bybit_client: Optional[BybitClient] = self.services.get('bybit_client')
        if data_loader is None or bybit_client is None:
            logger.warning("Aktif sinyal kontrolü atlandı: gerekli servisler hazır değil.")
            return
        
        # Aktif sinyallerden sembolleri doğrudan al
        active_symbols = list(set(signal.symbol for signal in stats_tracker.active_signals.values() if signal.symbol))
        logger.debug(f"Aktif semboller: {active_symbols}")
        
        current_prices = {}
        if active_symbols:
            try:
                # Heartbeat modunda aktif pozisyon yönetimi canlı fiyatla yapılmalı.
                # Kapanmış mum close değeri yalnız OHLC fallback içindir; current_price kaynağı olamaz.
                fetched = bybit_client.get_current_prices_batch(active_symbols)
                current_prices.update(
                    {
                        symbol: float(price)
                        for symbol, price in fetched.items()
                        if price is not None
                    }
                )
                for symbol, price in current_prices.items():
                    logger.debug(f"📊 {symbol}: Güncel fiyat = {price}")
            except Exception as e:
                logger.error(f"❌ Toplu fiyat alınırken hata - {e}")

            missing_symbols = [s for s in active_symbols if s not in current_prices]
            if missing_symbols and preloaded_data:
                for symbol in missing_symbols:
                    data = preloaded_data.get(symbol)
                    if not data or 'close' not in data:
                        continue
                    try:
                        current_prices[symbol] = float(data['close'])
                        logger.warning(
                            f"[{symbol}] Canlı fiyat alınamadı, son kapalı mum close fallback kullanıldı."
                        )
                    except (TypeError, ValueError):
                        logger.warning(
                            f"[{symbol}] Fallback close fiyatı parse edilemedi, fiyat atlandı."
                        )

        # OHLC verileri için güncel analiz verilerini topla
        # Önce preloaded veriyi kullan
        all_timeframe_data = preloaded_data.copy() if preloaded_data else {}
        smc_analyzer = self.analyzers.get('smc')
        
        if smc_analyzer and active_symbols:
            main_timeframe = self.config.get('main_timeframe', DEFAULT_MAIN_TIMEFRAME)
            
            # PERFORMANS: O(N²) -> O(N) optimizasyonu
            # PENDING_ENTRY sinyallerini symbol bazlı indeksle (tek geçiş)
            pending_by_symbol = {
                s.symbol: s 
                for s in stats_tracker.active_signals.values() 
                if s.status == 'PENDING_ENTRY'
            }
            
            for symbol in active_symbols:
                # Eğer veri zaten preload edildiyse tekrar çekme
                if symbol in all_timeframe_data:
                    continue

                try:
                    # O(1) lookup ile PENDING_ENTRY kontrolü (önceden O(N) idi)
                    signal = pending_by_symbol.get(symbol)
                    if not signal:
                        continue
                    
                    # Minimum bar sayısını hesapla
                    pivot_left = getattr(smc_analyzer, 'swing_len', 20)
                    pivot_right = 1
                    minimum_required_bars = pivot_left + pivot_right + 10
                    fetch_limit = max(
                        int(self.config.get("main_fetch_limit", 220)),
                        minimum_required_bars,
                    )
                    
                    # Güncel mum verilerini al
                    # include_forming_candle parametresini SMC config'den al
                    include_forming = getattr(smc_analyzer, 'include_forming_candle', False)
                    candles = data_loader.get_candles(
                        symbol,
                        timeframe=main_timeframe,
                        limit=fetch_limit,
                        enforce_min_bars=False,
                        minimum_required_bars=minimum_required_bars,
                        include_forming_candle=include_forming
                    )
                    
                    if candles is not None and not candles.empty:
                        # OHLC fallback için yalnız son kapalı setup timeframe mumu kullanılır.
                        # include_forming=True ise son satır forming olabilir; kapalı mum bir önceki satırdır.
                        if include_forming and len(candles) < 2:
                            logger.debug(f"⚠️ {symbol}: Kapalı mum için yeterli veri yok")
                            continue
                        closed_candle_index = -2 if include_forming else -1
                        last_candle = candles.iloc[closed_candle_index]
                        ts = last_candle.get('timestamp', None)
                        if ts is None and hasattr(last_candle, 'name'):
                            ts = last_candle.name
                        ts = self._resolve_closed_bar_ts(ts, main_timeframe)
                        
                        # Sadece OHLC verilerini ekle
                        all_timeframe_data[symbol] = {
                            'ts': ts,
                            'high': float(last_candle['high']),
                            'low': float(last_candle['low']),
                            'close': float(last_candle['close']),
                            'last_high': float(last_candle['high']),
                            'last_low': float(last_candle['low']),
                            'last_close': float(last_candle['close']),
                        }
                        logger.debug(f"📊 {symbol}: OHLC verileri eklendi")
                    else:
                        logger.debug(f"⚠️ {symbol}: Mum verileri alınamadı")
                        
                except Exception as e:
                    logger.debug(f"⚠️ {symbol}: OHLC veri kontrolü sırasında hata - {e}")
        
        logger.debug(f"OHLC verileri toplanan semboller: {list(all_timeframe_data.keys())}")

        if current_prices:
            # PERFORMANS: trade_executor parametresi ile pozisyon cache güncellenir
            trade_executor = self.services.get('trade_executor')
            
            # Maker-exit fill kontrolünü reconcile'dan önce yap (sıralama düzeltmesi)
            # Her 2 saniyede bir kontrol et
            if trade_executor:
                if not hasattr(self, '_last_maker_exit_check'):
                    self._last_maker_exit_check = 0
                
                current_time = time.time()
                if current_time - self._last_maker_exit_check >= 2.0:  # 2 saniye
                    try:
                        trade_executor.check_maker_exit_fills()
                        self._last_maker_exit_check = current_time
                    except Exception as e:
                        logger.error(f"⚠️ Maker-exit fill kontrolü hatası: {e}")

            stats_tracker.check_active_signals(current_prices, all_timeframe_data, trade_executor=trade_executor)
            
            # Kısmi kar ve diğer pozisyon yönetimi kurallarını KONTROL ET
            # Paper trade modunda da çalışır (simülasyon)
            # Canlı işlemde borsaya SL güncelleme isteği gönderilir
            # GUARD: Sadece ACTIVE pozisyonlar için (PENDING_ENTRY değil)
            if trade_executor and stats_tracker.active_signals:
                logger.debug(f"🔧 Profit management başlatılıyor: {len(stats_tracker.active_signals)} sinyal")
                for signal_id, signal in list(stats_tracker.active_signals.items()):
                    # Henüz pozisyon olmayan entry statülerini atla
                    if signal.status == 'PENDING_ENTRY':
                        continue
                    try:
                        trade_executor.apply_profit_management(signal_id)
                    except Exception as e:
                        logger.error(f"⚠️ Pozisyon yönetimi hatası {signal_id}: {e}")
                
        else:
            logger.warning("⚠️ Hiçbir sembol için güncel fiyat alınamadı")
        
        # Aktif sinyallerin özet durumunu gönder (saat başı ve sadece aktif sinyal varsa)
        # Fiyat alınamasa bile aktif sinyalleri göster (PNL 0 olarak)
        active_signals_summary = stats_tracker.get_active_signals_summary(current_prices=current_prices)
        logger.debug(f"Aktif sinyal özeti: {len(active_signals_summary)} sinyal")
        
        if active_signals_summary:
            now_ts = time.time()
            next_summary_ts = getattr(self, '_next_active_summary_ts', None)
            if next_summary_ts is None:
                next_summary_ts = self._next_active_summary_timestamp(now_ts)
                self._next_active_summary_ts = next_summary_ts

            if now_ts >= next_summary_ts:
                logger.info(
                    "Aktif sinyal özeti gönderiliyor: "
                    f"{len(active_signals_summary)} sinyal"
                )
                self.send_active_signals_summary(active_signals_summary)
                while self._next_active_summary_ts <= now_ts:
                    self._next_active_summary_ts += self._telegram_active_summary_interval_seconds
            else:
                wait_seconds = int(next_summary_ts - now_ts)
                logger.debug(f"Aktif sinyal özeti zamanını bekliyor: {wait_seconds}s")
        else:
            logger.debug("Aktif sinyal bulunamadı, özet gönderilmiyor")

    def analyze_symbol(self, symbol: str, warmup: bool = False):
        """Belirtilen bir sembol için SMC analizini yürütür."""
        
        # Circuit Breaker kontrolü: Devre açıksa analizi atla
        if symbol in self._circuit_open_until:
            if time.time() < self._circuit_open_until[symbol]:
                remaining = int(self._circuit_open_until[symbol] - time.time())
                logger.warning(f"[{symbol}] ⚡ Circuit breaker AÇIK. {remaining}s sonra tekrar denenecek.")
                return
            else:
                # Cooldown süresi doldu, devreyi kapat
                del self._circuit_open_until[symbol]
                self._consecutive_errors[symbol] = 0
                logger.info(f"[{symbol}] ✅ Circuit breaker kapatıldı, analiz yeniden başlıyor.")
        
        if not warmup:
            logger.info(f"--- {symbol} için SMC analizi başlıyor ---")
        else:
            logger.debug(f"--- {symbol} için ISINMA analizi ---")
        try:
            # Aktif sinyal/cooldown kontrolü aşağıya (execution öncesine) taşındı.
            # Analiz her zaman çalışmalı ki TrendState güncel kalsın (MSS/BOS takibi için).
            stats_tracker = self.services.get('stats_tracker')

            # Veri Toplama
            data_loader = self.services['data_loader']
            main_timeframe = self.config.get('main_timeframe', DEFAULT_MAIN_TIMEFRAME)
            
            # SMC için minimum bar gereksinimi
            smc_analyzer = self.analyzers.get('smc')
            if smc_analyzer:
                pivot_left = getattr(smc_analyzer, 'swing_len', 20)
                pivot_right = 1
                minimum_required_bars = pivot_left + pivot_right + 10
            else:
                minimum_required_bars = 30
            
            if warmup:
                configured_limit = int(self.config.get("warmup_fetch_limit", 300))
            else:
                configured_limit = int(self.config.get("main_fetch_limit", 220))
            fetch_limit = max(configured_limit, minimum_required_bars)

            # include_forming_candle parametresini SMC config'den al
            include_forming = getattr(smc_analyzer, 'include_forming_candle', False) if smc_analyzer else False
            candles = data_loader.get_candles(
                symbol,
                timeframe=main_timeframe,
                limit=fetch_limit,
                enforce_min_bars=True,
                minimum_required_bars=minimum_required_bars,
                include_forming_candle=include_forming
            )

            # Return edilecek son mum verisi (başlangıçta None)
            last_candle_data = None
            last_c = None
            if candles is not None and not candles.empty:
                # OHLC fallback kontratı kapalı setup timeframe mumunu taşır.
                if include_forming and len(candles) < 2:
                    last_c = None
                else:
                    closed_candle_index = -2 if include_forming else -1
                    last_c = candles.iloc[closed_candle_index]
            if last_c is not None:
                ts = last_c.get('timestamp', None)
                if ts is None and hasattr(last_c, 'name'):
                    ts = last_c.name
                ts = self._resolve_closed_bar_ts(ts, main_timeframe)
                
                last_candle_data = {
                    'ts': ts, # Timestamp ekle
                    'high': float(last_c['high']),
                    'low': float(last_c['low']),
                    'close': float(last_c['close']),
                    'last_high': float(last_c['high']),
                    'last_low': float(last_c['low']),
                    'last_close': float(last_c['close']),
                }

            if candles is None or candles.empty:
                logger.error(f"[{symbol}] Mum verileri alınamadı. Analiz atlanıyor.")
                self.send_symbol_status(symbol, "error", "Mum verileri alınamadı")
                return

            latest_closed_bar_ts = self._extract_latest_closed_bar_ts(
                candles,
                include_forming_candle=include_forming,
                timeframe=main_timeframe,
            )
            analysis_candles = candles
            processed_closed_bar_ts = latest_closed_bar_ts
            if warmup and self._preserve_latest_closed_bar_for_warmup:
                analysis_candles, processed_closed_bar_ts = (
                    self._warmup_candles_excluding_latest_closed(
                        candles,
                        include_forming_candle=include_forming,
                        timeframe=main_timeframe,
                    )
                )
                logger.debug(
                    f"[{symbol}] Warmup son kapalı mumu canlı scan'e bıraktı: "
                    f"{latest_closed_bar_ts}"
                )
                if analysis_candles is None or analysis_candles.empty:
                    logger.warning(
                        f"[{symbol}] Warmup için son kapalı mum hariç yeterli veri yok; "
                        "canlı scan son kapalı mumu değerlendirecek."
                    )
                    return last_candle_data

            should_analyze = warmup or self._has_new_closed_bar(symbol, latest_closed_bar_ts)
            if should_analyze:
                analysis_ok = self.analyze_smc_signal(
                    symbol,
                    analysis_candles,
                    main_timeframe,
                    warmup=warmup,
                )
                if not analysis_ok:
                    raise RuntimeError(f"SMC analysis failed for {symbol}")
                if processed_closed_bar_ts is not None:
                    self._last_processed_closed_bar_ts[symbol] = processed_closed_bar_ts
            else:
                logger.debug(
                    f"[{symbol}] Yeni kapalı {main_timeframe} mum yok, "
                    "sinyal analizi atlandı; yalnız state/trade yönetimi devam ediyor."
                )
            
            # Başarılı analiz, hata sayacını sıfırla
            self._consecutive_errors[symbol] = 0
            
            return last_candle_data

        except InvalidDataError as e:
            logger.error(f"[{symbol}] Veri hatası: {e}")
            self.send_symbol_status(symbol, "error", f"Veri Hatası: {str(e)[:100]}")
            self._increment_error_count(symbol, str(e))
            return None
        except Exception as e:
            logger.error(f"[{symbol}] Analiz hatası: {e}", exc_info=True)
            self.send_symbol_status(symbol, "error", f"Analiz Hatası: {str(e)[:100]}")
            self._increment_error_count(symbol, str(e))
            # Kritik hataları telegram'a bildir
            if "CriticalAnalysisError" in str(type(e)) or "InvalidDataError" in str(type(e)):
                self.send_error_alert("Analiz Hatası", str(e), symbol)
            return None

    def _increment_error_count(self, symbol: str, error_msg: str):
        """
        Circuit Breaker: Ardışık hata sayacını artırır.
        Eşik aşılırsa devreyi açar ve belirli süre analizi durdurur.
        """
        self._consecutive_errors[symbol] = self._consecutive_errors.get(symbol, 0) + 1
        error_count = self._consecutive_errors[symbol]
        
        logger.warning(f"[{symbol}] ⚠️ Ardışık hata #{error_count}/{self._circuit_breaker_threshold}")
        
        if error_count >= self._circuit_breaker_threshold:
            # Devreyi aç
            self._circuit_open_until[symbol] = time.time() + self._circuit_breaker_cooldown
            logger.error(
                f"[{symbol}] ⚡ CIRCUIT BREAKER AÇILDI! {self._circuit_breaker_threshold} ardışık hata. "
                f"{self._circuit_breaker_cooldown}s boyunca analiz duraklatıldı."
            )
            # Telegram bildirimi
            self.send_error_alert(
                "Circuit Breaker Açıldı",
                f"{symbol} için {self._circuit_breaker_threshold} ardışık hata. "
                f"Analiz {self._circuit_breaker_cooldown}s duraklatıldı. Son hata: {error_msg[:100]}",
                symbol
            )

    def analyze_smc_signal(self, symbol: str, candles: pd.DataFrame, main_timeframe: str, warmup: bool = False) -> bool:
        """SMC (Smart Money Concepts) sinyalini analiz eder."""
        smc_analyzer = self.analyzers.get('smc')
        if not smc_analyzer:
            logger.debug(f"[{symbol}] SMC analyzer mevcut değil.")
            return False
        
        try:
            # SMC analizi (otomatik telegram bildirimleri içerir)
            smc_signal = smc_analyzer.analyze(candles, symbol, main_timeframe, warmup=warmup)
            if hasattr(smc_analyzer, "consume_analysis_event_records"):
                self._collect_smc_analysis_decisions(
                    smc_analyzer.consume_analysis_event_records(),
                    warmup=warmup,
                )
            
            if smc_signal:
                event_type = str(getattr(smc_signal, 'event_type', '') or '').upper()
                trigger_reason = getattr(smc_signal, 'trigger_reason', '')
                
                dir_up = str(getattr(smc_signal, "direction", "") or "").upper()
                logger.info(
                    f"[{symbol}] ✅ SMC Sinyali: {dir_up} @ {smc_signal.entry_price:.6f} | "
                    f"Event: {event_type} | Tetikleyici: {trigger_reason}"
                )
                
                # SMC sinyalini FinalSignalModel'e dönüştür
                final_signal = map_smc_to_final_signal(smc_signal)
                
                if final_signal:
                    signal_gate = self.services.get('signal_gate')
                    if signal_gate:
                        gate_decision = signal_gate.can_accept_signal_for_symbol(symbol)
                        if not gate_decision.accepted:
                            stats_tracker = self.services.get('stats_tracker')
                            if stats_tracker:
                                stats_tracker.record_trade_event(
                                    "",
                                    "SIGNAL_GATE_REJECTED",
                                    {
                                        "symbol": symbol,
                                        "reason": gate_decision.reason,
                                        "message": gate_decision.message,
                                        "stage": "symbol_acceptance",
                                    },
                                )
                            self._record_telegram_decision(
                                category="unprocessed",
                                symbol=symbol,
                                reason=gate_decision.reason,
                                source="signal_gate",
                            )
                            logger.info(gate_decision.message)
                            return True

                    # Sinyali işleme al (trade executor + stats tracker)
                    self.finalize_signal(symbol, final_signal)
                else:
                    logger.error(f"[{symbol}] SMC sinyali FinalSignalModel'e dönüştürülemedi")
                    self._record_telegram_decision(
                        category="unprocessed",
                        symbol=symbol,
                        reason="signal_mapping_failed",
                        source="orchestration",
                    )
                    return False
            else:
                logger.debug(f"[{symbol}] SMC analizi sonucu sinyal bulunamadı.")
            return True

        except Exception as e:
            logger.error(f"[{symbol}] SMC analizi sırasında hata: {e}", exc_info=True)
            raise
    
    # Geriye uyumluluk için alias
    analyze_fts_signal = analyze_smc_signal

    def finalize_signal(self, symbol: str, final_signal: FinalSignalModel):
        """Geçerli bir sinyali işler, bildirir ve işleme alır."""
        # Güvenlik kontrolü: final_signal'in geçerli olduğunu doğrula
        if not final_signal:
            logger.error(f"[{symbol}] final_signal None, işlem iptal edildi.")
            return

        if not hasattr(final_signal, 'symbol') or not final_signal.symbol:
            logger.error(f"[{symbol}] final_signal.symbol eksik, işlem iptal edildi.")
            return

        if not hasattr(final_signal, 'direction') or not final_signal.direction:
            logger.error(f"[{symbol}] final_signal.direction eksik, işlem iptal edildi.")
            return

        stats_tracker = self.services['stats_tracker']
        stats_tracker.start_potential_signal_cooldown(symbol, timeframe=final_signal.timeframe)

        logger.info(f"[{symbol}] GEÇERLİ KURULUM BULUNDU! İşleme gönderiliyor...")
        
        trade_executor = self.services['trade_executor'] # Executor'ı al

        # Sinyali işleme al - Telegram mesajı execute_signal içinde gönderilecek
        # Not: record_signal artık executor içinde çağrılıyor.
        try:
            executed = trade_executor.execute_signal(final_signal)
            if executed:
                # Sinyal sayacını artır (performans özeti için)
                if hasattr(self, '_signals_generated_count'):
                    self._signals_generated_count += 1
                else:
                    self._signals_generated_count = 1
            else:
                self._record_telegram_decision(
                    category="unprocessed",
                    symbol=symbol,
                    reason="executor_rejected",
                    source="trade_executor",
                )
                logger.info(f"[{symbol}] Sinyal emir kabulüne geçemedi.")
        except Exception as e:
            logger.error(f"[{symbol}] Sinyal işleme alınırken hata: {e}")

if __name__ == "__main__":
    main()
