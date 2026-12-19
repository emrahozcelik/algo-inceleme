"""
İstatistik Takip Modülü (StatsTracker)
-------------------------------------
Bu modül, Automaton tarafından üretilen sinyallerin takibi,
işlem sonuçlarının kaydedilmesi ve performans istatistiklerinin tutulmasından sorumludur.
"""

import os
import csv
import json
import shutil
import threading
import pandas as pd
import numpy as np
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Any, Optional, Union, Tuple
from collections import OrderedDict
from loguru import logger
from schemas import TrackedSignalModel, FinalSignalModel, ExchangePositionModel
from utils import PYDANTIC_V1, format_price_standard, utcnow, ensure_aware_utc, to_utc_iso_z, parse_iso_z, floor_to_timeframe, timeframe_to_minutes, normalize_direction, normalize_direction_upper, is_long, is_short
from atomic_writer import AtomicWriter
from execution_policy import calculate_breakout_reclaim_margin
from exchange_state_reconciler import ExchangeStateReconciler
from trade_outcome import TradeOutcomeClassifier

# SMC için basitleştirilmiş results fields
RESULTS_FIELDS = [
    "signal_id", "symbol", "direction", "entry_timestamp", "exit_timestamp",
    "entry_price", "exit_price", "initial_stop_price", "risk_usd", "qty",
    "r_value", "profit_usd", "balance", "result", "exit_reason",
    "was_breakeven", "partial_tp_hits"
]

EXTRA_SIGNAL_FIELDS = [
    "initial_risk_locked",
]


def _model_field_names(model_cls: Any) -> List[str]:
    """Pydantic v1/v2 model alanlarını CSV sözleşmesinin SSOT'u olarak döndürür."""
    model_fields = getattr(model_cls, "model_fields", None)
    if model_fields is not None:
        return list(model_fields.keys())
    return list(getattr(model_cls, "__fields__", {}).keys())


SIGNAL_FIELDS = list(dict.fromkeys(_model_field_names(TrackedSignalModel) + EXTRA_SIGNAL_FIELDS))

EVENT_FIELDS = ["timestamp", "signal_id", "symbol", "event_type", "details"]
EXCHANGE_EVENT_FIELDS = [
    "timestamp",
    "source",
    "topic",
    "symbol",
    "event_type",
    "event_id",
    "order_id",
    "order_link_id",
    "exec_id",
    "creation_time",
    "event_time",
    "raw",
]
PatternKey = Tuple[str, str, datetime, str, str]


def _coerce_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


from data_loader import DataLoader

class StatsTracker:
    def __init__(
        self,
        stats_dir: str = "stats",
        main_timeframe: str = "240",
        alert_manager: Optional[Any] = None,
        trading_config: Optional[Any] = None,
        bybit_client: Optional[Any] = None,
        data_loader: Optional[DataLoader] = None,
    ):
        self._state_lock = threading.RLock()
        self.stats_dir = stats_dir
        self.main_timeframe = main_timeframe
        self.trading_config = trading_config
        os.makedirs(self.stats_dir, exist_ok=True)
        
        # Duplicate guard cache (stats seviyesinde)
        self._duplicate_guard_cache: OrderedDict[PatternKey, bool] = OrderedDict()
        # self._max_stats_cache_size = 1000 # Eski hard-coded değer
        self._max_stats_cache_size = getattr(trading_config, 'stats_cache_max', int(os.getenv('STATS_CACHE_MAX', '1000')))
        self.backup_dir = os.path.join(self.stats_dir, "backups")
        os.makedirs(self.backup_dir, exist_ok=True)

        self.signals_file = os.path.join(self.stats_dir, "trade_signals.csv")
        self.results_file = os.path.join(self.stats_dir, "trade_results.csv")
        # Legacy uyumluluk: yanlış adlandırılmış results.csv'yi yeni ada taşı
        try:
            legacy_results = os.path.join(self.stats_dir, "results.csv")
            if os.path.exists(legacy_results) and not os.path.exists(self.results_file):
                shutil.move(legacy_results, self.results_file)
                logger.info(f"Legacy results.csv taşındı: {legacy_results} -> {self.results_file}")
        except Exception as e:
            logger.warning(f"results.csv migration başarısız: {e}")
        self.metrics_file = os.path.join(self.stats_dir, "performance_metrics.json")
        self.events_file = os.path.join(self.stats_dir, "trade_events.csv")
        self.exchange_events_file = os.path.join(self.stats_dir, "exchange_events.csv")
        self.positions_state_file = os.path.join(self.stats_dir, "positions_state.json")
        self.event_cooldown_seconds = 180
        self._exchange_event_lock = threading.Lock()
        # Cooldown bilgilerinin kalıcı saklanacağı dosya yolu
        self.cooldowns_file = os.path.join(self.stats_dir, "signal_cooldowns.json")
        
        self.alert_manager = alert_manager
        self.trading_config = trading_config
        self.bybit_client = bybit_client
        self._data_loader = data_loader
        
        self._initialize_files()
        self.positions_state = self._load_positions_state()
        self.active_signals: Dict[str, TrackedSignalModel] = {}
        self.last_pivot_points: Dict[str, List[Dict[str, Any]]] = {}
        self.signal_cooldown: Dict[str, datetime] = {}
        # Uygulama yeniden başlatıldığında cooldown'ları geri yükle
        self._load_persisted_cooldowns()
        
        # Bar-bazlı timeout sistemi (trading_config'den alınır)
        self.entry_timeout_bars = trading_config.entry_timeout_bars if trading_config else 2
        self.main_timeframe_minutes = self._get_timeframe_minutes(main_timeframe)
        self.last_signal_count = 0
        self.last_signal_symbols = set()
        self.notification_service: Optional[Any] = None
        self._orphan_entry_order_check_seconds = 60
        self.live_execution_unsafe = False
        self.live_execution_unsafe_reasons: List[str] = []
        self.exchange_state_reconciler = ExchangeStateReconciler(self)

        self._load_active_signals()
        self._update_signal_tracking()
        logger.info(
            f"StatsTracker başlatıldı: {len(self.active_signals)} aktif sinyal yüklendi."
        )

    def set_notification_service(self, notification_service: Any) -> None:
        self.notification_service = notification_service

    def mark_live_execution_unsafe(self, reason: str) -> None:
        """Fail-closed marker consumed by live execution preflight."""
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            clean_reason = "unknown unsafe exchange state"
        if clean_reason not in self.live_execution_unsafe_reasons:
            self.live_execution_unsafe_reasons.append(clean_reason)
        self.live_execution_unsafe = True
        logger.critical(f"Live execution unsafe state set: {clean_reason}")

    def get_live_execution_unsafe_reasons(self) -> List[str]:
        return list(self.live_execution_unsafe_reasons)

    def _ensure_aware_utc(self, dt: Optional[datetime]) -> Optional[datetime]:
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _parse_iso(self, value: Any) -> Optional[datetime]:
        """ISO-8601 timestamp'leri parse eder. 'Z' soneki ve naive datetime desteklenir."""
        if value is None:
            return None
        if isinstance(value, datetime):
            return self._ensure_aware_utc(value)
        if not isinstance(value, str):
            raise TypeError("_parse_iso: value must be str or datetime")
        try:
            # SSoT: utils.parse_iso_z kullan
            return parse_iso_z(value)
        except Exception as e:
            logger.warning(f"ISO tarih parse edilemedi: {value} (hata: {e})")
            return None

    def _extract_ohlc_bar_ts(
        self,
        ohlc_data: Optional[Dict[str, Any]],
    ) -> Optional[datetime]:
        """OHLC sözleşmesindeki kapalı bar timestamp'ini UTC datetime olarak döndürür."""
        if not isinstance(ohlc_data, dict):
            return None

        ts_val = ohlc_data.get('ts')
        if isinstance(ts_val, pd.Timestamp):
            return ensure_aware_utc(ts_val.to_pydatetime())
        if isinstance(ts_val, datetime):
            return ensure_aware_utc(ts_val)
        if isinstance(ts_val, str):
            parsed = self._parse_iso(ts_val)
            if parsed is not None:
                return ensure_aware_utc(parsed)
        return None

    def _pending_fill_ohlc_data(
        self,
        signal: TrackedSignalModel,
        ohlc_data: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """
        Pending entry fill kontrolünde kullanılabilecek kapalı OHLC verisini döndürür.

        Kapalı bar pending oluşturulmadan önce/eşzamanlı kapanmışsa yalnız o OHLC
        fill kanıtı olamaz. Bu durumda None dönülür ve fill kontrolü güncel fiyat
        fallback'iyle intrabar takip yapmaya devam eder.
        """
        if not isinstance(ohlc_data, dict):
            return None

        bar_ts = self._extract_ohlc_bar_ts(ohlc_data)
        pending_created_at = ensure_aware_utc(getattr(signal, 'entry_time', None))
        if (
            bar_ts is not None
            and pending_created_at is not None
            and bar_ts <= pending_created_at
        ):
            return None

        return ohlc_data

    def _load_persisted_cooldowns(self) -> None:
        """Diskte saklanan cooldown bilgilerini yükler, süresi geçmiş olanları temizler."""
        try:
            if os.path.exists(self.cooldowns_file) and os.path.getsize(self.cooldowns_file) > 0:
                with open(self.cooldowns_file, 'r', encoding='utf-8') as f:
                    raw = json.load(f)
                loaded: Dict[str, datetime] = {}
                now = utcnow()
                
                for symbol, value in (raw or {}).items():
                    # Eski format: {"ETHUSDT": "2025-12-16T..."}
                    if isinstance(value, str):
                        dt = self._parse_iso(value)
                        if isinstance(dt, datetime) and dt > now:
                            loaded[symbol] = dt
                    # Geçiş uyumluluğu: {"ETHUSDT": {"general": "...", ...}}
                    elif isinstance(value, dict):
                        general_ts = value.get("general")
                        if isinstance(general_ts, str):
                            dt = self._parse_iso(general_ts)
                            if isinstance(dt, datetime) and dt > now:
                                loaded[symbol] = dt
                
                self.signal_cooldown = loaded
                
                if loaded:
                    logger.info(f"✅ {len(loaded)} genel cooldown yüklendi.")
                else:
                    logger.debug("Cooldown dosyası mevcut ancak aktif kayıt yok veya hepsi süresi geçmiş.")
            else:
                logger.debug("Cooldown dosyası bulunamadı ya da boş; başlangıçta cooldown yok.")
        except Exception as e:
            logger.warning(f"⚠️ Cooldown bilgileri yüklenemedi: {e}. Güvenli boş başlangıç.")

    def _persist_cooldowns(self) -> None:
        """Mevcut cooldown sözlüklerini atomic olarak diske yazar (ISO 8601)."""
        try:
            payload = {}
            
            # Genel cooldown'lar
            for sym, dt in (self.signal_cooldown or {}).items():
                if isinstance(dt, datetime):
                    payload[sym] = to_utc_iso_z(ensure_aware_utc(dt))
            
            success = AtomicWriter.write_json(self.cooldowns_file, payload)
            if success:
                logger.debug(f"Cooldown bilgileri dosyaya kaydedildi: {self.cooldowns_file}")
            else:
                logger.error(f"❌ Cooldown bilgileri dosyaya yazılamadı: {self.cooldowns_file}")
        except Exception as e:
            logger.error(f"❌ Cooldown bilgileri kaydetme hatası: {e}")

    def _get_timeframe_minutes(self, timeframe: str) -> int:
        """Timeframe string'ini dakika cinsinden döndürür"""
        from utils import parse_timeframe_minutes
        return parse_timeframe_minutes(timeframe)
    
    def _calculate_timeout_bars(
        self,
        entry_time: datetime,
        ohlc_data: Optional[Dict[str, Any]] = None,
        current_timestamp: Optional[Union[pd.Timestamp, datetime]] = None,
    ) -> int:
        """
        Girişten sonra geçen kapanmış bar sayısını hesaplar.
        Öncelik sırası:
        1) ohlc_data['ts'] (mevcut bar timestamp'i)
        2) current_timestamp
        """
        entry_dt = ensure_aware_utc(entry_time)
        if entry_dt is None:
            raise ValueError("entry_time cannot be None")
        bar_dt = self._extract_ohlc_bar_ts(ohlc_data)

        if bar_dt is None and current_timestamp is not None:
            if isinstance(current_timestamp, pd.Timestamp):
                bar_dt = ensure_aware_utc(current_timestamp.to_pydatetime())
            elif isinstance(current_timestamp, datetime):
                bar_dt = ensure_aware_utc(current_timestamp)

        if bar_dt is None:
            return 0

        timeframe = str(self.main_timeframe)
        timeframe_minutes = max(1, int(self.main_timeframe_minutes))
        try:
            entry_floor = floor_to_timeframe(entry_dt, timeframe)
            bar_floor = floor_to_timeframe(bar_dt, timeframe)
            if bar_floor <= entry_floor:
                return 0
            elapsed_minutes = (bar_floor - entry_floor).total_seconds() / 60.0
            return max(0, int(elapsed_minutes // timeframe_minutes))
        except Exception as e:
            logger.debug(f"Bar timeout hesaplama fallback kullanıldı: {e}")
            elapsed_minutes = (bar_dt - entry_dt).total_seconds() / 60.0
            return max(0, int(elapsed_minutes // timeframe_minutes))

    def _load_positions_state(self) -> Dict[str, Any]:
        try:
            if os.path.exists(self.positions_state_file):
                with open(self.positions_state_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
        except Exception as e:
            logger.debug(f"positions_state yüklenemedi: {e}")
        return {}

    def _save_positions_state(self, sync_active_signals: bool = True) -> None:
        """Pozisyon state'ini atomic olarak kaydeder."""
        try:
            if sync_active_signals:
                self._sync_positions_state_from_active_signals()
            success = AtomicWriter.write_json(
                self.positions_state_file,
                self.positions_state
            )
            if not success:
                logger.debug(f"positions_state kaydedilemedi: {self.positions_state_file}")
        except Exception as e:
            logger.debug(f"positions_state kaydetme hatası: {e}")

    def _sync_positions_state_from_active_signals(self) -> None:
        """Aktif sinyalleri positions_state için kalıcı mirror olarak yazar."""
        for signal in self.active_signals.values():
            symbol = getattr(signal, "symbol", None)
            if not symbol:
                continue

            old_state = self.positions_state.get(symbol, {})
            remaining_qty = getattr(signal, "remaining_qty_after_partial", None)
            state = {
                "size": _coerce_float(
                    remaining_qty if remaining_qty is not None else getattr(signal, "qty", None),
                    0.0,
                ),
                "sl": _coerce_float(getattr(signal, "sl_price", None), 0.0),
                "ts": utcnow().timestamp(),
                "last_events": old_state.get("last_events", {}),
                "signal_id": getattr(signal, "signal_id", None),
                "status": getattr(signal, "status", None),
                "direction": getattr(signal, "direction", None),
                "entry_price": _coerce_float(getattr(signal, "entry_price", None), 0.0),
                "risk_usd": _coerce_float(getattr(signal, "risk_usd", None), 0.0),
                "original_qty": _coerce_float(getattr(signal, "qty", None), 0.0),
                "partial_profit_qty": _coerce_float(getattr(signal, "partial_profit_qty", None), 0.0),
                "remaining_qty_after_partial": _coerce_float(remaining_qty, 0.0),
                "order_id": getattr(signal, "order_id", None),
                "order_link_id": getattr(signal, "order_link_id", None),
                "order_status": getattr(signal, "order_status", None),
            }
            self.positions_state[symbol] = state

    def _mark_position_state_closed(self, signal: TrackedSignalModel) -> None:
        """Tamamlanan sinyal için positions_state açık pozisyon gibi görünmesin."""
        symbol = getattr(signal, "symbol", None)
        if not symbol:
            return

        old_state = self.positions_state.get(symbol, {})
        self.positions_state[symbol] = {
            "size": 0.0,
            "sl": _coerce_float(getattr(signal, "sl_price", None), 0.0),
            "ts": utcnow().timestamp(),
            "last_events": old_state.get("last_events", {}),
            "signal_id": getattr(signal, "signal_id", None),
            "status": getattr(signal, "status", None),
            "direction": getattr(signal, "direction", None),
            "entry_price": _coerce_float(getattr(signal, "entry_price", None), 0.0),
            "risk_usd": _coerce_float(getattr(signal, "risk_usd", None), 0.0),
            "closed_at": to_utc_iso_z(utcnow()),
            "result_price": _coerce_float(getattr(signal, "result_price", None), 0.0),
        }

    def _should_throttle_event(self, symbol: str, event_type: str, cooldown_seconds: Optional[int] = None) -> bool:
        """Event throttling kontrolü yapar. cooldown_seconds belirtilmezse self.event_cooldown_seconds kullanılır."""
        st = self.positions_state.get(symbol, {})
        last_events = st.get("last_events", {})
        ts = last_events.get(event_type)
        if ts is None:
            return False
        cooldown = cooldown_seconds if cooldown_seconds is not None else self.event_cooldown_seconds
        return (utcnow().timestamp() - float(ts)) < cooldown

    def _mark_event(self, symbol: str, event_type: str) -> None:
        with self._state_lock:
            st = self.positions_state.setdefault(symbol, {})
            last_events = st.setdefault("last_events", {})
            last_events[event_type] = utcnow().timestamp()

    def _prices_equivalent(self, symbol: str, price_a: float, price_b: float) -> bool:
        """İki fiyatın tick-size açısından eşit olup olmadığını KESİNLİKLE kontrol eder."""
        if price_a is None or price_b is None:
            return False
        try:
            bybit_client = getattr(self, 'bybit_client', None)
            if not bybit_client:
                logger.critical("BybitClient, StatsTracker içinde mevcut değil.")
                return False

            rounded_a = bybit_client.round_price(symbol, float(price_a))
            rounded_b = bybit_client.round_price(symbol, float(price_b))

            if rounded_a is None or rounded_b is None:
                # round_price, tickSize alamadığında None dönebilir. Bu durumu kritik bir hata olarak ele al.
                logger.critical(f"[{symbol}] Fiyat karşılaştırması için tickSize alınamadı. İşlem güvenliği riski!")
                return False # Veya bir exception fırlatılabilir.

            return rounded_a == rounded_b
        except Exception as e:
            logger.critical(f"[{symbol}] _prices_equivalent fonksiyonunda kritik hata: {e}")
            return False # Hata durumunda fiyatlar eşit değil varsaymak daha güvenlidir.

    def _update_position_state(
        self,
        symbol: str,
        size: Optional[float] = None,
        sl: Optional[float] = None,
        **extra_fields: Any,
    ) -> None:
        """
        Position state'i günceller ve last_events'i korur (throttle bozulmasını önler).
        
        THREAD-SAFETY: Lock ile korunur (paylaşılan state güncellemesi).
        """
        with self._state_lock:
            old_state = self.positions_state.get(symbol, {})
            self.positions_state[symbol] = {
                "size": size if size is not None else old_state.get("size"),
                "sl": sl if sl is not None else old_state.get("sl"),
                "ts": utcnow().timestamp(),
                "last_events": old_state.get("last_events", {}),
                **extra_fields
            }

    def _initialize_files(self):
        csv_files = [
            (self.signals_file, SIGNAL_FIELDS),
            (self.results_file, RESULTS_FIELDS),
            (self.events_file, EVENT_FIELDS),
            (self.exchange_events_file, EXCHANGE_EVENT_FIELDS),
        ]
        for file_path, fields in csv_files:
            try:
                if not os.path.exists(file_path):
                    with open(file_path, 'w', newline='', encoding='utf-8') as f:
                        csv.DictWriter(f, fieldnames=fields).writeheader()
                    logger.info(f"✅ CSV dosyası oluşturuldu: {file_path}")
                else:
                    self._validate_csv_headers(file_path, fields)
            except IOError as e:
                logger.error(f"❌ {file_path} dosyası oluşturulurken hata: {e}")

        json_files = [
            # Başlangıçta metrik dosyası için statik default sözlüğü kullan
            (self.metrics_file, self._default_metrics_dict()),
            (self.positions_state_file, {})
        ]
        for file_path, initial_data in json_files:
            try:
                if not os.path.exists(file_path):
                    with open(file_path, 'w', encoding='utf-8') as f:
                        json.dump(initial_data, f, indent=4)
                    logger.info(f"✅ JSON dosyası oluşturuldu: {file_path}")
            except IOError as e:
                logger.error(f"❌ {file_path} dosyası oluşturulurken hata: {e}")

    def _validate_csv_headers(self, file_path: str, expected_fields: List[str]):
        try:
            if os.path.getsize(file_path) < 10:
                self._recreate_csv_file(file_path, expected_fields)
                return
            with open(file_path, 'r', encoding='utf-8') as f:
                actual_headers = [h.strip() for h in f.readline().strip().split(',')]
            
            # Eksik alanları tespit et
            missing_fields = [field for field in expected_fields if field not in actual_headers]
            
            if missing_fields:
                logger.info(f"📝 CSV'ye eksik alanlar ekleniyor: {missing_fields}")
                self._append_missing_fields(file_path, actual_headers, missing_fields)
            elif actual_headers != expected_fields:
                # Sadece sıralama farklıysa yeniden oluştur
                self._recreate_csv_file(file_path, expected_fields)
        except Exception as e:
            logger.error(f"❌ CSV başlık kontrolü hatası: {e}")
            self._recreate_csv_file(file_path, expected_fields)

    def _append_missing_fields(self, file_path: str, current_headers: List[str], missing_fields: List[str]):
        """Mevcut CSV dosyasına eksik alanları ekler, veriyi korur"""
        try:
            # Mevcut veriyi oku
            import pandas as pd
            df = pd.read_csv(file_path)
            
            # Eksik alanları None/NaN ile ekle
            for field in missing_fields:
                df[field] = None
            
            # Yeni sıralamaya göre kolonları düzenle
            new_headers = current_headers + missing_fields
            df = df[new_headers]
            
            # Backup oluştur
            backup_path = f"{file_path}.backup_{utcnow().strftime('%Y%m%d_%H%M%S')}"
            shutil.copy2(file_path, backup_path)
            logger.info(f"📁 Dosya yedeklendi: {backup_path}")
            
            # Güncellenmiş veriyi yaz
            df.to_csv(file_path, index=False)
            logger.info(f"✅ CSV başlıkları güncellendi: {file_path}, eklenen alanlar: {missing_fields}")
            
        except Exception as e:
            logger.error(f"❌ CSV başlık ekleme hatası: {e}")
            # Hata durumunda eski yöntemi kullan
            self._recreate_csv_file(file_path, current_headers + missing_fields)
    
    def _recreate_csv_file(self, file_path: str, fields: List[str]):
        try:
            if os.path.exists(file_path):
                backup_path = f"{file_path}.backup_{utcnow().strftime('%Y%m%d_%H%M%S')}"
                os.rename(file_path, backup_path)
                logger.info(f"📁 Dosya yedeklendi: {backup_path}")
            with open(file_path, 'w', newline='', encoding='utf-8') as f:
                csv.DictWriter(f, fieldnames=fields).writeheader()
            logger.info(f"✅ CSV dosyası yeniden oluşturuldu: {file_path}")
        except Exception as e:
            logger.error(f"❌ CSV dosyası yeniden oluşturulurken hata: {e}")

    def _rotate_csv_if_needed(self, file_path: str, fields: List[str]) -> None:
        """Belirtilen CSV dosyası çevrim boyutunu aştığında backup klasörüne taşır ve yeni bir dosyayı header ile oluşturur.
        Eşikler (MB): RESULTS_ROTATION_MB, DEFAULT: GENERIC_CSV_ROTATION_MB (0=kapalı)
        """
        try:
            if not os.path.exists(file_path):
                return
            # Hedefe özgü eşik
            if file_path == self.results_file:
                max_size_mb = int(os.environ.get("RESULTS_ROTATION_MB", "20"))
            else:
                max_size_mb = int(os.environ.get("GENERIC_CSV_ROTATION_MB", "0"))
            if max_size_mb <= 0:
                return
            size_bytes = os.path.getsize(file_path)
            if size_bytes >= max_size_mb * 1024 * 1024:
                ts = utcnow().strftime('%Y%m%d_%H%M%S')
                base = os.path.basename(file_path)
                name, ext = os.path.splitext(base)
                rotated = os.path.join(self.backup_dir, f"{name}_{ts}{ext}")
                try:
                    shutil.move(file_path, rotated)
                except Exception:
                    # Windows üzerinde olası kilitlenme durumunda rename fallback
                    os.rename(file_path, rotated)
                logger.info(f"🔄 CSV rotasyonu: {base} → {rotated} (>{max_size_mb} MB)")
                # Yeni dosyayı başlıkla oluştur
                with open(file_path, 'w', newline='', encoding='utf-8') as f:
                    csv.DictWriter(f, fieldnames=fields).writeheader()
        except Exception as e:
            logger.error(f"CSV rotasyonunda hata ({file_path}): {e}")

    def _validate_signal_data(self, signal_dict: Dict[str, Any]) -> bool:
        required = ["symbol", "entry_price", "direction", "timeframe", "sl_price"]
        return all(signal_dict.get(f) is not None for f in required)

    def generate_signal_id(self, symbol: str, direction: str) -> str:
        return f"{symbol}_{utcnow().strftime('%Y%m%d_%H%M%S%f')}_{direction}"



    def record_trade_event(self, signal_id: str, event_type: str, details: Dict[str, Any]) -> None:
        """İşlem olaylarını (ORDER_PLACED, EXTERNAL_CLOSE, PARTIAL_CLOSE, SL_UPDATE vb.) olay günlüğüne yazar.
        
        Event Spam Önleme: Aynı symbol ve event_type için 180 saniye cooldown uygulanır.
        Kritik eventler (ORDER_PLACED, EXTERNAL_CLOSE, PARTIAL_PROFIT_TAKEN) throttling'den muaftır.
        """
        try:
            symbol = None
            if signal_id and signal_id in self.active_signals:
                try:
                    symbol = self.active_signals[signal_id].symbol
                    
                    # PARTIAL_PROFIT_TAKEN event'i geldiğinde partial_profit_taken=True set et
                    if event_type == "PARTIAL_PROFIT_TAKEN":
                        self.active_signals[signal_id].partial_profit_taken = True
                        logger.debug(f"📊 {signal_id} için partial_profit_taken=True set edildi")
                        
                except Exception:
                    symbol = None
            if symbol is None:
                symbol = details.get("symbol")
            
            # Kritik olmayan eventler için throttling uygula
            critical_events = {
                "ORDER_PLACED",
                "EXTERNAL_CLOSE",
                "PARTIAL_PROFIT_TAKEN",
                "EXTERNAL_OPEN",
                "EXTERNAL_REVERSE",
                "EXTERNAL_CLOSE_WS_COMPARE",
                "TRADE_COMPLETED",
                "TRADE_COMPLETED_REPLACED",
            }
            if symbol and event_type not in critical_events:
                if self._should_throttle_event(symbol, event_type):
                    logger.debug(f"🔇 Event throttled: {event_type} for {symbol} (cooldown active)")
                    return
                self._mark_event(symbol, event_type)
            row = {
                "timestamp": to_utc_iso_z(utcnow()),
                "signal_id": signal_id or "",
                "symbol": symbol,
                "event_type": event_type,
                "details": json.dumps(details, ensure_ascii=False)
            }
            with open(self.events_file, 'a', newline='', encoding='utf-8') as f:
                writer = csv.DictWriter(f, fieldnames=EVENT_FIELDS, extrasaction='ignore')
                if f.tell() == 0:
                    writer.writeheader()
                writer.writerow(row)
        except Exception as e:
            # Kritik işlem: Log yazma hatası ana akışı etkilemez
            try:
                logger.debug(f"Olay günlüğü yazılamadı: {e}")
            except:
                pass  # Logger bile başarısız olursa sessizce devam et

    def record_exchange_event(
        self,
        *,
        source: str,
        topic: str,
        raw_event: Dict[str, Any],
        symbol: Optional[str] = None,
        event_type: Optional[str] = None,
        event_id: Optional[str] = None,
        order_id: Optional[str] = None,
        order_link_id: Optional[str] = None,
        exec_id: Optional[str] = None,
        creation_time: Optional[Any] = None,
        event_time: Optional[Any] = None,
    ) -> None:
        """Private exchange stream eventlerini lifecycle kararı vermeden kaydeder."""
        try:
            row = {
                "timestamp": to_utc_iso_z(utcnow()),
                "source": source,
                "topic": topic,
                "symbol": symbol or "",
                "event_type": event_type or "",
                "event_id": event_id or "",
                "order_id": order_id or "",
                "order_link_id": order_link_id or "",
                "exec_id": exec_id or "",
                "creation_time": "" if creation_time is None else str(creation_time),
                "event_time": "" if event_time is None else str(event_time),
                "raw": json.dumps(raw_event, ensure_ascii=False),
            }
            with self._exchange_event_lock:
                with open(self.exchange_events_file, 'a', newline='', encoding='utf-8') as f:
                    writer = csv.DictWriter(
                        f,
                        fieldnames=EXCHANGE_EVENT_FIELDS,
                        extrasaction='ignore',
                    )
                    if f.tell() == 0:
                        writer.writeheader()
                    writer.writerow(row)
        except Exception as e:
            try:
                logger.debug(f"Borsa event günlüğü yazılamadı: {e}")
            except Exception:
                pass

    def get_recent_exchange_events(
        self,
        *,
        symbol: str,
        max_age_seconds: int = 900,
        limit: int = 100,
        topics: Optional[List[str]] = None,
        order_ids: Optional[List[str]] = None,
        order_link_ids: Optional[List[str]] = None,
        event_types: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """exchange_events.csv içinden pasif karşılaştırma için son eventleri döndürür."""
        clean_symbol = str(symbol or "").strip().upper()
        if not clean_symbol or not os.path.exists(self.exchange_events_file):
            return []

        cutoff = utcnow() - timedelta(seconds=max(0, int(max_age_seconds or 0)))
        topic_set = {str(topic).strip() for topic in (topics or []) if str(topic).strip()}
        order_id_set = {str(order_id).strip() for order_id in (order_ids or []) if str(order_id).strip()}
        order_link_id_set = {
            str(order_link_id).strip()
            for order_link_id in (order_link_ids or [])
            if str(order_link_id).strip()
        }
        event_type_set = {
            str(event_type).strip()
            for event_type in (event_types or [])
            if str(event_type).strip()
        }

        rows: List[Dict[str, Any]] = []
        try:
            with self._exchange_event_lock:
                with open(self.exchange_events_file, newline='', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        if str(row.get("symbol") or "").strip().upper() != clean_symbol:
                            continue
                        try:
                            row_ts = parse_iso_z(row.get("timestamp"))
                        except Exception:
                            row_ts = None
                        if row_ts is not None and not pd.isna(row_ts) and row_ts < cutoff:
                            continue
                        if topic_set and row.get("topic") not in topic_set:
                            continue
                        if event_type_set and row.get("event_type") not in event_type_set:
                            continue
                        if order_id_set and row.get("order_id") not in order_id_set:
                            continue
                        if order_link_id_set and row.get("order_link_id") not in order_link_id_set:
                            continue

                        raw_payload: Dict[str, Any] = {}
                        try:
                            raw_payload = json.loads(row.get("raw") or "{}")
                        except Exception:
                            raw_payload = {}
                        rows.append({**row, "raw_payload": raw_payload})
        except Exception as e:
            logger.debug(f"Exchange event sorgusu başarısız ({clean_symbol}): {e}")
            return []

        return rows[-max(1, int(limit or 1)):]

    def reserve_signal_pattern(self, final_signal: FinalSignalModel) -> Tuple[bool, str]:
        """
        Pattern duplicate guard için sinyal pattern'ini rezerve eder.

        Dönüş:
        - (True, message): Sinyal kayıt akışına devam edebilir.
        - (False, message): Aynı pattern pencere içinde zaten görülmüş.
        """
        with self._state_lock:
            if not (
                hasattr(self, 'trading_config')
                and self.trading_config
                and hasattr(self.trading_config, 'pattern_dedup_window_bars')
            ):
                return True, "Pattern dedup kapalı."

            symbol = final_signal.symbol
            direction = normalize_direction_upper(final_signal.direction)
            signal_timeframe = str(
                getattr(final_signal, 'timeframe', None) or self.main_timeframe
            )
            signal_ts = ensure_aware_utc(final_signal.timestamp)
            if signal_ts is None:
                raise ValueError("final_signal.timestamp cannot be None")

            ts_floor = floor_to_timeframe(signal_ts, signal_timeframe)
            pattern_id = getattr(final_signal, 'pattern_id', None) or 'unknown'
            pattern_key = (symbol, signal_timeframe, ts_floor, direction, pattern_id)

            if self._is_duplicate_in_stats(pattern_key):
                return (
                    False,
                    f"[{symbol}] Duplicate pattern tespit edildi, kayıt atlanıyor.",
                )

            self._add_to_stats_cache(pattern_key)
            return True, f"[{symbol}] Pattern duplicate guard rezerve edildi."

    def record_signal(
        self,
        final_signal: FinalSignalModel,
        discard_reason: Optional[str] = None,
        duplicate_guard_reserved: bool = False,
    ) -> Optional[str]:
        """FinalSignalModel nesnesini alır, TrackedSignalModel'e dönüştürür ve kaydeder."""
        with self._state_lock:
            try:
                symbol = final_signal.symbol
                direction = normalize_direction_upper(final_signal.direction)
                signal_timeframe = str(
                    getattr(final_signal, 'timeframe', None) or self.main_timeframe
                )
                signal_timestamp = ensure_aware_utc(final_signal.timestamp)
                pending_created_at = utcnow()
                
                if not duplicate_guard_reserved:
                    duplicate_ok, duplicate_message = self.reserve_signal_pattern(final_signal)
                    if not duplicate_ok:
                        logger.info(duplicate_message)
                        return None
                
                # Zorunlu alan doğrulaması ve initial_risk kontrolü
                if not symbol:
                    logger.warning("⚠️ Sembol eksik, sinyal kaydı atlanıyor.")
                    return None
                temp_signal_data = {
                    "symbol": symbol,
                    "entry_price": final_signal.primary_entry,
                    "direction": direction,
                    "timeframe": signal_timeframe,
                    "sl_price": final_signal.stop_loss,
                }
                if not self._validate_signal_data(temp_signal_data):
                    logger.warning(f"⚠️ {symbol} için zorunlu alanlar eksik veya geçersiz, sinyal kaydı atlanıyor.")
                    return None
                if final_signal.initial_risk is None or final_signal.initial_risk <= 0:
                    logger.error(f"❌ {symbol} için initial_risk <= 0, sinyal kaydı yapılamaz.")
                    return None
                if self.has_active_signal_for_symbol(symbol):
                    logger.warning(f"⚠️ {symbol} için zaten aktif sinyal var, kayıt atlanıyor.")
                    return None
                
                # Risk-003: TP/SL güvenlik katmanı - SL yüzdesi kontrolü
                # SMC stratejisinde pattern'in doğal stop'u korunur
                signal_type = getattr(final_signal, 'signal_type', 'smc')
                
                if final_signal.stop_loss and final_signal.primary_entry:
                    sl_percentage = (
                        abs(final_signal.primary_entry - final_signal.stop_loss)
                        / final_signal.primary_entry
                        * 100
                    )
                    
                    max_sl_distance_pct = _coerce_float(
                        getattr(self.trading_config, "max_signal_sl_distance_pct", 6.0)
                        if self.trading_config is not None
                        else None,
                        6.0,
                    )
                    # SMC modunda minimum kontrol atlanır; üst sınır config SSoT'tan gelir.
                    if max_sl_distance_pct > 0 and sl_percentage > max_sl_distance_pct:
                        logger.error(
                            f"❌ {symbol} için SL yüzdesi çok yüksek "
                            f"({sl_percentage:.2f}% > {max_sl_distance_pct:.2f}%), sinyal reddedildi."
                        )
                        return None
                    
                    logger.info(f"✅ {symbol} SL kontrolü (SMC doğal stop): {sl_percentage:.2f}%")

                signal_model = TrackedSignalModel(
                    signal_id=self.generate_signal_id(symbol, direction),
                    symbol=symbol,
                    timeframe=signal_timeframe,
                    entry_time=pending_created_at,
                    signal_timestamp=signal_timestamp,
                    entry_price=final_signal.primary_entry,
                    direction=direction,
                    status="PENDING_ENTRY",
                    sl_price=final_signal.stop_loss,
                    initial_stop_price=final_signal.stop_loss,
                    initial_risk=final_signal.initial_risk,
                    is_breakeven=False,
                    # FinalSignalModel'den gelen zengin verileri aktar
                    confirmations=", ".join(final_signal.positive_factors),
                    # Referans TP'yi de kaydedelim
                    tp1_price=final_signal.tp1,
                    # Sinyal meta bilgileri (SMC için)
                    signal_type=getattr(final_signal, 'signal_type', 'smc'),
                    order_type=getattr(final_signal, 'order_type', 'LIMIT'),
                    entry_type=getattr(final_signal, 'entry_type', None),
                    source_mode=getattr(final_signal, 'source_mode', None),
                    trigger_reason=getattr(final_signal, 'trigger_reason', None),
                    structure_type=getattr(final_signal, 'structure_type', None),
                    event_type=getattr(final_signal, 'event_type', None),
                    event_price=getattr(final_signal, 'event_price', None),
                    event_timestamp=getattr(final_signal, 'event_timestamp', None),
                    base_entry_price=getattr(final_signal, 'base_entry_price', None),
                    entry_buffer_pct_used=getattr(final_signal, 'entry_buffer_pct_used', None),
                    entry_touch_tolerance_pct_used=getattr(
                        final_signal,
                        'entry_touch_tolerance_pct_used',
                        None,
                    ),
                    displacement_entry_applied=getattr(final_signal, 'displacement_entry_applied', None),
                    event_candle_range=getattr(final_signal, 'event_candle_range', None),
                    event_candle_range_pct=getattr(final_signal, 'event_candle_range_pct', None),
                    event_volume_ratio=getattr(final_signal, 'event_volume_ratio', None),
                    raw_atr_floor_distance=getattr(final_signal, 'raw_atr_floor_distance', None),
                    effective_atr_floor_distance=getattr(final_signal, 'effective_atr_floor_distance', None),
                    atr_floor_capped=getattr(final_signal, 'atr_floor_capped', None),
                    wick_stop=getattr(final_signal, 'wick_stop', None),
                    atr_floor_stop=getattr(final_signal, 'atr_floor_stop', None),
                    final_stop_source=getattr(final_signal, 'final_stop_source', None),
                    initial_risk_pct=getattr(final_signal, 'initial_risk_pct', None),
                    stop_floor_range_cap_mult=getattr(final_signal, 'stop_floor_range_cap_mult', None),
                    broken_level=getattr(final_signal, 'broken_level', None),
                    structure_bias=getattr(final_signal, 'structure_bias', None),
                    weak_level_type=getattr(final_signal, 'weak_level_type', None),
                    weak_level=getattr(final_signal, 'weak_level', None),
                    strong_level_type=getattr(final_signal, 'strong_level_type', None),
                    strong_level=getattr(final_signal, 'strong_level', None),
                    event_level_role=getattr(final_signal, 'event_level_role', None),
                    event_broke=getattr(final_signal, 'event_broke', None),
                    event_trade_role=getattr(final_signal, 'event_trade_role', None),
                    breakout_score=getattr(final_signal, 'breakout_score', None),
                    breakout_grade=getattr(final_signal, 'breakout_grade', None),
                    breakout_entry_mode=getattr(final_signal, 'breakout_entry_mode', None),
                    breakout_is_valid=getattr(final_signal, 'breakout_is_valid', None),
                    breakout_reject_reason=getattr(final_signal, 'breakout_reject_reason', None),
                    effective_entry_timeout_bars=getattr(final_signal, 'effective_entry_timeout_bars', None),
                    bars_waited_index=getattr(final_signal, 'bars_waited_index', None),
                    bars_waited_time=getattr(final_signal, 'bars_waited_time', None),
                    effective_bars_waited=getattr(final_signal, 'effective_bars_waited', None),
                    latest_closed_timestamp=getattr(final_signal, 'latest_closed_timestamp', None),
                    event_close_distance_pct=getattr(final_signal, 'event_close_distance_pct', None),
                    limit_retest_guard_reason=getattr(final_signal, 'limit_retest_guard_reason', None),
                    body_ratio=getattr(final_signal, 'body_ratio', None),
                    range_atr=getattr(final_signal, 'range_atr', None),
                    close_beyond_atr=getattr(final_signal, 'close_beyond_atr', None),
                    close_beyond_pct=getattr(final_signal, 'close_beyond_pct', None),
                    close_location=getattr(final_signal, 'close_location', None),
                    opposite_wick_ratio=getattr(final_signal, 'opposite_wick_ratio', None),
                    approach_strength=getattr(final_signal, 'approach_strength', None),
                    escape_strength=getattr(final_signal, 'escape_strength', None),
                    follow_through_score=getattr(final_signal, 'follow_through_score', None),
                    reclaim_risk=getattr(final_signal, 'reclaim_risk', None),
                    confirmation_status=getattr(final_signal, 'confirmation_status', None),
                    confirmation_bars_waited=getattr(final_signal, 'confirmation_bars_waited', None),
                    reclaim_exit_triggered=getattr(final_signal, 'reclaim_exit_triggered', None),
                )

                signal_model_dict = signal_model.dict(exclude_none=True)
                signal_model_dict['initial_risk_locked'] = float(final_signal.initial_risk)
                signal_dict = signal_model_dict

                # Trade-entry anında ek metrikleri de CSV'ye yaz
                try:
                    # bars_since_signal hesapla (pattern timestamp ile current time arasındaki fark)
                    bars_since = None
                    if hasattr(final_signal, 'timestamp') and final_signal.timestamp:
                        try:
                            current_time = utcnow()
                            prev_time = self._ensure_aware_utc(final_signal.timestamp)
                            # Basit bar hesaplama (timeframe'e göre)
                            time_diff = current_time - prev_time if prev_time else None
                            if time_diff is not None:
                                timeframe_minutes = max(1, int(timeframe_to_minutes(signal_timeframe)))
                                bars_since = int(time_diff.total_seconds() / (timeframe_minutes * 60))
                            else:
                                bars_since = None
                        except Exception:
                            bars_since = None
                    
                    risk_factor = float(
                        getattr(self.trading_config, 'default_risk_factor', 1.0) or 1.0
                    )
                    signal_dict.update({
                        "risk_factor": risk_factor,
                        "risk_factor_applied": risk_factor,
                        # Yeni metrik alanları
                        "bars_since_signal": bars_since,
                        "discard_reason": discard_reason,
                        "is_engulfing": getattr(final_signal, 'is_engulfing', None),
                        "tbr_variant": getattr(final_signal, 'tbr_variant', None),
                        "pattern_id": getattr(final_signal, 'pattern_id', None),
                        # Distance metrikleri
                        "distance_atr": getattr(final_signal, 'distance_atr', None),
                        "distance_bucket": getattr(final_signal, 'distance_bucket', None),
                        # Ek kalıcı metrikler
                        "supertrend_slope": getattr(final_signal, 'supertrend_slope', None),
                        "prev1_candle_type": getattr(final_signal, 'prev1_candle_type', None),
                        "prev12_relation": getattr(final_signal, 'prev12_relation', None),
                    })
                except Exception as extra_e:
                    logger.debug(f"Trade-entry ek alanları yazılamadı: {extra_e}")

                with open(self.signals_file, 'a', newline='', encoding='utf-8') as f:
                    writer = csv.DictWriter(f, fieldnames=SIGNAL_FIELDS, extrasaction='ignore')
                    # Dosya boşsa başlıkları yaz
                    if f.tell() == 0:
                        writer.writeheader()
                    # Datetime alanlarını ISO-8601 UTC (Z) serileştir
                    try:
                        if 'entry_time' in signal_dict and signal_model.entry_time:
                            signal_dict['entry_time'] = to_utc_iso_z(signal_model.entry_time)
                        if 'signal_timestamp' in signal_dict and signal_dict.get('signal_timestamp'):
                            signal_dict['signal_timestamp'] = to_utc_iso_z(
                                self._ensure_aware_utc(signal_dict['signal_timestamp'])
                            )
                        if 'event_timestamp' in signal_dict and signal_dict.get('event_timestamp'):
                            signal_dict['event_timestamp'] = to_utc_iso_z(
                                self._ensure_aware_utc(signal_dict['event_timestamp'])
                            )
                        if 'result_time' in signal_dict and signal_dict.get('result_time'):
                            signal_dict['result_time'] = to_utc_iso_z(self._ensure_aware_utc(signal_dict['result_time']))
                    except Exception:
                        pass
                    writer.writerow(signal_dict)

                self.active_signals[signal_model.signal_id] = signal_model
                logger.info(f"✅ Yeni sinyal kaydedildi: {signal_model.signal_id}")
                
                # Metrikleri güncellemek için sözlük halini kullanmaya devam edebiliriz
                self._update_metrics(new_signal=True, signal_data=signal_dict)
                
                # Yeni sinyal eklendi: aktif sinyal özetlerini ve positions_state'i senkronize et
                try:
                    self._update_signal_tracking()
                except Exception:
                    logger.debug("_update_signal_tracking çağrısı başarısız oldu (record_signal sonrası)")
                
                return signal_model.signal_id
            except Exception as e:
                logger.error(f"❌ Sinyal kaydı sırasında kritik hata: {e}", exc_info=True)
                return None
    
    def _is_duplicate_in_stats(self, pattern_key: PatternKey) -> bool:
        """Stats seviyesinde duplicate pattern kontrolü (thread-safe)."""
        with self._state_lock:
            symbol, timeframe, timestamp, direction, pattern_id = pattern_key
            
            if self.trading_config and hasattr(self.trading_config, 'pattern_dedup_window_bars'):
                window_bars = self.trading_config.pattern_dedup_window_bars
                
                # Aynı (symbol, timeframe, direction, pattern_id) için zaman penceresi içindeki patternleri kontrol et
                for cached_key in list(self._duplicate_guard_cache.keys()):
                    cached_symbol, cached_timeframe, cached_timestamp, cached_direction, cached_pattern_id = cached_key
                    
                    if (cached_symbol == symbol and 
                        cached_timeframe == timeframe and 
                        cached_direction == direction and
                        cached_pattern_id == pattern_id):
                        
                        # Zaman farkını bar cinsinden hesapla
                        time_diff = timestamp - cached_timestamp
                        timeframe_minutes = max(1, int(timeframe_to_minutes(timeframe)))
                        bars_diff = int(time_diff.total_seconds() / (timeframe_minutes * 60))
                        
                        if abs(bars_diff) <= window_bars:
                            logger.debug(f"[{symbol}] Stats duplicate pattern: cached_ts={cached_timestamp}, new_ts={timestamp}, diff={bars_diff} bars")
                            return True
            
            return False
    
    def _add_to_stats_cache(self, pattern_key: PatternKey) -> None:
        """Stats cache'e pattern ekle ve gerekirse temizle."""
        with self._state_lock:
            # LRU: Eğer zaten varsa sil ve en sona ekle
            if pattern_key in self._duplicate_guard_cache:
                del self._duplicate_guard_cache[pattern_key]
            
            self._duplicate_guard_cache[pattern_key] = True
            
            # Cache boyut kontrolü - Limit aşıldığında en eski %20'yi temizle
            if len(self._duplicate_guard_cache) > self._max_stats_cache_size:
                items_to_remove = max(1, self._max_stats_cache_size // 5)  # En az 1, maksimum %20
                for _ in range(items_to_remove):
                    try:
                        self._duplicate_guard_cache.popitem(last=False)
                    except KeyError:
                        break  # Cache boşsa dur
                logger.debug(f"Cache temizlendi: {items_to_remove} eski öğe silindi")
            
            logger.debug(f"Stats pattern cache'e eklendi: {pattern_key}, cache_size={len(self._duplicate_guard_cache)}")

    def _load_active_signals(self):
        with self._state_lock:
            try:
                if not os.path.exists(self.signals_file) or os.path.getsize(self.signals_file) < 50:
                    self.active_signals = {}
                    return

                df = pd.read_csv(self.signals_file)
                # Yeni statüler: FILLED, MISSED_ENTRY_BAND, MISSED_ENTRY_TIMEOUT
                active_statuses = [
                    'PENDING_ENTRY', 'FILLED', 'ACTIVE', 'BREAKEVEN',
                    'PARTIAL_PROFIT_HIT',
                    'TP1_HIT', 'TP1.5_HIT', 'TP2_HIT', 'TP3_HIT'
                ]
                active_df = df[df['status'].isin(active_statuses)]

                self.active_signals = {}
                for _, row in active_df.iterrows():
                    try:
                        # Veri tiplerini düzelt
                        row_dict = row.replace({np.nan: None}).to_dict()
                        
                        # Timeframe'i string'e çevir
                        if 'timeframe' in row_dict and row_dict['timeframe'] is not None:
                            row_dict['timeframe'] = str(row_dict['timeframe'])
                        
                        for ts_field in (
                            'entry_time',
                            'signal_timestamp',
                            'event_timestamp',
                        ):
                            if ts_field in row_dict and row_dict[ts_field] is not None:
                                if isinstance(row_dict[ts_field], str):
                                    row_dict[ts_field] = self._parse_iso(row_dict[ts_field])
                        
                        # result_time'ı da kontrol et
                        if 'result_time' in row_dict and row_dict['result_time'] is not None:
                            if isinstance(row_dict['result_time'], str):
                                row_dict['result_time'] = self._parse_iso(row_dict['result_time'])
                        
                        signal = TrackedSignalModel(**row_dict)
                        self.active_signals[signal.signal_id] = signal
                    except Exception as signal_error:
                        logger.warning(f"⚠️ Sinyal yüklenirken hata (atlanıyor): {row.get('signal_id', 'Unknown')} - {signal_error}")
                        continue
                        
                logger.info(f"✅ {len(self.active_signals)} aktif sinyal yüklendi.")
                for signal_id, signal in self.active_signals.items():
                    logger.debug(f"Yüklenen sinyal: {signal_id} - {signal.symbol} {signal.direction} {signal.status}")
            except Exception as e:
                logger.error(f"❌ Aktif sinyaller yüklenirken hata: {e}", exc_info=True)
                self._repair_csv_file()

        # FTS stratejisinde st_filter_mode kullanılmıyor, backfill kaldırıldı
        pass

    def _repair_csv_file(self):
        """Bozuk CSV dosyasını onarır veya yeniden oluşturur."""
        try:
            logger.warning("🔧 CSV dosyası onarılıyor...")
            
            # Yedek oluştur
            if os.path.exists(self.signals_file):
                backup_path = f"{self.signals_file}.backup_{utcnow().strftime('%Y%m%d_%H%M%S')}"
                shutil.copy2(self.signals_file, backup_path)
                logger.info(f"📁 CSV yedeklendi: {backup_path}")
            
            # Yeni dosya oluştur
            self._recreate_csv_file(self.signals_file, SIGNAL_FIELDS)
            self.active_signals = {}
            logger.info("✅ CSV dosyası onarıldı ve aktif sinyaller temizlendi.")
            
        except Exception as e:
            logger.error(f"❌ CSV onarımı sırasında hata: {e}")

    def _update_signal_tracking(self) -> None:
        """
        Aktif sinyallerden hızlı erişim/kısa özet alanlarını ve pozisyon durum kalıcılığını senkronize eder.
        - last_signal_count ve last_signal_symbols'ı günceller
        - positions_state içinde sembol bazlı 'last_events' yapısını garanti eder
        - aktif sinyaller için SL ve zaman damgası alanlarını senkronize eder
        """
        with self._state_lock:
            try:
                self.last_signal_count = len(self.active_signals)
                self.last_signal_symbols = {s.symbol for s in self.active_signals.values() if getattr(s, 'symbol', None)}

                for s in self.active_signals.values():
                    sym = getattr(s, 'symbol', None)
                    if not sym:
                        continue

                    st = self.positions_state.setdefault(sym, {})

                    # last_events sözlüğü garanti altına alınır
                    if not isinstance(st.get("last_events"), dict):
                        st["last_events"] = {}

                    # SL eşitleme (varsa)
                    try:
                        if getattr(s, "sl_price", None) is not None:
                            st["sl"] = float(s.sl_price)
                    except Exception:
                        pass

                    # Size bilgisi yoksa 0.0 kabul edilir (dış kaynaktan sonradan güncellenecek)
                    if "size" not in st:
                        st["size"] = _coerce_float(st.get("size"), 0.0)

                    # Zaman damgası güncelle
                    st["ts"] = utcnow().timestamp()

                self._save_positions_state()
                logger.debug(f"Sinyal izleme metrikleri güncellendi: {self.last_signal_count} aktif sinyal")
            except Exception as e:
                logger.debug(f"_update_signal_tracking çalıştırılırken hata: {e}")
    def _update_signals_csv(self):
        with self._state_lock:
            try:
                with open(self.signals_file, 'w', newline='', encoding='utf-8') as f:
                    writer = csv.DictWriter(f, fieldnames=SIGNAL_FIELDS, extrasaction='ignore')
                    writer.writeheader()
                    writer.writerows([s.dict(exclude_none=True) for s in self.active_signals.values()])
                logger.debug(f"Aktif sinyaller CSV güncellendi: {len(self.active_signals)} sinyal.")
            except Exception as e:
                # Kritik işlem: CSV yazma hatası ana akışı etkilemez
                try:
                    logger.error(f"Aktif sinyaller CSV güncellenirken hata: {e}", exc_info=True)
                except:
                    pass  # Logger bile başarısız olursa sessizce devam et

    def _expected_entry_order_link_id(self, signal: TrackedSignalModel) -> Optional[str]:
        """Sinyal için beklenen entry orderLinkId sözleşmesini döndürür."""
        existing = str(getattr(signal, "order_link_id", "") or "").strip()
        if existing:
            return existing
        if not getattr(signal, "signal_id", None):
            return None
        if self.bybit_client and hasattr(self.bybit_client, "build_order_link_id"):
            return self.bybit_client.build_order_link_id(
                prefix="entry",
                stable_key=signal.signal_id,
            )
        return f"ENTRY_{signal.signal_id}"[:36]

    def _matching_entry_orders(
        self,
        signal: TrackedSignalModel,
        open_orders: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """
        Sadece bu sinyale ait entry emirlerini döndürür.

        Veri kontratı:
        - Öncelik orderLinkId; yoksa orderId.
        - Kimlik yoksa semboldeki başka emirler sahiplenilmez.
        """
        expected_link_id = self._expected_entry_order_link_id(signal)
        expected_order_id = str(getattr(signal, "order_id", "") or "").strip()
        matches: List[Dict[str, Any]] = []
        for order in open_orders:
            order_link_id = str(order.get("orderLinkId", "") or "").strip()
            order_id = str(order.get("orderId", "") or "").strip()
            if expected_link_id and order_link_id == expected_link_id:
                matches.append(order)
                continue
            if expected_order_id and order_id == expected_order_id:
                matches.append(order)
        return matches

    def _active_entry_order_identity(self) -> Tuple[set, set]:
        """Aktif sinyallerin sahip olduğu entry emir kimliklerini döndürür."""
        order_link_ids = set()
        order_ids = set()
        for signal in self.active_signals.values():
            expected_link_id = self._expected_entry_order_link_id(signal)
            if expected_link_id:
                order_link_ids.add(str(expected_link_id))
            order_id = str(getattr(signal, "order_id", "") or "").strip()
            if order_id:
                order_ids.add(order_id)
        return order_link_ids, order_ids

    @staticmethod
    def _is_bot_entry_order(order: Dict[str, Any]) -> bool:
        """
        Bot entry emir sözleşmesi.

        Sadece `entry_` prefix'li orderLinkId bot-owned kabul edilir.
        Semboldeki kimliksiz veya manuel emirler bu akışta sahiplenilmez/iptal edilmez.
        """
        order_link_id = str(order.get("orderLinkId", "") or "").strip().lower()
        return order_link_id.startswith("entry_")

    def _recover_orphan_entry_orders(self, symbols: Optional[List[str]] = None) -> None:
        """Restart sonrası aktif sinyale bağlı olmayan bot entry emirlerini güvenli yönetir."""
        self.exchange_state_reconciler.recover_orphan_entry_orders(symbols=symbols)

    def reconcile_with_exchange(self, bybit_client: Any, current_prices: Optional[Dict[str, float]] = None, trade_executor: Optional[Any] = None) -> None:
        """
        Borsadaki gerçek pozisyonlarla aktif sinyalleri çift yönlü uzlaştırır.
        1. İçeriden Dışarıya: Kendi takip ettiği sinyallerin borsadaki durumunu kontrol eder (kapanmış mı, SL değişmiş mi vb.).
        2. Dışarıdan İçeriye: Borsada açık olan ama kendi takibinde olmayan "sahipsiz" pozisyonları tespit eder ve takibe alır.
        
        NOT: Canlı işlem kapalıyken (paper trading modu) bu fonksiyon çalışmaz.
        
        PERFORMANS OPTİMİZASYONU:
        - Pozisyon bilgileri trade_executor'a cache'lenir (maker-exit için get_position çağrısı önlenir)
        
        Veri Sözleşmesi:
            - bybit_client.get_all_open_positions() -> Optional[List[ExchangePositionModel]]
            - ExchangePositionModel: symbol, side, size, avgPrice, stopLoss (Pydantic model)
        """
        with self._state_lock:
            self.exchange_state_reconciler.reconcile_with_exchange(
                bybit_client,
                current_prices=current_prices,
                trade_executor=trade_executor,
            )

    def check_active_signals(self, current_prices: Dict[str, float], all_timeframe_data: Dict[str, Any], current_timestamp: Optional[pd.Timestamp] = None, trade_executor: Optional[Any] = None):
        with self._state_lock:
            completed_trades = []
            logger.info(f"🔍 Aktif sinyal kontrolü başlıyor: {len(self.active_signals)} sinyal, {len(current_prices)} fiyat")
            
            # Timestamp yoksa şimdiyi kullan
            if current_timestamp is None:
                current_timestamp = pd.Timestamp.now(tz='UTC')
            
            # LIMIT Order Fill Kontrolü (Canlı modda)
            live_exec = bool(
                self.trading_config and getattr(self.trading_config, "trade_execution_enabled", False)
            )
            if live_exec:
                self._check_pending_limit_orders()
                self._recover_orphan_entry_orders(symbols=list(current_prices.keys()))
                # Borsa ile uzlaştırma (PENDING_ENTRY kontrolünden SONRA)
                # Bu sayede limit emirleri dolmuş sinyaller önce ACTIVE'e geçer,
                # sonra reconcile gerçek pozisyon durumunu kontrol eder
                # PERFORMANS: trade_executor parametresi ile pozisyon cache güncellenir
                try:
                    if self.bybit_client:
                        self.reconcile_with_exchange(self.bybit_client, current_prices, trade_executor=trade_executor)
                except Exception as e:
                    logger.debug(f"Borsa uzlaştırma çağrısı sırasında hata: {e}")
            
            for signal_id, signal in list(self.active_signals.items()):
                if not signal.symbol or signal.symbol not in current_prices:
                    logger.debug(f"ℹ️ {signal_id}: Sembol ({signal.symbol}) için güncel fiyat bulunamadı")
                    continue

                current_price = current_prices[signal.symbol]
                old_status = signal.status
                logger.debug(f"📊 {signal_id}: Mevcut durum={old_status}, Güncel fiyat={current_price}, Giriş fiyatı={signal.entry_price}")

                new_status = self._evaluate_signal_status(signal, current_price, all_timeframe_data, current_timestamp)
                
                if new_status != signal.status:
                    if not self._should_throttle_event(signal.symbol, f"STATUS_{old_status}_TO_{new_status}"):
                        logger.info(f"🔄 {signal_id}: Durum değişti {old_status} → {new_status}")
                        self._mark_event(signal.symbol, f"STATUS_{old_status}_TO_{new_status}")
                    signal.status = new_status
                    if old_status == 'PENDING_ENTRY' and new_status == 'ACTIVE':
                        ohlc_data = all_timeframe_data.get(signal.symbol, {})
                        if live_exec:
                            self.notify_entry_filled(
                                signal,
                                current_price,
                                source="live_status_transition",
                            )
                            self.record_trade_event(
                                signal_id,
                                "LIVE_ENTRY_FILLED",
                                {
                                    "entry_price": signal.entry_price,
                                    "filled_price": current_price,
                                    "source": "live_status_transition",
                                },
                            )
                        else:
                            self._notify_entry_filled_for_paper(signal, current_price)
                            self.record_trade_event(
                                signal_id,
                                "PAPER_ENTRY_FILLED",
                                self._build_paper_entry_fill_details(
                                    signal,
                                    current_price,
                                    ohlc_data,
                                ),
                            )
                    
                    # Yeni statüler: FILLED, MISSED_ENTRY_BAND, MISSED_ENTRY_TIMEOUT
                    if new_status not in [
                        'PENDING_ENTRY', 'FILLED', 'ACTIVE',
                        'BREAKEVEN', 'PARTIAL_PROFIT_HIT',
                        'TP1_HIT', 'TP1.5_HIT', 'TP2_HIT', 'TP3_HIT',
                    ]:
                        logger.info(f"✅ {signal_id}: İşlem tamamlandı - {new_status}")
                        
                        # Kaçırılan trade'ler için missed_reason set et
                        if new_status == 'MISSED_ENTRY_TIMEOUT':
                            signal.missed_reason = 'TIMEOUT'
                        elif new_status == 'MISSED_ENTRY_BAND':
                            signal.missed_reason = 'BAND'
                        elif new_status == 'MISSED_ENTRY_MARGIN':
                            signal.missed_reason = signal.missed_reason or 'INSUFFICIENT_MARGIN'
                        completion_price = self._resolve_completion_price(
                            signal,
                            new_status,
                            current_price,
                            all_timeframe_data,
                            live_exec,
                        )

                        # Bug #2 fix: Canlı modda tamamlanan sinyalin pending entry emri ve
                        # dolmuş pozisyonu kapat. SoC: TradeExecutor borsa eylemlerini yönetir.
                        completion_close_result = None
                        if live_exec and trade_executor is not None:
                            completion_close_result = trade_executor.close_position_on_completion(signal)

                        if (
                            live_exec
                            and new_status == "BREAK_RECLAIM_EXIT"
                            and (
                                completion_close_result is None
                                or (
                                    isinstance(completion_close_result, dict)
                                    and completion_close_result.get("status") == "error"
                                )
                            )
                        ):
                            logger.error(
                                f"[{signal.symbol}] BREAK_RECLAIM_EXIT market close başarısız; "
                                "sinyal tamamlanmadı, bir sonraki döngüde tekrar denenecek."
                            )
                            signal.status = old_status
                            self._update_signals_csv()
                            continue

                        if (
                            live_exec
                            and new_status == "BREAK_RECLAIM_EXIT"
                            and isinstance(completion_close_result, dict)
                        ):
                            live_fill_price = _coerce_float(
                                completion_close_result.get("avgPrice"),
                                0.0,
                            )
                            if live_fill_price > 0:
                                completion_price = live_fill_price

                        self._handle_trade_completion(signal, completion_price)
                        completed_trades.append(signal.dict())
                        del self.active_signals[signal_id]
                        self._mark_position_state_closed(signal)
                        self._save_positions_state(sync_active_signals=False)

                    # Aktif sinyaller CSV'sini her değişiklikten sonra güncelle (tamamlananlar silinmiş olabilir)
                    self._update_signals_csv()
                else:
                    logger.debug(f"📊 {signal_id}: Durum değişmedi ({old_status})")

            if completed_trades:
                logger.info(f"📈 {len(completed_trades)} işlem tamamlandı")
                self._update_metrics(completed_trades=completed_trades)
            else:
                logger.debug("📊 Hiçbir işlem tamamlanmadı")

    def _build_paper_entry_fill_details(
        self,
        signal: TrackedSignalModel,
        current_price: float,
        ohlc_data: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Paper entry fill event'i için karar girdilerini kayda hazırlar."""
        entry_price = _coerce_float(getattr(signal, 'entry_price', None), 0.0)
        fill_ohlc_data = self._pending_fill_ohlc_data(signal, ohlc_data)
        details: Dict[str, Any] = {
            "symbol": signal.symbol,
            "entry_price": entry_price,
            "filled_price": current_price,
            "current_price": current_price,
            "entry_fill_basis": "ohlc_low_high_or_current_price",
            "fill_source": (
                "closed_bar_ohlc_or_current_price"
                if fill_ohlc_data is not None
                else "current_price"
            ),
        }

        pending_created_at = ensure_aware_utc(getattr(signal, 'entry_time', None))
        if pending_created_at is not None:
            details["pending_created_at"] = to_utc_iso_z(pending_created_at)

        bar_ts = self._extract_ohlc_bar_ts(ohlc_data)
        if bar_ts is not None:
            details["bar_ts"] = to_utc_iso_z(bar_ts)
            if fill_ohlc_data is None:
                details["closed_bar_ohlc_ignored"] = True

        try:
            ohlc = self._extract_bar_ohlc(current_price, fill_ohlc_data)
            details.update({
                "bar_low": ohlc["low"],
                "bar_high": ohlc["high"],
            })
        except Exception as e:
            logger.debug(f"[{signal.symbol}] Paper fill OHLC detayı hazırlanamadı: {e}")

        if entry_price > 0:
            tolerance, tolerance_pct_raw, tolerance_ticks = (
                self._calculate_entry_fill_tolerance(entry_price, signal.symbol)
            )
            details.update({
                "tolerance_pct": tolerance * 100.0,
                "config_tolerance_pct": tolerance_pct_raw,
                "tolerance_ticks": tolerance_ticks,
            })
            if is_long(signal.direction):
                details["entry_threshold"] = entry_price * (1 + tolerance)
            elif is_short(signal.direction):
                details["entry_threshold"] = entry_price * (1 - tolerance)

        return details

    def notify_entry_filled(
        self,
        signal: TrackedSignalModel,
        filled_price: float,
        source: str = "exchange",
        planned_entry_price: Optional[float] = None,
    ) -> None:
        """
        Entry dolumunu Telegram'a tek seferlik bildirir.
        """
        if not self.alert_manager:
            return

        live_exec = bool(getattr(self.trading_config, 'trade_execution_enabled', False)) if self.trading_config else False
        mode = "LIVE" if live_exec else "PAPER"
        event_key = f"{mode}_TG_ENTRY_FILLED_{signal.signal_id}"
        if self._should_throttle_event(signal.symbol, event_key, cooldown_seconds=86400):
            logger.debug(f"[{signal.symbol}] 🔇 Entry filled Telegram throttled: {event_key}")
            return

        entry_price = _coerce_float(
            planned_entry_price if planned_entry_price is not None else getattr(signal, 'entry_price', None),
            0.0,
        )
        if entry_price <= 0:
            entry_price = _coerce_float(filled_price, 0.0)
        if entry_price <= 0:
            logger.warning(f"[{signal.symbol}] Entry filled Telegram atlandı: entry fiyatı geçersiz.")
            return

        filled_price_value = _coerce_float(filled_price, entry_price)
        stop_level = _coerce_float(getattr(signal, 'sl_price', None), 0.0)
        tp_price = _coerce_float(
            getattr(signal, 'tp1_price', None)
            or getattr(signal, 'tp_price', None),
            entry_price,
        )
        structure_type = str(getattr(signal, 'structure_type', 'INTERNAL') or 'INTERNAL').upper()
        event_type = str(
            getattr(signal, 'event_type', None)
            or getattr(signal, 'source_mode', 'BOS')
            or 'BOS'
        ).upper()
        direction = normalize_direction_upper(getattr(signal, 'direction', 'LONG') or 'LONG')

        try:
            sent = self.alert_manager.send_smc_entry_filled_alert(
                symbol=signal.symbol,
                direction=direction,
                entry_price=entry_price,
                filled_price=filled_price_value,
                stop_level=stop_level,
                tp_price=tp_price,
                structure_type=structure_type,
                event_type=event_type,
            )
            if sent:
                self._mark_event(signal.symbol, event_key)
                logger.info(
                    f"[{signal.symbol}] 📱 Entry filled Telegram bildirimi gönderildi "
                    f"(source={source})."
                )
            else:
                logger.warning(f"[{signal.symbol}] Entry filled Telegram gönderilemedi; throttle mark atlanıyor.")
        except Exception as e:
            logger.error(f"[{signal.symbol}] Entry filled Telegram gönderimi başarısız: {e}")

    def _notify_entry_filled_for_paper(self, signal: TrackedSignalModel, current_price: float) -> None:
        """Geriye uyumluluk wrapper'ı: paper dolum bildirimi gönderir."""
        live_exec = bool(getattr(self.trading_config, 'trade_execution_enabled', False)) if self.trading_config else False
        if live_exec:
            return
        self.notify_entry_filled(signal, current_price, source="paper")

    def _evaluate_signal_status(self, signal: TrackedSignalModel, current_price: float, all_timeframe_data: Dict[str, Any], current_timestamp: Optional[pd.Timestamp] = None) -> str:
        """
        Sinyal durumunu değerlendirir. SL, Timeout ve Trailing SL'den sorumludur.
        BE ve PP mantığı TradeExecutor'a taşınmıştır.
        """
        if current_timestamp is None:
            current_timestamp = pd.Timestamp.now(tz='UTC')

        risk_management_cfg = getattr(self.trading_config, 'risk_management', None) if self.trading_config else None
        risk_management_enabled = bool(getattr(risk_management_cfg, 'enabled', True)) if risk_management_cfg else True
        breakeven_enabled = (
            risk_management_enabled and
            bool(getattr(risk_management_cfg, 'breakeven_enabled', True))
        ) if risk_management_cfg else True

        logger.debug(f"[{signal.symbol}] Status check: current_price={current_price}, sl_price={signal.sl_price}, is_breakeven={signal.is_breakeven}")
        if breakeven_enabled and not signal.is_breakeven:
            try:
                be_line = self._compute_fee_inclusive_breakeven_sl(signal)
                tick = 0.0
                if self.bybit_client:
                    info = self.bybit_client.get_instrument_info(signal.symbol)
                    tick = _coerce_float(info.get('tickSize'), 0.0)
                eps = tick or 1e-9
                if (is_long(signal.direction) and signal.sl_price >= be_line - eps) or \
                   (is_short(signal.direction) and signal.sl_price <= be_line + eps):
                    # BE’yi senkronla
                    self.mark_signal_as_breakeven(signal.signal_id, signal.sl_price, float(signal.entry_price))
                    logger.info(f"[{signal.symbol}] BE durumu otomatik senkronlandı (SL ~ BE çizgisi).")
            except Exception:
                pass
    
        # --- 1. PENDING_ENTRY durumu ---
        if signal.status == 'PENDING_ENTRY':
            # OHLC verilerini al (LIMIT emir kontrolü için)
            ohlc_data = all_timeframe_data.get(signal.symbol, {})
            bar_ts = self._extract_ohlc_bar_ts(ohlc_data)
            pending_created_at = ensure_aware_utc(signal.entry_time)
            fill_ohlc_data = self._pending_fill_ohlc_data(signal, ohlc_data)
            waited_bars = self._calculate_timeout_bars(
                signal.entry_time,
                ohlc_data=ohlc_data,
                current_timestamp=current_timestamp,
            )
            
            live_exec = bool(getattr(self.trading_config, 'trade_execution_enabled', False)) if self.trading_config else False
            if not live_exec:
                # LEGACY: Eski FTS aktivasyon mantığı - artık kullanılmıyor
                # SMC için basit fiyat kontrolü yeterli
                # Kapalı event mumu fill kanıtı olamaz; order sonrası current_price
                # entry mumundaki intrabar fill takibini sürdürür.
                allow_same_bar_fill = False

                if fill_ohlc_data is None and bar_ts is not None:
                    logger.debug(
                        f"[{signal.symbol}] Kapalı OHLC pending fill kanıtı olarak atlandı: "
                        f"bar pending oluşturulmadan önce/eş zamanda kapandı "
                        f"(bar_ts={bar_ts}, pending_created_at={pending_created_at}); "
                        f"current_price ile intrabar kontrol sürecek."
                    )
                if (
                    fill_ohlc_data is not None
                    and waited_bars < 1
                    and not allow_same_bar_fill
                ):
                    logger.debug(
                        f"[{signal.symbol}] Pending fill ertelendi: signal barı henüz kapanmadı "
                        f"(waited_bars={waited_bars})."
                    )
                elif self._has_price_reached_entry(
                    signal.direction,
                    current_price,
                    signal.entry_price,
                    signal.symbol,
                    fill_ohlc_data,
                ):
                    logger.info(f"✅ GİRİŞ: {signal.signal_id} aktif oldu @ {format_price_standard(signal.entry_price)}")
                    return 'ACTIVE'

            # Canlı mod güvenliği: pozisyon açıldıysa ACTIVE'e geçir.
            if live_exec and self.bybit_client:
                try:
                    position = self.bybit_client.get_position(signal.symbol)
                    if position and _coerce_float(position.get('size'), 0.0) > 0:
                        return 'ACTIVE'
                except Exception as e:
                    logger.debug(f"[{signal.symbol}] Pending pozisyon doğrulama hatası: {e}")

            # Timeout: bekleme süresi aşıldıysa pending sinyali sonlandır.
            timeout_bars = max(
                0,
                _coerce_int(
                    getattr(signal, 'effective_entry_timeout_bars', None),
                    _coerce_int(getattr(self, 'entry_timeout_bars', None), 0),
                ),
            )
            if timeout_bars > 0:
                if waited_bars >= timeout_bars:
                    logger.info(
                        f"[{signal.symbol}] ⏱️ Entry timeout: {waited_bars} bar >= {timeout_bars} bar"
                    )
                    if live_exec:
                        self._cancel_pending_order(signal)
                    return 'MISSED_ENTRY_TIMEOUT'
            return 'PENDING_ENTRY'
    
        # --- 2. SL KONTROLÜ (HER ZAMAN EN YÜKSEK ÖNCELİK) ---
        if (is_long(signal.direction) and current_price <= signal.sl_price) or \
           (is_short(signal.direction) and current_price >= signal.sl_price):
            if signal.is_breakeven:
                be_line = float(signal.entry_price)
                eps = 1e-9
                try:
                    be_line = self._compute_fee_inclusive_breakeven_sl(signal)
                    if self.bybit_client:
                        info = self.bybit_client.get_instrument_info(signal.symbol)
                        eps = _coerce_float(info.get('tickSize'), eps)
                except Exception:
                    pass

                is_locked_profit_stop = (
                    (is_long(signal.direction) and signal.sl_price > be_line + eps) or
                    (is_short(signal.direction) and signal.sl_price < be_line - eps)
                )
                if is_locked_profit_stop:
                    logger.info(
                        f"📈 TRAILING SL: {signal.signal_id} kilitli kâr stopuna çarptı "
                        f"@ {format_price_standard(current_price)}"
                    )
                    return "TRAILING_SL"

                logger.info(
                    f"🛡️ BREAKEVEN STOP: {signal.signal_id} takip eden stop'a çarptı "
                    f"@ {format_price_standard(current_price)}"
                )
                return "BREAKEVEN_STOP"
            else:
                logger.info(f"🛑 SL HIT: {signal.signal_id} stop oldu @ {format_price_standard(current_price)}")
                return "SL"

        # --- 2.5 BREAKOUT RECLAIM EXIT ---
        broken_level = getattr(signal, "broken_level", None)
        reclaim_enabled = bool(
            getattr(self.trading_config, "breakout_reclaim_exit_enabled", True)
        ) if self.trading_config else True
        reclaim_bars = (
            _coerce_int(
                getattr(self.trading_config, "breakout_reclaim_exit_bars", 2) or 0,
                2,
            )
            if self.trading_config
            else 2
        )
        if reclaim_enabled and reclaim_bars > 0 and broken_level is not None:
            ohlc_data = all_timeframe_data.get(signal.symbol, {})
            bars_since_entry = self._calculate_timeout_bars(
                signal.entry_time,
                ohlc_data=ohlc_data,
                current_timestamp=current_timestamp,
            )
            # Guard #1: İlk bar muafiyeti — giriş barında normal post-fill davranışı reclaim sayılmaz.
            if bars_since_entry == 0:
                logger.debug(
                    f"[{signal.symbol}] Reclaim exit atlandı: bars_since_entry=0 (ilk bar muafiyeti)."
                )
            elif 0 < bars_since_entry <= reclaim_bars:
                close_price = self._extract_closed_bar_close(ohlc_data)
                if close_price is None:
                    logger.debug(
                        f"[{signal.symbol}] Reclaim exit atlandı: kapalı setup timeframe close yok."
                    )
                    return signal.status
                level = float(broken_level)
                entry_price_val = _coerce_float(getattr(signal, "entry_price", None), level)
                # Guard #2: Dinamik margin — close, sadece level'ı geçmekle yetmez.
                # Entry≈level olduğunda initial_risk tabanlı marj sıfır-margin reclaim'i engeller.
                initial_risk_val = getattr(signal, "initial_risk_locked", None)
                if initial_risk_val is None:
                    initial_risk_val = getattr(signal, "initial_risk", None)
                reclaim_margin = calculate_breakout_reclaim_margin(
                    entry_price=entry_price_val,
                    broken_level=level,
                    initial_risk=initial_risk_val,
                )
                reclaimed = (
                    is_long(signal.direction) and close_price < level - reclaim_margin
                ) or (
                    is_short(signal.direction) and close_price > level + reclaim_margin
                )
                if reclaimed:
                    signal.reclaim_exit_triggered = True
                    logger.info(
                        f"↩️ BREAK RECLAIM EXIT: {signal.signal_id} "
                        f"close={format_price_standard(close_price)} level={format_price_standard(level)} "
                        f"margin={format_price_standard(reclaim_margin)}"
                    )
                    return "BREAK_RECLAIM_EXIT"
    
        # --- 3. TRAILING STOP MANTIĞI (SADECE BE SONRASI) ---
        # LEGACY: Eski FTS/TBR trailing stop mantığı kaldırıldı
        # SMC için trailing stop TradeExecutor'da ATR bazlı yapılıyor
        
        return signal.status

    @staticmethod
    def _extract_closed_bar_close(ohlc_data: Optional[Dict[str, Any]]) -> Optional[float]:
        """Reclaim exit için yalnız kapalı setup timeframe mumunun close değerini döndürür."""
        if not isinstance(ohlc_data, dict):
            return None
        if ohlc_data.get("ts") is None:
            return None

        for key in ("last_close", "close"):
            raw_value = ohlc_data.get(key)
            if raw_value is None:
                continue
            try:
                return float(raw_value)
            except (TypeError, ValueError):
                continue
        return None

    def _resolve_completion_price(
        self,
        signal: TrackedSignalModel,
        new_status: str,
        current_price: float,
        all_timeframe_data: Dict[str, Any],
        live_exec: bool,
    ) -> float:
        """Tamamlanan sinyal için status'a uygun canonical exit fiyatını seçer.

        BREAK_RECLAIM_EXIT her zaman tetikleyici close_price'ı kullanır (live/paper fark etmez).
        Bu sayede Telegram Exit fiyatı ile log'daki reclaim close tutarlı olur.
        """
        # Bug #4 fix: Reclaim exit için tetikleyici close_price her zaman öncelikli.
        # live_exec early-return'den önce kontrol edilmeli; aksi halde canlı modda
        # current_price dönüp Telegram/R hesabı tutarsız olur.
        if new_status == "BREAK_RECLAIM_EXIT":
            close_price = self._extract_closed_bar_close(
                all_timeframe_data.get(signal.symbol, {})
            )
            if close_price is not None:
                return close_price

        if live_exec:
            return float(current_price)

        if new_status in {"SL", "BREAKEVEN_STOP"}:
            return _coerce_float(getattr(signal, "sl_price", None), current_price)

        return float(current_price)

    def _extract_bar_ohlc(self, current_price: float, ohlc_data: Optional[Dict[str, Any]]) -> Dict[str, float]:
        """Pending kararları için OHLC fallback sözleşmesini normalize eder."""
        bar_close = float(current_price)
        bar_high = float(current_price)
        bar_low = float(current_price)
        if isinstance(ohlc_data, dict):
            try:
                source_close = _coerce_float(
                    ohlc_data.get('last_close', ohlc_data.get('close')),
                    bar_close,
                )
                source_high = _coerce_float(
                    ohlc_data.get('last_high', ohlc_data.get('high')),
                    bar_high,
                )
                source_low = _coerce_float(
                    ohlc_data.get('last_low', ohlc_data.get('low')),
                    bar_low,
                )
                if current_price > 0:
                    bar_close = float(current_price)
                    bar_high = max(source_high, float(current_price))
                    bar_low = min(source_low, float(current_price))
                else:
                    bar_close = source_close
                    bar_high = source_high
                    bar_low = source_low
            except Exception:
                pass
        return {
            'close': bar_close,
            'high': bar_high,
            'low': bar_low,
        }

    def _legacy_trailing_stop_disabled(
        self,
        signal: TrackedSignalModel,
        current_price: Any,
        all_timeframe_data: Dict[str, pd.DataFrame],
    ) -> None:
        """
        LEGACY: Eski TBR stratejisi için trailing stop mantığı.
        SMC'de kullanılmıyor, TradeExecutor'da ATR trailing var.
        Bu fonksiyon devre dışı bırakıldı - geriye dönük uyumluluk için korunuyor.
        """
        pass

    def _ensure_trailing_state_initialized(self, signal: TrackedSignalModel) -> None:
        """Trailing state alanlarını güvenli şekilde başlatır."""
        try:
            if getattr(signal, 'highest_price_in_trail', None) is None:
                signal.highest_price_in_trail = float(signal.entry_price)
            if getattr(signal, 'is_breakeven', False) and getattr(signal, 'trailing_activation_price', None) is None:
                signal.trailing_activation_price = float(signal.entry_price)
        except Exception as e:
            logger.debug(f"{getattr(signal, 'signal_id', 'UNKNOWN')}: trailing state init hatası: {e}")

    def _update_trailing_state_monotonic(self, signal: TrackedSignalModel, current_price: float) -> None:
        """highest_price_in_trail alanını yön bazında monotonik olarak günceller ve invariantları garanti eder.
        - LONG: highest_price_in_trail = max(prev, current_price)
        - SHORT: highest_price_in_trail = min(prev, current_price)
        trailing_activation_price ilk BE anındaki fiyata sabitlenir (set-once)."""
        try:
            self._ensure_trailing_state_initialized(signal)
            is_long_direction = is_long(signal.direction)
            entry = float(signal.entry_price)
            hp_prev_raw = getattr(signal, 'highest_price_in_trail', None)
            hp_prev = float(hp_prev_raw) if hp_prev_raw is not None else entry
            cp = float(current_price)

            hp_new = max(hp_prev, cp) if is_long_direction else min(hp_prev, cp)
            current_trail_price = hp_new
            if hp_new != hp_prev:
                signal.highest_price_in_trail = hp_new

            # Invariantlar: entry ve trailing_activation_price ile tutarlılık
            tap = getattr(signal, 'trailing_activation_price', None)
            if is_long_direction:
                if current_trail_price < entry:
                    logger.warning(f"{getattr(signal, 'signal_id', 'UNKNOWN')}: invariant ihlali (LONG): highest_price_in_trail<entry, düzeltildi → entry")
                    current_trail_price = entry
                    signal.highest_price_in_trail = entry
                if tap is not None:
                    tap_value = float(tap)
                    if current_trail_price < tap_value:
                        logger.warning(f"{getattr(signal, 'signal_id', 'UNKNOWN')}: invariant ihlali (LONG): highest_price_in_trail<trailing_activation_price, düzeltildi → tap")
                        current_trail_price = tap_value
                        signal.highest_price_in_trail = tap_value
            else:
                if current_trail_price > entry:
                    logger.warning(f"{getattr(signal, 'signal_id', 'UNKNOWN')}: invariant ihlali (SHORT): highest_price_in_trail>entry, düzeltildi → entry")
                    current_trail_price = entry
                    signal.highest_price_in_trail = entry
                if tap is not None:
                    tap_value = float(tap)
                    if current_trail_price > tap_value:
                        logger.warning(f"{getattr(signal, 'signal_id', 'UNKNOWN')}: invariant ihlali (SHORT): highest_price_in_trail>trailing_activation_price, düzeltildi → tap")
                        current_trail_price = tap_value
                        signal.highest_price_in_trail = tap_value

            # BE aktifse ve tap henüz set edilmemişse set-once
            if getattr(signal, 'is_breakeven', False) and getattr(signal, 'trailing_activation_price', None) is None:
                signal.trailing_activation_price = cp
        except Exception as e:
            logger.debug(f"{getattr(signal, 'signal_id', 'UNKNOWN')}: trailing monotonic güncelleme hatası: {e}")

    def _handle_trade_completion(self, signal: TrackedSignalModel, result_price: float):
        signal.result_time = utcnow()
        signal.result_price = result_price
        
        # Enhanced PnL calculation with partial profit support
        profit_data = self._calculate_enhanced_profit(signal, result_price)
        
        # BREAKEVEN_STOP: Gerçek PnL'yi göster (ücret dahil BE seviyesinden sapma olabilir)
        # Kullanıcı "breakeven" kelimesini duysa da, gerçek PnL küçük pozitif/negatif olabilir
        signal.profit_percentage = profit_data['total_profit']
        
        if signal.status == 'BREAKEVEN_STOP':
            logger.debug(f"[{signal.symbol}] BREAKEVEN_STOP: Gerçek PnL={profit_data['total_profit']:.2f}% (BE SL'den sapma)")
        
        # Store partial profit data for metrics and CSV export
        signal.realized_profit_percentage = _coerce_float(
            profit_data.get('realized_profit'),
            0.0,
        )
        signal.unrealized_profit_percentage = _coerce_float(
            profit_data.get('unrealized_profit'),
            0.0,
        )
        signal.partial_profit_taken = bool(profit_data.get('partial_profit_taken', False))
        
        # --- ÇÖZÜM: Nihai R değerini hesapla ve kaydet (kısmi kar alma dahil) ---
        entry = float(signal.entry_price)
        res  = float(result_price)

        risk_plain = _coerce_float(getattr(signal, 'initial_risk', None), 0.0)
        risk_locked = _coerce_float(getattr(signal, 'initial_risk_locked', None), 0.0)
        use_risk     = risk_locked if risk_locked > 0 else risk_plain

        # R değerini hesapla (BREAKEVEN_STOP dahil tüm durumlar için)
        if use_risk > 0:
            if is_long(signal.direction):
                base_r = (res - entry) / use_risk
            else:
                base_r = (entry - res) / use_risk
            
            # Kısmi kar alma durumunda R değerini düzelt
            if signal.is_partial_profit_hit and signal.partial_profit_price:
                pp = float(signal.partial_profit_price)
                if is_long(signal.direction):
                    partial_r = (pp - entry) / use_risk
                else:
                    partial_r = (entry - pp) / use_risk
                
                # pp_fraction koruyarak:
                if not self.trading_config or not self.trading_config.risk_management:
                    logger.error("TradingConfig.risk_management bulunamadı! exit_r_value hesaplanamıyor.")
                    signal.exit_r_value = base_r
                else:
                    pp_fraction = self.trading_config.risk_management.partial_profit_fraction
                    signal.exit_r_value = (partial_r * pp_fraction) + (base_r * (1.0 - pp_fraction))
            else:
                signal.exit_r_value = base_r
        else:
            signal.exit_r_value = 0.0
        # --- Bitiş ---
        
        # Yazım öncesi boyut rotasyonu
        try:
            self._rotate_csv_if_needed(self.results_file, RESULTS_FIELDS)
        except Exception as rot_e:
            logger.warning(f"results rotasyon kontrolü yapılamadı: {rot_e}")
        
        trade_result_data: Dict[str, Any] = {}
        # Basitleştirilmiş CSV yazımı
        try:
            trade_result_data = self._convert_signal_to_trade_result(signal)
            
            with open(self.results_file, 'a', newline='', encoding='utf-8') as f:
                writer = csv.DictWriter(f, fieldnames=RESULTS_FIELDS, extrasaction='ignore')
                if f.tell() == 0:
                    writer.writeheader()
                writer.writerow(trade_result_data)
        except Exception as e:
            logger.error(f"TradeResult CSV yazımında hata: {e}")
        
        status_upper = str(getattr(signal, 'status', '') or '').upper()
        is_replaced_completion = status_upper == 'MISSED_ENTRY_REPLACED'
        completion_event_type = (
            "TRADE_COMPLETED_REPLACED"
            if is_replaced_completion
            else "TRADE_COMPLETED"
        )
        self.record_trade_event(
            signal.signal_id,
            completion_event_type,
            {
                "symbol": signal.symbol,
                "status": signal.status,
                "exit_reason": signal.status or "unknown",
                "entry_price": getattr(signal, "entry_price", None),
                "exit_price": getattr(signal, "result_price", None),
                "r_value": getattr(signal, "exit_r_value", None),
                "profit_usd": trade_result_data.get("profit_usd", 0.0),
            },
        )
        should_send_completion_alert = (
            bool(self.alert_manager and signal.symbol)
            and (
                is_replaced_completion
                or not self._should_throttle_event(signal.symbol, completion_event_type)
            )
        )

        # Kullanıcıya tamamlanma alerti gönder
        alert_manager = self.alert_manager
        if should_send_completion_alert and alert_manager is not None:
            completion_alert_sent = False
            try:
                direction = signal.direction if signal.direction else "long"
                entry_price = float(signal.entry_price or 0.0)
                
                # Kaçırılan/açılmayan trade'ler için özel bildirim.
                # ORDER_FAILED durumunda pozisyon hiç açılmadığı için position-close
                # şablonuna düşüp fee/net R göstermemelidir.
                if signal.status in [
                    'MISSED_ENTRY_TIMEOUT',
                    'MISSED_ENTRY_BAND',
                    'MISSED_ENTRY_MARGIN',
                    'MISSED_ENTRY_REPLACED',
                    'ORDER_FAILED',
                ]:
                    raw_missed_reason = getattr(
                        signal,
                        'missed_reason',
                        signal.status.replace('MISSED_ENTRY_', '').replace('CANCELLED_', ''),
                    )
                    missed_reason = (
                        'ORDER_FAILED'
                        if signal.status == 'ORDER_FAILED'
                        else raw_missed_reason
                    )
                    
                    # Detay bilgisi oluştur
                    details = ""
                    if signal.status == 'MISSED_ENTRY_TIMEOUT':
                        timeout_bars = self._calculate_timeout_bars(
                            signal.entry_time,
                            current_timestamp=signal.result_time,
                        )
                        details = f"{timeout_bars} bar beklendi"
                    elif signal.status == 'MISSED_ENTRY_BAND':
                        details = "Fiyat TP bölgesine erken ulaştı"
                    elif signal.status == 'MISSED_ENTRY_MARGIN':
                        details = "Available margin yeni emir için yeterli değil"
                    elif signal.status == 'MISSED_ENTRY_REPLACED':
                        details = "Yeni sinyal için pending emir replace edildi"
                    elif signal.status == 'ORDER_FAILED':
                        details = str(raw_missed_reason or "Entry emri gerçekleşmedi")
                    
                    completion_alert_sent = alert_manager.send_missed_entry_alert(
                        symbol=signal.symbol,
                        direction=direction,
                        entry_price=entry_price,
                        missed_reason=missed_reason,
                        details=details
                    )
                else:
                    # Normal trade kapanışı için mevcut bildirim
                    pnl_pct = float(signal.profit_percentage or 0.0)
                    r_val = _coerce_float(getattr(signal, 'exit_r_value', None), 0.0)
                    exit_price = float(signal.result_price or 0.0)
                    close_reason = signal.status or "UNKNOWN"
                    risk_plain = _coerce_float(getattr(signal, 'initial_risk', None), 0.0)
                    risk_locked = _coerce_float(getattr(signal, 'initial_risk_locked', None), 0.0)
                    effective_risk = risk_locked if risk_locked > 0 else risk_plain
                    risk_pct = (effective_risk / entry_price * 100.0) if entry_price > 0 and effective_risk > 0 else None
                    
                    # Max R değerini al (varsa)
                    max_r = _coerce_float(getattr(signal, 'max_r_value', None), 0.0)
                    
                    # Structure type ve event type bilgilerini al
                    structure_type = getattr(signal, 'structure_type', 'INTERNAL')
                    event_type = getattr(signal, 'event_type', None) or getattr(signal, 'source_mode', 'BOS')
                    
                    # Realized/Unrealized profit bilgisini al (varsa)
                    realized_pnl = signal.realized_profit_percentage
                    unrealized_pnl = signal.unrealized_profit_percentage
                    partial_profit_taken = bool(signal.partial_profit_taken or False)
                    
                    # SMC pozisyon kapanış mesajı gönder
                    completion_alert_sent = alert_manager.send_smc_position_closed_alert(
                        symbol=signal.symbol,
                        direction=direction,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        pnl_pct=pnl_pct,
                        r_value=r_val,
                        close_reason=close_reason,
                        structure_type=structure_type,
                        event_type=event_type,
                        max_r=max_r,
                        risk_pct=risk_pct,
                        realized_pnl=realized_pnl,
                        unrealized_pnl=unrealized_pnl,
                        partial_profit_taken=partial_profit_taken
                    )
            except Exception as e:
                logger.error(f"Trade tamamlanma bildirimi gönderilirken hata: {e}")
            if completion_alert_sent:
                self._mark_event(signal.symbol, completion_event_type)
            else:
                logger.warning(
                    f"[{signal.symbol}] Trade completion Telegram gönderilemedi; "
                    f"event mark atlanıyor ({completion_event_type})."
                )

        logger.info(f"İşlem tamamlandı: {signal.signal_id}, Sonuç: {signal.status}, Kar: {signal.profit_percentage:.2f}%, R Değeri: {signal.exit_r_value:.2f}R")
        no_cooldown_statuses = {
            'MISSED_ENTRY_TIMEOUT',
            'MISSED_ENTRY_BAND',
            'MISSED_ENTRY_MARGIN',
            'MISSED_ENTRY_REPLACED',
            'ORDER_FAILED',
        }
        if signal.symbol and signal.status not in no_cooldown_statuses:
            self.start_cooldown(signal.symbol)
    
    def _convert_signal_to_trade_result(self, signal: TrackedSignalModel) -> Dict[str, Any]:
        """TrackedSignalModel'den basitleştirilmiş trade result verisi hazırlar."""
        profit_pct = signal.profit_percentage or 0.0
        
        # Yeni statüleri işle
        if signal.status == 'BREAKEVEN_STOP':
            result = "breakeven"
            # Breakeven'de R değeri her zaman 0 olmalı (giriş fiyatında çıkış)
            r_value = 0.0
        elif signal.status in [
            'MISSED_ENTRY_BAND',
            'MISSED_ENTRY_TIMEOUT',
            'MISSED_ENTRY_MARGIN',
            'MISSED_ENTRY_REPLACED',
        ]:
            result = "missed"
            profit_pct = 0.0  # Kaçırılan trade'lerde kar/zarar yok
            r_value = 0.0
        elif signal.status == 'ORDER_FAILED':
            result = "missed"
            profit_pct = 0.0
            r_value = 0.0
        else:
            r_value = getattr(signal, 'exit_r_value', 0.0) or 0.0
            outcome = TradeOutcomeClassifier.classify(
                r_value=r_value,
                exit_reason=signal.status,
            )
            result = outcome.outcome.value.lower()

        profit_usd = self._calculate_trade_result_profit_usd(signal, r_value, result)
        initial_stop_price = _coerce_float(
            getattr(signal, 'initial_stop_price', None),
            _coerce_float(getattr(signal, 'sl_price', None), 0.0),
        )
        
        return {
            "signal_id": signal.signal_id,
            "symbol": signal.symbol,
            "direction": normalize_direction(signal.direction) if signal.direction else "long",
            "entry_timestamp": self._ensure_aware_utc(signal.entry_time or utcnow()),
            "exit_timestamp": self._ensure_aware_utc(signal.result_time or utcnow()),
            "entry_price": signal.entry_price or 0.0,
            "exit_price": signal.result_price or 0.0,
            "initial_stop_price": initial_stop_price,
            "risk_usd": getattr(signal, 'risk_usd', None) or 0.0,
            "qty": getattr(signal, 'qty', None) or 0.0,
            "r_value": r_value,
            "profit_usd": profit_usd,
            "balance": 0.0,
            "result": result,
            "exit_reason": signal.status or "unknown",
            "was_breakeven": signal.is_breakeven or False,
            "partial_tp_hits": 1 if signal.is_partial_profit_hit else 0,
        }

    def _calculate_trade_result_profit_usd(
        self,
        signal: TrackedSignalModel,
        r_value: float,
        result: str,
    ) -> float:
        if result == "missed":
            return 0.0

        risk_usd = _coerce_float(getattr(signal, "risk_usd", None), 0.0)
        if risk_usd > 0:
            return float(r_value) * risk_usd

        qty = _coerce_float(getattr(signal, "qty", None), 0.0)
        entry_price = _coerce_float(getattr(signal, "entry_price", None), 0.0)
        exit_price = _coerce_float(getattr(signal, "result_price", None), 0.0)
        if qty <= 0 or entry_price <= 0 or exit_price <= 0:
            return 0.0

        if is_long(signal.direction):
            return (exit_price - entry_price) * qty
        if is_short(signal.direction):
            return (entry_price - exit_price) * qty
        return 0.0

    def _update_metrics(
        self,
        completed_trades: Optional[List[Any]] = None,
        new_signal: bool = False,
        signal_data: Optional[Dict[str, Any]] = None,
    ):
        metrics: Dict[str, Any] = dict(self.get_performance_metrics())
        if new_signal and signal_data:
            metrics['total_signals'] = metrics.get('total_signals', 0) + 1
        if completed_trades:
            missed_statuses = {
                'MISSED_ENTRY_TIMEOUT',
                'MISSED_ENTRY_BAND',
                'MISSED_ENTRY_MARGIN',
                'MISSED_ENTRY_REPLACED',
                'ORDER_FAILED',
            }
            for trade in completed_trades:
                metrics['completed_trades'] = metrics.get('completed_trades', 0) + 1
                status = trade.get("status")
                profit = _coerce_float(trade.get("profit_percentage"), 0.0)
                status_upper = str(status or "").upper()
                is_missed = status_upper in missed_statuses
                is_breakeven = status_upper == "BREAKEVEN_STOP"
                is_realized_trade = not is_missed
                
                # Pozisyon süresi hesaplama (Perf-001)
                entry_time = trade.get("entry_time")
                result_time = trade.get("result_time")
                if entry_time and result_time:
                    try:
                        if isinstance(entry_time, str):
                            entry_dt = self._parse_iso(entry_time)
                        else:
                            entry_dt = self._ensure_aware_utc(entry_time)
                        if isinstance(result_time, str):
                            result_dt = self._parse_iso(result_time)
                        else:
                            result_dt = self._ensure_aware_utc(result_time)
                        if entry_dt is not None and result_dt is not None:
                            duration_hours = (result_dt - entry_dt).total_seconds() / 3600
                            metrics['total_position_duration_hours'] = metrics.get('total_position_duration_hours', 0.0) + duration_hours
                    except Exception as e:
                        logger.debug(f"Pozisyon süresi hesaplanamadı: {e}")
                
                # Consecutive wins/losses hesaplama (Perf-001)
                # Missed ve breakeven durumları streak'e dahil edilmez.
                if is_missed or is_breakeven:
                    metrics['current_consecutive_wins'] = 0
                    metrics['current_consecutive_losses'] = 0
                else:
                    trade_r_value = _coerce_float(trade.get("exit_r_value"), 0.0)
                    outcome = TradeOutcomeClassifier.classify(
                        r_value=trade_r_value,
                        exit_reason=status,
                    )
                    if outcome.is_win:
                        metrics['current_consecutive_wins'] = metrics.get('current_consecutive_wins', 0) + 1
                        metrics['current_consecutive_losses'] = 0
                        metrics['max_consecutive_wins'] = max(metrics.get('max_consecutive_wins', 0), metrics['current_consecutive_wins'])
                    elif outcome.is_loss:
                        metrics['current_consecutive_losses'] = metrics.get('current_consecutive_losses', 0) + 1
                        metrics['current_consecutive_wins'] = 0
                        metrics['max_consecutive_losses'] = max(metrics.get('max_consecutive_losses', 0), metrics['current_consecutive_losses'])
                    else:
                        # BE veya UNKNOWN: streak'i sıfırla
                        metrics['current_consecutive_wins'] = 0
                        metrics['current_consecutive_losses'] = 0
                
                # Enhanced drawdown hesaplama (kısmi kar alma dahil)
                profit_data = trade.get('profit_data', {})
                if profit_data.get('partial_profit_taken', False):
                    # Kısmi kar alma durumunda realized profit'i hemen equity'ye ekle
                    realized_profit = profit_data.get('realized_profit', 0.0)
                    metrics['realized_profit_percentage'] = metrics.get('realized_profit_percentage', 0.0) + realized_profit
                    metrics['partial_profit_count'] = metrics.get('partial_profit_count', 0) + 1
                    
                    # Peak equity'yi realized profit ile güncelle
                    current_equity_with_realized = metrics.get('total_profit_percentage', 0.0) + realized_profit
                    peak_equity = max(metrics.get('peak_equity_percentage', 0.0), current_equity_with_realized)
                    metrics['peak_equity_percentage'] = peak_equity
                
                # Normal drawdown hesaplama
                current_equity = metrics.get('total_profit_percentage', 0.0) + profit
                peak_equity = max(metrics.get('peak_equity_percentage', 0.0), current_equity)
                current_drawdown = ((peak_equity - current_equity) / max(peak_equity, 1.0)) * 100 if peak_equity > 0 else 0.0
                metrics['peak_equity_percentage'] = peak_equity
                metrics['current_drawdown_percentage'] = current_drawdown
                metrics['max_drawdown_percentage'] = max(metrics.get('max_drawdown_percentage', 0.0), current_drawdown)
                
                # Perf-002: TP hit count metriği
                if status in ["TP1_HIT", "TP1.5_HIT", "TP2_HIT", "TP3_HIT"]:
                    metrics['tp_hit_count'] = metrics.get('tp_hit_count', 0) + 1
                
                # Kaçırılan trade'leri say
                if status in [
                    'MISSED_ENTRY_TIMEOUT',
                    'MISSED_ENTRY_BAND',
                    'MISSED_ENTRY_MARGIN',
                    'MISSED_ENTRY_REPLACED',
                ]:
                    metrics['missed_entries'] = metrics.get('missed_entries', 0) + 1
                    
                    # Kaçırılma nedenine göre detaylı sayım
                    if status == 'MISSED_ENTRY_TIMEOUT':
                        metrics['missed_timeout'] = metrics.get('missed_timeout', 0) + 1
                    elif status == 'MISSED_ENTRY_BAND':
                        metrics['missed_band'] = metrics.get('missed_band', 0) + 1
                    elif status == 'MISSED_ENTRY_MARGIN':
                        metrics['missed_margin'] = metrics.get('missed_margin', 0) + 1
                    elif status == 'MISSED_ENTRY_REPLACED':
                        metrics['missed_replaced'] = metrics.get('missed_replaced', 0) + 1
                elif status == "TIMEOUT":
                    metrics['timeouts'] = metrics.get('timeouts', 0) + 1
                elif status == "SL":
                    metrics['failed_trades'] = metrics.get('failed_trades', 0) + 1
                elif status == "BREAKEVEN_STOP":
                    metrics['breakeven_trades'] = metrics.get('breakeven_trades', 0) + 1
                elif profit > 0:
                    metrics['successful_trades'] = metrics.get('successful_trades', 0) + 1
                elif is_realized_trade:
                    metrics['failed_trades'] = metrics.get('failed_trades', 0) + 1

                # USD bazlı PnL (özellikle Telegram detay raporu için)
                try:
                    qty = _coerce_float(trade.get("qty"), 0.0)
                    entry_price = _coerce_float(trade.get("entry_price"), 0.0)
                    exit_price = _coerce_float(trade.get("result_price"), 0.0)
                    direction = normalize_direction_upper(trade.get("direction", ""))
                    trade_pnl_usd = 0.0
                    if is_realized_trade and qty > 0 and entry_price > 0 and exit_price > 0:
                        if direction == "LONG":
                            trade_pnl_usd = (exit_price - entry_price) * qty
                        elif direction == "SHORT":
                            trade_pnl_usd = (entry_price - exit_price) * qty

                    if trade_pnl_usd >= 0:
                        metrics['total_profit_usd'] = metrics.get('total_profit_usd', 0.0) + trade_pnl_usd
                    else:
                        metrics['total_loss_usd'] = metrics.get('total_loss_usd', 0.0) + trade_pnl_usd
                except Exception as e:
                    logger.debug(f"USD PnL hesaplanamadı ({trade.get('signal_id', 'UNKNOWN')}): {e}")

                metrics['total_profit_percentage'] = metrics.get('total_profit_percentage', 0.0) + profit
            
            total_r_value = sum(trade.get("exit_r_value", 0) for trade in completed_trades if trade.get("exit_r_value") is not None)
            metrics['total_r_value'] = metrics.get('total_r_value', 0) + total_r_value

        completed_count = metrics.get('completed_trades', 0)
        if completed_count > 0:
            actual_trades = max(
                completed_count
                - metrics.get('missed_entries', 0)
                - metrics.get('breakeven_trades', 0),
                0
            )
            metrics['success_rate'] = (metrics.get('successful_trades', 0) / actual_trades) * 100 if actual_trades > 0 else 0
            metrics['avg_profit_percentage'] = metrics.get('total_profit_percentage', 0.0) / completed_count if completed_count > 0 else 0.0
            metrics['avg_r_per_trade'] = metrics.get('total_r_value', 0) / completed_count if completed_count > 0 else 0.0
            # Ortalama pozisyon süresi hesaplama (Perf-001)
            metrics['avg_position_duration_hours'] = metrics.get('total_position_duration_hours', 0.0) / completed_count if completed_count > 0 else 0.0
        
        metrics['last_updated'] = to_utc_iso_z(utcnow())
        try:
            with open(self.metrics_file, 'w', encoding='utf-8') as f:
                json.dump(metrics, f, indent=4)
        except Exception as e:
            logger.error(f"Metrikler güncellenirken hata: {e}")

    # Default metrik sözlüğü — statik tutarak başlangıç ve fallback'i güvenceye alın
    @staticmethod
    def _default_metrics_dict() -> Dict[str, Any]:
        return {
            "total_signals": 0,
            "completed_trades": 0,
            "successful_trades": 0,
            "failed_trades": 0,
            "breakeven_trades": 0,
            "timeouts": 0,
            "missed_entries": 0,  # Yeni: Kaçırılan trade sayısı
            "missed_timeout": 0,  # Yeni: Timeout nedeniyle kaçırılan
            "missed_band": 0,  # Yeni: Band nedeniyle kaçırılan
            "missed_margin": 0,  # Yeni: Marjin yetersizliği nedeniyle açılmayan
            "missed_replaced": 0,  # Yeni sinyal ile replace edilen pending
            "success_rate": 0.0,
            "avg_profit_percentage": 0.0,
            "total_profit_percentage": 0.0,
            "total_r_value": 0.0,
            "avg_r_per_trade": 0.0,
            "max_consecutive_wins": 0,
            "max_consecutive_losses": 0,
            "current_consecutive_wins": 0,
            "current_consecutive_losses": 0,
            "avg_position_duration_hours": 0.0,
            "total_position_duration_hours": 0.0,
            "max_drawdown_percentage": 0.0,
            "current_drawdown_percentage": 0.0,
            "peak_equity_percentage": 0.0,
            "tp_hit_count": 0,
            "partial_profit_count": 0,
            "realized_profit_percentage": 0.0,
            "total_profit_usd": 0.0,
            "total_loss_usd": 0.0,
            "last_updated": to_utc_iso_z(utcnow())
        }

    def get_performance_metrics(self) -> Dict[str, Any]:
        try:
            if os.path.exists(self.metrics_file):
                with open(self.metrics_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
        except (IOError, json.JSONDecodeError):
            pass
        # Fallback: statik default sözlük
        return self._default_metrics_dict()

    def get_tracked_signal(self, signal_id: str) -> Optional[TrackedSignalModel]:
        """Belirli bir signal_id için TrackedSignalModel döndürür."""
        return self.active_signals.get(signal_id)
    
    def get_tracked_signal_summary(self, signal_id: str) -> Optional[Dict[str, Any]]:
        """BE kuralı için gerekli alanları içeren sinyal özeti döndürür."""
        signal = self.active_signals.get(signal_id)
        if not signal:
            return None
            
        # initial_risk’i her zaman kayıt anındaki değerden alın
        initial_risk = float(signal.initial_risk or 0.0)

        remaining_qty = getattr(signal, 'remaining_qty_after_partial', None)
        effective_qty = (
            _coerce_float(remaining_qty, 0.0)
            if remaining_qty is not None
            else _coerce_float(getattr(signal, 'qty', None), 0.0)
        )

        return {
            'signal_id': signal.signal_id,
            'symbol': signal.symbol,
            'direction': signal.direction,
            'timeframe': signal.timeframe,  # ATR trailing için gerekli
            'entry_price': signal.entry_price,
            'sl_price': signal.sl_price,
            'initial_risk': initial_risk,  # <-- değişiklik
            'is_breakeven': signal.is_breakeven,
            'status': signal.status,
            'is_partial_profit_hit': getattr(signal, 'is_partial_profit_hit', False),
            'partial_profit_taken': getattr(signal, 'partial_profit_taken', False),
            'qty': effective_qty,  # Paper trade ve sonraki maker-exit için kalan qty
            'original_qty': _coerce_float(getattr(signal, 'qty', None), 0.0),
            'partial_profit_qty': _coerce_float(getattr(signal, 'partial_profit_qty', None), 0.0),
            'remaining_qty_after_partial': effective_qty,
        }

    def get_active_signals_summary(self, current_prices: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
        summary_list = []
        logger.debug(f"Aktif sinyal özeti hazırlanıyor: {len(self.active_signals)} sinyal")
        
        for s in self.active_signals.values():
            pnl_percentage = 0.0
            current_r = 0.0
            locked_r = 0.0
            protection_state = getattr(s, 'status', None) or 'UNKNOWN'
            distance_to_sl_pct = 0.0
            distance_to_be_pct = 0.0
            entry_age_minutes = 0
            entry_age_bars = 0

            try:
                entry_dt = self._ensure_aware_utc(s.entry_time)
                if entry_dt is not None:
                    entry_age_minutes = max(
                        0,
                        int((utcnow() - entry_dt).total_seconds() // 60),
                    )
                    timeframe_minutes = max(1, int(self.main_timeframe_minutes))
                    entry_age_bars = entry_age_minutes // timeframe_minutes
            except Exception:
                entry_age_minutes = 0
                entry_age_bars = 0

            # --- ÇÖZÜM: Anlık fiyat varsa PNL'yi hesapla ---
            if current_prices and s.symbol in current_prices:
                current_price = current_prices[s.symbol]
                pnl_percentage = self._calculate_profit(s.direction, s.entry_price, current_price)
                current_r = self._compute_directional_r(s, current_price)
                try:
                    if current_price > 0 and s.sl_price:
                        distance_to_sl_pct = abs(float(current_price) - float(s.sl_price)) / float(current_price) * 100.0
                    if current_price > 0 and s.entry_price:
                        distance_to_be_pct = abs(float(current_price) - float(s.entry_price)) / float(current_price) * 100.0
                except Exception:
                    distance_to_sl_pct = 0.0
                    distance_to_be_pct = 0.0
                logger.debug(f"PNL hesaplandı - {s.symbol}: {pnl_percentage:.2f}%")
            # --- Bitiş ---

            try:
                if getattr(s, 'sl_price', None) is not None:
                    locked_r = self._compute_directional_r(s, float(s.sl_price))
                    if locked_r > 0:
                        protection_state = "LOCKED_PROFIT"
            except Exception:
                locked_r = 0.0
    
            summary_list.append({
                'signal_id': s.signal_id,
                'symbol': s.symbol,
                'direction': s.direction,
                'status': s.status,
                'protection_state': protection_state,
                'entry_price': s.entry_price,
                'sl_price': s.sl_price,
                'risk_usd': getattr(s, 'risk_usd', None) or 0.0,
                'qty': getattr(s, 'qty', None) or 0.0,
                'pnl_percentage': pnl_percentage,
                'current_r': current_r,
                'locked_r': locked_r,
                'max_r_seen': getattr(s, 'max_r_value', 0.0) or 0.0,
                'structure_bias': getattr(s, 'structure_bias', None),
                'weak_level_type': getattr(s, 'weak_level_type', None),
                'weak_level': getattr(s, 'weak_level', None),
                'strong_level_type': getattr(s, 'strong_level_type', None),
                'strong_level': getattr(s, 'strong_level', None),
                'event_level_role': getattr(s, 'event_level_role', None),
                'event_broke': getattr(s, 'event_broke', None),
                'event_trade_role': getattr(s, 'event_trade_role', None),
                'distance_to_sl_pct': distance_to_sl_pct,
                'distance_to_be_pct': distance_to_be_pct,
                'entry_age_bars': entry_age_bars,
                'entry_age_minutes': entry_age_minutes,
            })
            
        logger.debug(f"Özet hazırlandı: {len(summary_list)} sinyal")
        return summary_list
    
    def has_active_signal_for_symbol(self, symbol: str) -> bool:
        return any(s.symbol == symbol for s in self.active_signals.values())

    def get_active_signal_for_symbol(self, symbol: str) -> Optional[TrackedSignalModel]:
        for s in self.active_signals.values():
            if s.symbol == symbol:
                return s
        return None

    def cancel_pending_signal(self, signal: TrackedSignalModel, reason: str, status: str) -> None:
        """Bekleyen sinyali iptal eder ve sonuçlandırır."""
        if signal is None:
            return

        try:
            self._cancel_pending_order(signal)
        except Exception:
            pass

        signal.status = status
        signal.missed_reason = reason
        signal.result_time = utcnow()
        signal.result_price = signal.entry_price
        signal.profit_percentage = 0.0
        signal.exit_r_value = 0.0

        self.active_signals.pop(signal.signal_id, None)
        self._update_signals_csv()

        try:
            self._handle_trade_completion(signal, signal.entry_price)
            self._mark_position_state_closed(signal)
            self._save_positions_state(sync_active_signals=False)
        except Exception as e:
            logger.error(f"Cancel pending signal sırasında hata: {e}")

    def start_cooldown(self, symbol: str, minutes: Optional[int] = None):
        if minutes is None:
            minutes = max(1, int(self.main_timeframe_minutes))
        self.signal_cooldown[symbol] = utcnow() + timedelta(minutes=minutes)
        logger.info(f"❄️ {symbol} için {minutes}dk soğuma periyodu başlatıldı.")
        try:
            self._persist_cooldowns()
        except Exception:
            pass

    def start_potential_signal_cooldown(self, symbol: str, timeframe: str):
        """
        Potansiyel sinyal bulunduğunda, bir sonraki mumun başlangıcına kadar cooldown başlatır.
        Bu, aynı mum üzerinde tekrar tekrar sinyal bulunmasını engeller.
        """
        try:
            timeframe_minutes = max(1, int(timeframe_to_minutes(timeframe)))
        except (ValueError, TypeError):
            timeframe_minutes = max(1, int(self.main_timeframe_minutes))
            logger.warning(
                f"Geçersiz zaman aralığı '{timeframe}', "
                f"varsayılan ana timeframe cooldown'u uygulanıyor ({timeframe_minutes}dk)."
            )

        # Bir sonraki barın başlangıcına kadar timeframe süresi kadar cooldown uygula
        cooldown_minutes = timeframe_minutes
        self.signal_cooldown[symbol] = utcnow() + timedelta(minutes=cooldown_minutes)
        logger.info(f"⏳ {symbol} için potansiyel sinyal cooldown'u başlatıldı ({cooldown_minutes}dk).")
        try:
            self._persist_cooldowns()
        except Exception:
            pass

    def is_on_cooldown(self, symbol: str) -> bool:
        if symbol in self.signal_cooldown:
            if utcnow() < self.signal_cooldown[symbol]:
                return True
            del self.signal_cooldown[symbol]
            try:
                self._persist_cooldowns()
            except Exception:
                pass
        return False

    def _calculate_entry_fill_tolerance(
        self,
        entry_price: float,
        symbol: Optional[str] = None,
    ) -> Tuple[float, float, int]:
        """Entry fill için effective toleransı tek kaynak olarak hesaplar."""
        cfg = self.trading_config
        tolerance_pct_raw = _coerce_float(
            getattr(cfg, 'entry_fill_tolerance_pct', None),
            0.15,
        )
        tolerance_ticks = _coerce_int(
            getattr(cfg, 'entry_fill_tolerance_ticks', None),
            3,
        )
        tolerance_pct_raw = max(0.0, tolerance_pct_raw)
        tolerance_ticks = max(0, tolerance_ticks)
        tolerance_pct = tolerance_pct_raw / 100.0

        tick_tolerance = 0.0
        if symbol and hasattr(self, 'bybit_client') and self.bybit_client:
            try:
                instrument_info = self.bybit_client.get_instrument_info(symbol)
                if instrument_info:
                    tick_size = _coerce_float(instrument_info.get('tickSize'), 0.0)
                    if tick_size > 0 and entry_price > 0:
                        tick_tolerance = (tolerance_ticks * tick_size) / entry_price
            except Exception as e:
                logger.debug(f"[{symbol}] Tick size alınamadı: {e}")

        return max(tick_tolerance, tolerance_pct), tolerance_pct_raw, tolerance_ticks
        
    def _has_price_reached_entry(self, direction: Optional[str], current_price: float, entry_price: Optional[float], symbol: Optional[str] = None, ohlc_data: Optional[Dict] = None) -> bool:
        """
        LIMIT order simülasyonu için entry fiyatına ulaşma kontrolü.
        
        Mantık:
        - LONG: Bar'ın low'u entry seviyesine veya altına inmeli (limit buy tetiklenir)
        - SHORT: Bar'ın high'ı entry seviyesine veya üstüne çıkmalı (limit sell tetiklenir)
        - Tolerans: TradingConfig'ten okunan hibrit sistem (tick + percentage)
        
        Args:
            direction: İşlem yönü (long/short)
            current_price: Mevcut close fiyatı (fallback için)
            entry_price: Hedef entry fiyatı
            symbol: Sembol adı
            ohlc_data: Bar'ın OHLC verileri (high, low, close)
        """
        if not entry_price or not direction: 
            logger.warning(f"⚠️ Giriş kontrolü için eksik veri: entry_price={entry_price}, direction={direction}")
            return False

        tolerance, _, _ = self._calculate_entry_fill_tolerance(
            float(entry_price),
            symbol,
        )
        
        direction_lower = normalize_direction(direction)
        
        ohlc = self._extract_bar_ohlc(current_price, ohlc_data)
        bar_high = float(ohlc['high'])
        bar_low = float(ohlc['low'])
        
        if 'long' in direction_lower or 'bull' in direction_lower:
            # LONG: Limit buy entry'de veya altında tetiklenir
            # Bar'ın low'u entry seviyesine ulaşmalı
            # Tolerans ile: entry * (1 + tolerance) seviyesine kadar kabul et
            upper_threshold = entry_price * (1 + tolerance)
            reached = bar_low <= upper_threshold
            logger.debug(f"📈 LONG limit kontrolü: bar_low={bar_low} <= {upper_threshold} (entry={entry_price}, tol={tolerance*100:.3f}%) = {reached}")
            return reached
        elif 'short' in direction_lower or 'bear' in direction_lower:
            # SHORT: Limit sell entry'de veya üstünde tetiklenir
            # Bar'ın high'ı entry seviyesine ulaşmalı
            # Tolerans ile: entry * (1 - tolerance) seviyesine kadar kabul et
            lower_threshold = entry_price * (1 - tolerance)
            reached = bar_high >= lower_threshold
            logger.debug(f"📉 SHORT limit kontrolü: bar_high={bar_high} >= {lower_threshold} (entry={entry_price}, tol={tolerance*100:.3f}%) = {reached}")
            return reached
        
        logger.warning(f"⚠️ Bilinmeyen yön: {direction}")
        return False
    
    def _should_activate_fts_signal(self, signal: TrackedSignalModel, current_price: float, current_timestamp: pd.Timestamp, ohlc_data: Optional[Dict] = None) -> bool:
        """
        LEGACY: FTS Hybrid sinyalleri için özel aktivasyon kontrolü.
        
        Bu fonksiyon artık kullanılmıyor (SMC'ye geçildi).
        Geriye dönük uyumluluk için korunuyor.
        
        Args:
            signal: Kontrol edilecek sinyal
            current_price: Mevcut fiyat
            current_timestamp: Mevcut zaman
            ohlc_data: Bar'ın OHLC verileri (high, low, close)
            
        Returns:
            True eğer sinyal aktif edilmeli ise
        """
        # Entry timestamp'i al
        entry_timestamp = getattr(signal, 'entry_time', None)
        if not entry_timestamp:
            # Entry timestamp yoksa eski mantığı kullan
            return self._has_price_reached_entry(signal.direction, current_price, signal.entry_price, signal.symbol, ohlc_data)
        
        # Entry timestamp'inden sonra mıyız?
        if current_timestamp <= entry_timestamp:
            logger.debug(f"[{signal.symbol}] Henüz entry mumundan sonraki mum değil (current={current_timestamp}, entry={entry_timestamp})")
            return False
        
        # Entry timestamp'inden sonrayız, fiyat kontrolü yap
        return self._has_price_reached_entry(signal.direction, current_price, signal.entry_price, signal.symbol, ohlc_data)

    def _calculate_profit(self, direction: Optional[str], entry_price: Optional[float], exit_price: Optional[float]) -> float:
        if not entry_price or entry_price == 0 or not exit_price or not direction: return 0.0
        direction_lower = normalize_direction(direction)
        if 'long' in direction_lower or 'bull' in direction_lower:
            return ((exit_price - entry_price) / entry_price) * 100
        elif 'short' in direction_lower or 'bear' in direction_lower:
            return ((entry_price - exit_price) / entry_price) * 100
        return 0.0
    
    def _calculate_enhanced_profit(self, signal: TrackedSignalModel, result_price: float) -> Dict[str, float]:
        """
        Kısmi kar alma dahil gelişmiş PnL hesaplama.
        
        KONTRAT: Her durumda aynı anahtarları döndürür:
        - total_profit: float
        - realized_profit: float
        - unrealized_profit: float
        - partial_profit_taken: bool
        """
        base_profit = self._calculate_profit(signal.direction, signal.entry_price, result_price)
        
        if signal.is_partial_profit_hit and signal.partial_profit_price:
            # Dinamik kısmi kapama oranı
            if not self.trading_config or not self.trading_config.risk_management:
                logger.error("TradingConfig.risk_management bulunamadı! Kısmi kar hesaplanamıyor.")
                # DÜZELTME: Hata durumunda da aynı kontratı döndür
                return {
                    'total_profit': 0.0,
                    'realized_profit': 0.0,
                    'unrealized_profit': 0.0,
                    'partial_profit_taken': False
                }
            
            pp_fraction = self.trading_config.risk_management.partial_profit_fraction

            # Kısmi kar alma durumunda
            partial_profit = self._calculate_profit(signal.direction, signal.entry_price, signal.partial_profit_price)
            realized_profit = partial_profit * pp_fraction
            
            remaining_profit = self._calculate_profit(signal.direction, signal.entry_price, result_price)
            unrealized_profit = remaining_profit * (1.0 - pp_fraction)
            
            total_profit = realized_profit + unrealized_profit
            
            return {
                'total_profit': total_profit,
                'realized_profit': realized_profit,
                'unrealized_profit': unrealized_profit,
                'partial_profit_taken': True
            }
        else:
            return {
                'total_profit': base_profit,
                'realized_profit': base_profit,
                'unrealized_profit': 0.0,
                'partial_profit_taken': False
            }

    def _compute_fee_inclusive_breakeven_sl(self, signal: TrackedSignalModel) -> float:
        """Giriş/çıkış ücretleri ve slippage dahil breakeven SL hesaplar.
        Varsayımlar: giriş=maker (limit), çıkış=taker (market). Slippage çıkışa eklenir.
        LONG: s = e * (1 + maker) / (1 - (taker + slippage))
        SHORT: s = e * (1 - maker) / (1 + (taker + slippage))
        """
        conf = self.trading_config or None
        if not conf or not getattr(conf, 'use_computed_breakeven_for_sl', False):
            return float(signal.entry_price)
        maker = _coerce_float(getattr(conf, 'maker_fee_rate', None), 0.0)
        taker = _coerce_float(getattr(conf, 'taker_fee_rate', None), 0.0)
        slipp = _coerce_float(getattr(conf, 'slippage_pct', None), 0.0)
        e = float(signal.entry_price)
        if is_long(signal.direction):
            denom = max(1.0 - (taker + slipp), 1e-9)
            return e * (1.0 + maker) / denom
        else:
            denom = 1.0 + (taker + slipp)
            return e * (1.0 - maker) / denom

    def _check_pending_limit_orders(self) -> None:
        """
        PENDING_ENTRY durumundaki sinyaller için LIMIT emirlerinin durumunu kontrol eder.
        
        Kontrol Edilen Durumlar:
        - Filled: Emir doldu → ACTIVE'e geçir
        - PartiallyFilled: Kısmi dolum → ACTIVE'e geçir (kısmi miktar ile)
        - Cancelled/Rejected: Emir iptal/reddedildi → Sinyali kapat
        - New: Hala bekliyor → Devam et
        
        Bu fonksiyon her döngüde çağrılır (throttle ile spam önlenir).
        """
        if not self.bybit_client:
            return
        
        pending_signals = [
            (sid, sig) for sid, sig in self.active_signals.items() 
            if sig.status == 'PENDING_ENTRY'
        ]
        
        if not pending_signals:
            return
        
        for signal_id, signal in pending_signals:
            symbol = signal.symbol
            
            # Throttle: Her sembol için 10 saniyede bir kontrol et
            if self._should_throttle_event(symbol, "LIMIT_ORDER_CHECK", cooldown_seconds=10):
                continue
            
            try:
                # Borsadaki açık emirleri sorgula
                open_orders = self.bybit_client.get_open_orders(symbol)
                
                # API hatası durumunda (None) işlem yapma, bir sonraki döngüyü bekle
                if open_orders is None:
                    logger.debug(f"[{symbol}] Açık emir sorgusu başarısız (API hatası), kontrol atlanıyor")
                    self._mark_event(symbol, "LIMIT_ORDER_CHECK")
                    continue
                
                matched_orders = self._matching_entry_orders(signal, open_orders)

                if not open_orders or not matched_orders:
                    if open_orders and not matched_orders:
                        logger.warning(
                            f"[{symbol}] Açık emir var ama bu sinyalin orderLinkId/orderId "
                            "eşleşmesi yok; sahipsiz emir bu sinyale bağlanmadı. "
                            "Pozisyon dolumu ayrıca kontrol edilecek."
                        )

                    # Emir yok ama sinyal PENDING_ENTRY'de
                    # Muhtemelen doldu veya iptal edildi, pozisyon kontrolü yap
                    position = self.bybit_client.get_position(symbol)
                    
                    if position and _coerce_float(position.get('size'), 0.0) > 0:
                        # Pozisyon var → Emir dolmuş
                        planned_entry_price = _coerce_float(signal.entry_price, 0.0)
                        avg_price = _coerce_float(position.get('avgPrice'), signal.entry_price)
                        position_size = _coerce_float(position.get('size'), 0.0)
                        logger.success(f"[{symbol}] ✅ LIMIT emri doldu! Entry: {avg_price}")

                        signal.status = 'ACTIVE'
                        signal.entry_price = avg_price
                        signal.order_status = "Filled"
                        # Source-of-truth: borsadaki gerçek dolum miktarı modele yazılır.
                        # Eski plan miktarı (999) yerine gerçek dolan miktar kullanılır.
                        if position_size > 0:
                            signal.qty = position_size

                        self.record_trade_event(
                            signal_id,
                            "LIMIT_ORDER_FILLED",
                            {"avg_price": avg_price, "size": position.get('size')}
                        )

                        # Telegram bildirimi: ORDER_FILLED (pozisyon açıldı)
                        if self.alert_manager:
                            # Detaylı pozisyon açılış bildirimi
                            direction_emoji = '🟢⬆️' if signal.direction.lower() == 'long' else '🔴⬇️'
                            
                            # Risk bilgilerini güvenli şekilde formatla
                            risk_usd = getattr(signal, 'risk_usd', None)
                            initial_risk = getattr(signal, 'initial_risk', None)
                            risk_info = f"${risk_usd:.2f}" if risk_usd else "N/A"
                            if initial_risk and signal.entry_price:
                                risk_pct = (initial_risk / signal.entry_price) * 100
                                risk_info += f" ({risk_pct:.2f}%)"
                            
                            alert_message = (
                                f"✅ *POZİSYON AÇILDI*\n\n"
                                f"🪙 Sembol: `{symbol}`\n"
                                f"{direction_emoji} Yön: `{signal.direction.upper()}`\n"
                                f"💰 Giriş Fiyatı: `{avg_price}`\n"
                                f"🛑 Stop Loss: `{signal.sl_price}`\n"
                                f"🎯 Take Profit: `{signal.tp_price or 'N/A'}`\n"
                                f"📊 Miktar: `{position.get('size')}`\n"
                                f"💵 Risk: `{risk_info}`\n\n"
                                f"🎉 LIMIT emri başarıyla doldu!"
                            )
                            self.alert_manager.send_alert(alert_message, "order_filled")
                    else:
                        # Ne emir var ne pozisyon → Muhtemelen iptal edildi
                        logger.warning(f"[{symbol}] ⚠️ LIMIT emri bulunamadı ve pozisyon yok (iptal edilmiş olabilir)")
                        self.cancel_signal_due_to_order_failure(
                            signal_id,
                            reason="LIMIT order not found on exchange",
                            ret_code=None
                        )
                    
                    self._mark_event(symbol, "LIMIT_ORDER_CHECK")
                    continue
                
                # Emir var, durumunu kontrol et
                for order in matched_orders:
                    order_status = order.get('orderStatus', '')
                    order_id = order.get('orderId', '')
                    order_link_id = order.get('orderLinkId', '')
                    cum_exec_qty = _coerce_float(order.get('cumExecQty'), 0.0)
                    avg_price = (
                        _coerce_float(order.get('avgPrice'), 0.0)
                        if cum_exec_qty > 0
                        else 0.0
                    )
                    signal.order_id = order_id or getattr(signal, "order_id", None)
                    signal.order_link_id = order_link_id or getattr(signal, "order_link_id", None)
                    signal.order_status = order_status
                    
                    if order_status == 'Filled':
                        # Emir tamamen doldu
                        logger.success(f"[{symbol}] ✅ LIMIT emri tamamen doldu! Entry: {avg_price}")
                        
                        signal.status = 'ACTIVE'
                        signal.entry_price = avg_price
                        # Source-of-truth: cum_exec_qty gerçek dolan miktardır, plan miktarından
                        # farklı olabilir (tick/lot yuvarlaması). Modele gerçek değer yazılır.
                        if cum_exec_qty > 0:
                            signal.qty = cum_exec_qty
                        
                        self.record_trade_event(
                            signal_id,
                            "LIMIT_ORDER_FILLED",
                            {"order_id": order_id, "avg_price": avg_price, "qty": cum_exec_qty}
                        )
                        
                        if self.alert_manager:
                            direction_emoji = '🟢⬆️' if signal.direction.lower() == 'long' else '🔴⬇️'
                            
                            # Risk bilgilerini güvenli şekilde formatla
                            risk_usd = getattr(signal, 'risk_usd', None)
                            initial_risk = getattr(signal, 'initial_risk', None)
                            risk_info = f"${risk_usd:.2f}" if risk_usd else "N/A"
                            if initial_risk and signal.entry_price:
                                risk_pct = (initial_risk / signal.entry_price) * 100
                                risk_info += f" ({risk_pct:.2f}%)"
                            
                            alert_message = (
                                f"✅ *POZİSYON AÇILDI*\n\n"
                                f"🪙 Sembol: `{symbol}`\n"
                                f"{direction_emoji} Yön: `{signal.direction.upper()}`\n"
                                f"💰 Giriş Fiyatı: `{avg_price}`\n"
                                f"🛑 Stop Loss: `{signal.sl_price}`\n"
                                f"🎯 Take Profit: `{signal.tp_price or 'N/A'}`\n"
                                f"📊 Miktar: `{cum_exec_qty}`\n"
                                f"💵 Risk: `{risk_info}`\n\n"
                                f"🎉 LIMIT emri başarıyla doldu!"
                            )
                            self.alert_manager.send_alert(alert_message, "order_filled")
                    
                    elif order_status == 'PartiallyFilled':
                        # Kısmi dolum
                        logger.info(f"[{symbol}] 🔄 LIMIT emri kısmi doldu: {cum_exec_qty} @ {avg_price}")

                        signal.status = 'ACTIVE'
                        signal.entry_price = avg_price
                        # Source-of-truth: kısmi dolan gerçek miktar modele yazılır.
                        # Plan miktarı (999) yerine gerçek dolan miktar (628) kullanılır;
                        # aksi halde positions_state.size=0.0 kalır ve canlı exit miktarı yanlış olur.
                        if cum_exec_qty > 0:
                            signal.qty = cum_exec_qty
                        if order_id:
                            signal.order_id = order_id

                        self.record_trade_event(
                            signal_id,
                            "LIMIT_ORDER_PARTIALLY_FILLED",
                            {"order_id": order_id, "avg_price": avg_price, "filled_qty": cum_exec_qty}
                        )
                    
                    elif order_status in ['Cancelled', 'Rejected']:
                        # Emir iptal/reddedildi
                        reject_reason = order.get('rejectReason', 'Unknown')
                        logger.warning(f"[{symbol}] ❌ LIMIT emri {order_status}: {reject_reason}")
                        
                        self.record_trade_event(
                            signal_id,
                            f"LIMIT_ORDER_{order_status.upper()}",
                            {"order_id": order_id, "reason": reject_reason}
                        )
                        
                        if self.alert_manager:
                            self.alert_manager.send_alert(
                                f"❌ LIMIT Emri {order_status}\n"
                                f"Sembol: {symbol}\n"
                                f"Sebep: {reject_reason}",
                                "order_cancelled"
                            )
                        self.cancel_signal_due_to_order_failure(
                            signal_id,
                            reason=f"LIMIT order {order_status}: {reject_reason}",
                            ret_code=None
                        )
                        break
                    
                    elif order_status == 'New':
                        # Hala bekliyor
                        logger.debug(f"[{symbol}] ⏳ LIMIT emri hala bekliyor (ID: {order_id})")
                
                self._mark_event(symbol, "LIMIT_ORDER_CHECK")
                
            except Exception as e:
                logger.error(f"[{symbol}] LIMIT order kontrolü sırasında hata: {e}")

    def _cancel_pending_order(self, signal: TrackedSignalModel) -> None:
        """Borsadaki bekleyen limit emri iptal eder.
        
        Bu fonksiyon early invalidation (fırsat kaçtı) durumunda çağrılır.
        Eğer fiyat giriş yapmadan TP'ye çok yaklaştıysa, borsadaki limit emri iptal edilir.
        """
        if not self.bybit_client or not signal.symbol:
            logger.warning(f"[{signal.symbol}] Emir iptali için BybitClient veya symbol eksik")
            return
        
        try:
            logger.info(f"[{signal.symbol}] Bekleyen limit emir iptal ediliyor...")
            order_id = str(getattr(signal, "order_id", "") or "").strip()
            order_link_id = self._expected_entry_order_link_id(signal)
            if not order_id and not order_link_id:
                logger.error(
                    f"[{signal.symbol}] Pending emir iptali için order_id/order_link_id yok; "
                    "semboldeki tüm emirler iptal edilmeyecek."
                )
                return
            success = self.bybit_client.cancel_order(
                symbol=signal.symbol,
                order_id=order_id or None,
                order_link_id=order_link_id if not order_id else None,
            )
            
            if success:
                self.record_trade_event(
                    signal.signal_id,
                    "ORDER_CANCELLED_REACH_THROUGH",
                    {
                        "reason": "Price reached TP zone before entry",
                        "entry_price": float(signal.entry_price),
                        "current_price": _coerce_float(
                            getattr(signal, 'last_checked_price', None),
                            0.0,
                        )
                    }
                )
                logger.success(f"[{signal.symbol}] Limit emir başarıyla iptal edildi (fırsat kaçtı)")
            else:
                logger.error(f"[{signal.symbol}] Limit emir iptali başarısız oldu")
                
        except Exception as e:
            logger.error(f"[{signal.symbol}] Emir iptali sırasında hata: {e}")

    def _compute_directional_r(self, signal: TrackedSignalModel, current_price: float) -> float:
        """İşlem yönüne göre R değerini hesaplar.
        
        R Değeri Hesaplama Sözleşmesi:
        - LONG pozisyonlar: R = (current_price - entry_price) / initial_risk
        - SHORT pozisyonlar: R = (entry_price - current_price) / initial_risk
        
        Bu formül tüm modüllerde (TradeExecutor, StatsTracker) tutarlı olarak kullanılmalıdır.
        R > 0: Kar durumu, R < 0: Zarar durumu, R = 1: 1R kar (initial_risk kadar kar)
        """
        try:
            initial_risk = getattr(signal, 'initial_risk', 0)
            if not isinstance(initial_risk, (int, float)) or initial_risk <= 0:
                return 0.0
            direction = normalize_direction_upper(signal.direction) or ''
            if direction == 'LONG':
                return (current_price - signal.entry_price) / initial_risk
            else:  # SHORT
                return (signal.entry_price - current_price) / initial_risk
        except Exception as e:
            logger.error(f"R hesaplanırken hata: {e}", exc_info=True)
            return 0.0

    def mark_signal_as_breakeven(self, signal_id: str, new_sl_price: float, activation_price: float):
        if signal_id in self.active_signals:
            signal = self.active_signals[signal_id]
            signal.is_breakeven = True
            signal.status = "BREAKEVEN"
            signal.sl_price = new_sl_price

            if getattr(signal, 'trailing_activation_price', None) is None:
                signal.trailing_activation_price = activation_price

            # Yeni: BE anında trailing state hizalama
            try:
                from utils import is_long
                hp = getattr(signal, 'highest_price_in_trail', None)
                entry = float(signal.entry_price)
                base = float(hp if hp is not None else entry)
                if is_long(signal.direction):
                    signal.highest_price_in_trail = max(base, float(activation_price))
                else:
                    signal.highest_price_in_trail = min(base, float(activation_price))
            except Exception:
                pass

            self._update_signals_csv()
            self.record_trade_event(signal_id, "BREAKEVEN_APPLIED", {"new_sl": new_sl_price, "activation_price": activation_price})
            logger.debug(f"[{signal.symbol}] Sinyal durumu BREAKEVEN olarak güncellendi.")

    def mark_signal_as_pp_hit(
        self,
        signal_id: str,
        partial_profit_price: float,
        partial_profit_qty: Optional[float] = None,
        remaining_qty: Optional[float] = None,
    ):
        """Bir sinyalin PP durumunu günceller ve CSV'ye yazar."""
        if signal_id in self.active_signals:
            signal = self.active_signals[signal_id]
            signal.is_partial_profit_hit = True
            signal.status = "PARTIAL_PROFIT_HIT"
            signal.partial_profit_price = partial_profit_price
            if partial_profit_qty is not None:
                signal.partial_profit_qty = max(0.0, float(partial_profit_qty))
            if remaining_qty is not None:
                signal.remaining_qty_after_partial = max(0.0, float(remaining_qty))
            
            self._update_signals_csv()
            # --- ÇÖZÜM: Kritik durumu anlık state dosyasına da yaz ---
            self._save_positions_state()
            # --- Bitiş ---
            self.record_trade_event(
                signal_id,
                "PARTIAL_PROFIT_HIT",
                {
                    "price": partial_profit_price,
                    "partial_profit_qty": signal.partial_profit_qty,
                    "remaining_qty": signal.remaining_qty_after_partial,
                },
            )
            logger.info(f"[{signal.symbol}] Sinyal durumu PARTIAL_PROFIT_HIT olarak güncellendi ve kalıcı hale getirildi.")

    def mark_signal_as_failed(self, signal_id: str, reason: str) -> None:
        """TradeExecutor ile mevcut sözleşmeyi koruyarak başarısız sinyali kapatır."""
        self.cancel_signal_due_to_order_failure(
            signal_id,
            reason=reason,
            ret_code=None,
        )

    def cancel_signal_due_to_order_failure(self, signal_id: str, reason: str, ret_code: Optional[Any] = None):
        """
        Emir borsa tarafından reddedildiğinde veya gönderilemediğinde sinyali güvenli şekilde sonlandırır.
        Sinyali active_signals'tan çıkarır, sonuç dosyasına yazar ve cooldown başlatır.
        """
        if signal_id not in self.active_signals:
            return

        signal = self.active_signals[signal_id]

        # Olayı önce kaydet (symbol bilgisini kaybetmemek için)
        self.record_trade_event(signal_id, "ORDER_FAILED", {"reason": reason, "ret_code": ret_code})

        # Telegram bildirimi (varsa)
        try:
            if self.alert_manager:
                self.alert_manager.send_alert(
                    f"⚠️ Emir Gönderilemedi\n"
                    f"Sembol: {signal.symbol}\n"
                    f"Neden: {reason}\n"
                    f"retCode: {ret_code if ret_code is not None else 'yok'}",
                    "order_failed"
                )
        except Exception as e:
            logger.debug(f"ORDER_FAILED bildirimi gönderilemedi: {e}")

        # Nihai sonuç alanlarını set et ve sinyali sonuçlandır
        signal.status = "ORDER_FAILED"
        signal.missed_reason = reason
        signal.result_time = utcnow()
        signal.result_price = signal.entry_price
        signal.profit_percentage = 0.0
        signal.exit_r_value = 0.0

        # Sinyali aktif listeden çıkar
        self.active_signals.pop(signal_id, None)
        self._update_signals_csv()

        # Sonuç dosyasına yaz
        try:
            self._handle_trade_completion(signal, signal.entry_price)
            self._mark_position_state_closed(signal)
            self._save_positions_state(sync_active_signals=False)
        except Exception as e:
            logger.error(f"ORDER_FAILED sinyalini tamamlarken hata: {e}")

    def mark_signal_as_missed_entry_margin(
        self,
        signal_id: str,
        reason: str,
        ret_code: Optional[Any] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Available margin yetersizliğinde sinyali pozisyon açılmadan missed tamamlar.
        """
        with self._state_lock:
            signal = self.active_signals.get(signal_id)
            if not signal:
                return

            signal.status = "MISSED_ENTRY_MARGIN"
            signal.missed_reason = "INSUFFICIENT_MARGIN"
            signal.result_time = utcnow()
            signal.result_price = signal.entry_price
            signal.profit_percentage = 0.0
            signal.exit_r_value = 0.0
            self.record_trade_event(
                signal_id,
                "ENTRY_REJECTED_MARGIN",
                {
                    "reason": reason,
                    "ret_code": ret_code,
                    **(details or {}),
                },
            )
            self.active_signals.pop(signal_id, None)
            self._update_signals_csv()

            try:
                self._handle_trade_completion(signal, signal.entry_price)
                self._mark_position_state_closed(signal)
                self._save_positions_state(sync_active_signals=False)
            except Exception as e:
                logger.error(f"MISSED_ENTRY_MARGIN sinyalini tamamlarken hata: {e}")
