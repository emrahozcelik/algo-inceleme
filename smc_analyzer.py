# Automaton_TBR/smc_analyzer.py
"""
LuxAlgo Smart Money Concepts (SMC) Analyzer

Market Structure Shift (MSS/CHoCH) ve Break of Structure (BOS) tabanlı Price Action stratejisi.
LuxAlgo SMC indikatörünün Python implementasyonu.

Strateji Akışı:
1. Çift Katmanlı Pivot Sistemi:
   - Internal Structure (L=5): Erken MSS/CHoCH sinyalleri
   - Swing Structure (L=20): Ana trend yönü ve BOS tespiti
2. MSS/CHoCH tespiti → Market yapısı değişimi (trend dönüşü)
3. BOS tespiti → Market yapısı devamı (trend güçlenmesi)
4. Pullback bekleme → Fib 0.50 seviyesine geri çekilme
5. Entry: Mavi Bandın Ortası (Fib 0.50) + Tolerans
6. Stop: Pivot Low (Long) / Pivot High (Short) + Buffer
7. TP: Risk bazlı (1.5R default)

Terminoloji:
- MSS (Market Structure Shift): Trend değişimi sinyali
- CHoCH (Change of Character): MSS ile aynı anlam (LuxAlgo terminolojisi)
- BOS (Break of Structure): Trend devam sinyali
- Internal Structure: Kısa vadeli yapı (5 bar)
- Swing Structure: Uzun vadeli yapı (20-50 bar)
"""

from __future__ import annotations
from typing import Optional, Dict, List, Tuple, Callable, Any, cast
import pandas as pd
import numpy as np
from loguru import logger
from dataclasses import dataclass
from datetime import datetime
from entry_pricing import entry_cap_price
from utils import (
    build_smc_event_id,
    ensure_timestamp,
    resolve_mss_stop_details,
    resolve_mss_stop_level,
    timeframe_to_minutes,
    utcnow,
)
from schemas import FTSConfig
from breakout_validator import (
    BreakoutQuality,
    BreakoutValidationConfig,
    BreakoutValidator,
)


def _as_series(value: Any) -> pd.Series:
    return cast(pd.Series, value)


def _optional_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class SMCSignalModel:
    """SMC Market Structure strateji sinyal modeli (Momentum Entry)"""
    symbol: str
    direction: str  # 'long' veya 'short'
    timeframe: str
    
    # MSS/BOS/CHoCH olay bilgileri
    event_timestamp: datetime  # Olayın gerçekleştiği zaman
    event_price: float  # Olayın gerçekleştiği fiyat
    event_bar_index: int  # Olayın gerçekleştiği bar index
    
    # Entry bilgileri
    entry_fib_level: float  # Momentum'da 0.0 (geriye uyumluluk için)
    entry_price: float  # Gerçek giriş fiyatı
    
    # Stop ve TP
    stop_mode: str  # 'zone_based' | 'fixed_pct' | 'mss_event_candle'
    stop_level: float  # Stop loss seviyesi
    pattern_level: float  # Pivot seviyesi (zone_based) veya stop seviyesi (fixed_pct)
    tp_price: float  # Take profit fiyatı

    # Fibonacci seviyeleri (yalnızca sayısal değerler; diğer metadata alanları top-level tutulur)
    fib_levels: Dict[str, float]
    
    # Pivot bilgileri
    pivot_high: float  # Setup için kullanılan pivot high
    pivot_low: float  # Setup için kullanılan pivot low
    
    # Entry detayları
    entry_timestamp: datetime  # Gerçek giriş zamanı
    entry_bar_index: int  # Gerçek giriş bar index
    bars_waited: int  # MSS/BOS'tan entry'ye kadar geçen bar sayısı (tazelik kontrolü)
    bars_waited_index: Optional[int] = None
    bars_waited_time: Optional[int] = None
    effective_bars_waited: Optional[int] = None
    latest_closed_timestamp: Optional[datetime] = None
    effective_entry_timeout_bars: Optional[int] = None
    event_close_distance_pct: Optional[float] = None
    limit_retest_guard_reason: Optional[str] = None
    stop_anchor_high: Optional[float] = None
    stop_anchor_low: Optional[float] = None
    stop_floor_mode: Optional[str] = None
    stop_floor_atr_period: Optional[int] = None
    stop_floor_atr_mult: Optional[float] = None
    stop_floor_range_cap_mult: Optional[float] = None
    atr_value: Optional[float] = None
    raw_atr_floor_distance: Optional[float] = None
    effective_atr_floor_distance: Optional[float] = None
    atr_floor_capped: bool = False
    wick_stop: Optional[float] = None
    atr_floor_stop: Optional[float] = None
    final_stop_source: Optional[str] = None
    initial_risk_pct: Optional[float] = None
    # REMOVED: is_aggressive_entry - Artık kullanılmıyor
    entry_reason: str = "MOMENTUM_ENTRY"  # Giriş nedeni
    entry_type: str = "MOMENTUM"  # Entry tipi
    order_type: str = "LIMIT"  # Emir tipi
    trigger_reason: str = ""  # HH/HL/LH/LL pattern bilgisi
    source_mode: str = "MSS"  # "MSS" (trend değişim) veya "BOS" (trend devam)
    event_type: str = "MSS"  # "MSS" | "BOS"
    structure_type: str = "SWING"  # "INTERNAL" veya "SWING"
    has_displacement: bool = False  # Displacement (güçlü momentum mum) var mı
    allow_same_bar_entry: bool = False  # Sinyal barında fill izni
    base_entry_price: Optional[float] = None
    entry_buffer_pct_used: Optional[float] = None
    entry_touch_tolerance_pct_used: Optional[float] = None
    displacement_entry_applied: bool = False
    event_candle_range: Optional[float] = None
    event_candle_range_pct: Optional[float] = None
    event_volume_ratio: Optional[float] = None
    broken_level: Optional[float] = None
    structure_bias: Optional[str] = None
    weak_level_type: Optional[str] = None
    weak_level: Optional[float] = None
    strong_level_type: Optional[str] = None
    strong_level: Optional[float] = None
    event_level_role: Optional[str] = None
    event_broke: Optional[str] = None
    event_trade_role: Optional[str] = None
    entry_distance_from_broken_level_pct: Optional[float] = None
    base_entry_distance_from_broken_level_pct: Optional[float] = None
    base_vs_aggressive_entry_delta_pct: Optional[float] = None
    breakout_score: Optional[float] = None
    breakout_grade: Optional[str] = None
    breakout_entry_mode: Optional[str] = None
    breakout_is_valid: Optional[bool] = None
    breakout_reject_reason: Optional[str] = None
    body_ratio: Optional[float] = None
    range_atr: Optional[float] = None
    close_beyond_atr: Optional[float] = None
    close_beyond_pct: Optional[float] = None
    close_location: Optional[float] = None
    opposite_wick_ratio: Optional[float] = None
    approach_strength: Optional[float] = None
    escape_strength: Optional[float] = None
    follow_through_score: Optional[float] = None
    reclaim_risk: bool = False
    confirmation_status: Optional[str] = None
    confirmation_bars_waited: Optional[int] = None
    reclaim_exit_triggered: bool = False


@dataclass
class TrendState:
    """
    Sembol bazlı trend durumu ve swing dizisi takibi
    
    LuxAlgo Uyumlu: Pivot seviyeleri ve crossed flag'leri ile
    fiyat kırılımı bazlı BOS/MSS tespiti
    """
    symbol: str
    current_trend: str  # 'bullish', 'bearish', 'undefined'
    last_swing_sequence: List[str]  # ['HH', 'HL', 'HH', 'HL'] gibi son 4-6 swing
    last_pivot_type: Optional[str] = None  # 'high' veya 'low'
    last_pivot_price: float = 0.0
    last_pivot_bar_index: int = -1
    last_pivot_timestamp: Optional[datetime] = None
    last_mss_event: Optional[Dict] = None
    last_bos_event: Optional[Dict] = None
    
    # LuxAlgo uyumlu: Pivot seviyeleri ve crossed flag'leri
    swing_high_level: float = 0.0  # Son swing high seviyesi
    swing_low_level: float = 0.0   # Son swing low seviyesi
    swing_high_bar_time: Optional[datetime] = None  # Swing high bar zamanı
    swing_low_bar_time: Optional[datetime] = None   # Swing low bar zamanı
    swing_high_bar_index: int = -1  # Swing high bar index (crossover taraması için)
    swing_low_bar_index: int = -1   # Swing low bar index (crossover taraması için)
    swing_high_crossed: bool = False  # Swing high kırıldı mı?
    swing_low_crossed: bool = False   # Swing low kırıldı mı?
    
    # Crossover tarama cache'i (performans optimizasyonu)
    # Son kontrol edilen bar index - sadece bundan sonraki barlar taranır
    last_checked_high_idx: int = -1
    last_checked_low_idx: int = -1

@dataclass
class PendingBreakoutConfirmation:
    event: Dict[str, Any]
    symbol: str
    timeframe: str
    direction: str
    broken_level: float
    created_bar_index: int
    expires_bar_index: int
    breakout_quality: BreakoutQuality
    event_type: str
    structure_type: str
    pivot_high: float
    pivot_low: float
    entry_buffer_pct: float
    metric_key: Optional[str]
    stop_pct: Optional[float] = None
    confirmation_bars_waited: int = 0


# REMOVED: PendingSMCSetup dataclass - Artık momentum entry kullanılıyor, pullback bekleme yok


class SMCAnalyzer:
    """
    LuxAlgo Smart Money Concepts (SMC) Analyzer
    
    Çift katmanlı market structure analizi:
    - Internal Structure (L=5): Erken MSS/CHoCH sinyalleri
    - Swing Structure (L=20): Ana trend ve BOS tespiti
    
    Strateji:
    - MSS/CHoCH: Trend değişim sinyali (HH → Bullish MSS, LL → Bearish MSS)
    - BOS: Trend devam sinyali (mevcut trend yönünde structure kırılımı)
    - Entry: Pullback sonrası Fib 0.50 seviyesi (Mavi band ortası)
    - Stop: Pivot seviyesi (zone_based)
    - TP: Risk bazlı (1.5R default)
    """

    def __init__(
        self,
        config: Optional[FTSConfig] = None,
        # DI bağımlılıkları
        tick_size_provider: Optional[Callable[[str], Optional[float]]] = None,
        alert_manager: Optional[Any] = None,
        # Geriye uyumluluk için eski parametreler
        pivot_left: int = 20,
        pivot_right: int = 1,
        fib_level: float = -0.382,
        limit_order_timeout_bars: int = 10,
        pending_setup_max_bars: int = 100,
        fib_touch_tolerance_ticks: int = 2,
        fib_touch_tolerance_pct: float = 0.10,
        require_close_confirmation: bool = True,
        stop_mode: str = 'zone_based',
        stop_buffer_pct: float = 0.0012,
        slippage_pct: float = 0.0005,
        tp_r: float = 1.5,
        verbose_logging: bool = True,
        min_pivot_range_pct: float = 0.0,
        max_pivot_range_pct: float = 0.0,
        entry_fib_target: float = 0.50,
        mss_bos_mode_enabled: bool = True,
        mss_bos_symbols: Optional[List[str]] = None,
        require_msb_confirmation: bool = False,
        mss_bos_timeout_bars: int = 100,
        displacement_tracking_enabled: bool = True,
        fts_line_filter_enabled: bool = False,
    ):
        """
        SMC Analyzer başlatıcı.
        
        Args:
            config: FTSConfig dataclass (SSoT - tercih edilen yöntem)
            tick_size_provider: Tick size sağlayıcı fonksiyon (DI)
            alert_manager: AlertManager instance (DI)
        """
        # Config varsa kullan, yoksa parametrelerden oluştur
        if config is not None:
            cfg = config
        else:
            cfg = FTSConfig(
                pivot_left=pivot_left,
                pivot_right=pivot_right,
                stop_mode=stop_mode,
                stop_buffer_pct=stop_buffer_pct,
                slippage_pct=slippage_pct,
                min_pivot_range_pct=min_pivot_range_pct,
                max_pivot_range_pct=max_pivot_range_pct,
                mss_bos_mode_enabled=mss_bos_mode_enabled,
                mss_bos_symbols=mss_bos_symbols,
                displacement_tracking_enabled=displacement_tracking_enabled,
                fts_line_filter_enabled=fts_line_filter_enabled,
                verbose_logging=verbose_logging,
            )
        
        # Config'i sakla (SSoT)
        self.config = cfg
        
        # LuxAlgo SMC parametreleri
        self.internal_len = 5  # Internal structure için pivot derinliği
        self.swing_len = cfg.pivot_left  # Swing structure için pivot derinliği (config'den)
        
        # Config'den instance değişkenlerine ata
        # REMOVED: Pullback entry parametreleri (artık kullanılmıyor)
        # - limit_order_timeout_bars
        # - pending_setup_max_bars
        # - fib_touch_tolerance_ticks
        # - fib_touch_tolerance_pct
        # - entry_fib_target
        
        self.stop_mode = cfg.stop_mode
        self.stop_buffer_pct = cfg.stop_buffer_pct
        self.slippage_pct = cfg.slippage_pct
        self.tp_r = cfg.tp_r
        self.verbose_logging = cfg.verbose_logging
        
        # DI bağımlılıkları
        self.tick_size_provider = tick_size_provider
        self.alert_manager = alert_manager
        
        # Pivot range rapor metrikleri; kalite gate'i BreakoutValidator verir.
        self.min_pivot_range_pct = cfg.min_pivot_range_pct
        self.max_pivot_range_pct = cfg.max_pivot_range_pct
        
        # MSS/BOS Modu
        self.mss_bos_mode_enabled = cfg.mss_bos_mode_enabled
        self.mss_bos_symbols = set(cfg.mss_bos_symbols) if cfg.mss_bos_symbols else None
        # REMOVED: require_msb_confirmation, mss_bos_timeout_bars - Artık kullanılmıyor
        self.displacement_tracking_enabled = cfg.displacement_tracking_enabled
        
        # ICT'ye yakın displacement ayarları
        self.disp_body_ratio = cfg.disp_body_ratio
        self.disp_atr_period = cfg.disp_atr_period
        self.disp_atr_mult = cfg.disp_atr_mult
        self.disp_level_buffer_atr = cfg.disp_level_buffer_atr
        self.disp_require_fvg = cfg.disp_require_fvg
        self.disp_max_opposite_wick_ratio = cfg.disp_max_opposite_wick_ratio
        
        # ===== MOMENTUM ENTRY PARAMETRELERİ =====
        # Internal MSS Momentum Entry
        self.internal_mss_momentum_entry = getattr(cfg, 'internal_mss_momentum_entry', True)
        self.internal_mss_entry_buffer_pct = getattr(cfg, 'internal_mss_entry_buffer_pct', 0.05)
        self.entry_touch_tolerance_pct = max(
            0.0,
            float(getattr(cfg, 'entry_touch_tolerance_pct', 0.05) or 0.0),
        )
        self.mss_displacement_aggressive_entry_enabled = bool(
            getattr(cfg, 'mss_displacement_aggressive_entry_enabled', True)
        )
        self.mss_displacement_entry_buffer_mult = max(
            0.0,
            float(getattr(cfg, 'mss_displacement_entry_buffer_mult', 0.35) or 0.0),
        )
        self.mss_signal_max_age_bars = max(
            0,
            int(getattr(cfg, 'mss_signal_max_age_bars', 1) or 0),
        )
        self.internal_mss_require_opposite_bos = bool(getattr(cfg, 'internal_mss_require_opposite_bos', False))
        self.internal_mss_opposite_bos_max_bars = max(
            0,
            int(getattr(cfg, 'internal_mss_opposite_bos_max_bars', 0) or 0),
        )
        
        # Internal BOS Momentum Entry
        self.internal_bos_momentum_entry = bool(
            getattr(cfg, 'internal_bos_momentum_entry', False)
        )
        self.internal_bos_stop_pct = float(
            getattr(cfg, 'internal_bos_stop_pct', 0.0)
        )
        self.internal_bos_entry_buffer_pct = float(
            getattr(cfg, 'internal_bos_entry_buffer_pct', 0.05)
        )
        
        # Swing MSS Momentum Entry
        self.swing_mss_momentum_entry = getattr(cfg, 'swing_mss_momentum_entry', True)
        self.swing_mss_entry_buffer_pct = getattr(cfg, 'swing_mss_entry_buffer_pct', 0.05)
        self.mss_stop_atr_period = max(
            1, int(getattr(cfg, 'mss_stop_atr_period', 14) or 14)
        )
        self.mss_stop_atr_mult = max(
            0.0, float(getattr(cfg, 'mss_stop_atr_mult', 0.35) or 0.0)
        )
        self.mss_stop_atr_range_cap_mult = max(
            0.0,
            float(getattr(cfg, 'mss_stop_atr_range_cap_mult', 2.0) or 0.0),
        )

        # Swing BOS Momentum Entry
        self.swing_bos_momentum_entry = bool(
            getattr(cfg, 'swing_bos_momentum_entry', False)
        )
        self.swing_bos_entry_buffer_pct = float(
            getattr(cfg, 'swing_bos_entry_buffer_pct', 0.05)
        )
        self.mss_only_momentum_mode = True
        
        # Sinyal Tipi Anahtarları
        self.internal_mss_enabled = getattr(cfg, 'internal_mss_enabled', False)
        self.internal_bos_enabled = bool(
            getattr(cfg, 'internal_bos_enabled', False)
        )
        self.swing_mss_enabled = getattr(cfg, 'swing_mss_enabled', True)
        self.swing_bos_enabled = bool(
            getattr(cfg, 'swing_bos_enabled', False)
        )
        self.internal_confluence_filter_enabled = bool(
            getattr(cfg, 'internal_confluence_filter_enabled', False)
        )
        
        # ===== BREAKOUT TESPİT MODU =====
        self.include_forming_candle = getattr(cfg, 'include_forming_candle', False)
        self.breakout_mode = getattr(cfg, 'breakout_mode', 'close')
        self.breakout_buffer_pct = getattr(cfg, 'breakout_buffer_pct', 0.0)
        self.breakout_validation_enabled = bool(
            getattr(cfg, 'breakout_validation_enabled', True)
        )
        self.breakout_confirmation_bars = max(
            1,
            int(getattr(cfg, 'breakout_confirmation_bars', 1) or 1),
        )
        self.backtest_allow_stale_events_for_analysis = bool(
            getattr(cfg, 'backtest_allow_stale_events_for_analysis', False)
        )
        self.breakout_reclaim_exit_enabled = bool(
            getattr(cfg, 'breakout_reclaim_exit_enabled', True)
        )
        self.breakout_reclaim_exit_bars = max(
            0,
            int(getattr(cfg, 'breakout_reclaim_exit_bars', 2) or 0),
        )
        self.breakout_max_stop_distance_pct = max(
            0.0,
            float(getattr(cfg, 'breakout_max_stop_distance_pct', 1.20) or 0.0),
        )
        self.breakout_a_entry_timeout_bars = max(
            0,
            int(getattr(cfg, 'breakout_a_entry_timeout_bars', 4) or 0),
        )
        self.breakout_b_entry_timeout_bars = max(
            0,
            int(getattr(cfg, 'breakout_b_entry_timeout_bars', 3) or 0),
        )
        self.breakout_c_entry_timeout_bars = max(
            0,
            int(getattr(cfg, 'breakout_c_entry_timeout_bars', 2) or 0),
        )
        self.breakout_c_max_close_beyond_pct = max(
            0.0,
            float(getattr(cfg, 'breakout_c_max_close_beyond_pct', 0.60) or 0.0),
        )
        self.breakout_validator = BreakoutValidator(
            BreakoutValidationConfig(
                enabled=self.breakout_validation_enabled,
                entry_mode=str(getattr(cfg, 'breakout_entry_mode', 'balanced') or 'balanced'),
                min_score=float(getattr(cfg, 'breakout_min_score', 55.0) or 55.0),
                a_score=float(getattr(cfg, 'breakout_a_score', 80.0) or 80.0),
                b_score=float(getattr(cfg, 'breakout_b_score', 65.0) or 65.0),
                c_score=float(getattr(cfg, 'breakout_c_score', 50.0) or 50.0),
                min_body_ratio=float(getattr(cfg, 'breakout_min_body_ratio', 0.55) or 0.55),
                min_range_atr=float(getattr(cfg, 'breakout_min_range_atr', 0.80) or 0.80),
                strong_range_atr=float(getattr(cfg, 'breakout_strong_range_atr', 1.20) or 1.20),
                min_close_beyond_atr=float(getattr(cfg, 'breakout_min_close_beyond_atr', 0.05) or 0.05),
                strong_close_beyond_atr=float(getattr(cfg, 'breakout_strong_close_beyond_atr', 0.10) or 0.10),
                max_opposite_wick_ratio=float(getattr(cfg, 'breakout_max_opposite_wick_ratio', 0.35) or 0.35),
                min_close_location=float(getattr(cfg, 'breakout_min_close_location', 0.65) or 0.65),
                confirmation_bars=self.breakout_confirmation_bars,
                reclaim_exit_enabled=self.breakout_reclaim_exit_enabled,
                reclaim_exit_bars=self.breakout_reclaim_exit_bars,
                max_candle_range_atr=float(getattr(cfg, 'breakout_max_candle_range_atr', 2.50) or 2.50),
                max_stop_distance_pct=self.breakout_max_stop_distance_pct,
            )
        )

        # CONFIG GUARD: Intrabar modunda forming candle kapalıysa uyar
        if self.breakout_mode == 'intrabar' and not self.include_forming_candle:
            logger.warning(
                "⚠️ UYARI: BREAKOUT_MODE='intrabar' seçili ancak INCLUDE_FORMING_CANDLE=false! "
                "Bu durumda intrabar kırılımları anlık değil, mum kapanışından sonra tespit edilir. "
                "Gerçek zamanlı kırılım için INCLUDE_FORMING_CANDLE=true yapın."
            )

        # Volatilite filtresi uyarı kontrolü (log spam önlemek için)
        self._volatility_warned_short = False
        self._volatility_warned_atr = False
        
        # Genel Aktiflik Kontrolü (Performans için)
        self.is_internal_active = bool(
            self.internal_mss_enabled or self.internal_bos_enabled
        )
        # Internal confluence gate için swing seviyeleri güncel kalmalı.
        self.is_swing_active = bool(
            self.swing_mss_enabled or self.swing_bos_enabled or self.is_internal_active
        )
        
        # Minimum bar gereksinimi
        self.min_bars = max(self.internal_len, self.swing_len) + 10
        
        # Event dedup state
        # Veri sözleşmesi: {symbol: {"STRUCTURE:EVENT": last_processed_event_timestamp}}
        self.last_processed_event_timestamps: Dict[str, Dict[str, datetime]] = {}
        self._pending_breakout_confirmations: Dict[str, PendingBreakoutConfirmation] = {}
        self._last_signal_build_reject_reason: Optional[str] = None
        
        # LuxAlgo uyumlu: Internal ve Swing için AYRI trend state'ler
        # Pine Script'te: var trend swingTrend, var trend internalTrend
        self.internal_trend_states: Dict[str, TrendState] = {}
        self.swing_trend_states: Dict[str, TrendState] = {}
        
        # PERFORMANS: Pivot cache (incremental mode için)
        self._cached_internal_pivots: Dict[str, List[Dict]] = {}
        self._cached_swing_pivots: Dict[str, List[Dict]] = {}
        self._last_processed_idx: Dict[str, int] = {}
        self._analysis_event_records: List[Dict[str, Any]] = []
        
        # Metrikler
        self.metrics: Dict[str, float] = {
            'internal_mss_events': 0.0,
            'internal_bos_events': 0.0,
            'swing_mss_events': 0.0,
            'swing_bos_events': 0.0,
            'total_mss_events': 0.0,
            'mss_with_displacement': 0.0,
            'displacement_events': 0.0,
            'stale_events_skipped': 0.0,
            'signals_generated': 0.0,
            'duplicate_event_skipped': 0.0,
            'invalid_pivot_range': 0.0,
            'pivot_range_filtered_min': 0.0,
            'pivot_range_filtered_max': 0.0,
            'structure_disabled_events': 0.0,
            'entry_disabled_events': 0.0,
            'signal_build_failed': 0.0,
            # Momentum entry metrikleri
            'internal_mss_momentum_entries': 0.0,
            'internal_bos_momentum_entries': 0.0,
            'swing_mss_momentum_entries': 0.0,
            'swing_bos_momentum_entries': 0.0,
            'displacement_aggressive_entries': 0.0,
            'atr_floor_applied_count': 0.0,
            'atr_floor_capped_count': 0.0,
            'breakout_events_validated': 0.0,
            'breakout_rejected': 0.0,
            'breakout_grade_a': 0.0,
            'breakout_grade_b': 0.0,
            'breakout_grade_c': 0.0,
            'breakout_grade_f': 0.0,
            'breakout_pending_confirmations': 0.0,
            'breakout_confirmed': 0.0,
            'breakout_confirmation_rejected': 0.0,
            'internal_confluence_rejections': 0.0,
            # Pivot cache performans metrikleri
            'pivot_cache_hits': 0,
            'pivot_cache_misses': 0,
            'pivot_bars_skipped': 0,  # Cache sayesinde atlanan bar sayısı
        }
        
        # Log başlatma bilgisi
        logger.info(
            f"SMC Analyzer Başlatıldı (LuxAlgo Style): "
            f"Internal L={self.internal_len}, Swing L={self.swing_len}"
        )
        
        # Breakout Mode durumu
        logger.info(f"   🎯 Breakout Mode: {self.breakout_mode.upper()}")
        if self.breakout_mode == 'intrabar':
            logger.info(f"   📊 Intrabar Buffer: %{self.breakout_buffer_pct * 100:.2f}")
        logger.info(f"   📈 Forming Candle: {'DAHİL' if self.include_forming_candle else 'FİLTRELİ (LuxAlgo uyumlu)'}")
        
        # Momentum Entry durumu
        logger.info("   Entry: MOMENTUM (MSS/BOS, backtest-eşdeğer entry cap limit order)")
        logger.info(
            f"   Stop: Event mumu wick + ATR floor "
            f"(ATR{self.mss_stop_atr_period} x {self.mss_stop_atr_mult:.2f}, "
            f"range cap x {self.mss_stop_atr_range_cap_mult:.2f})"
        )
        logger.info(f"   TP: Risk Bazlı (R={self.tp_r})")
        logger.info(
            "   ⚡ Displacement agresif entry (MSS/BOS): "
            f"{'AKTİF' if self.mss_displacement_aggressive_entry_enabled else 'KAPALI'} "
            f"(buffer mult={self.mss_displacement_entry_buffer_mult:.2f})"
        )
        logger.info(
            f"   🕒 Momentum maksimum event yaşı: {self.mss_signal_max_age_bars} bar"
        )
        if self.internal_mss_require_opposite_bos:
            logger.info(
                "   🧩 Internal MSS opposite BOS gate konfigürasyonda mevcut, "
                "ancak mevcut momentum modelinde trade filtresi olarak kullanılmıyor."
            )
        
        if self.displacement_tracking_enabled:
            logger.info(f"   📊 Displacement Takibi: AKTİF")

        # Sinyal tipi anahtarları durumu
        enabled_signals = []
        if self.internal_mss_enabled:
            enabled_signals.append("I-MSS")
        if self.internal_bos_enabled:
            enabled_signals.append("I-BOS")
        if self.swing_mss_enabled:
            enabled_signals.append("S-MSS")
        if self.swing_bos_enabled:
            enabled_signals.append("S-BOS")
        logger.info(f"   📊 Aktif Sinyal Tipleri: {', '.join(enabled_signals) if enabled_signals else 'HİÇBİRİ'}")

    def _get_tick_size(
        self,
        symbol: str,
        reference_price: Optional[float] = None,
    ) -> float:
        """Sembol için tick size al"""
        if self.tick_size_provider:
            try:
                tick_size = self.tick_size_provider(symbol)
                if tick_size and tick_size > 0:
                    return float(tick_size)
            except Exception as e:
                logger.warning(f"[{symbol}] Tick size alınamadı: {e}")
        
        # Güvenli varsayılan: Fiyata göre dinamik hesapla
        if reference_price and reference_price > 0:
            if reference_price < 1:
                return 0.0001
            elif reference_price < 10:
                return 0.001
            elif reference_price < 100:
                return 0.01
            elif reference_price < 1000:
                return 0.1
            else:
                return 1.0
        
        return 0.0001

    def get_tick_size(
        self,
        symbol: str,
        reference_price: Optional[float] = None,
    ) -> float:
        """Sembol tick size bilgisini public analyzer interface'i uzerinden verir."""
        return self._get_tick_size(symbol, reference_price=reference_price)

    def _calculate_atr(
        self,
        df: pd.DataFrame,
        period: int = 14,
        end_idx: Optional[int] = None,
    ) -> float:
        """ATR hesapla"""
        from utils import calculate_atr
        return calculate_atr(df, period, end_idx)

    @staticmethod
    def _slice_dataframe(df: pd.DataFrame, end: int) -> pd.DataFrame:
        """Pandas iloc diliminin DataFrame sözleşmesini tip denetleyiciye açıklar."""
        return cast(pd.DataFrame, df.iloc[:end])

    def _filter_volatile_bars(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        LuxAlgo tarzı volatilite filtresi
        
        Yüksek volatilite barlarında pivot tespitini düzelt:
        - highVolatilityBar = (high - low) >= (2 * ATR)
        - parsedHigh = highVolatilityBar ? low : high
        - parsedLow = highVolatilityBar ? high : low
        """
        df = df.copy()
        period = 200
        if len(df) < period and not self._volatility_warned_short:
            logger.warning(
                f"⚠️ Volatilite filtresi: ATR({period}) için yetersiz bar ({len(df)}). "
                "MAIN_FETCH_LIMIT'i artırmanız önerilir."
            )
            self._volatility_warned_short = True

        atr = self._calculate_atr(df, period=period)
        if not atr or atr <= 0:
            if not self._volatility_warned_atr:
                logger.warning("⚠️ Volatilite filtresi: ATR hesaplanamadı, parsed_high/low orijinal değerlerle dolduruldu.")
                self._volatility_warned_atr = True
            df['is_volatile'] = False
            df['parsed_high'] = df['high']
            df['parsed_low'] = df['low']
            return df

        df['is_volatile'] = (df['high'] - df['low']) >= (2 * atr)
        df['parsed_high'] = np.where(df['is_volatile'], df['low'], df['high'])
        df['parsed_low'] = np.where(df['is_volatile'], df['high'], df['low'])
        
        return df

    def prepare_candles(self, candles: pd.DataFrame) -> pd.DataFrame:
        """Analyzer'in bekledigi parsed candle sozlesmesini public olarak uretir."""
        prepared = candles.copy()
        if 'timestamp' in prepared.columns:
            prepared = prepared.set_index('timestamp')
        return self._filter_volatile_bars(prepared)

    def _log_status_snapshot(
        self,
        symbol: str,
        structure_type: str = 'SWING'
    ) -> None:
        """
        Status Snapshot - Her analiz döngüsünde sembol durumunu loglar.
        
        Loglanan bilgiler:
        - Trend durumu (bullish/bearish/undefined)
        - Swing seviyeleri (high/low + crossed flags + bar index)
        - Beklenen tetikler (BOS seviyesi / MSS seviyesi)
        - Cache durumu (last_checked indices)
        
        Args:
            symbol: Sembol adı
            structure_type: 'INTERNAL' veya 'SWING' (hangi yapının loglanacağı)
        """
        # State'leri al
        if structure_type == 'INTERNAL':
            state = self.internal_trend_states.get(symbol)
            prefix = "I"
        else:
            state = self.swing_trend_states.get(symbol)
            prefix = "S"
        
        if not state:
            logger.debug(f"[{symbol}] 📊 {prefix}-Status: TrendState mevcut değil")
            return
        
        # Trend bilgisi
        trend = state.current_trend
        trend_emoji = "🟢" if trend == 'bullish' else "🔴" if trend == 'bearish' else "⚪"
        
        # Swing seviyeleri
        high_level = state.swing_high_level
        low_level = state.swing_low_level
        high_crossed = state.swing_high_crossed
        low_crossed = state.swing_low_crossed
        high_bar_idx = state.swing_high_bar_index
        low_bar_idx = state.swing_low_bar_index
        
        # Cache indeksleri
        last_checked_high = state.last_checked_high_idx
        last_checked_low = state.last_checked_low_idx
        
        # Beklenen tetikleri hesapla
        expected_triggers = []
        
        if trend == 'bullish':
            # Bullish trendde:
            # - High kırılırsa (henüz kırılmamışsa) → BOS (trend devam)
            # - Low kırılırsa (henüz kırılmamışsa) → MSS (trend değişir, bearish olur)
            if not high_crossed and high_level > 0:
                expected_triggers.append(f"BOS (LONG devam) > {high_level:.6f}")
            if not low_crossed and low_level > 0:
                expected_triggers.append(f"MSS (SHORT dönüş) < {low_level:.6f}")
        elif trend == 'bearish':
            # Bearish trendde:
            # - Low kırılırsa (henüz kırılmamışsa) → BOS (trend devam)
            # - High kırılırsa (henüz kırılmamışsa) → MSS (trend değişir, bullish olur)
            if not low_crossed and low_level > 0:
                expected_triggers.append(f"BOS (SHORT devam) < {low_level:.6f}")
            if not high_crossed and high_level > 0:
                expected_triggers.append(f"MSS (LONG dönüş) > {high_level:.6f}")
        else:
            # Undefined - ilk kırılım MSS olacak
            if high_level > 0:
                expected_triggers.append(f"İlk MSS (LONG) > {high_level:.6f}")
            if low_level > 0:
                expected_triggers.append(f"İlk MSS (SHORT) < {low_level:.6f}")
        
        triggers_str = " | ".join(expected_triggers) if expected_triggers else "Tetik yok"
        
        # Ana durum log'u
        logger.info(
            f"[{symbol}] {trend_emoji} {prefix}-DURUM: trend={trend.upper()} | "
            f"High={high_level:.6f} (x={high_crossed}, bar={high_bar_idx}) | "
            f"Low={low_level:.6f} (x={low_crossed}, bar={low_bar_idx})"
        )
        logger.info(
            f"[{symbol}] 🎯 {prefix}-BEKLENTİ: {triggers_str}"
        )
        
        # Cache durumu (debug seviyesinde)
        logger.debug(
            f"[{symbol}] 📦 {prefix}-Cache: last_checked_high={last_checked_high}, "
            f"last_checked_low={last_checked_low}"
        )
        
    def _find_pivots_leg_based(
        self,
        df: pd.DataFrame,
        size: int = 5,
        use_parsed: bool = True,
        symbol: Optional[str] = None,
        use_cache: bool = True
    ) -> List[Dict]:
        """
        LuxAlgo tarzı leg-based pivot tespiti (INCREMENTAL CACHE DESTEKLİ)
        
        Pine Script mantığı:
        ```pinescript
        leg(int size) =>
            var leg = 0    
            newLegHigh = high[size] > ta.highest(size)  // size bar ÖNCEKİ high
            newLegLow = low[size] < ta.lowest(size)     // ta.highest = son size barın max'ı
        ```
        
        Önemli: 
        - high[size] = size bar önceki değer (pivot bar)
        - ta.highest(size) = son size barın max'ı (pivot bar hariç, ondan sonraki barlar)
        - Pivot, size bar GECİKMELİ tespit edilir (confirmation için)
        
        PERFORMANS OPTİMİZASYONU:
        - use_cache=True ve symbol verildiğinde incremental hesaplama yapılır
        - Sadece son işlenen index'ten sonrası hesaplanır (5-10x hız artışı)
        
        Args:
            df: Veri DataFrame (parsed_high/parsed_low kolonları olmalı)
            size: Geriye bakış derinliği (internal=5, swing=20)
            use_parsed: Volatilite filtreli değerleri kullan
            symbol: Sembol adı (cache için gerekli)
            use_cache: Cache kullan (varsayılan True)
            
        Returns:
            Pivot listesi
        """
        # Cache key oluştur
        cache_key = f"{symbol}_{size}" if symbol else None
        
        # Cache kontrolü
        cached_pivots = []
        last_processed_idx = 0
        last_leg = None
        
        if use_cache and cache_key and symbol is not None:
            # Internal veya Swing cache'i seç
            if size == self.internal_len:
                cached_pivots = self._cached_internal_pivots.get(symbol, [])
            else:
                cached_pivots = self._cached_swing_pivots.get(symbol, [])
            
            last_processed_idx = self._last_processed_idx.get(cache_key, 0)
            
            # Cache geçerli mi kontrol et (df boyutu değişmiş olabilir)
            if last_processed_idx > 0 and last_processed_idx <= len(df):
                # Son pivot'un leg durumunu al
                if cached_pivots:
                    last_leg = cached_pivots[-1].get('leg')
            else:
                # Cache geçersiz, sıfırla
                cached_pivots = []
                last_processed_idx = 0
                last_leg = None
        
        # Eğer cache geçerli ve yeni veri yoksa, cache'i döndür
        if use_cache and cache_key and last_processed_idx >= len(df):
            return cached_pivots.copy()
        
        # Yeni pivotları hesapla
        pivots = cached_pivots.copy() if cached_pivots else []
        leg = last_leg
        
        if use_parsed and 'parsed_high' in df.columns and 'parsed_low' in df.columns:
            highs = np.asarray(df['parsed_high'], dtype=float)
            lows = np.asarray(df['parsed_low'], dtype=float)
        else:
            highs = np.asarray(df['high'], dtype=float)
            lows = np.asarray(df['low'], dtype=float)
        
        # Başlangıç index'i belirle
        # Cache varsa son işlenen index'ten devam et, yoksa size*2'den başla
        start_idx = max(size * 2, last_processed_idx + 1) if last_processed_idx > 0 else size * 2
        
        for i in range(start_idx, len(df)):
            # Pine: high[size] = size bar önceki değer (pivot adayı)
            pivot_bar_idx = i - size
            pivot_bar_high = highs[pivot_bar_idx]
            pivot_bar_low = lows[pivot_bar_idx]
            
            # Pine: ta.highest(size) = pivot bar'dan SONRAKİ size barın max'ı
            # Yani pivot_bar_idx+1'den i'ye kadar (i dahil)
            confirmation_highs = highs[pivot_bar_idx + 1:i + 1]
            confirmation_lows = lows[pivot_bar_idx + 1:i + 1]
            
            if len(confirmation_highs) == 0:
                continue
                
            highest = float(np.max(confirmation_highs))
            lowest = float(np.min(confirmation_lows))
            
            new_leg = None
            pivot_type = None
            pivot_price = None
            
            # Pivot High: pivot bar'ın high'ı, sonraki size barın max'ından büyük mü?
            if pivot_bar_high > highest:
                new_leg = 'bearish'  # Tepe sonrası düşüş bacağı başlıyor
                pivot_type = 'high'
                pivot_price = float(pivot_bar_high)
            
            # Pivot Low: pivot bar'ın low'u, sonraki size barın min'inden küçük mü?
            elif pivot_bar_low < lowest:
                new_leg = 'bullish'  # Dip sonrası yükseliş bacağı başlıyor
                pivot_type = 'low'
                pivot_price = float(pivot_bar_low)
            
            # Leg değişti mi? (Yeni pivot sadece leg değiştiğinde oluşur)
            if new_leg and new_leg != leg:
                pivots.append({
                    'idx': pivot_bar_idx,  # Pivot'un GERÇEK index'i (size bar önce)
                    'bar_index': pivot_bar_idx,  # Alias (crossover taraması için)
                    'price': pivot_price,
                    'type': pivot_type,
                    'timestamp': df.index[pivot_bar_idx],
                    'leg': new_leg,
                    'confirmed_at_idx': i  # Teyit edildiği bar (bilgi amaçlı)
                })
                leg = new_leg
        
        # Cache'i güncelle
        if use_cache and cache_key and symbol is not None:
            if size == self.internal_len:
                self._cached_internal_pivots[symbol] = pivots.copy()
            else:
                self._cached_swing_pivots[symbol] = pivots.copy()
            self._last_processed_idx[cache_key] = len(df) - 1
            
            # Performans metrikleri güncelle
            bars_processed = len(df) - start_idx if start_idx < len(df) else 0
            bars_skipped = start_idx - (size * 2) if start_idx > size * 2 else 0
            
            if bars_skipped > 0:
                self.metrics['pivot_cache_hits'] += 1
                self.metrics['pivot_bars_skipped'] += bars_skipped
            else:
                self.metrics['pivot_cache_misses'] += 1
        
        return pivots

    def _classify_pivot(self, pivots: List[Dict], new_pivot_idx: int = -1) -> str:
        """
        Pivot'u HH/HL/LH/LL olarak sınıflandır
        
        Returns:
            'HH', 'HL', 'LH', 'LL', 'FIRST_HIGH', 'FIRST_LOW'
        """
        if len(pivots) < 2:
            p = pivots[new_pivot_idx] if pivots else None
            if p:
                return f"FIRST_{p['type'].upper()}"
            return "UNKNOWN"
        
        current = pivots[new_pivot_idx]
        current_type = current['type']
        current_price = float(current['price'])
        
        # Önceki aynı tip pivot'u bul
        prev_same_type = None
        search_start = new_pivot_idx - 1 if new_pivot_idx >= 0 else len(pivots) + new_pivot_idx - 1
        
        for i in range(search_start, -1, -1):
            if pivots[i]['type'] == current_type:
                prev_same_type = pivots[i]
                break
        
        if not prev_same_type:
            return f"FIRST_{current_type.upper()}"
        
        prev_price = float(prev_same_type['price'])
        
        if current_type == 'high':
            return 'HH' if current_price > prev_price else 'LH'
        else:  # low
            return 'HL' if current_price > prev_price else 'LL'

    def _warmup_trend_from_history(
        self,
        symbol: str,
        pivots: List[Dict],
        df: pd.DataFrame,
        state_dict: Dict[str, TrendState],
        structure_type: str = 'INTERNAL'
    ) -> None:
        """
        Isınma sırasında geçmiş verileri tarayarak trend'i belirler.
        
        LuxAlgo mantığı: Geçmiş barlarda kırılım olmuş mu kontrol et.
        Son kırılıma göre trend'i başlat.
        
        Optimizasyon: O(n) karmaşıklık - tek geçişte son kırılımı bul
        
        Args:
            symbol: Sembol adı
            pivots: Pivot listesi
            df: OHLC DataFrame
            state_dict: Trend state dictionary
            structure_type: 'INTERNAL' veya 'SWING'
        """
        if len(pivots) < 3 or len(df) < 2:
            logger.debug(f"[{symbol}] 🔥 WARMUP {structure_type}: Yetersiz veri (pivots={len(pivots)}, bars={len(df)})")
            return
        
        # State'i al veya oluştur
        if symbol not in state_dict:
            state_dict[symbol] = TrendState(
                symbol=symbol,
                current_trend='undefined',
                last_swing_sequence=[],
            )
        
        state = state_dict[symbol]
        
        # Zaten trend belirlenmişse çık
        if state.current_trend != 'undefined':
            logger.debug(f"[{symbol}] 🔥 WARMUP {structure_type}: Trend zaten belirli ({state.current_trend})")
            return
        
        # Pivotları bar_index'e göre sırala (eskiden yeniye)
        sorted_pivots = sorted(pivots, key=lambda p: p.get('bar_index', 0))
        
        # OPTİMİZASYON: Pivot seviyelerini dict'e al (hızlı erişim için)
        # Her bar için aktif pivot seviyelerini takip et
        high_pivots = [(p.get('bar_index', 0), float(p['price'])) for p in sorted_pivots if p['type'] == 'high']
        low_pivots = [(p.get('bar_index', 0), float(p['price'])) for p in sorted_pivots if p['type'] == 'low']
        
        if not high_pivots or not low_pivots:
            logger.debug(f"[{symbol}] 🔥 WARMUP {structure_type}: High veya Low pivot yok (high={len(high_pivots)}, low={len(low_pivots)})")
            return
        
        last_mss_trend = None
        last_mss_bar_index = -1
        
        # Aktif pivot seviyeleri (henüz kırılmamış en son pivot)
        active_high_idx = 0
        active_low_idx = 0
        
        # Tek geçişte tüm barları tara
        start_bar = min(high_pivots[0][0], low_pivots[0][0]) + 1
        
        for bar_idx in range(start_bar, len(df)):
            close = float(df.iloc[bar_idx]['close'])
            
            # Aktif high pivot'u güncelle (bu bar'dan önceki en son high)
            while active_high_idx < len(high_pivots) - 1 and high_pivots[active_high_idx + 1][0] < bar_idx:
                active_high_idx += 1
            
            # Aktif low pivot'u güncelle (bu bar'dan önceki en son low)
            while active_low_idx < len(low_pivots) - 1 and low_pivots[active_low_idx + 1][0] < bar_idx:
                active_low_idx += 1
            
            current_high = high_pivots[active_high_idx][1]
            current_low = low_pivots[active_low_idx][1]
            
            # Kırılım kontrolü
            if close > current_high:
                last_mss_trend = 'bullish'
                last_mss_bar_index = bar_idx
            elif close < current_low:
                last_mss_trend = 'bearish'
                last_mss_bar_index = bar_idx
        
        # Son kırılıma göre trend'i belirle
        if last_mss_trend:
            state.current_trend = last_mss_trend
            
            # Son pivot seviyelerini ayarla
            # ÖNEMLİ: Crossed flag'leri SON PİVOT'a göre ayarla, son kırılıma göre değil!
            # Eğer son kırılımdan SONRA yeni pivot oluştuysa, o pivot henüz kırılmamış demektir
            
            last_high_bar = high_pivots[-1][0] if high_pivots else -1
            last_low_bar = low_pivots[-1][0] if low_pivots else -1
            
            if high_pivots:
                state.swing_high_level = high_pivots[-1][1]
                state.swing_high_bar_index = high_pivots[-1][0]  # Pivot bar index'ini set et!
                # Son high pivot, son kırılımdan SONRA mı oluştu?
                # Eğer öyleyse henüz kırılmamış (crossed=False)
                state.swing_high_crossed = (last_high_bar < last_mss_bar_index) and (last_mss_trend == 'bullish')
            
            if low_pivots:
                state.swing_low_level = low_pivots[-1][1]
                state.swing_low_bar_index = low_pivots[-1][0]  # Pivot bar index'ini set et!
                # Son low pivot, son kırılımdan SONRA mı oluştu?
                # Eğer öyleyse henüz kırılmamış (crossed=False)
                state.swing_low_crossed = (last_low_bar < last_mss_bar_index) and (last_mss_trend == 'bearish')
            
            # Bir sonraki beklenen sinyal ne?
            # MSS = trend değişimi (zıt yönde kırılım)
            # BOS = trend devamı (aynı yönde kırılım)
            if last_mss_trend == 'bullish':
                # Bullish trendde:
                # - High kırılırsa (crossed=False) → BOS (trend devam)
                # - Low kırılırsa (crossed=False) → MSS (trend değişir)
                if not state.swing_high_crossed:
                    next_signal = "BOS bekleniyor (High kırılırsa)"
                    next_level = state.swing_high_level
                else:
                    next_signal = "MSS bekleniyor (Low kırılırsa)"
                    next_level = state.swing_low_level
            else:  # bearish
                # Bearish trendde:
                # - Low kırılırsa (crossed=False) → BOS (trend devam)
                # - High kırılırsa (crossed=False) → MSS (trend değişir)
                if not state.swing_low_crossed:
                    next_signal = "BOS bekleniyor (Low kırılırsa)"
                    next_level = state.swing_low_level
                else:
                    next_signal = "MSS bekleniyor (High kırılırsa)"
                    next_level = state.swing_high_level
            
            logger.info(
                f"[{symbol}] 🔥 WARMUP {structure_type}: Geçmiş taraması sonucu trend={last_mss_trend.upper()} | "
                f"High={state.swing_high_level:.6f} (x={state.swing_high_crossed}), "
                f"Low={state.swing_low_level:.6f} (x={state.swing_low_crossed})"
            )
            logger.info(
                f"[{symbol}] 📍 WARMUP {structure_type}: Sonraki sinyal → {next_signal} @ {next_level:.6f}"
            )
        else:
            logger.debug(
                f"[{symbol}] 🔥 WARMUP {structure_type}: Geçmişte kırılım bulunamadı, trend=undefined → İlk kırılım MSS olacak"
            )

    @staticmethod
    def _empty_trend_state(symbol: str) -> TrendState:
        """Sembol için başlangıç trend state'i oluşturur."""
        return TrendState(
            symbol=symbol,
            current_trend='undefined',
            last_swing_sequence=[],
        )

    def _reset_symbol_runtime_state(self, symbol: str) -> None:
        """
        Sembol bazlı runtime state'i sıfırlar.
        Warmup replay'de state kirlenmesini önlemek için kullanılır.
        """
        self.internal_trend_states[symbol] = self._empty_trend_state(symbol)
        self.swing_trend_states[symbol] = self._empty_trend_state(symbol)

        self._cached_internal_pivots.pop(symbol, None)
        self._cached_swing_pivots.pop(symbol, None)
        for cache_key in list(self._last_processed_idx.keys()):
            if str(cache_key).startswith(f"{symbol}_"):
                self._last_processed_idx.pop(cache_key, None)

        self.last_processed_event_timestamps.pop(symbol, None)

    @staticmethod
    def _build_event_scope_key(
        event_type: Optional[str],
        structure_type: Optional[str],
    ) -> str:
        """Dedup state için yapı + event scope anahtarını normalize eder."""
        normalized_event_type = str(event_type or "").strip().upper() or "UNKNOWN"
        normalized_structure_type = (
            str(structure_type or "").strip().upper() or "UNKNOWN"
        )
        return f"{normalized_structure_type}:{normalized_event_type}"

    def _get_last_processed_event_timestamp(
        self,
        symbol: str,
        event_type: Optional[str],
        structure_type: Optional[str],
    ) -> Optional[datetime]:
        """Sembol + yapı/event scope için son işlenen event timestamp'ini döndürür."""
        symbol_state = self.last_processed_event_timestamps.get(symbol, {})
        scope_key = self._build_event_scope_key(event_type, structure_type)
        return symbol_state.get(scope_key)

    def _remember_processed_event_timestamp(
        self,
        symbol: str,
        event_type: Optional[str],
        structure_type: Optional[str],
        event_timestamp: datetime,
    ) -> None:
        """Sembol + yapı/event scope için son işlenen event timestamp'ini kaydeder."""
        symbol_state = self.last_processed_event_timestamps.setdefault(symbol, {})
        scope_key = self._build_event_scope_key(event_type, structure_type)
        symbol_state[scope_key] = event_timestamp

    @staticmethod
    def _pivot_confirmation_index(pivot: Dict) -> int:
        """Pivot'un warmup replay'de görünür olacağı index'i döndürür."""
        raw_val = pivot.get("confirmed_at_idx", pivot.get("bar_index", -1))
        try:
            return int(raw_val)
        except (TypeError, ValueError):
            return -1

    @staticmethod
    def _pivot_identity(pivot: Dict) -> Tuple[int, str, float]:
        """Son pivot değişimini takip etmek için sabit kimlik döndürür."""
        try:
            bar_index = int(pivot.get("bar_index", -1))
        except (TypeError, ValueError):
            bar_index = -1
        pivot_type = str(pivot.get("type", "") or "")
        try:
            price = float(pivot.get("price", 0.0))
        except (TypeError, ValueError):
            price = 0.0
        return (bar_index, pivot_type, price)

    @staticmethod
    def _pivot_range_metadata(
        pivot_high: Optional[float],
        pivot_low: Optional[float],
    ) -> Optional[float]:
        """Pivot range'i analyzer filtresiyle aynı yüzde metriğiyle döndürür."""
        if pivot_high is None or pivot_low is None:
            return None
        try:
            high = float(pivot_high)
            low = float(pivot_low)
        except (TypeError, ValueError):
            return None
        if low <= 0 or high <= low:
            return None

        return (high - low) / low * 100.0

    def _set_latest_analysis_records(self, records: List[Dict[str, Any]]) -> None:
        """Son analyze çağrısında üretilen event kararlarını saklar."""
        self._analysis_event_records = [dict(record) for record in records]

    def consume_analysis_event_records(self) -> List[Dict[str, Any]]:
        """Analyzer'ın son analyze çağrısında ürettiği event kararlarını tüketir."""
        records = [dict(record) for record in self._analysis_event_records]
        self._analysis_event_records = []
        return records

    def _build_analysis_event_record(
        self,
        *,
        symbol: str,
        timeframe: str,
        event_type: str,
        structure_type: str,
        event: Dict[str, Any],
        pivot_high: Optional[float],
        pivot_low: Optional[float],
    ) -> Dict[str, Any]:
        """Tek yapı event'i için analyzer karar kaydı üretir."""
        raw_direction = str(event.get("direction", "") or "").lower()
        if raw_direction in {"bullish", "long"}:
            normalized_direction = "long"
        elif raw_direction in {"bearish", "short"}:
            normalized_direction = "short"
        else:
            normalized_direction = raw_direction or "unknown"

        raw_event_bar_index = event.get("bar_index", -1)
        try:
            event_bar_index = int(raw_event_bar_index)
        except (TypeError, ValueError):
            event_bar_index = -1

        event_timestamp = event.get("timestamp")
        atr_value = _optional_float(event.get("atr_value"))
        pivot_range_pct = self._pivot_range_metadata(
            pivot_high,
            pivot_low,
        )
        weak_strong_context = self._weak_strong_context(
            event=event,
            pivot_high=pivot_high,
            pivot_low=pivot_low,
        )

        return {
            "event_id": build_smc_event_id(
                symbol=symbol,
                structure_type=structure_type,
                direction=normalized_direction,
                event_timestamp=event_timestamp,
                event_bar_index=event_bar_index,
                event_type=event_type,
            ),
            "symbol": symbol,
            "timeframe": timeframe,
            "event_type": str(event_type or "").upper(),
            "source_mode": str(event_type or "").upper(),
            "structure_type": str(structure_type or "").upper(),
            "direction": normalized_direction,
            "event_timestamp": (
                ensure_timestamp(event_timestamp)
                if event_timestamp is not None
                else None
            ),
            "event_bar_index": event_bar_index,
            "event_price": float(event.get("price", 0.0) or 0.0),
            "broken_level": float(
                event.get("broken_level", event.get("price", 0.0)) or 0.0
            ),
            **weak_strong_context,
            "has_displacement": bool(event.get("has_displacement", False)),
            "pivot_high": float(pivot_high) if pivot_high is not None else None,
            "pivot_low": float(pivot_low) if pivot_low is not None else None,
            "pivot_range_pct": float(pivot_range_pct) if pivot_range_pct is not None else None,
            "atr_value": atr_value,
            "bars_waited": None,
            "bars_waited_index": None,
            "bars_waited_time": None,
            "effective_bars_waited": None,
            "latest_closed_timestamp": None,
            "base_entry_price": None,
            "signal_entry_price": None,
            "signal_entry_bar_index": None,
            "effective_entry_timeout_bars": None,
            "event_close_distance_pct": None,
            "limit_retest_guard_reason": None,
            "entry_buffer_pct_used": None,
            "entry_touch_tolerance_pct_used": None,
            "entry_distance_from_broken_level_pct": None,
            "base_entry_distance_from_broken_level_pct": None,
            "base_vs_aggressive_entry_delta_pct": None,
            "displacement_entry_applied": False,
            "event_candle_range": _optional_float(event.get("event_candle_range")),
            "event_candle_range_pct": _optional_float(event.get("event_candle_range_pct")),
            "event_volume_ratio": _optional_float(event.get("event_volume_ratio")),
            "confluence_pass": bool(event.get("confluence_pass", True)),
            "confluence_fail": bool(event.get("confluence_fail", False)),
            "upper_wick": _optional_float(event.get("upper_wick")),
            "lower_wick": _optional_float(event.get("lower_wick")),
            "analyzer_status": str(event.get("analyzer_status") or "detected"),
            "analyzer_reason": event.get("analyzer_reason"),
            "signal_generated": False,
        }

    @staticmethod
    def _weak_strong_context(
        *,
        event: Dict[str, Any],
        pivot_high: Optional[float],
        pivot_low: Optional[float],
    ) -> Dict[str, Any]:
        """LuxAlgo Weak/Strong High-Low etiketlerini report-only üretir."""
        raw_bias = (
            event.get("previous_trend")
            or event.get("current_trend")
            or event.get("structure_bias")
        )
        bias = str(raw_bias or "undefined").lower()

        high = _optional_float(pivot_high)
        low = _optional_float(pivot_low)
        weak_level_type = None
        weak_level = None
        strong_level_type = None
        strong_level = None

        if bias == "bullish":
            weak_level_type = "HIGH"
            weak_level = high
            strong_level_type = "LOW"
            strong_level = low
        elif bias == "bearish":
            weak_level_type = "LOW"
            weak_level = low
            strong_level_type = "HIGH"
            strong_level = high

        pivot_class = str(event.get("pivot_class") or "").upper()
        broken_side = ""
        if pivot_class == "BREAK_HIGH":
            broken_side = "HIGH"
        elif pivot_class == "BREAK_LOW":
            broken_side = "LOW"

        event_level_role = "UNKNOWN"
        if broken_side and weak_level_type and broken_side == weak_level_type:
            event_level_role = "WEAK"
        elif broken_side and strong_level_type and broken_side == strong_level_type:
            event_level_role = "STRONG"
        elif bias == "undefined":
            event_level_role = "INITIAL"

        event_broke = (
            f"{event_level_role}_{broken_side}"
            if broken_side and event_level_role != "UNKNOWN"
            else None
        )
        trade_role_map = {
            "WEAK": "CONTINUATION",
            "STRONG": "REVERSAL",
            "INITIAL": "INITIAL_BREAK",
        }

        return {
            "structure_bias": bias.upper(),
            "weak_level_type": weak_level_type,
            "weak_level": weak_level,
            "strong_level_type": strong_level_type,
            "strong_level": strong_level,
            "event_level_role": event_level_role,
            "event_broke": event_broke,
            "event_trade_role": trade_role_map.get(event_level_role, "UNKNOWN"),
        }

    @staticmethod
    def _breakout_quality_fields(quality: BreakoutQuality) -> Dict[str, Any]:
        return {
            "broken_level": quality.broken_level,
            "breakout_score": quality.score,
            "breakout_grade": quality.grade,
            "breakout_entry_mode": quality.entry_mode,
            "breakout_is_valid": quality.is_valid,
            "breakout_reject_reason": quality.reject_reason,
            "body_ratio": quality.body_ratio,
            "range_atr": quality.range_atr,
            "close_beyond_atr": quality.close_beyond_atr,
            "close_beyond_pct": quality.close_beyond_pct,
            "event_close_distance_pct": abs(float(quality.close_beyond_pct)),
            "close_location": quality.close_location,
            "opposite_wick_ratio": quality.opposite_wick_ratio,
            "approach_strength": quality.approach_strength,
            "escape_strength": quality.escape_strength,
            "follow_through_score": quality.follow_through_score,
            "reclaim_risk": quality.reclaim_risk,
        }

    @staticmethod
    def _entry_cap_price(
        *,
        broken_level: float,
        direction: str,
        entry_buffer_pct: float,
        touch_tolerance_pct: float,
    ) -> float:
        return entry_cap_price(
            broken_level=broken_level,
            direction=direction,
            entry_buffer_pct=entry_buffer_pct,
            touch_tolerance_pct=touch_tolerance_pct,
        )

    @staticmethod
    def _entry_mechanics_fields(
        *,
        entry_price: Optional[float],
        base_entry_price: Optional[float],
        broken_level: Optional[float],
    ) -> Dict[str, Optional[float]]:
        if entry_price is None or broken_level is None:
            return {
                "entry_distance_from_broken_level_pct": None,
                "base_entry_distance_from_broken_level_pct": None,
                "base_vs_aggressive_entry_delta_pct": None,
            }
        try:
            entry = float(entry_price)
            broken = float(broken_level)
        except (TypeError, ValueError):
            return {
                "entry_distance_from_broken_level_pct": None,
                "base_entry_distance_from_broken_level_pct": None,
                "base_vs_aggressive_entry_delta_pct": None,
            }
        if broken <= 0:
            return {
                "entry_distance_from_broken_level_pct": None,
                "base_entry_distance_from_broken_level_pct": None,
                "base_vs_aggressive_entry_delta_pct": None,
            }

        result: Dict[str, Optional[float]] = {
            "entry_distance_from_broken_level_pct": abs(entry - broken) / broken * 100.0,
            "base_entry_distance_from_broken_level_pct": None,
            "base_vs_aggressive_entry_delta_pct": None,
        }
        if base_entry_price is None:
            return result
        try:
            base_entry = float(base_entry_price)
        except (TypeError, ValueError):
            return result

        result["base_entry_distance_from_broken_level_pct"] = (
            abs(base_entry - broken) / broken * 100.0
        )
        result["base_vs_aggressive_entry_delta_pct"] = (
            abs(base_entry - entry) / broken * 100.0
        )
        return result

    def _evaluate_breakout_quality(
        self,
        *,
        df: pd.DataFrame,
        event: Dict[str, Any],
    ) -> BreakoutQuality:
        direction = str(event.get("direction", "") or "")
        broken_level = float(event.get("broken_level", event.get("price", 0.0)) or 0.0)
        event_bar_index = int(event.get("bar_index", len(df) - 1) or len(df) - 1)
        return self.breakout_validator.evaluate(
            candles=df.reset_index() if "timestamp" not in df.columns else df,
            direction=direction,
            broken_level=broken_level,
            event_bar_index=event_bar_index,
            atr_column="atr",
        )

    @staticmethod
    def _breakout_pending_key(
        symbol: str,
        structure_type: str,
        event_type: str,
        event_bar_index: int,
    ) -> str:
        return (
            f"{symbol}:"
            f"{str(structure_type or '').upper()}:"
            f"{str(event_type or '').upper()}:"
            f"{int(event_bar_index)}"
        )

    def _process_pending_breakout_confirmation(
        self,
        *,
        symbol: str,
        timeframe: str,
        df: pd.DataFrame,
    ) -> Tuple[Optional[SMCSignalModel], Optional[Dict[str, Any]]]:
        if not self._pending_breakout_confirmations:
            return None, None

        current_bar_index = len(df) - 1
        matching_keys = [
            key
            for key, pending in self._pending_breakout_confirmations.items()
            if pending.symbol == symbol and pending.timeframe == timeframe
        ]
        for key in matching_keys:
            pending = self._pending_breakout_confirmations.get(key)
            if pending is None:
                continue
            if current_bar_index <= pending.created_bar_index:
                continue
            if current_bar_index > pending.expires_bar_index:
                self.metrics['breakout_confirmation_rejected'] += 1
                self._pending_breakout_confirmations.pop(key, None)
                continue

            close_price = float(df.iloc[current_bar_index]['close'])
            held = (
                close_price > pending.broken_level
                if pending.direction == "long"
                else close_price < pending.broken_level
            )
            pending.confirmation_bars_waited = current_bar_index - pending.created_bar_index
            freshness_fields = self._freshness_fields(
                df=df,
                event_bar_index=pending.created_bar_index,
                event_timestamp=pending.event.get("timestamp"),
                timeframe=timeframe,
            )
            record = self._build_analysis_event_record(
                symbol=symbol,
                timeframe=timeframe,
                event_type=pending.event_type,
                structure_type=pending.structure_type,
                event=pending.event,
                pivot_high=pending.pivot_high,
                pivot_low=pending.pivot_low,
            )
            follow_through_score = self._follow_through_score(
                df=df,
                event_bar_index=pending.created_bar_index,
                confirm_bar_index=current_bar_index,
                direction=pending.direction,
                atr_value=pending.event.get("atr_value"),
            )
            pending.breakout_quality.follow_through_score = follow_through_score
            record.update(self._breakout_quality_fields(pending.breakout_quality))
            record.update(freshness_fields)
            record["confirmation_bars_waited"] = pending.confirmation_bars_waited

            if not held:
                record["confirmation_status"] = "rejected_reclaimed"
                record["analyzer_status"] = "rejected_breakout_confirmation"
                record["analyzer_reason"] = "confirmation_reclaimed"
                record["lifecycle_status"] = "rejected_breakout_confirmation"
                self.metrics['breakout_confirmation_rejected'] += 1
                self._pending_breakout_confirmations.pop(key, None)
                return None, record

            signal = self._create_momentum_signal(
                symbol=symbol,
                timeframe=timeframe,
                event=pending.event,
                event_type=pending.event_type,
                structure_type=pending.structure_type,
                pivot_high=pending.pivot_high,
                pivot_low=pending.pivot_low,
                df_len=len(df),
                entry_buffer_pct=pending.entry_buffer_pct,
                stop_pct=pending.stop_pct,
                breakout_quality=pending.breakout_quality,
                confirmation_status="confirmed",
                confirmation_bars_waited=pending.confirmation_bars_waited,
                entry_timestamp=self._timestamp_for_bar(df, current_bar_index, pending.event.get("timestamp")),
                entry_bar_index=current_bar_index,
                freshness_fields=freshness_fields,
                effective_entry_timeout_bars=self._timeout_bars_for_breakout(
                    pending.breakout_quality
                ),
            )
            record["confirmation_status"] = "confirmed"
            record["signal_generated"] = bool(signal)
            if signal:
                if pending.metric_key is not None:
                    self.metrics[pending.metric_key] += 1
                self.metrics['signals_generated'] += 1
                record["analyzer_status"] = "signal_generated"
                record["analyzer_reason"] = None
                record["lifecycle_status"] = "signal_generated"
                record["base_entry_price"] = getattr(signal, 'base_entry_price', None)
                record["signal_entry_price"] = getattr(signal, 'entry_price', None)
                record["signal_entry_bar_index"] = getattr(signal, 'entry_bar_index', None)
                record["effective_entry_timeout_bars"] = getattr(
                    signal,
                    'effective_entry_timeout_bars',
                    None,
                )
                record["entry_buffer_pct_used"] = getattr(signal, 'entry_buffer_pct_used', None)
                record["entry_touch_tolerance_pct_used"] = getattr(
                    signal,
                    'entry_touch_tolerance_pct_used',
                    None,
                )
                record["entry_distance_from_broken_level_pct"] = getattr(
                    signal,
                    'entry_distance_from_broken_level_pct',
                    None,
                )
                record["base_entry_distance_from_broken_level_pct"] = getattr(
                    signal,
                    'base_entry_distance_from_broken_level_pct',
                    None,
                )
                record["base_vs_aggressive_entry_delta_pct"] = getattr(
                    signal,
                    'base_vs_aggressive_entry_delta_pct',
                    None,
                )
                self.metrics['breakout_confirmed'] += 1
            else:
                record["analyzer_status"] = "rejected_signal_build_failed"
                record["analyzer_reason"] = (
                    self._last_signal_build_reject_reason
                    or "confirmed_breakout_signal_build_failed"
                )
                record["lifecycle_status"] = "rejected_signal_build_failed"
                self.metrics['signal_build_failed'] += 1
            self._pending_breakout_confirmations.pop(key, None)
            return signal, record

        return None, None

    def _update_trend_state(
        self,
        symbol: str,
        pivots: List[Dict],
        state_dict: Optional[Dict[str, TrendState]] = None,
        df: Optional[pd.DataFrame] = None
    ) -> TrendState:
        """
        Trend state'i güncelle (swing sequence takibi)
        
        LuxAlgo uyumlu: Internal ve Swing için ayrı state dict'ler kullanılır.
        
        Args:
            symbol: Sembol adı
            pivots: Pivot listesi
            state_dict: Kullanılacak state dictionary (None ise swing_trend_states)
            df: DataFrame (pivot tespit edildiğinde crossed durumunu kontrol için)
        
        Trend Belirleme:
        - Yükseliş: HH-HL dizisi baskın
        - Düşüş: LH-LL dizisi baskın
        """
        # Hangi state dict kullanılacak?
        if state_dict is None:
            state_dict = self.swing_trend_states
        
        if symbol not in state_dict:
            state_dict[symbol] = TrendState(
                symbol=symbol,
                current_trend='undefined',
                last_swing_sequence=[],
            )
        
        state = state_dict[symbol]
        
        if len(pivots) < 2:
            return state
        
        last_pivot = pivots[-1]
        last_pivot_type = str(last_pivot.get('type', '') or '')
        raw_last_pivot_price = last_pivot.get('price')
        if raw_last_pivot_price is None:
            return state
        try:
            last_pivot_price = float(raw_last_pivot_price)
        except (TypeError, ValueError):
            return state
        last_pivot_timestamp = last_pivot.get('timestamp')
        try:
            last_pivot_bar_index = int(last_pivot.get('bar_index', last_pivot.get('idx', -1)))
        except (TypeError, ValueError):
            last_pivot_bar_index = -1

        # Sequence sadece gerçekten yeni bir pivot geldiğinde güncellenmeli.
        is_same_last_pivot = (
            state.last_pivot_type == last_pivot_type
            and self._price_match(state.last_pivot_price, last_pivot_price)
            and state.last_pivot_timestamp == last_pivot_timestamp
        )
        if not is_same_last_pivot:
            pivot_class = self._classify_pivot(pivots, -1)
            if pivot_class not in ['FIRST_HIGH', 'FIRST_LOW', 'UNKNOWN']:
                state.last_swing_sequence.append(pivot_class)
                if len(state.last_swing_sequence) > 6:
                    state.last_swing_sequence = state.last_swing_sequence[-6:]

        state.last_pivot_type = last_pivot_type
        state.last_pivot_price = last_pivot_price
        state.last_pivot_timestamp = last_pivot_timestamp
        state.last_pivot_bar_index = last_pivot_bar_index

        # LuxAlgo'da high/low pivotları ayrı ayrı tutulur. Live pencerede bar index kaydığı için
        # her analizde mevcut penceredeki son high ve low pivotlarını state'e senkronla.
        latest_high_pivot = next((p for p in reversed(pivots) if p.get('type') == 'high'), None)
        latest_low_pivot = next((p for p in reversed(pivots) if p.get('type') == 'low'), None)

        def _sync_side(
            latest_pivot: Optional[Dict],
            *,
            level_attr: str,
            time_attr: str,
            index_attr: str,
            crossed_attr: str,
            checked_attr: str,
        ) -> None:
            if not latest_pivot:
                return
            raw_new_level = latest_pivot.get('price')
            if raw_new_level is None:
                return
            try:
                new_level = float(raw_new_level)
            except (TypeError, ValueError):
                return

            old_level = float(getattr(state, level_attr, 0.0) or 0.0)
            old_time = getattr(state, time_attr, None)
            try:
                old_index = int(getattr(state, index_attr, -1) or -1)
            except (TypeError, ValueError):
                old_index = -1

            new_time = latest_pivot.get('timestamp')
            try:
                new_index = int(latest_pivot.get('bar_index', latest_pivot.get('idx', -1)))
            except (TypeError, ValueError):
                new_index = -1

            resolved_time = new_time if new_time is not None else old_time
            resolved_index = new_index if new_index >= 0 else old_index

            setattr(state, level_attr, new_level)
            setattr(state, time_attr, resolved_time)
            setattr(state, index_attr, resolved_index)

            level_changed = old_level <= 0 or not self._price_match(old_level, new_level)
            pivot_changed = (
                old_time != resolved_time
                if (old_time is not None or resolved_time is not None)
                else old_index != resolved_index
            )
            if level_changed or pivot_changed:
                setattr(state, crossed_attr, False)
                setattr(state, checked_attr, -1)

        _sync_side(
            latest_high_pivot,
            level_attr='swing_high_level',
            time_attr='swing_high_bar_time',
            index_attr='swing_high_bar_index',
            crossed_attr='swing_high_crossed',
            checked_attr='last_checked_high_idx',
        )
        _sync_side(
            latest_low_pivot,
            level_attr='swing_low_level',
            time_attr='swing_low_bar_time',
            index_attr='swing_low_bar_index',
            crossed_attr='swing_low_crossed',
            checked_attr='last_checked_low_idx',
        )
        
        return state

    def _check_displacement(
        self,
        df: pd.DataFrame,
        direction: str,
        broken_level: Optional[float] = None
    ) -> bool:
        """
        ICT'ye daha yakın displacement kontrolü.

        Şartlar (varsayılan):
        - Gövde oranı >= disp_body_ratio
        - Range >= disp_atr_mult * ATR(disp_atr_period)
        - Close, kırılan level'ın ötesinde (ATR buffer ile)
        - (Opsiyonel) FVG bırakır: i-2 ile i arasında gap
        - (Opsiyonel) ters wick çok büyük değil
        """
        if not self.displacement_tracking_enabled:
            return False

        if df is None or len(df) < 3:
            # FVG için en az 3 bar (i-2, i-1, i) lazım
            return False

        last = df.iloc[-1]
        o = float(last["open"])
        h = float(last["high"])
        l = float(last["low"])
        c = float(last["close"])

        rng = h - l
        if rng <= 0:
            return False

        body = abs(c - o)
        body_ratio = body / rng
        if body_ratio < self.disp_body_ratio:
            return False

        # Yön kontrolü
        if direction == "bullish":
            if c <= o:
                return False
            # ters wick (üst wick) çok büyük olmasın
            upper_wick = h - max(o, c)
            if (upper_wick / rng) > self.disp_max_opposite_wick_ratio:
                return False
        else:
            if c >= o:
                return False
            # ters wick (alt wick) çok büyük olmasın
            lower_wick = min(o, c) - l
            if (lower_wick / rng) > self.disp_max_opposite_wick_ratio:
                return False

        # ATR al (df'de 'atr' varsa onu kullan, yoksa hesapla)
        atr = None
        if "atr" in df.columns and pd.notna(df.iloc[-1].get("atr", None)):
            try:
                atr = float(df.iloc[-1]["atr"])
            except Exception:
                atr = None

        if atr is None or atr <= 0:
            try:
                atr = float(self._calculate_atr(df, period=self.disp_atr_period, end_idx=len(df) - 1))
            except Exception:
                atr = None

        # ATR şartı
        if atr is not None and atr > 0:
            if rng < (self.disp_atr_mult * atr):
                return False

        # Kırılan level ötesinde kapanış şartı
        if broken_level is not None:
            buf = 0.0
            if atr is not None and atr > 0:
                buf = self.disp_level_buffer_atr * atr

            if direction == "bullish":
                if c <= (float(broken_level) + buf):
                    return False
            else:
                if c >= (float(broken_level) - buf):
                    return False

        # FVG şartı (opsiyonel)
        if self.disp_require_fvg:
            prev2 = df.iloc[-3]
            h2 = float(prev2["high"])
            l2 = float(prev2["low"])

            if direction == "bullish":
                # bullish FVG: high[i-2] < low[i]
                if not (h2 < l):
                    return False
            else:
                # bearish FVG: low[i-2] > high[i]
                if not (l2 > h):
                    return False

        return True

    def _passes_internal_swing_level_gate(
        self,
        symbol: str,
        structure_type: str,
        direction: str,
        trend_state: TrendState,
    ) -> bool:
        """
        LuxAlgo internal confluence filtresi:
        - Bullish kırılımda internal high, swing high ile aynı olmamalı.
        - Bearish kırılımda internal low, swing low ile aynı olmamalı.
        Not: Swing seviyesi henüz oluşmadıysa filtre uygulanmaz.
        """
        if str(structure_type or "").upper() != "INTERNAL":
            return True

        swing_state = self.swing_trend_states.get(symbol)
        if swing_state is None:
            return True

        direction_norm = str(direction or "").lower()
        if direction_norm == "bullish":
            internal_level = float(getattr(trend_state, "swing_high_level", 0.0) or 0.0)
            swing_level = float(getattr(swing_state, "swing_high_level", 0.0) or 0.0)
        elif direction_norm == "bearish":
            internal_level = float(getattr(trend_state, "swing_low_level", 0.0) or 0.0)
            swing_level = float(getattr(swing_state, "swing_low_level", 0.0) or 0.0)
        else:
            return True

        if internal_level <= 0:
            return False
        if swing_level <= 0:
            return True

        return not self._price_match(internal_level, swing_level)

    def _internal_breakout_confluence_fields(
        self,
        df: pd.DataFrame,
        structure_type: str,
        direction: str,
        bar_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        LuxAlgo internal confluence filtresinin mum-yapısı alanlarını üretir.
        Export edilen Pine mantığına göre:
        - bullish breakout: üst wick alt wick'ten büyük olmalı
        - bearish breakout: üst wick alt wick'ten küçük olmalı
        """
        fields: Dict[str, Any] = {
            "confluence_pass": True,
            "confluence_fail": False,
            "upper_wick": None,
            "lower_wick": None,
        }
        if str(structure_type or "").upper() != "INTERNAL":
            return fields
        if df is None or len(df) < 1:
            if self.internal_confluence_filter_enabled:
                fields["confluence_pass"] = False
                fields["confluence_fail"] = True
            return fields

        try:
            target_index = len(df) - 1 if bar_index is None else int(bar_index)
            if target_index < 0 or target_index >= len(df):
                if self.internal_confluence_filter_enabled:
                    fields["confluence_pass"] = False
                    fields["confluence_fail"] = True
                return fields
            event_bar = df.iloc[target_index]
            high = float(event_bar["high"])
            low = float(event_bar["low"])
            open_price = float(event_bar["open"])
            close = float(event_bar["close"])
        except (TypeError, ValueError, KeyError):
            if self.internal_confluence_filter_enabled:
                fields["confluence_pass"] = False
                fields["confluence_fail"] = True
            return fields

        upper_wick = high - max(close, open_price)
        lower_wick = min(close, open_price) - low
        direction_norm = str(direction or "").strip().lower()
        fields["upper_wick"] = upper_wick
        fields["lower_wick"] = lower_wick

        if direction_norm == "bullish":
            raw_pass = upper_wick > lower_wick
        elif direction_norm == "bearish":
            raw_pass = upper_wick < lower_wick
        else:
            raw_pass = True

        fields["confluence_pass"] = (
            True if not self.internal_confluence_filter_enabled else raw_pass
        )
        fields["confluence_fail"] = (
            bool(self.internal_confluence_filter_enabled) and not raw_pass
        )
        return fields

    def _passes_internal_breakout_confluence_gate(
        self,
        df: pd.DataFrame,
        structure_type: str,
        direction: str,
        bar_index: Optional[int] = None,
    ) -> bool:
        """Internal confluence gate sonucunu döndürür."""
        fields = self._internal_breakout_confluence_fields(
            df=df,
            structure_type=structure_type,
            direction=direction,
            bar_index=bar_index,
        )
        return bool(fields.get("confluence_pass", True))

    def _build_internal_confluence_reject_event(
        self,
        *,
        event_type: str,
        direction: str,
        broken_level: float,
        bar_index: int,
        timestamp: Any,
        pivot_type: str,
        pivot_timestamp: Any,
        trend_state: TrendState,
        structure_type: str,
        confluence_fields: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Confluence filtresine takılan internal kırılımı ledger event'i olarak üretir."""
        pivot_class = "BREAK_HIGH" if direction == "bullish" else "BREAK_LOW"
        event: Dict[str, Any] = {
            "type": event_type,
            "direction": direction,
            "pivot": {
                "price": broken_level,
                "type": pivot_type,
                "timestamp": pivot_timestamp,
            },
            "pivot_class": pivot_class,
            "broken_level": broken_level,
            "timestamp": timestamp if timestamp else utcnow(),
            "price": broken_level,
            "bar_index": bar_index,
            "has_displacement": False,
            "swing_sequence": list(trend_state.last_swing_sequence),
            "structure_type": structure_type,
            "analyzer_status": "rejected_internal_confluence",
            "analyzer_reason": "internal_confluence_filter",
            "lifecycle_status": "rejected_internal_confluence",
        }
        if event_type == "MSS":
            event["previous_trend"] = trend_state.current_trend
            event["broken_structure"] = (
                "LH-LL" if direction == "bullish" else "HH-HL"
            )
        else:
            event["current_trend"] = trend_state.current_trend
        event.update(confluence_fields)
        return event

    def _is_internal_mss_opposite_bos_gate_active(self) -> bool:
        """
        Internal MSS opposite BOS gate kapsamını belirler.
        Veri kontratı:
        - Internal MSS trade açıksa gate aktif olur.
        """
        if not self.internal_mss_require_opposite_bos:
            return False

        return bool(self.internal_mss_enabled)

    @staticmethod
    def _price_match(left: Optional[float], right: Optional[float]) -> bool:
        """Fiyat eşitliğini küçük nümerik tolerans ile kontrol eder."""
        if left is None or right is None:
            return True
        base = max(abs(float(left)), abs(float(right)), 1.0)
        eps = base * 1e-8
        return abs(float(left) - float(right)) <= eps

    def _find_first_crossover_cached(
        self,
        df: pd.DataFrame,
        level: float,
        pivot_bar_index: int,
        last_checked_idx: int,
        direction: str  # 'bullish' (crossover) veya 'bearish' (crossunder)
    ) -> Dict:
        """
        Pivot'tan itibaren ilk crossover/crossunder barını bulur (cache destekli).
        
        GÜNCELLEME: Artık breakout_mode ve breakout_buffer_pct config parametrelerini kullanır.
        - mode='close': Kapanış fiyatı ile kırılım teyidi (LuxAlgo uyumlu - varsayılan)
        - mode='intrabar': High/Low ile anlık kırılım (erken sinyal)
        
        Performans optimizasyonu: Sadece last_checked_idx'ten sonraki barları tarar.
        
        Args:
            df: OHLC DataFrame
            level: Kırılım seviyesi (swing high veya swing low)
            pivot_bar_index: Pivot'un bar index'i
            last_checked_idx: Son kontrol edilen bar index'i (cache)
            direction: 'bullish' (close > level) veya 'bearish' (close < level)
        
        Returns:
            Dict with 'last_checked_idx' (always), and optionally 'bar_index', 'timestamp', 'close', 'prev_close'
        """
        # Geçersiz pivot - cache güncelleme yok
        if pivot_bar_index < 0 or len(df) < 2:
            return {'last_checked_idx': last_checked_idx}
        
        # Config'den breakout mode ve buffer al
        mode = getattr(self, 'breakout_mode', 'close')
        buffer_pct = getattr(self, 'breakout_buffer_pct', 0.0)
        
        # Buffer uygula
        if direction == 'bullish':
            # Bullish kırılım: seviyeyi biraz yukarı kaydır (daha zor kırılım)
            adjusted_level = level * (1 + buffer_pct)
        else:
            # Bearish kırılım: seviyeyi biraz aşağı kaydır (daha zor kırılım)
            adjusted_level = level * (1 - buffer_pct)
        
        # Başlangıç index'i belirle:
        # - Pivot'tan sonra başla (pivot_bar_index + 1)
        # - Ama daha önce kontrol edilmişse, son kontrol edilen yerden devam et
        start_idx = max(1, pivot_bar_index + 1, last_checked_idx + 1)
        
        # Zaten tüm barlar kontrol edilmişse - cache'i güncelle ve dön
        if start_idx >= len(df):
            return {'last_checked_idx': len(df) - 1}
        
        for i in range(start_idx, len(df)):
            prev_close = float(df.iloc[i - 1]['close'])
            curr_close = float(df.iloc[i]['close'])
            
            if mode == 'intrabar':
                # Intrabar mode: high/low ile anlık kırılım
                curr_high = float(df.iloc[i]['high'])
                curr_low = float(df.iloc[i]['low'])
                
                if direction == 'bullish':
                    # Bullish intrabar: prev_close <= level AND curr_high > level
                    # Önceki mum seviyenin altındaysa ve şu anki mum high ile kırdıysa
                    if prev_close <= adjusted_level and curr_high > adjusted_level:
                        return {
                            'bar_index': i,
                            'timestamp': df.iloc[i].name if hasattr(df.iloc[i], 'name') else None,
                            'close': curr_close,
                            'prev_close': prev_close,
                            'breakout_price': curr_high,  # Kırılım high'da oldu
                            'last_checked_idx': i
                        }
                else:  # bearish
                    # Bearish intrabar: prev_close >= level AND curr_low < level
                    if prev_close >= adjusted_level and curr_low < adjusted_level:
                        return {
                            'bar_index': i,
                            'timestamp': df.iloc[i].name if hasattr(df.iloc[i], 'name') else None,
                            'close': curr_close,
                            'prev_close': prev_close,
                            'breakout_price': curr_low,  # Kırılım low'da oldu
                            'last_checked_idx': i
                        }
            else:
                # Close mode: kapanış fiyatı ile kırılım teyidi (LuxAlgo uyumlu - varsayılan)
                if direction == 'bullish':
                    # Crossover: prev <= level AND curr > level
                    if prev_close <= adjusted_level and curr_close > adjusted_level:
                        return {
                            'bar_index': i,
                            'timestamp': df.iloc[i].name if hasattr(df.iloc[i], 'name') else None,
                            'close': curr_close,
                            'prev_close': prev_close,
                            'last_checked_idx': i  # Bulduğumuz bar'a kadar kontrol edildi
                        }
                else:  # bearish
                    # Crossunder: prev >= level AND curr < level
                    if prev_close >= adjusted_level and curr_close < adjusted_level:
                        return {
                            'bar_index': i,
                            'timestamp': df.iloc[i].name if hasattr(df.iloc[i], 'name') else None,
                            'close': curr_close,
                            'prev_close': prev_close,
                            'last_checked_idx': i  # Bulduğumuz bar'a kadar kontrol edildi
                        }
        
        # Breakout bulunamadı - tüm barlar kontrol edildi
        return {'last_checked_idx': len(df) - 1}

    def _build_mss_stop_context(self, df: pd.DataFrame, event_bar_index: int) -> Dict[str, Optional[float]]:
        """
        MSS stop ve displacement raporu için event mum metadata'sını üretir.
        """
        if df is None or event_bar_index < 0 or event_bar_index >= len(df):
            return {
                "stop_anchor_high": None,
                "stop_anchor_low": None,
                "atr_value": None,
                "event_candle_range": None,
                "event_candle_range_pct": None,
                "event_volume_ratio": None,
            }

        try:
            event_bar = df.iloc[event_bar_index]
            stop_anchor_high = float(event_bar["high"])
            stop_anchor_low = float(event_bar["low"])
            event_close = float(event_bar["close"])
        except (TypeError, ValueError, KeyError):
            return {
                "stop_anchor_high": None,
                "stop_anchor_low": None,
                "atr_value": None,
                "event_candle_range": None,
                "event_candle_range_pct": None,
                "event_volume_ratio": None,
            }

        event_candle_range = stop_anchor_high - stop_anchor_low
        event_candle_range_pct = None
        if event_close > 0 and event_candle_range > 0:
            event_candle_range_pct = (event_candle_range / event_close) * 100.0

        atr_value = None
        if "atr" in df.columns:
            raw_atr = df.iloc[event_bar_index].get("atr", None)
            if pd.notna(raw_atr):
                atr_value = _optional_float(raw_atr)

        if atr_value is None or atr_value <= 0:
            try:
                atr_value = float(
                    self._calculate_atr(
                        df,
                        period=self.mss_stop_atr_period,
                        end_idx=event_bar_index,
                    )
                )
            except Exception:
                atr_value = None

        event_volume_ratio: Optional[float] = None
        if "volume" in df.columns:
            try:
                event_volume = float(event_bar["volume"])
                start_idx = max(0, event_bar_index - 19)
                volume_window = _as_series(
                    pd.to_numeric(
                        _as_series(df.iloc[start_idx:event_bar_index + 1]["volume"]),
                        errors="coerce",
                    )
                ).dropna()
                rolling_avg = float(volume_window.mean()) if not volume_window.empty else 0.0
                if event_volume > 0 and rolling_avg > 0:
                    event_volume_ratio = event_volume / rolling_avg
            except Exception:
                event_volume_ratio = None

        return {
            "stop_anchor_high": stop_anchor_high,
            "stop_anchor_low": stop_anchor_low,
            "atr_value": atr_value if atr_value and atr_value > 0 else None,
            "event_candle_range": event_candle_range if event_candle_range > 0 else None,
            "event_candle_range_pct": (
                event_candle_range_pct
                if event_candle_range_pct is not None and event_candle_range_pct > 0
                else None
            ),
            "event_volume_ratio": (
                event_volume_ratio
                if event_volume_ratio is not None and event_volume_ratio > 0
                else None
            ),
        }

    def _detect_mss_choch(
        self,
        symbol: str,
        pivots: List[Dict],
        df: pd.DataFrame,
        trend_state: TrendState,
        structure_type: str = 'SWING'
    ) -> Optional[Dict]:
        """
        MSS/CHoCH tespiti (LuxAlgo uyumlu - Crossover Bazlı)
        
        LuxAlgo Pine Script mantığı:
        ```pinescript
        if ta.crossover(close, p_ivot.currentLevel) and not p_ivot.crossed
            tag = t_rend.bias == BEARISH ? CHOCH : BOS
            p_ivot.crossed := true
            t_rend.bias := BULLISH
        ```
        
        MSS/CHoCH = Trend DEĞİŞİMİ:
        - Bearish trendde swing HIGH kırılırsa → BULLISH MSS (trend değişiyor)
        - Bullish trendde swing LOW kırılırsa → BEARISH MSS (trend değişiyor)
        
        ÖNEMLİ: Pivot'tan itibaren ilk crossover barını bul (LuxAlgo uyumlu)
        
        Args:
            structure_type: 'INTERNAL' veya 'SWING'
        """
        if len(pivots) < 2 or len(df) < 1:
            return None
        
        seq = trend_state.last_swing_sequence

        def _passes_internal_opposite_bos_gate(mss_direction: str, mss_bar_index: int) -> bool:
            """Mevcut momentum modelinde zıt BOS önkoşulu trade filtresi değildir."""
            return True
        
        # LuxAlgo Uyumlu: undefined trend durumunda ilk kırılım CHoCH/MSS olarak işlenir
        # ve trend belirlenir. BOS sadece mevcut trend yönünde olabilir.
        
        # BULLISH MSS: Bearish trendde VEYA undefined trendde swing HIGH kırılması
        # LuxAlgo: ta.crossover(close, swingHigh.currentLevel) and not swingHigh.crossed
        if (
            trend_state.current_trend in ['bearish', 'undefined']
            and trend_state.swing_high_level > 0
            and not trend_state.swing_high_crossed
            and self._passes_internal_swing_level_gate(
                symbol=symbol,
                structure_type=structure_type,
                direction='bullish',
                trend_state=trend_state,
            )
        ):
            
            # Pivot'tan itibaren ilk crossover barını bul (cache destekli)
            crossover_info = self._find_first_crossover_cached(
                df=df,
                level=trend_state.swing_high_level,
                pivot_bar_index=trend_state.swing_high_bar_index,
                last_checked_idx=trend_state.last_checked_high_idx,
                direction='bullish'
            )
            
            # Cache'i her zaman güncelle
            trend_state.last_checked_high_idx = crossover_info['last_checked_idx']
            
            # Crossover bulundu mu?
            if 'bar_index' in crossover_info:
                crossover_bar_index = crossover_info['bar_index']
                if not _passes_internal_opposite_bos_gate('bullish', crossover_bar_index):
                    return None
                confluence_fields = self._internal_breakout_confluence_fields(
                    df=df,
                    structure_type=structure_type,
                    direction='bullish',
                    bar_index=crossover_bar_index,
                )
                if confluence_fields["confluence_fail"]:
                    logger.debug(
                        f"[{symbol}] {structure_type} bullish MSS confluence filtresine takıldı "
                        f"(bar={crossover_bar_index})"
                    )
                    return self._build_internal_confluence_reject_event(
                        event_type="MSS",
                        direction="bullish",
                        broken_level=trend_state.swing_high_level,
                        bar_index=crossover_bar_index,
                        timestamp=crossover_info.get("timestamp"),
                        pivot_type="high",
                        pivot_timestamp=trend_state.swing_high_bar_time,
                        trend_state=trend_state,
                        structure_type=structure_type,
                        confluence_fields=confluence_fields,
                    )
                else:
                    crossover_timestamp = crossover_info['timestamp']
                    crossover_close = crossover_info['close']
                    prev_close = crossover_info['prev_close']
                    
                    # Displacement kontrolü (crossover barında)
                    has_displacement = self._check_displacement(
                        self._slice_dataframe(df, crossover_bar_index + 1),
                        'bullish',
                        broken_level=trend_state.swing_high_level,
                    )
                    stop_context = self._build_mss_stop_context(df, crossover_bar_index)
                    
                    # Kırılan pivot bilgisi
                    broken_pivot = {
                        'price': trend_state.swing_high_level,
                        'type': 'high',
                        'timestamp': trend_state.swing_high_bar_time,
                    }
                    
                    event = {
                        'type': 'MSS',
                        'direction': 'bullish',
                        'pivot': broken_pivot,
                        'pivot_class': 'BREAK_HIGH',
                        'broken_structure': 'LH-LL',
                        'broken_level': trend_state.swing_high_level,
                        'timestamp': crossover_timestamp if crossover_timestamp else utcnow(),
                        'price': trend_state.swing_high_level,
                        'bar_index': crossover_bar_index,
                        'has_displacement': has_displacement,
                        'previous_trend': trend_state.current_trend,
                        'swing_sequence': list(seq),
                        'structure_type': structure_type,
                        'stop_anchor_high': stop_context.get('stop_anchor_high'),
                        'stop_anchor_low': stop_context.get('stop_anchor_low'),
                        'atr_value': stop_context.get('atr_value'),
                        'event_candle_range': stop_context.get('event_candle_range'),
                        'event_candle_range_pct': stop_context.get('event_candle_range_pct'),
                        'event_volume_ratio': stop_context.get('event_volume_ratio'),
                    }
                    event.update(confluence_fields)
                    
                    # Crossed flag'i set et (tekrar tetiklemeyi önle)
                    trend_state.swing_high_crossed = True
                    
                    # LuxAlgo uyumlu: MSS sonrası trend değişir
                    trend_state.current_trend = 'bullish'
                    
                    logger.info(
                        f"[{symbol}] 🔄 {structure_type} BULLISH MSS: Crossover @ {trend_state.swing_high_level:.6f} "
                        f"(bar={crossover_bar_index}, prev={prev_close:.6f}, curr={crossover_close:.6f}, Displacement: {has_displacement})"
                    )

                    return event
        
        # BEARISH MSS: Bullish trendde VEYA undefined trendde swing LOW kırılması
        # LuxAlgo: ta.crossunder(close, swingLow.currentLevel) and not swingLow.crossed
        if (
            trend_state.current_trend in ['bullish', 'undefined']
            and trend_state.swing_low_level > 0
            and not trend_state.swing_low_crossed
            and self._passes_internal_swing_level_gate(
                symbol=symbol,
                structure_type=structure_type,
                direction='bearish',
                trend_state=trend_state,
            )
        ):
            
            # Pivot'tan itibaren ilk crossunder barını bul (cache destekli)
            crossunder_info = self._find_first_crossover_cached(
                df=df,
                level=trend_state.swing_low_level,
                pivot_bar_index=trend_state.swing_low_bar_index,
                last_checked_idx=trend_state.last_checked_low_idx,
                direction='bearish'
            )
            
            # Cache'i her zaman güncelle
            trend_state.last_checked_low_idx = crossunder_info['last_checked_idx']
            
            # Crossunder bulundu mu?
            if 'bar_index' in crossunder_info:
                crossunder_bar_index = crossunder_info['bar_index']
                if not _passes_internal_opposite_bos_gate('bearish', crossunder_bar_index):
                    return None
                confluence_fields = self._internal_breakout_confluence_fields(
                    df=df,
                    structure_type=structure_type,
                    direction='bearish',
                    bar_index=crossunder_bar_index,
                )
                if confluence_fields["confluence_fail"]:
                    logger.debug(
                        f"[{symbol}] {structure_type} bearish MSS confluence filtresine takıldı "
                        f"(bar={crossunder_bar_index})"
                    )
                    return self._build_internal_confluence_reject_event(
                        event_type="MSS",
                        direction="bearish",
                        broken_level=trend_state.swing_low_level,
                        bar_index=crossunder_bar_index,
                        timestamp=crossunder_info.get("timestamp"),
                        pivot_type="low",
                        pivot_timestamp=trend_state.swing_low_bar_time,
                        trend_state=trend_state,
                        structure_type=structure_type,
                        confluence_fields=confluence_fields,
                    )
                else:
                    crossunder_timestamp = crossunder_info['timestamp']
                    crossunder_close = crossunder_info['close']
                    prev_close = crossunder_info['prev_close']
                    
                    # Displacement kontrolü (crossunder barında)
                    has_displacement = self._check_displacement(
                        self._slice_dataframe(df, crossunder_bar_index + 1),
                        'bearish',
                        broken_level=trend_state.swing_low_level,
                    )
                    stop_context = self._build_mss_stop_context(df, crossunder_bar_index)
                    
                    # Kırılan pivot bilgisi
                    broken_pivot = {
                        'price': trend_state.swing_low_level,
                        'type': 'low',
                        'timestamp': trend_state.swing_low_bar_time,
                    }
                    
                    event = {
                        'type': 'MSS',
                        'direction': 'bearish',
                        'pivot': broken_pivot,
                        'pivot_class': 'BREAK_LOW',
                        'broken_structure': 'HH-HL',
                        'broken_level': trend_state.swing_low_level,
                        'timestamp': crossunder_timestamp if crossunder_timestamp else utcnow(),
                        'price': trend_state.swing_low_level,
                        'bar_index': crossunder_bar_index,
                        'has_displacement': has_displacement,
                        'previous_trend': trend_state.current_trend,
                        'swing_sequence': list(seq),
                        'structure_type': structure_type,
                        'stop_anchor_high': stop_context.get('stop_anchor_high'),
                        'stop_anchor_low': stop_context.get('stop_anchor_low'),
                        'atr_value': stop_context.get('atr_value'),
                        'event_candle_range': stop_context.get('event_candle_range'),
                        'event_candle_range_pct': stop_context.get('event_candle_range_pct'),
                        'event_volume_ratio': stop_context.get('event_volume_ratio'),
                    }
                    event.update(confluence_fields)
                    
                    # Crossed flag'i set et (tekrar tetiklemeyi önle)
                    trend_state.swing_low_crossed = True
                    
                    # LuxAlgo uyumlu: MSS sonrası trend değişir
                    trend_state.current_trend = 'bearish'
                    
                    logger.info(
                        f"[{symbol}] 🔄 {structure_type} BEARISH MSS: Crossunder @ {trend_state.swing_low_level:.6f} "
                        f"(bar={crossunder_bar_index}, prev={prev_close:.6f}, curr={crossunder_close:.6f}, Displacement: {has_displacement})"
                    )

                    return event
        
        return None

    def _detect_bos(
        self,
        symbol: str,
        pivots: List[Dict],
        df: pd.DataFrame,
        trend_state: TrendState,
        structure_type: str = 'SWING'
    ) -> Optional[Dict]:
        """
        BOS (Break of Structure) tespiti (LuxAlgo uyumlu - Crossover Bazlı)
        
        LuxAlgo Pine Script mantığı:
        ```pinescript
        if ta.crossover(close, p_ivot.currentLevel) and not p_ivot.crossed
            tag = t_rend.bias == BEARISH ? CHOCH : BOS
            p_ivot.crossed := true
            t_rend.bias := BULLISH
        ```
        
        BOS = Trend DEVAMI:
        - Bullish trendde swing HIGH kırılırsa → BULLISH BOS (trend devam)
        - Bearish trendde swing LOW kırılırsa → BEARISH BOS (trend devam)
        
        ÖNEMLİ: Pivot'tan itibaren ilk crossover barını bul (LuxAlgo uyumlu)
        """
        if len(pivots) < 2 or len(df) < 1:
            return None
        
        seq = trend_state.last_swing_sequence
        
        # BULLISH BOS: Bullish trendde swing HIGH kırılması (trend devam)
        # LuxAlgo: ta.crossover(close, swingHigh.currentLevel) and not swingHigh.crossed
        if (
            trend_state.current_trend == 'bullish'
            and trend_state.swing_high_level > 0
            and not trend_state.swing_high_crossed
            and self._passes_internal_swing_level_gate(
                symbol=symbol,
                structure_type=structure_type,
                direction='bullish',
                trend_state=trend_state,
            )
        ):
            
            # Pivot'tan itibaren ilk crossover barını bul (cache destekli)
            crossover_info = self._find_first_crossover_cached(
                df=df,
                level=trend_state.swing_high_level,
                pivot_bar_index=trend_state.swing_high_bar_index,
                last_checked_idx=trend_state.last_checked_high_idx,
                direction='bullish'
            )
            
            # Cache'i her zaman güncelle
            trend_state.last_checked_high_idx = crossover_info['last_checked_idx']
            
            # Crossover bulundu mu?
            if 'bar_index' in crossover_info:
                crossover_bar_index = crossover_info['bar_index']
                confluence_fields = self._internal_breakout_confluence_fields(
                    df=df,
                    structure_type=structure_type,
                    direction='bullish',
                    bar_index=crossover_bar_index,
                )
                if confluence_fields["confluence_fail"]:
                    logger.debug(
                        f"[{symbol}] {structure_type} bullish BOS confluence filtresine takıldı "
                        f"(bar={crossover_bar_index})"
                    )
                    return self._build_internal_confluence_reject_event(
                        event_type="BOS",
                        direction="bullish",
                        broken_level=trend_state.swing_high_level,
                        bar_index=crossover_bar_index,
                        timestamp=crossover_info.get("timestamp"),
                        pivot_type="high",
                        pivot_timestamp=trend_state.swing_high_bar_time,
                        trend_state=trend_state,
                        structure_type=structure_type,
                        confluence_fields=confluence_fields,
                    )
                else:
                    crossover_timestamp = crossover_info['timestamp']
                    crossover_close = crossover_info['close']
                    prev_close = crossover_info['prev_close']
                    
                    has_displacement = self._check_displacement(
                        self._slice_dataframe(df, crossover_bar_index + 1),
                        'bullish',
                        broken_level=trend_state.swing_high_level,
                    )
                    stop_context = self._build_mss_stop_context(df, crossover_bar_index)
                    
                    broken_pivot = {
                        'price': trend_state.swing_high_level,
                        'type': 'high',
                        'timestamp': trend_state.swing_high_bar_time,
                    }
                    
                    event = {
                        'type': 'BOS',
                        'direction': 'bullish',
                        'pivot': broken_pivot,
                        'pivot_class': 'BREAK_HIGH',
                        'broken_level': trend_state.swing_high_level,
                        'timestamp': crossover_timestamp if crossover_timestamp else utcnow(),
                        'price': trend_state.swing_high_level,
                        'bar_index': crossover_bar_index,
                        'has_displacement': has_displacement,
                        'current_trend': trend_state.current_trend,
                        'swing_sequence': list(seq),
                        'structure_type': structure_type,
                        'stop_anchor_high': stop_context.get('stop_anchor_high'),
                        'stop_anchor_low': stop_context.get('stop_anchor_low'),
                        'atr_value': stop_context.get('atr_value'),
                        'event_candle_range': stop_context.get('event_candle_range'),
                        'event_candle_range_pct': stop_context.get('event_candle_range_pct'),
                        'event_volume_ratio': stop_context.get('event_volume_ratio'),
                    }
                    event.update(confluence_fields)
                    trend_state.last_bos_event = event
                    
                    trend_state.swing_high_crossed = True
                    
                    logger.info(
                        f"[{symbol}] 📈 {structure_type} BULLISH BOS: Crossover @ {trend_state.swing_high_level:.6f} "
                        f"(bar={crossover_bar_index}, prev={prev_close:.6f}, curr={crossover_close:.6f})"
                    )

                    return event
        
        # BEARISH BOS: Bearish trendde swing LOW kırılması (trend devam)
        # LuxAlgo: ta.crossunder(close, swingLow.currentLevel) and not swingLow.crossed
        if (
            trend_state.current_trend == 'bearish'
            and trend_state.swing_low_level > 0
            and not trend_state.swing_low_crossed
            and self._passes_internal_swing_level_gate(
                symbol=symbol,
                structure_type=structure_type,
                direction='bearish',
                trend_state=trend_state,
            )
        ):
            
            # Pivot'tan itibaren ilk crossunder barını bul (cache destekli)
            crossunder_info = self._find_first_crossover_cached(
                df=df,
                level=trend_state.swing_low_level,
                pivot_bar_index=trend_state.swing_low_bar_index,
                last_checked_idx=trend_state.last_checked_low_idx,
                direction='bearish'
            )
            
            # Cache'i her zaman güncelle
            trend_state.last_checked_low_idx = crossunder_info['last_checked_idx']
            
            # Crossunder bulundu mu?
            if 'bar_index' in crossunder_info:
                crossunder_bar_index = crossunder_info['bar_index']
                confluence_fields = self._internal_breakout_confluence_fields(
                    df=df,
                    structure_type=structure_type,
                    direction='bearish',
                    bar_index=crossunder_bar_index,
                )
                if confluence_fields["confluence_fail"]:
                    logger.debug(
                        f"[{symbol}] {structure_type} bearish BOS confluence filtresine takıldı "
                        f"(bar={crossunder_bar_index})"
                    )
                    return self._build_internal_confluence_reject_event(
                        event_type="BOS",
                        direction="bearish",
                        broken_level=trend_state.swing_low_level,
                        bar_index=crossunder_bar_index,
                        timestamp=crossunder_info.get("timestamp"),
                        pivot_type="low",
                        pivot_timestamp=trend_state.swing_low_bar_time,
                        trend_state=trend_state,
                        structure_type=structure_type,
                        confluence_fields=confluence_fields,
                    )
                else:
                    crossunder_timestamp = crossunder_info['timestamp']
                    crossunder_close = crossunder_info['close']
                    prev_close = crossunder_info['prev_close']
                    
                    has_displacement = self._check_displacement(
                        self._slice_dataframe(df, crossunder_bar_index + 1),
                        'bearish',
                        broken_level=trend_state.swing_low_level,
                    )
                    stop_context = self._build_mss_stop_context(df, crossunder_bar_index)
                    
                    broken_pivot = {
                        'price': trend_state.swing_low_level,
                        'type': 'low',
                        'timestamp': trend_state.swing_low_bar_time,
                    }
                    
                    event = {
                        'type': 'BOS',
                        'direction': 'bearish',
                        'pivot': broken_pivot,
                        'pivot_class': 'BREAK_LOW',
                        'broken_level': trend_state.swing_low_level,
                        'timestamp': crossunder_timestamp if crossunder_timestamp else utcnow(),
                        'price': trend_state.swing_low_level,
                        'bar_index': crossunder_bar_index,
                        'has_displacement': has_displacement,
                        'current_trend': trend_state.current_trend,
                        'swing_sequence': list(seq),
                        'structure_type': structure_type,
                        'stop_anchor_high': stop_context.get('stop_anchor_high'),
                        'stop_anchor_low': stop_context.get('stop_anchor_low'),
                        'atr_value': stop_context.get('atr_value'),
                        'event_candle_range': stop_context.get('event_candle_range'),
                        'event_candle_range_pct': stop_context.get('event_candle_range_pct'),
                        'event_volume_ratio': stop_context.get('event_volume_ratio'),
                    }
                    event.update(confluence_fields)
                    trend_state.last_bos_event = event
                    
                    trend_state.swing_low_crossed = True
                    
                    logger.info(
                        f"[{symbol}] 📉 {structure_type} BEARISH BOS: Crossunder @ {trend_state.swing_low_level:.6f} "
                        f"(bar={crossunder_bar_index}, prev={prev_close:.6f}, curr={crossunder_close:.6f})"
                    )

                    return event
        
        return None

    # REMOVED: _check_pending_setup() - Artık momentum entry kullanılıyor, pullback bekleme yok

    def _create_momentum_signal(
        self,
        symbol: str,
        timeframe: str,
        event: Dict,
        event_type: str,  # 'MSS' veya 'BOS'
        structure_type: str,  # 'INTERNAL' veya 'SWING'
        pivot_high: float,
        pivot_low: float,
        df_len: int,
        entry_buffer_pct: float,
        stop_pct: Optional[float] = None,  # None ise pivot bazlı stop
        stop_mode: str = 'mss_event_candle',
        breakout_quality: Optional[BreakoutQuality] = None,
        confirmation_status: Optional[str] = None,
        confirmation_bars_waited: Optional[int] = None,
        entry_timestamp: Optional[Any] = None,
        entry_bar_index: Optional[int] = None,
        freshness_fields: Optional[Dict[str, Any]] = None,
        effective_entry_timeout_bars: Optional[int] = None,
        limit_retest_guard_reason: Optional[str] = None,
    ) -> Optional[SMCSignalModel]:
        """
        MSS/BOS momentum entry sinyali oluşturur.
        """
        self._last_signal_build_reject_reason = None
        normalized_event_type = str(event_type or "").upper()
        if normalized_event_type not in {"MSS", "BOS"}:
            self._last_signal_build_reject_reason = "unsupported_event_type"
            return None

        event_bar_index = event.get('bar_index', df_len - 1)
        event_timestamp = event['timestamp']
        signal_entry_bar_index = int(entry_bar_index) if entry_bar_index is not None else df_len - 1
        signal_entry_timestamp = entry_timestamp if entry_timestamp is not None else event_timestamp
        event_direction = event['direction']
        broken_level = event.get('broken_level', event.get('price', 0))
        stop_anchor_high = event.get('stop_anchor_high')
        stop_anchor_low = event.get('stop_anchor_low')
        atr_value = event.get('atr_value')
        event_candle_range = event.get('event_candle_range')
        event_candle_range_pct = event.get('event_candle_range_pct')
        event_volume_ratio = event.get('event_volume_ratio')
        weak_strong_context = self._weak_strong_context(
            event=event,
            pivot_high=pivot_high,
            pivot_low=pivot_low,
        )
        structure_bias = weak_strong_context.get('structure_bias')
        weak_level_type = weak_strong_context.get('weak_level_type')
        weak_level = weak_strong_context.get('weak_level')
        strong_level_type = weak_strong_context.get('strong_level_type')
        strong_level = weak_strong_context.get('strong_level')
        event_level_role = weak_strong_context.get('event_level_role')
        event_broke = weak_strong_context.get('event_broke')
        event_trade_role = weak_strong_context.get('event_trade_role')
        freshness_fields = freshness_fields or {}
        bars_waited = int(
            freshness_fields.get(
                'effective_bars_waited',
                (df_len - 1) - event_bar_index,
            )
        )
        bars_waited_index = int(
            freshness_fields.get(
                'bars_waited_index',
                (df_len - 1) - event_bar_index,
            )
        )
        bars_waited_time = freshness_fields.get('bars_waited_time')
        effective_bars_waited = int(freshness_fields.get('effective_bars_waited', bars_waited))
        latest_closed_timestamp = freshness_fields.get('latest_closed_timestamp')

        base_entry_buffer_pct = float(entry_buffer_pct)
        displacement_entry_applied = bool(
            self.mss_displacement_aggressive_entry_enabled
            and event.get('has_displacement', False)
            and bars_waited <= self.mss_signal_max_age_bars
        )
        effective_entry_buffer_pct = base_entry_buffer_pct
        if displacement_entry_applied:
            effective_entry_buffer_pct = (
                base_entry_buffer_pct * self.mss_displacement_entry_buffer_mult
            )

        if event_direction == 'bullish':
            # LONG: Backtest fill kabul bandını canlı maker cap'ine taşı.
            base_entry_price = self._entry_cap_price(
                broken_level=broken_level,
                direction="long",
                entry_buffer_pct=base_entry_buffer_pct,
                touch_tolerance_pct=self.entry_touch_tolerance_pct,
            )
            entry_price = self._entry_cap_price(
                broken_level=broken_level,
                direction="long",
                entry_buffer_pct=effective_entry_buffer_pct,
                touch_tolerance_pct=self.entry_touch_tolerance_pct,
            )
            signal_direction = 'long'
            pattern_level = float(stop_anchor_low) if stop_anchor_low is not None else pivot_low
        else:
            # SHORT: Backtest fill kabul bandını canlı maker cap'ine taşı.
            base_entry_price = self._entry_cap_price(
                broken_level=broken_level,
                direction="short",
                entry_buffer_pct=base_entry_buffer_pct,
                touch_tolerance_pct=self.entry_touch_tolerance_pct,
            )
            entry_price = self._entry_cap_price(
                broken_level=broken_level,
                direction="short",
                entry_buffer_pct=effective_entry_buffer_pct,
                touch_tolerance_pct=self.entry_touch_tolerance_pct,
            )
            signal_direction = 'short'
            pattern_level = float(stop_anchor_high) if stop_anchor_high is not None else pivot_high

        stop_details = resolve_mss_stop_details(
            entry_price=float(entry_price),
            direction=signal_direction,
            stop_anchor_high=stop_anchor_high,
            stop_anchor_low=stop_anchor_low,
            atr_value=atr_value,
            stop_floor_mode="atr",
            stop_floor_atr_mult=self.mss_stop_atr_mult,
            event_candle_range=event_candle_range,
            stop_floor_range_cap_mult=self.mss_stop_atr_range_cap_mult,
        )
        stop_loss = (
            float(stop_details['stop_level'])
            if stop_details and stop_details.get('stop_level') is not None
            else None
        )
        if stop_loss is None:
            self._last_signal_build_reject_reason = "stop_level_unavailable"
            logger.warning(f"[{symbol}] Momentum stop seviyesi üretilemedi, sinyal atlandı.")
            return None

        wick_stop = None
        if signal_direction == 'long' and stop_anchor_low is not None:
            wick_stop = float(stop_anchor_low)
        elif signal_direction == 'short' and stop_anchor_high is not None:
            wick_stop = float(stop_anchor_high)

        effective_floor_distance = (
            float(stop_details['effective_atr_floor_distance'])
            if stop_details and stop_details.get('effective_atr_floor_distance') is not None
            else None
        )
        atr_floor_stop = None
        if effective_floor_distance is not None:
            atr_floor_stop = (
                float(entry_price) - effective_floor_distance
                if signal_direction == 'long'
                else float(entry_price) + effective_floor_distance
            )

        final_stop_source = "wick"
        price_eps = max(abs(float(stop_loss)) * 1e-10, 1e-12)
        if atr_floor_stop is not None and abs(float(stop_loss) - atr_floor_stop) <= price_eps:
            final_stop_source = (
                "capped_atr_floor"
                if stop_details and bool(stop_details.get('atr_floor_capped', False))
                else "atr_floor"
            )
        elif wick_stop is not None and abs(float(stop_loss) - wick_stop) <= price_eps:
            final_stop_source = "wick"
        elif atr_floor_stop is not None and wick_stop is not None:
            final_stop_source = "atr_floor" if abs(float(stop_loss) - atr_floor_stop) < abs(float(stop_loss) - wick_stop) else "wick"

        if signal_direction == 'long':
            risk = entry_price - stop_loss
            tp_price = entry_price + (risk * self.tp_r)
        else:
            risk = stop_loss - entry_price
            tp_price = entry_price - (risk * self.tp_r)

        if risk <= 0:
            self._last_signal_build_reject_reason = "invalid_risk"
            logger.warning(f"[{symbol}] Momentum risk <= 0, sinyal atlandı.")
            return None
        stop_distance_pct = (risk / entry_price * 100.0) if entry_price > 0 else 0.0
        if (
            self.breakout_validation_enabled
            and self.breakout_max_stop_distance_pct > 0
            and stop_distance_pct > self.breakout_max_stop_distance_pct
        ):
            logger.info(
                f"[{symbol}] Breakout sinyali reddedildi: stop_distance_too_wide "
                f"({stop_distance_pct:.3f}% > {self.breakout_max_stop_distance_pct:.3f}%)"
            )
            self._last_signal_build_reject_reason = "stop_distance_too_wide"
            return None

        # Trigger reason ve fib_levels
        trigger_reason = f"{event_direction.upper()}_{normalized_event_type}_MOMENTUM"
        fib_levels: Dict[str, float] = {'entry': 0.0}
        entry_reason = (
            "DISPLACEMENT_MOMENTUM_ENTRY"
            if displacement_entry_applied
            else "MOMENTUM_ENTRY"
        )
        entry_mechanics = self._entry_mechanics_fields(
            entry_price=float(entry_price),
            base_entry_price=float(base_entry_price),
            broken_level=float(broken_level),
        )
        
        # Sinyal oluştur
        signal = SMCSignalModel(
            symbol=symbol,
            direction=signal_direction,
            timeframe=timeframe,
            event_timestamp=event_timestamp,
            event_price=float(event['price']),
            event_bar_index=event_bar_index,
            entry_fib_level=0.0,
            entry_price=float(entry_price),
            stop_mode="mss_event_candle",
            stop_level=float(stop_loss),
            pattern_level=float(pattern_level),
            tp_price=float(tp_price),
            stop_anchor_high=float(stop_anchor_high) if stop_anchor_high is not None else None,
            stop_anchor_low=float(stop_anchor_low) if stop_anchor_low is not None else None,
            stop_floor_mode="atr",
            stop_floor_atr_period=self.mss_stop_atr_period,
            stop_floor_atr_mult=self.mss_stop_atr_mult,
            stop_floor_range_cap_mult=self.mss_stop_atr_range_cap_mult,
            atr_value=float(atr_value) if atr_value is not None else None,
            raw_atr_floor_distance=(
                float(stop_details['raw_atr_floor_distance'])
                if stop_details and stop_details.get('raw_atr_floor_distance') is not None
                else None
            ),
            effective_atr_floor_distance=effective_floor_distance,
            atr_floor_capped=bool(stop_details.get('atr_floor_capped', False)) if stop_details else False,
            wick_stop=wick_stop,
            atr_floor_stop=atr_floor_stop,
            final_stop_source=final_stop_source,
            initial_risk_pct=stop_distance_pct,
            fib_levels=fib_levels,
            pivot_high=pivot_high,
            pivot_low=pivot_low,
            entry_timestamp=signal_entry_timestamp,
            entry_bar_index=signal_entry_bar_index,
            bars_waited=bars_waited,
            bars_waited_index=bars_waited_index,
            bars_waited_time=bars_waited_time,
            effective_bars_waited=effective_bars_waited,
            latest_closed_timestamp=latest_closed_timestamp,
            effective_entry_timeout_bars=effective_entry_timeout_bars,
            event_close_distance_pct=abs(float(getattr(breakout_quality, 'close_beyond_pct', 0.0) or 0.0)),
            limit_retest_guard_reason=limit_retest_guard_reason,
            entry_reason=entry_reason,
            entry_type='MOMENTUM',
            order_type="LIMIT",
            trigger_reason=trigger_reason,
            source_mode=normalized_event_type,
            event_type=normalized_event_type,
            structure_type=structure_type,
            has_displacement=event.get('has_displacement', False),
            base_entry_price=float(base_entry_price),
            entry_buffer_pct_used=float(effective_entry_buffer_pct),
            entry_touch_tolerance_pct_used=float(self.entry_touch_tolerance_pct),
            displacement_entry_applied=displacement_entry_applied,
            event_candle_range=float(event_candle_range) if event_candle_range is not None else None,
            event_candle_range_pct=(
                float(event_candle_range_pct)
                if event_candle_range_pct is not None
                else None
            ),
            event_volume_ratio=float(event_volume_ratio) if event_volume_ratio is not None else None,
            broken_level=float(broken_level),
            structure_bias=str(structure_bias).upper() if structure_bias else None,
            weak_level_type=str(weak_level_type).upper() if weak_level_type else None,
            weak_level=float(weak_level) if weak_level is not None else None,
            strong_level_type=str(strong_level_type).upper() if strong_level_type else None,
            strong_level=float(strong_level) if strong_level is not None else None,
            event_level_role=str(event_level_role).upper() if event_level_role else None,
            event_broke=str(event_broke).upper() if event_broke else None,
            event_trade_role=str(event_trade_role).upper() if event_trade_role else None,
            entry_distance_from_broken_level_pct=entry_mechanics[
                "entry_distance_from_broken_level_pct"
            ],
            base_entry_distance_from_broken_level_pct=entry_mechanics[
                "base_entry_distance_from_broken_level_pct"
            ],
            base_vs_aggressive_entry_delta_pct=entry_mechanics[
                "base_vs_aggressive_entry_delta_pct"
            ],
            breakout_score=getattr(breakout_quality, 'score', None),
            breakout_grade=getattr(breakout_quality, 'grade', None),
            breakout_entry_mode=getattr(breakout_quality, 'entry_mode', None),
            breakout_is_valid=getattr(breakout_quality, 'is_valid', None),
            breakout_reject_reason=getattr(breakout_quality, 'reject_reason', None),
            body_ratio=getattr(breakout_quality, 'body_ratio', None),
            range_atr=getattr(breakout_quality, 'range_atr', None),
            close_beyond_atr=getattr(breakout_quality, 'close_beyond_atr', None),
            close_beyond_pct=getattr(breakout_quality, 'close_beyond_pct', None),
            close_location=getattr(breakout_quality, 'close_location', None),
            opposite_wick_ratio=getattr(breakout_quality, 'opposite_wick_ratio', None),
            approach_strength=getattr(breakout_quality, 'approach_strength', None),
            escape_strength=getattr(breakout_quality, 'escape_strength', None),
            follow_through_score=getattr(breakout_quality, 'follow_through_score', None),
            reclaim_risk=bool(getattr(breakout_quality, 'reclaim_risk', False)),
            confirmation_status=confirmation_status,
            confirmation_bars_waited=confirmation_bars_waited,
        )

        if signal.effective_atr_floor_distance is not None:
            self.metrics['atr_floor_applied_count'] += 1
        if signal.atr_floor_capped:
            self.metrics['atr_floor_capped_count'] += 1
        if displacement_entry_applied:
            self.metrics['displacement_aggressive_entries'] += 1

        # Log
        logger.info(
            f"[{symbol}] ⚡ {structure_type} {normalized_event_type} MOMENTUM: {signal_direction.upper()} | "
            f"Broken={broken_level:.6f}, Entry={entry_price:.6f}, Stop={stop_loss:.6f} "
            f"(wick+ATR floor)"
        )
        
        return signal

    @staticmethod
    def _timestamp_for_bar(
        df: pd.DataFrame,
        bar_index: int,
        fallback: Optional[Any] = None,
    ) -> Any:
        """Gerçek entry/confirmation bar timestamp'ini tek sözleşmeyle döndürür."""
        try:
            if df is None or df.empty:
                return fallback
            row = df.iloc[int(bar_index)]
            raw_timestamp = row.get("timestamp", None)
            if raw_timestamp is None:
                raw_timestamp = df.index[int(bar_index)]
            return ensure_timestamp(raw_timestamp)
        except Exception:
            return fallback

    def _freshness_fields(
        self,
        *,
        df: pd.DataFrame,
        event_bar_index: int,
        event_timestamp: Optional[Any],
        timeframe: str,
    ) -> Dict[str, Any]:
        """Event yaşını index ve timestamp kaynaklarından tek sözleşmeyle üretir."""
        latest_bar_index = max(0, len(df) - 1)
        bars_waited_index = max(0, latest_bar_index - int(event_bar_index))
        latest_closed_timestamp = self._timestamp_for_bar(df, latest_bar_index)
        bars_waited_time = None
        freshness_source = "index"

        try:
            if event_timestamp is not None and latest_closed_timestamp is not None:
                event_ts = ensure_timestamp(event_timestamp)
                latest_ts = ensure_timestamp(latest_closed_timestamp)
                timeframe_minutes = max(1, int(timeframe_to_minutes(timeframe)))
                elapsed_seconds = max(0.0, (latest_ts - event_ts).total_seconds())
                bars_waited_time = int(elapsed_seconds // (timeframe_minutes * 60))
                freshness_source = "index_time"
        except Exception as exc:
            logger.debug(f"Timestamp freshness fallback index bazlı yapıldı: {exc}")
            bars_waited_time = None
            freshness_source = "index_time_fallback"

        effective_bars_waited = max(
            bars_waited_index,
            bars_waited_time if bars_waited_time is not None else bars_waited_index,
        )
        return {
            "bars_waited": int(effective_bars_waited),
            "bars_waited_index": int(bars_waited_index),
            "bars_waited_time": bars_waited_time,
            "effective_bars_waited": int(effective_bars_waited),
            "latest_closed_timestamp": latest_closed_timestamp,
            "freshness_source": freshness_source,
        }

    def _timeout_bars_for_breakout(self, breakout_quality: Optional[BreakoutQuality]) -> Optional[int]:
        if breakout_quality is None:
            return None
        grade = str(getattr(breakout_quality, "grade", "") or "").upper()
        if grade == "A":
            return self.breakout_a_entry_timeout_bars
        if grade == "B":
            return self.breakout_b_entry_timeout_bars
        if grade == "C":
            return self.breakout_c_entry_timeout_bars
        return None

    @staticmethod
    def _normalized_breakout_entry_mode(breakout_quality: BreakoutQuality) -> str:
        mode = str(getattr(breakout_quality, "entry_mode", "") or "").strip().lower()
        if mode == "retest_only":
            return "limit_retest"
        return mode

    def _follow_through_score(
        self,
        *,
        df: pd.DataFrame,
        event_bar_index: int,
        confirm_bar_index: int,
        direction: str,
        atr_value: Optional[float],
    ) -> Optional[float]:
        """Confirmation bar geldiyse breakout sonrası devam kalitesini 0-100 skorlar."""
        try:
            if confirm_bar_index <= event_bar_index:
                return None
            if event_bar_index < 0 or confirm_bar_index >= len(df):
                return None
            atr = float(atr_value or 0.0)
            if atr <= 0:
                return None
            event_row = df.iloc[int(event_bar_index)]
            confirm_row = df.iloc[int(confirm_bar_index)]
            event_close = float(event_row["close"])
            confirm_open = float(confirm_row["open"])
            confirm_high = float(confirm_row["high"])
            confirm_low = float(confirm_row["low"])
            confirm_close = float(confirm_row["close"])
            confirm_range = confirm_high - confirm_low
            if confirm_range <= 0:
                return None

            normalized_direction = str(direction or "").lower()
            if normalized_direction in {"long", "bullish", "buy"}:
                if confirm_close <= event_close:
                    return 0.0
                direction_progress_atr = max(0.0, (confirm_close - event_close) / atr)
                close_location = (confirm_close - confirm_low) / confirm_range
                reclaimed = confirm_close < min(confirm_open, event_close)
            else:
                if confirm_close >= event_close:
                    return 0.0
                direction_progress_atr = max(0.0, (event_close - confirm_close) / atr)
                close_location = (confirm_high - confirm_close) / confirm_range
                reclaimed = confirm_close > max(confirm_open, event_close)

            if reclaimed:
                return 0.0
            score = 50.0 + 30.0 * min(direction_progress_atr, 1.0)
            score += 20.0 * max(0.0, min(close_location, 1.0))
            return float(max(0.0, min(score, 100.0)))
        except Exception as exc:
            logger.debug(f"Follow-through skoru hesaplanamadı: {exc}")
            return None

    def analyze(
        self,
        candles: pd.DataFrame,
        symbol: str,
        timeframe: str,
        warmup: bool = False,
        backtest_mode: bool = False,
        precomputed_df: Optional[pd.DataFrame] = None
    ) -> Optional[SMCSignalModel]:
        """
        SMC analizi - Çift katmanlı market structure
        
        Akış:
        1. Volatilite filtresi uygula
        2. Internal pivotlar (L=5) - Erken MSS/CHoCH sinyalleri
        3. Swing pivotlar (L=20) - Ana trend ve BOS
        4. Bekleyen setup kontrolü
        5. Trend state güncelle
        6. MSS/CHoCH ve BOS tespiti
        7. Setup oluştur ve pullback bekle
        
        Args:
            candles: OHLC verileri
            symbol: Sembol adı
            timeframe: Zaman dilimi
            warmup: Isınma modu (sinyal üretmez)
            backtest_mode: Backtest optimizasyonu (copy yapmaz)
            precomputed_df: Önceden hesaplanmış volatilite filtreli DataFrame
        """
        analysis_records: List[Dict[str, Any]] = []

        def _store_and_return(signal: Optional[SMCSignalModel]) -> Optional[SMCSignalModel]:
            self._set_latest_analysis_records(analysis_records)
            return signal

        if candles is None or len(candles) < self.min_bars:
            return _store_and_return(None)
        
        try:
            # BACKTEST OPTİMİZASYONU: Gereksiz copy'leri önle
            df: pd.DataFrame
            if backtest_mode and precomputed_df is not None:
                # Önceden hesaplanmış DataFrame'i kullan (slice)
                df = self._slice_dataframe(precomputed_df, len(candles))
            else:
                df = candles.copy()
                if 'timestamp' in df.columns:
                    df = df.set_index('timestamp')
                
                # 1. Volatilite filtresi uygula (sadece normal modda)
                df = self._filter_volatile_bars(df)
            
            required = ['open', 'high', 'low', 'close']
            if not all(col in df.columns for col in required):
                logger.error(f"[{symbol}] Gerekli kolonlar eksik")
                return _store_and_return(None)

            pending_signal, pending_record = self._process_pending_breakout_confirmation(
                symbol=symbol,
                timeframe=timeframe,
                df=df,
            )
            if pending_record is not None:
                analysis_records.append(pending_record)
            if pending_signal is not None:
                return _store_and_return(pending_signal)

            # 2. Çift katmanlı pivot hesaplama (INCREMENTAL CACHE ile)
            # Sadece AKTİF modlar için hesaplama yap (Performans optimizasyonu)
            # DÜZELTME: Sliding window (Live/Paper) verisinde index'ler kaydığı için cache KULLANILMAMALI
            # veya her seferinde sıfırlanmalı. Küçük veride (80-100 bar) hesaplama maliyeti önemsizdir.
            use_caching = backtest_mode or (len(df) > 2000)
            
            # 3. Trend state'leri al/oluştur (warmup için gerekli)
            # CACHE KONTROLÜNDEN ÖNCE ALINMALI (UnboundLocalError fix)
            internal_trend_state = self.internal_trend_states.get(symbol)
            if internal_trend_state is None:
                internal_trend_state = TrendState(
                    symbol=symbol,
                    current_trend='undefined',
                    last_swing_sequence=[],
                )
                self.internal_trend_states[symbol] = internal_trend_state
            
            swing_trend_state = self.swing_trend_states.get(symbol)
            if swing_trend_state is None:
                swing_trend_state = TrendState(
                    symbol=symbol,
                    current_trend='undefined',
                    last_swing_sequence=[],
                )
                self.swing_trend_states[symbol] = swing_trend_state

            if not use_caching:
                # Cache kullanmıyorsak (Live mod), TrendState içindeki crossover cache'ini de sıfırla
                # Artık initialize edildikleri için güvenle erişilebilir
                internal_trend_state.last_checked_high_idx = -1
                internal_trend_state.last_checked_low_idx = -1
                
                swing_trend_state.last_checked_high_idx = -1
                swing_trend_state.last_checked_low_idx = -1

            internal_pivots = []
            if self.is_internal_active:
                # Internal pivots (L=5) - Erken sinyal
                internal_pivots = self._find_pivots_leg_based(
                    df, size=self.internal_len, use_parsed=True, 
                    symbol=symbol, use_cache=use_caching
                )
            
            swing_pivots = []
            if self.is_swing_active:
                # Swing pivots (L=20) - Ana trend
                swing_pivots = self._find_pivots_leg_based(
                    df, size=self.swing_len, use_parsed=True,
                    symbol=symbol, use_cache=use_caching
                )
            
            # 3. Trend state'leri artık yukarıda (cache kontrolünden önce) alınıyor
            # (Tekrar almaya gerek yok)
            
            # 3.5 WARMUP: Trend undefined ise geçmiş verileri tarayarak trend belirle
            # Bu, cold start problemini çözer - sistem başladığında trend zaten belirlenmiş olur
            # NOT: Bu kod erken return'lerden ÖNCE çalışmalı!
            if warmup:
                logger.debug(
                    f"[{symbol}] 🔥 WARMUP başlıyor: internal_pivots={len(internal_pivots)}, "
                    f"swing_pivots={len(swing_pivots)}, bars={len(df)}"
                )
                if internal_trend_state.current_trend == 'undefined' and len(internal_pivots) >= 3:
                    self._warmup_trend_from_history(
                        symbol, internal_pivots, df,
                        self.internal_trend_states, 'INTERNAL'
                    )
                if swing_trend_state.current_trend == 'undefined' and len(swing_pivots) >= 3:
                    self._warmup_trend_from_history(
                        symbol, swing_pivots, df,
                        self.swing_trend_states, 'SWING'
                    )
                # Warmup modunda sinyal üretme, sadece trend belirle
                return _store_and_return(None)
            
            # 4. REMOVED: Pending setup kontrolü - Artık momentum entry kullanılıyor
            
            # Swing pivot yetersiz olsa bile Internal analiz devam etmeli
            # if len(swing_pivots) < 2 kontrolü aşağıda her blokta ayrı ayrı yapılır
            
            # MSS/BOS modu kontrolü
            
            # MSS/BOS modu kontrolü
            if not self.mss_bos_mode_enabled:
                return _store_and_return(None)
            
            if self.mss_bos_symbols is not None and symbol not in self.mss_bos_symbols:
                return _store_and_return(None)
            
            # 5. Trend state'leri güncelle (pivot seviyeleri set edilsin)
            # NOT: Pivot tespiti _find_pivots_leg_based ile yapılıyor (gecikmeli - size bar sonra)
            # Bu yüzden pivot zaten geçmişte oluşmuş, şimdi sadece tespit ediliyor
            # LuxAlgo'da da aynı mantık: pivot oluştuğunda crossed=False, kırılımda crossed=True
            if len(internal_pivots) >= 2:
                self._update_trend_state(symbol, internal_pivots, self.internal_trend_states, df)
            if len(swing_pivots) >= 2:
                self._update_trend_state(symbol, swing_pivots, self.swing_trend_states, df)

            def _get_latest_pivot_range(pivots: List[Dict]) -> Tuple[Optional[float], Optional[float]]:
                if len(pivots) < 2:
                    return None, None
                pivot_0 = pivots[-1]
                pivot_1 = pivots[-2]
                pivot_high_local = max(float(pivot_0['price']), float(pivot_1['price']))
                pivot_low_local = min(float(pivot_0['price']), float(pivot_1['price']))
                return pivot_high_local, pivot_low_local

            internal_pivot_high, internal_pivot_low = _get_latest_pivot_range(internal_pivots)
            swing_pivot_high, swing_pivot_low = _get_latest_pivot_range(swing_pivots)
            
            # 6. Event tespiti (fiyat kırılımı bazlı - LuxAlgo uyumlu)
            # Her yapı KENDİ trend state'ini kullanır (ÖNCEKİ seviyelerle)
            # Sinyal tipi anahtarları ile filtreleme yapılır
            event: Optional[Dict[str, Any]] = None
            event_type: Optional[str] = None
            structure_type: Optional[str] = None
            selected_record: Optional[Dict[str, Any]] = None
            
            # INTERNAL STRUCTURE kontrolü (erken sinyal) - internal_trend_state kullan
            if len(internal_pivots) >= 2:
                # Internal MSS/CHoCH - HER ZAMAN tespit et (trend belirlemek için gerekli)
                internal_mss = self._detect_mss_choch(symbol, internal_pivots, df, internal_trend_state, 'INTERNAL')

                if internal_mss:
                    internal_record = self._build_analysis_event_record(
                        symbol=symbol,
                        timeframe=timeframe,
                        event_type='MSS',
                        structure_type='INTERNAL',
                        event=internal_mss,
                        pivot_high=internal_pivot_high,
                        pivot_low=internal_pivot_low,
                    )
                    analysis_records.append(internal_record)
                    if internal_mss.get('confluence_fail'):
                        self.metrics['internal_confluence_rejections'] += 1
                    else:
                        self.metrics['internal_mss_events'] += 1
                        self.metrics['total_mss_events'] += 1
                        if internal_mss.get('has_displacement'):
                            self.metrics['mss_with_displacement'] += 1
                            self.metrics['displacement_events'] += 1
                    if internal_mss.get('confluence_fail'):
                        pass
                    elif self.internal_mss_enabled:
                        event = internal_mss
                        event_type = 'MSS'
                        structure_type = 'INTERNAL'
                        selected_record = internal_record
                    else:
                        internal_record['analyzer_status'] = 'rejected_structure_disabled'
                        internal_record['analyzer_reason'] = 'internal_mss_disabled'
                        internal_record['lifecycle_status'] = 'rejected_structure_disabled'
                        self.metrics['structure_disabled_events'] += 1

                internal_bos = self._detect_bos(
                    symbol,
                    internal_pivots,
                    df,
                    internal_trend_state,
                    'INTERNAL',
                )
                if internal_bos:
                    internal_bos_record = self._build_analysis_event_record(
                        symbol=symbol,
                        timeframe=timeframe,
                        event_type='BOS',
                        structure_type='INTERNAL',
                        event=internal_bos,
                        pivot_high=internal_pivot_high,
                        pivot_low=internal_pivot_low,
                    )
                    analysis_records.append(internal_bos_record)
                    if internal_bos.get('confluence_fail'):
                        self.metrics['internal_confluence_rejections'] += 1
                    else:
                        self.metrics['internal_bos_events'] += 1
                        if internal_bos.get('has_displacement'):
                            self.metrics['displacement_events'] += 1
                    if internal_bos.get('confluence_fail'):
                        pass
                    elif event is None and self.internal_bos_enabled:
                        event = internal_bos
                        event_type = 'BOS'
                        structure_type = 'INTERNAL'
                        selected_record = internal_bos_record
                    elif not self.internal_bos_enabled:
                        internal_bos_record['analyzer_status'] = 'rejected_structure_disabled'
                        internal_bos_record['analyzer_reason'] = 'internal_bos_disabled'
                        internal_bos_record['lifecycle_status'] = 'rejected_structure_disabled'
                        self.metrics['structure_disabled_events'] += 1
            
            # SWING STRUCTURE kontrolü (ana trend) - swing_trend_state kullan
            if not event and len(swing_pivots) >= 2:
                # Swing MSS/CHoCH - HER ZAMAN tespit et (trend belirlemek için gerekli)
                swing_mss = self._detect_mss_choch(symbol, swing_pivots, df, swing_trend_state, 'SWING')

                if swing_mss:
                    self.metrics['swing_mss_events'] += 1
                    self.metrics['total_mss_events'] += 1
                    if swing_mss.get('has_displacement'):
                        self.metrics['mss_with_displacement'] += 1
                        self.metrics['displacement_events'] += 1
                    swing_record = self._build_analysis_event_record(
                        symbol=symbol,
                        timeframe=timeframe,
                        event_type='MSS',
                        structure_type='SWING',
                        event=swing_mss,
                        pivot_high=swing_pivot_high,
                        pivot_low=swing_pivot_low,
                    )
                    analysis_records.append(swing_record)
                    if self.swing_mss_enabled:
                        event = swing_mss
                        event_type = 'MSS'
                        structure_type = 'SWING'
                        selected_record = swing_record
                    else:
                        swing_record['analyzer_status'] = 'rejected_structure_disabled'
                        swing_record['analyzer_reason'] = 'swing_mss_disabled'
                        swing_record['lifecycle_status'] = 'rejected_structure_disabled'
                        self.metrics['structure_disabled_events'] += 1

                swing_bos = self._detect_bos(
                    symbol,
                    swing_pivots,
                    df,
                    swing_trend_state,
                    'SWING',
                )
                if swing_bos:
                    self.metrics['swing_bos_events'] += 1
                    if swing_bos.get('has_displacement'):
                        self.metrics['displacement_events'] += 1
                    swing_bos_record = self._build_analysis_event_record(
                        symbol=symbol,
                        timeframe=timeframe,
                        event_type='BOS',
                        structure_type='SWING',
                        event=swing_bos,
                        pivot_high=swing_pivot_high,
                        pivot_low=swing_pivot_low,
                    )
                    analysis_records.append(swing_bos_record)
                    if event is None and self.swing_bos_enabled:
                        event = swing_bos
                        event_type = 'BOS'
                        structure_type = 'SWING'
                        selected_record = swing_bos_record
                    elif not self.swing_bos_enabled:
                        swing_bos_record['analyzer_status'] = 'rejected_structure_disabled'
                        swing_bos_record['analyzer_reason'] = 'swing_bos_disabled'
                        swing_bos_record['lifecycle_status'] = 'rejected_structure_disabled'
                        self.metrics['structure_disabled_events'] += 1

            if not event:
                # STATUS SNAPSHOT: Trend durumu ve beklenen tetikleri logla
                if self.verbose_logging:
                    has_internal = len(internal_pivots) >= 2
                    has_swing = len(swing_pivots) >= 2
                    
                    if has_internal:
                        self._log_status_snapshot(symbol, structure_type='INTERNAL')
                    
                    if has_swing:
                        self._log_status_snapshot(symbol, structure_type='SWING')
                return _store_and_return(None)
            
            # Event bulunduysa momentum için filtrele
            event_data = event if isinstance(event, dict) and event else None
            event_valid = event_data is not None
            if event_data is not None and selected_record is not None:
                event_timestamp = event_data.get('timestamp')
                normalized_event_timestamp = (
                    ensure_timestamp(event_timestamp)
                    if event_timestamp is not None
                    else None
                )
                last_processed_timestamp = self._get_last_processed_event_timestamp(
                    symbol=symbol,
                    event_type=event_type,
                    structure_type=structure_type,
                )
                if (
                    normalized_event_timestamp is not None
                    and last_processed_timestamp is not None
                    and normalized_event_timestamp == last_processed_timestamp
                ):
                    scope_key = self._build_event_scope_key(
                        event_type=event_type,
                        structure_type=structure_type,
                    )
                    selected_record['analyzer_status'] = 'rejected_duplicate_event'
                    selected_record['analyzer_reason'] = (
                        f"{scope_key.lower()}_event_timestamp_already_processed"
                    )
                    selected_record['lifecycle_status'] = 'rejected_duplicate_event'
                    self.metrics['duplicate_event_skipped'] += 1
                    return _store_and_return(None)

                if normalized_event_timestamp is not None:
                    self._remember_processed_event_timestamp(
                        symbol=symbol,
                        event_type=event_type,
                        structure_type=structure_type,
                        event_timestamp=normalized_event_timestamp,
                    )

            pivot_high = None
            pivot_low = None
            if event_valid and event_data is not None and selected_record is not None:
                if structure_type == 'INTERNAL':
                    pivot_high, pivot_low = internal_pivot_high, internal_pivot_low
                else:
                    pivot_high, pivot_low = swing_pivot_high, swing_pivot_low

                if pivot_high is None or pivot_low is None or pivot_high <= pivot_low:
                    logger.warning(f"[{symbol}] Geçersiz pivot range, momentum sinyali iptal")
                    selected_record['analyzer_status'] = 'rejected_invalid_pivot_range'
                    selected_record['analyzer_reason'] = 'pivot_range_missing_or_inverted'
                    selected_record['lifecycle_status'] = 'rejected_invalid_pivot_range'
                    self.metrics['invalid_pivot_range'] += 1
                    return _store_and_return(None)
                else:
                    atr_value = _optional_float(event_data.get('atr_value'))
                    pivot_range_pct = self._pivot_range_metadata(
                        pivot_high,
                        pivot_low,
                    )
                    if pivot_range_pct is None:
                        logger.warning(f"[{symbol}] Geçersiz pivot range, momentum sinyali iptal")
                        selected_record['analyzer_status'] = 'rejected_invalid_pivot_range'
                        selected_record['analyzer_reason'] = 'pivot_range_missing_or_inverted'
                        selected_record['lifecycle_status'] = 'rejected_invalid_pivot_range'
                        self.metrics['invalid_pivot_range'] += 1
                        return _store_and_return(None)
                    selected_record['pivot_high'] = float(pivot_high)
                    selected_record['pivot_low'] = float(pivot_low)
                    selected_record['pivot_range_pct'] = float(pivot_range_pct)
                    selected_record['atr_value'] = atr_value

            if warmup:
                return _store_and_return(None)

            if not event_valid or event_data is None:
                return _store_and_return(None)

            if pivot_high is None or pivot_low is None:
                return _store_and_return(None)

            raw_event_bar_index = event_data.get('bar_index', len(df) - 1)
            try:
                event_bar_index = int(raw_event_bar_index)
            except (TypeError, ValueError):
                event_bar_index = len(df) - 1
            freshness_fields = self._freshness_fields(
                df=df,
                event_bar_index=event_bar_index,
                event_timestamp=event_data.get('timestamp'),
                timeframe=timeframe,
            )
            bars_waited = int(freshness_fields["effective_bars_waited"])
            if selected_record is not None:
                selected_record.update(freshness_fields)
            
            # TAZELİK KONTROLÜ: config'de izin verilen event yaşını aşan sinyalleri atla
            allow_stale_for_analysis = (
                bool(backtest_mode)
                and self.backtest_allow_stale_events_for_analysis
            )
            if bars_waited > self.mss_signal_max_age_bars and not allow_stale_for_analysis:
                self.metrics['stale_events_skipped'] += 1
                logger.debug(f"[{symbol}] Eski sinyal atlandı ({structure_type} {event_type}): {bars_waited} bar önce")
                if selected_record is not None:
                    selected_record['analyzer_status'] = 'rejected_stale_event'
                    selected_record['analyzer_reason'] = (
                        f"{bars_waited} > {self.mss_signal_max_age_bars}"
                    )
                    selected_record['lifecycle_status'] = 'rejected_stale_event'
                return _store_and_return(None)

            entry_enabled = False
            entry_disabled_reason = "unsupported_structure_event"
            entry_buffer_pct = 0.0
            stop_pct_for_signal = None
            metric_key = None

            if structure_type == 'INTERNAL' and event_type == 'MSS':
                entry_enabled = bool(self.internal_mss_momentum_entry)
                entry_disabled_reason = 'internal_mss_momentum_entry_disabled'
                entry_buffer_pct = self.internal_mss_entry_buffer_pct
                metric_key = 'internal_mss_momentum_entries'
            elif structure_type == 'INTERNAL' and event_type == 'BOS':
                entry_enabled = bool(self.internal_bos_momentum_entry)
                entry_disabled_reason = 'internal_bos_momentum_entry_disabled'
                entry_buffer_pct = self.internal_bos_entry_buffer_pct
                stop_pct_for_signal = self.internal_bos_stop_pct
                metric_key = 'internal_bos_momentum_entries'
            elif structure_type == 'SWING' and event_type == 'MSS':
                entry_enabled = bool(self.swing_mss_momentum_entry)
                entry_disabled_reason = 'swing_mss_momentum_entry_disabled'
                entry_buffer_pct = self.swing_mss_entry_buffer_pct
                metric_key = 'swing_mss_momentum_entries'
            elif structure_type == 'SWING' and event_type == 'BOS':
                entry_enabled = bool(self.swing_bos_momentum_entry)
                entry_disabled_reason = 'swing_bos_momentum_entry_disabled'
                entry_buffer_pct = self.swing_bos_entry_buffer_pct
                metric_key = 'swing_bos_momentum_entries'

            if not entry_enabled:
                self.metrics['entry_disabled_events'] += 1
                if selected_record is not None:
                    selected_record['analyzer_status'] = 'rejected_entry_disabled'
                    selected_record['analyzer_reason'] = entry_disabled_reason
                    selected_record['lifecycle_status'] = 'rejected_entry_disabled'
                return _store_and_return(None)

            breakout_quality = self._evaluate_breakout_quality(df=df, event=event_data)
            self.metrics['breakout_events_validated'] += 1
            self.metrics[f"breakout_grade_{breakout_quality.grade.lower()}"] += 1
            if selected_record is not None:
                selected_record.update(self._breakout_quality_fields(breakout_quality))
                selected_record.update(freshness_fields)

            if self.breakout_validation_enabled and not breakout_quality.is_valid:
                self.metrics['breakout_rejected'] += 1
                if selected_record is not None:
                    selected_record['analyzer_status'] = 'rejected_breakout_quality'
                    selected_record['analyzer_reason'] = breakout_quality.reject_reason or 'grade_too_low'
                    selected_record['lifecycle_status'] = 'rejected_breakout_quality'
                return _store_and_return(None)

            breakout_entry_mode = self._normalized_breakout_entry_mode(breakout_quality)

            if self.breakout_validation_enabled and breakout_entry_mode == "skip":
                self.metrics['breakout_rejected'] += 1
                if selected_record is not None:
                    selected_record['analyzer_status'] = 'rejected_breakout_entry_mode_skip'
                    selected_record['analyzer_reason'] = breakout_quality.reject_reason or 'entry_mode_skip'
                    selected_record['lifecycle_status'] = 'rejected_breakout_entry_mode_skip'
                return _store_and_return(None)

            normalized_event_type = str(event_type or "").upper()
            normalized_structure_type = str(structure_type or "").upper()

            if self.breakout_validation_enabled and breakout_entry_mode == "confirm_next_close":
                pending_key = self._breakout_pending_key(
                    symbol=symbol,
                    structure_type=normalized_structure_type,
                    event_type=normalized_event_type,
                    event_bar_index=event_bar_index,
                )
                self._pending_breakout_confirmations[pending_key] = PendingBreakoutConfirmation(
                    event=dict(event_data),
                    symbol=symbol,
                    timeframe=timeframe,
                    direction=breakout_quality.direction,
                    broken_level=breakout_quality.broken_level,
                    created_bar_index=event_bar_index,
                    expires_bar_index=event_bar_index + self.breakout_confirmation_bars,
                    breakout_quality=breakout_quality,
                    event_type=normalized_event_type,
                    structure_type=normalized_structure_type,
                    pivot_high=float(pivot_high),
                    pivot_low=float(pivot_low),
                    entry_buffer_pct=float(entry_buffer_pct),
                    metric_key=metric_key,
                    stop_pct=stop_pct_for_signal,
                )
                self.metrics['breakout_pending_confirmations'] += 1
                if selected_record is not None:
                    selected_record['analyzer_status'] = 'pending_breakout_confirmation'
                    selected_record['analyzer_reason'] = None
                    selected_record['lifecycle_status'] = 'pending_breakout_confirmation'
                    selected_record['confirmation_status'] = 'pending'
                    selected_record['confirmation_bars_waited'] = 0
                return _store_and_return(None)

            limit_retest_guard_reason = None
            if self.breakout_validation_enabled and breakout_entry_mode == "limit_retest":
                if str(getattr(breakout_quality, "grade", "") or "").upper() == "C":
                    if bars_waited != 0:
                        self.metrics['breakout_rejected'] += 1
                        limit_retest_guard_reason = "c_limit_retest_stale_event"
                        if selected_record is not None:
                            selected_record['analyzer_status'] = 'rejected_limit_retest_guard'
                            selected_record['analyzer_reason'] = limit_retest_guard_reason
                            selected_record['lifecycle_status'] = 'rejected_limit_retest_guard'
                            selected_record['limit_retest_guard_reason'] = limit_retest_guard_reason
                        return _store_and_return(None)
                    close_beyond_pct = abs(float(breakout_quality.close_beyond_pct or 0.0))
                    if (
                        self.breakout_c_max_close_beyond_pct > 0
                        and close_beyond_pct > self.breakout_c_max_close_beyond_pct
                    ):
                        self.metrics['breakout_rejected'] += 1
                        limit_retest_guard_reason = "c_close_beyond_too_large"
                        if selected_record is not None:
                            selected_record['analyzer_status'] = 'rejected_limit_retest_guard'
                            selected_record['analyzer_reason'] = limit_retest_guard_reason
                            selected_record['lifecycle_status'] = 'rejected_limit_retest_guard'
                            selected_record['limit_retest_guard_reason'] = limit_retest_guard_reason
                        return _store_and_return(None)
                    limit_retest_guard_reason = "c_limit_retest_allowed"

            signal = self._create_momentum_signal(
                symbol=symbol,
                timeframe=timeframe,
                event=event_data,
                event_type=normalized_event_type,
                structure_type=normalized_structure_type,
                pivot_high=pivot_high,
                pivot_low=pivot_low,
                df_len=len(df),
                entry_buffer_pct=entry_buffer_pct,
                stop_pct=stop_pct_for_signal,
                breakout_quality=breakout_quality,
                confirmation_status="not_required",
                confirmation_bars_waited=0,
                entry_timestamp=self._timestamp_for_bar(df, len(df) - 1, event_data.get("timestamp")),
                entry_bar_index=len(df) - 1,
                freshness_fields=freshness_fields,
                effective_entry_timeout_bars=self._timeout_bars_for_breakout(
                    breakout_quality
                ),
                limit_retest_guard_reason=limit_retest_guard_reason,
            )
            
            if signal:
                if metric_key is not None:
                    self.metrics[metric_key] += 1
                self.metrics['signals_generated'] += 1
                if selected_record is not None:
                    selected_record['analyzer_status'] = 'signal_generated'
                    selected_record['analyzer_reason'] = None
                    selected_record['lifecycle_status'] = 'signal_generated'
                    selected_record['signal_generated'] = True
                    selected_record['base_entry_price'] = getattr(signal, 'base_entry_price', None)
                    selected_record['signal_entry_price'] = getattr(signal, 'entry_price', None)
                    selected_record['signal_entry_bar_index'] = getattr(signal, 'entry_bar_index', None)
                    selected_record['effective_entry_timeout_bars'] = getattr(
                        signal,
                        'effective_entry_timeout_bars',
                        None,
                    )
                    selected_record['limit_retest_guard_reason'] = getattr(
                        signal,
                        'limit_retest_guard_reason',
                        None,
                    )
                    selected_record['entry_buffer_pct_used'] = getattr(signal, 'entry_buffer_pct_used', None)
                    selected_record['entry_touch_tolerance_pct_used'] = getattr(
                        signal,
                        'entry_touch_tolerance_pct_used',
                        None,
                    )
                    selected_record['entry_distance_from_broken_level_pct'] = getattr(
                        signal,
                        'entry_distance_from_broken_level_pct',
                        None,
                    )
                    selected_record['base_entry_distance_from_broken_level_pct'] = getattr(
                        signal,
                        'base_entry_distance_from_broken_level_pct',
                        None,
                    )
                    selected_record['base_vs_aggressive_entry_delta_pct'] = getattr(
                        signal,
                        'base_vs_aggressive_entry_delta_pct',
                        None,
                    )
                    selected_record['displacement_entry_applied'] = bool(
                        getattr(signal, 'displacement_entry_applied', False)
                    )
                    selected_record['confirmation_status'] = getattr(
                        signal, 'confirmation_status', None
                    )
                    selected_record['confirmation_bars_waited'] = getattr(
                        signal, 'confirmation_bars_waited', None
                    )
                return _store_and_return(signal)
            
            self.metrics['signal_build_failed'] += 1
            if selected_record is not None:
                selected_record['analyzer_status'] = 'rejected_signal_build_failed'
                selected_record['analyzer_reason'] = (
                    self._last_signal_build_reject_reason
                    or 'momentum_signal_build_failed'
                )
                selected_record['lifecycle_status'] = 'rejected_signal_build_failed'
            return _store_and_return(None)
            
        except Exception as e:
            logger.exception(f"[{symbol}] SMC analizi hatası: {e}")
            return _store_and_return(None)

    def get_metrics(self) -> Dict:
        """Metrik istatistiklerini döndür"""
        metrics = self.metrics.copy()
        total_mss_events = metrics.get('total_mss_events', 0.0)
        metrics['total_events'] = total_mss_events
        metrics['signal_generation_rate'] = (
            (metrics.get('signals_generated', 0.0) / total_mss_events * 100.0)
            if total_mss_events > 0
            else 0.0
        )
        # Pivot cache performans metrikleri
        cache_hits = metrics.get('pivot_cache_hits', 0)
        cache_misses = metrics.get('pivot_cache_misses', 0)
        total_cache_calls = cache_hits + cache_misses
        if total_cache_calls > 0:
            metrics['pivot_cache_hit_rate'] = (cache_hits / total_cache_calls * 100)
        else:
            metrics['pivot_cache_hit_rate'] = 0.0
        
        return metrics

    def clear_state(self) -> None:
        """Analyzer state'ini temizle."""
        self.internal_trend_states.clear()
        self.swing_trend_states.clear()
        self._cached_internal_pivots.clear()
        self._cached_swing_pivots.clear()
        self._last_processed_idx.clear()
        self._pending_breakout_confirmations.clear()
        self._last_signal_build_reject_reason = None
        self.last_processed_event_timestamps.clear()
        self._analysis_event_records = []
        logger.info("SMC state temizlendi")

    def clear_pending_setups(self) -> None:
        """Geriye dönük uyumluluk için clear_state alias'ı."""
        self.clear_state()


# Geriye uyumluluk için alias'lar
FTSHybridAnalyzer = SMCAnalyzer
FTSHybridSignalModel = SMCSignalModel
