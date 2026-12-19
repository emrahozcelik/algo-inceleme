from __future__ import annotations
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field, validator, root_validator
from datetime import datetime
from dataclasses import dataclass, field
from utils import utcnow, ensure_aware_utc, parse_iso_z
from enum import Enum
import math

class DirectionEnum(str, Enum):
    long = 'long'
    short = 'short'


class StructureTermEnum(str, Enum):
    """Market architecture structure horizon."""
    ST = "ST"
    MT = "MT"
    LT = "LT"


class StructureSideEnum(str, Enum):
    """Market architecture level side."""
    high = "high"
    low = "low"


class BiasEnum(str, Enum):
    """Market architecture directional bias."""
    bullish = "bullish"
    bearish = "bearish"
    neutral = "neutral"
    unknown = "unknown"


class BiasAlignmentEnum(str, Enum):
    """Signal direction alignment with market architecture context."""
    aligned = "aligned"
    counter = "counter"
    neutral = "neutral"
    unknown = "unknown"


@dataclass(frozen=True)
class StructureLevel:
    """Confirmed market architecture structure level.

    `pivot_bar_index` is where the pivot happened. `confirmed_bar_index` is the
    first bar where the level is safe to use without lookahead.
    """
    term: StructureTermEnum
    side: StructureSideEnum
    price: float
    pivot_bar_index: int
    confirmed_bar_index: int
    detected_at_timestamp: datetime
    rel_atr: Optional[float] = None
    rel_volume: Optional[float] = None
    quality_score: Optional[float] = None
    source: str = "market_architecture"


@dataclass(frozen=True)
class MarketArchitectureContext:
    """Backtest-first market architecture context for report-only use."""
    symbol: str
    timeframe: str
    timestamp: datetime
    st_bias: BiasEnum = BiasEnum.unknown
    mt_bias: BiasEnum = BiasEnum.unknown
    lt_bias: BiasEnum = BiasEnum.unknown
    active_term: Optional[StructureTermEnum] = None
    selected_high: Optional[StructureLevel] = None
    selected_low: Optional[StructureLevel] = None
    range_position: Optional[float] = None
    bias_alignment: BiasAlignmentEnum = BiasAlignmentEnum.unknown
    nearest_structure_level: Optional[StructureLevel] = None
    distance_to_structure_pct: Optional[float] = None
    pseudo_delta_ratio: Optional[float] = None
    volume_profile_poc: Optional[float] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def unknown(
        cls,
        symbol: str,
        timeframe: str,
        timestamp: datetime,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> "MarketArchitectureContext":
        """Build an explicit unknown context when candles are insufficient."""
        return cls(
            symbol=symbol,
            timeframe=timeframe,
            timestamp=timestamp,
            metadata=dict(metadata or {}),
        )


@dataclass
class DataLoaderConfig:
    """DataLoader cache ayarları için SSoT runtime sözleşmesi."""
    cache_enabled: bool = True
    cache_incremental_limit: int = 20
    cache_min_refresh_sec: float = 2.0
    cache_close_only: bool = True
    cache_close_grace_sec: float = 2.0
    per_symbol_fetch_jitter_min_ms: int = 150
    per_symbol_fetch_jitter_max_ms: int = 350


class ExchangePositionModel(BaseModel):
    """
    Bybit API'den dönen pozisyon verisinin standart modeli.
    SSoT: bybit_client bu modeli üretir, tüketici modüller bu sözleşmeye güvenir.
    """
    symbol: str
    side: str  # "Buy" veya "Sell"
    size: float
    avgPrice: float
    stopLoss: Optional[float] = None
    takeProfit: Optional[float] = None
    unrealisedPnl: Optional[float] = None
    leverage: Optional[str] = None
    positionIdx: Optional[int] = None
    
    @validator('size', 'avgPrice', pre=True)
    def _coerce_float(cls, v: Any) -> float:
        if v is None or v == '':
            return 0.0
        return float(v)
    
    @validator('stopLoss', 'takeProfit', 'unrealisedPnl', pre=True)
    def _coerce_optional_float(cls, v: Any) -> Optional[float]:
        if v is None or v == '':
            return None
        try:
            return float(v)
        except (ValueError, TypeError):
            return None

@dataclass
class RiskManagementConfig:
    """Risk yönetimi konfigürasyonu - FTS Hybrid için sadeleştirilmiş."""
    enabled: bool = True
    breakeven_enabled: bool = True
    be_trigger_r: float = 1.8
    
    # ATR Trailing Stop
    atr_trailing_enabled: bool = True
    atr_trailing_multiplier: float = 2.2
    atr_period: int = 14
    
    # High R Profit Ratchet (7 Seviyeli Spike & Reverse Koruması)
    high_r_threshold_0: float = 1.5    # Seviye 0: 1.5R'da tetiklenir
    lock_r_amount_0: float = 1.0       # Seviye 0: SL 1.0R'a çekilir
    high_r_threshold: float = 2.0      # Seviye 1: 2R'da tetiklenir
    lock_r_amount: float = 1.5         # Seviye 1: SL 1.5R'a çekilir
    high_r_threshold_1: float = 2.5    # Seviye 1.5: 2.5R'da tetiklenir
    lock_r_amount_1: float = 2.0       # Seviye 1.5: SL 2.0R'a çekilir
    high_r_threshold_2: float = 3.0    # Seviye 2: 3R'da tetiklenir
    lock_r_amount_2: float = 2.5       # Seviye 2: SL 2.5R'a çekilir
    high_r_threshold_3: float = 3.5    # Seviye 3: 3.5R'da tetiklenir
    lock_r_amount_3: float = 3.0       # Seviye 3: SL 3.0R'a çekilir
    high_r_threshold_4: float = 4.0    # Seviye 4: 4R'da tetiklenir
    lock_r_amount_4: float = 3.5       # Seviye 4: SL 3.5R'a çekilir
    super_r_threshold: float = 4.0     # Seviye 5: 4R'da tetiklenir
    super_lock_r: float = 3.5          # Seviye 5: SL 3.5R'a çekilir
    
    # Kısmi Kar Alma (Partial Profit)
    partial_profit_enabled: bool = True
    partial_profit_after_be_r: float = 0.5  # BE'den sonra kaç R'da kısmi kar alınacak
    partial_profit_fraction: float = 0.5    # Pozisyonun yüzde kaçı kapatılacak
    
    # Maker-Exit Ayarları (Trailing/Partial için)
    be_maker_exit_enabled: bool = False     # Deprecated/ignored: BE artık sadece SL günceller
    atr_maker_exit_enabled: bool = True     # ATR trailing'de maker-exit kullan


@dataclass
class TradingConfig:
    """Trading konfigürasyonu - SMC stratejisi için sadeleştirilmiş."""
    # Risk yönetimi
    risk_management: RiskManagementConfig = field(
        default_factory=RiskManagementConfig
    )

    # Çalışma zamanı risk/işlem parametreleri
    risk_percentage_per_trade: float = 0.0
    risk_per_trade_usd: float = 0.0
    default_risk_factor: float = 1.0
    max_concurrent_trades: int = 1
    trade_execution_enabled: bool = False
    slippage_pct: float = 0.0005
    maker_fee_rate: float = 0.0002
    taker_fee_rate: float = 0.00055
    use_computed_breakeven_for_sl: bool = True
    leverage: int = 10
    position_mode: str = "cross"
    max_signal_sl_distance_pct: float = 6.0
    breakout_reclaim_exit_enabled: bool = True
    breakout_reclaim_exit_bars: int = 2
    pattern_dedup_window_bars: int = 0
    
    # Pozisyon büyüklüğü güvenlik limitleri
    min_sl_distance_pct: float = 0.5
    # Dar SL davranışı:
    #   "skip"  → eşik altı işlemleri atla (canlı default, live_execution_guard paritesi)
    #   "widen" → stop'u eşiğe genişlet, TP'yi tp_r oranına göre yeniden hesapla
    min_sl_distance_behavior: str = "skip"
    max_notional_multiplier: float = 0.5

    # Bar-bazlı timeout (SMC için)
    entry_timeout_bars: int = 2

    # PENDING LIMIT fill toleransı (SMC)
    # yüzde cinsinden değer tutulur (örn. 0.15 = %0.15)
    entry_fill_tolerance_pct: float = 0.15
    entry_fill_tolerance_ticks: int = 3
    
    # PostOnly Limit Emirleri (Maker-Only)
    entry_post_only: bool = True
    maker_exit_update_interval_ms: int = 500
    maker_exit_max_retries: int = 3
    paper_maker_exit_fill_policy: str = "immediate"
    paper_maker_exit_fill_delay_seconds: int = 0
    
    # Yabancı Pozisyon Sahiplenme Koruması
    # False: Bot dışında açılan pozisyonları yoksay (hibrit hesap güvenliği)
    # True: Borsadaki tüm pozisyonları sahiplen (tek bot kullanımı)
    adopt_external_positions: bool = False
    cancel_orphan_entry_orders: bool = True

    # Canlı işlem güvenliği için doğrulanabilir runtime alanları.
    # Secret değerler tutulmaz; yalnızca varlık bilgisi taşınır.
    allow_live_trading: bool = False
    bybit_base_url: str = "https://api.bybit.com"
    api_key_present: bool = False
    api_secret_present: bool = False
    symbols: List[str] = field(default_factory=list)

    def __post_init__(self):
        if self.risk_management is None:
            self.risk_management = RiskManagementConfig()


@dataclass
class BybitRuntimeConfig:
    """
    BybitClient runtime sözleşmesi.

    Secret değerler yalnız client DI için taşınır; rapor/log çıktısında yazdırılmaz.
    """
    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://api.bybit.com"
    timeout_connect: float = 3.05
    timeout_read: float = 10.0
    rate_limit_per_sec: float = 10.0
    position_mode_override: Optional[str] = None


@dataclass
class CopyTradeConfig:
    """
    Copy-trade follower runtime sözleşmesi.

    Secret değerler yalnız follower client DI için taşınır; log/rapor çıktısında yazdırılmaz.
    """
    enabled: bool = False
    api_key: str = ""
    api_secret: str = ""
    follower_name: str = "Follower-1"
    risk_per_trade_usd: Optional[float] = None
    leverage: Optional[int] = None
    position_mode: Optional[str] = None
    max_concurrent_trades: Optional[int] = None


@dataclass
class AppRuntimeConfig:
    """Canlı uygulama entrypoint runtime sözleşmesi."""
    log_level: str = "INFO"
    symbols: List[str] = field(default_factory=list)
    analysis_interval: int = 6
    active_trade_heartbeat_seconds: int = 10
    candle_close_aligned_scan: bool = False
    candle_close_scan_grace_seconds: int = 5
    main_timeframe: str = "15"
    stats_dir: str = "stats"
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_active_summary_interval_seconds: int = 3600
    telegram_active_summary_align_to_interval: bool = True
    telegram_status_summary_interval_seconds: int = 3 * 3600
    telegram_status_summary_interval_cycles: int = 0
    telegram_decision_summary_reset_seconds: int = 4 * 3600
    telegram_performance_summary_interval_seconds: int = 6 * 3600
    telegram_performance_summary_interval_cycles: int = 0
    maker_fee_rate: float = 0.0002
    taker_fee_rate: float = 0.00055
    entry_post_only: bool = True
    leverage: int = 10
    circuit_breaker_threshold: int = 5
    circuit_breaker_cooldown_seconds: int = 300
    warmup_fetch_limit: int = 300
    main_fetch_limit: int = 220


@dataclass
class BacktestRuntimeConfig:
    """Backtest entrypoint runtime sözleşmesi."""
    symbols: List[str] = field(default_factory=list)
    main_timeframe: str = "15"
    timeframes: List[str] = field(default_factory=lambda: ["15"])
    htf_timeframes: List[str] = field(default_factory=lambda: ["60", "240"])
    trigger_timeframe: str = "5"
    start_date: str = "2024-09-15"
    end_date: str = "2024-12-15"
    initial_balance_usd: float = 250.0
    risk_per_trade_usd: float = 5.0
    volatility_slippage_enabled: bool = False
    correlation_filter_enabled: bool = False
    max_correlated_positions: int = 3
    smc_atr_period: int = 14
    cooldown_seconds: int = 1000
    persistent_bar_cache_enabled: bool = False
    bar_cache_path: str = "data/market_cache/ohlcv.sqlite"
    micro_replay_enabled: bool = False
    micro_timeframe: str = "1"
    micro_price_type: str = "last"
    micro_fetch_missing: bool = True
    micro_strict_coverage: bool = False

class TradeStatusEnum(str, Enum):
    """Trade durumları için enum"""
    PENDING_ENTRY = "PENDING_ENTRY"  # Limit emir bekliyor
    FILLED = "FILLED"  # Emir doldu, pozisyon açık
    ACTIVE = "ACTIVE"  # Pozisyon aktif (legacy uyumluluk)
    BREAKEVEN = "BREAKEVEN"  # BE tetiklendi
    PARTIAL_PROFIT_HIT = "PARTIAL_PROFIT_HIT"  # Kısmi kar alındı
    MISSED_ENTRY_BAND = "MISSED_ENTRY_BAND"  # Fiyat band'e girmedi
    MISSED_ENTRY_TIMEOUT = "MISSED_ENTRY_TIMEOUT"  # Timeout doldu
    MISSED_ENTRY_MARGIN = "MISSED_ENTRY_MARGIN"  # Available margin yetersiz
    CLOSED = "CLOSED"  # Pozisyon kapatıldı


class TrackedSignalModel(BaseModel):
    """StatsTracker tarafından aktif olarak takip edilen bir sinyalin veri modeli."""
    signal_id: str
    symbol: str
    timeframe: str
    entry_time: datetime  # Pending/order-created time; event zamanı değildir.
    signal_timestamp: Optional[datetime] = None
    entry_price: float
    direction: str
    status: str = "PENDING_ENTRY"
    
    # Dinamik Takip için Alanlar
    sl_price: float  # Bu alan artık dinamik olarak güncellenecek
    initial_stop_price: Optional[float] = None
    initial_risk: float # R hesaplamaları için
    is_breakeven: bool = False
    is_partial_profit_hit: bool = False
    partial_profit_price: Optional[float] = None
    partial_profit_qty: Optional[float] = None
    remaining_qty_after_partial: Optional[float] = None
    
    # Risk ve pozisyon bilgileri (TradeExecutor tarafından hesaplanır)
    risk_usd: Optional[float] = None
    qty: Optional[float] = None
    order_id: Optional[str] = None
    order_link_id: Optional[str] = None
    order_status: Optional[str] = None
    # CSV sözleşmesiyle hizalama (StatsTracker.SIGNAL_FIELDS)
    trailing_activation_price: Optional[float] = None
    highest_price_in_trail: Optional[float] = None
    
    # Sinyal meta bilgileri (FTS/TBR ayrımı için)
    signal_type: Optional[str] = None  # "fts_hybrid" veya "tbr"
    order_type: Optional[str] = None   # "MARKET" veya "LIMIT"
    entry_type: Optional[str] = None   # "MOMENTUM"
    source_mode: Optional[str] = None  # "MSS" | "BOS"
    trigger_reason: Optional[str] = None
    structure_type: Optional[str] = None  # "INTERNAL" | "SWING"
    event_type: Optional[str] = None  # "MSS" | "BOS"
    event_price: Optional[float] = None
    event_timestamp: Optional[datetime] = None
    base_entry_price: Optional[float] = None
    entry_buffer_pct_used: Optional[float] = None
    entry_touch_tolerance_pct_used: Optional[float] = None
    displacement_entry_applied: Optional[bool] = None
    event_candle_range: Optional[float] = None
    event_candle_range_pct: Optional[float] = None
    event_volume_ratio: Optional[float] = None
    raw_atr_floor_distance: Optional[float] = None
    effective_atr_floor_distance: Optional[float] = None
    atr_floor_capped: Optional[bool] = None
    wick_stop: Optional[float] = None
    atr_floor_stop: Optional[float] = None
    final_stop_source: Optional[str] = None
    initial_risk_pct: Optional[float] = None
    stop_floor_range_cap_mult: Optional[float] = None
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
    effective_entry_timeout_bars: Optional[int] = None
    bars_waited_index: Optional[int] = None
    bars_waited_time: Optional[int] = None
    effective_bars_waited: Optional[int] = None
    latest_closed_timestamp: Optional[datetime] = None
    event_close_distance_pct: Optional[float] = None
    limit_retest_guard_reason: Optional[str] = None
    body_ratio: Optional[float] = None
    range_atr: Optional[float] = None
    close_beyond_atr: Optional[float] = None
    close_beyond_pct: Optional[float] = None
    close_location: Optional[float] = None
    opposite_wick_ratio: Optional[float] = None
    approach_strength: Optional[float] = None
    escape_strength: Optional[float] = None
    follow_through_score: Optional[float] = None
    reclaim_risk: Optional[bool] = None
    confirmation_status: Optional[str] = None
    confirmation_bars_waited: Optional[int] = None
    reclaim_exit_triggered: Optional[bool] = None
    
    # Orijinal Sinyal Bilgileri (opsiyonel)
    confirmations: Optional[str] = None
    
    # Sonuç Alanları
    result_time: Optional[datetime] = None
    result_price: Optional[float] = None
    profit_percentage: Optional[float] = None
    exit_r_value: Optional[float] = None # <-- YENİ ALAN
    
    # Kaçırılma nedeni (MISSED durumları için)
    missed_reason: Optional[str] = None  # "BAND", "TIMEOUT", "GAP", "INSUFFICIENT_MARGIN"
    
    # Kısmi kar alma PnL ayrımı için yeni alanlar
    realized_profit_percentage: Optional[float] = None
    unrealized_profit_percentage: Optional[float] = None
    partial_profit_taken: Optional[bool] = None
    
    # BE sonrası peak R takibi (kısmi kar alma için)
    peak_r_after_be: Optional[float] = None
    
    # TP alanları (FTS stratejisinde tp1_price kullanılır)
    tp_price: Optional[float] = None
    tp1_price: Optional[float] = None
    tp2_price: Optional[float] = None


# === Veri Sözleşmesi ve CSV Alanları ===
class BacktestConfigModel(BaseModel):
    """Backtest konfigürasyonu için Pydantic modeli."""
    symbols: List[str] = Field(..., description="Test edilecek semboller")
    timeframe: str = Field(..., description="Zaman aralığı")
    start_date: str = Field(..., description="Başlangıç tarihi")
    end_date: Optional[str] = Field(None, description="Bitiş tarihi")
    initial_balance: float = Field(..., description="Başlangıç bakiyesi")
    risk_per_trade_usd: float = Field(..., description="İşlem başı risk (USD)")
    trading_config: TradingConfig = Field(..., description="Trading kuralları konfigürasyonu")




class FinalSignalModel(BaseModel):
    """Karar motoru tarafından oluşturulan nihai sinyal veri modeli (SSoT)."""
    symbol: str
    direction: DirectionEnum
    timestamp: datetime
    timeframe: str

    # Fiyat ve risk alanları
    primary_entry: float
    stop_loss: float
    initial_risk: float
    tp1: Optional[float] = None

    # Meta bilgiler
    positive_factors: List[str] = Field(default_factory=list)
    signal_type: str = Field("smc", description="Sinyal türü (SMC)")
    entry_policy_used: Optional[str] = None
    stop_level: Optional[float] = None
    
    # SMC (Smart Money Concepts) özgü alanlar
    stop_mode: Optional[str] = Field(None, description="Stop modu (zone_based, mss_event_candle)")
    structure_type: Optional[str] = Field(None, description="Yapı tipi: INTERNAL veya SWING")
    event_type: Optional[str] = Field(None, description="Olay tipi: MSS veya BOS")
    pivot_high: Optional[float] = Field(None, description="Pivot yüksek seviyesi")
    pivot_low: Optional[float] = Field(None, description="Pivot düşük seviyesi")
    entry_type: Optional[str] = Field(None, description="Entry tipi: MOMENTUM")
    stop_pct: Optional[float] = Field(None, description="Stop yüzdesi")
    has_displacement: Optional[bool] = Field(None, description="Displacement (güçlü momentum mum) var mı")
    order_type: str = Field("LIMIT", description="Emir tipi: MARKET veya LIMIT (varsayılan LIMIT - düşük fee)")
    source_mode: Optional[str] = Field(None, description="Kaynak mod: MSS veya BOS")
    trigger_reason: Optional[str] = Field(None, description="Tetik nedeni")
    event_price: Optional[float] = Field(None, description="Kırılım/olay fiyatı")
    event_timestamp: Optional[datetime] = Field(None, description="Kırılım/olay zamanı")
    stop_anchor_high: Optional[float] = Field(None, description="MSS event mumunun high anchor seviyesi")
    stop_anchor_low: Optional[float] = Field(None, description="MSS event mumunun low anchor seviyesi")
    stop_floor_mode: Optional[str] = Field(None, description="Minimum stop floor modu")
    stop_floor_atr_period: Optional[int] = Field(None, description="ATR floor periyodu")
    stop_floor_atr_mult: Optional[float] = Field(None, description="ATR floor çarpanı")
    stop_floor_range_cap_mult: Optional[float] = Field(None, description="ATR floor için event range cap çarpanı")
    atr_value: Optional[float] = Field(None, description="Event bar için hesaplanan ATR değeri")
    base_entry_price: Optional[float] = Field(None, description="Displacement öncesi baz entry fiyatı")
    entry_buffer_pct_used: Optional[float] = Field(None, description="Sinyalde kullanılan entry buffer yüzdesi")
    entry_touch_tolerance_pct_used: Optional[float] = Field(None, description="Sinyalde kullanılan entry cap touch toleransı")
    displacement_entry_applied: Optional[bool] = Field(None, description="Displacement tabanlı agresif entry uygulandı mı")
    event_candle_range: Optional[float] = Field(None, description="MSS event mumunun toplam range değeri")
    event_candle_range_pct: Optional[float] = Field(None, description="Event mum range'inin fiyat bazlı yüzdesi")
    event_volume_ratio: Optional[float] = Field(None, description="Event mum volume / rolling average oranı")
    raw_atr_floor_distance: Optional[float] = Field(None, description="Ham ATR floor mesafesi")
    effective_atr_floor_distance: Optional[float] = Field(None, description="Range cap sonrası kullanılan ATR floor mesafesi")
    atr_floor_capped: Optional[bool] = Field(None, description="ATR floor range cap ile sınırlandı mı")
    wick_stop: Optional[float] = Field(None, description="Event wick tabanlı stop seviyesi")
    atr_floor_stop: Optional[float] = Field(None, description="ATR floor tabanlı stop seviyesi")
    final_stop_source: Optional[str] = Field(None, description="Nihai stop kaynağı: wick/atr_floor/capped_atr_floor")
    initial_risk_pct: Optional[float] = Field(None, description="Entry ile ilk stop arasındaki yüzde risk")
    broken_level: Optional[float] = Field(None, description="Kırılan MSS/BOS seviyesi")
    structure_bias: Optional[str] = Field(None, description="Event öncesi yapı bias'ı: BULLISH/BEARISH/UNDEFINED")
    weak_level_type: Optional[str] = Field(None, description="LuxAlgo Weak seviye tipi: HIGH/LOW")
    weak_level: Optional[float] = Field(None, description="LuxAlgo Weak High/Low seviyesi")
    strong_level_type: Optional[str] = Field(None, description="LuxAlgo Strong seviye tipi: HIGH/LOW")
    strong_level: Optional[float] = Field(None, description="LuxAlgo Strong High/Low seviyesi")
    event_level_role: Optional[str] = Field(None, description="Kırılan seviyenin rolü: WEAK/STRONG/INITIAL")
    event_broke: Optional[str] = Field(None, description="Kırılan Weak/Strong seviye etiketi: WEAK_HIGH/STRONG_LOW vb.")
    event_trade_role: Optional[str] = Field(None, description="Event rolü: CONTINUATION/REVERSAL/INITIAL_BREAK")
    entry_distance_from_broken_level_pct: Optional[float] = Field(None, description="Entry fiyatının kırılan seviyeye yüzde uzaklığı")
    base_entry_distance_from_broken_level_pct: Optional[float] = Field(None, description="Normal/base entry fiyatının kırılan seviyeye yüzde uzaklığı")
    base_vs_aggressive_entry_delta_pct: Optional[float] = Field(None, description="Base entry ile agresif entry arasındaki yüzde fark")
    breakout_score: Optional[float] = Field(None, description="Breakout kalite skoru")
    breakout_grade: Optional[str] = Field(None, description="Breakout kalite sınıfı: A/B/C/F")
    breakout_entry_mode: Optional[str] = Field(None, description="Breakout entry modu")
    breakout_is_valid: Optional[bool] = Field(None, description="Breakout validator sonucu")
    breakout_reject_reason: Optional[str] = Field(None, description="Breakout ret nedeni")
    effective_entry_timeout_bars: Optional[int] = Field(None, description="Sinyale özel pending entry timeout bar sayısı")
    bars_waited_index: Optional[int] = Field(None, description="Event yaşı: bar index farkı")
    bars_waited_time: Optional[int] = Field(None, description="Event yaşı: timestamp/timeframe farkı")
    effective_bars_waited: Optional[int] = Field(None, description="Index/time freshness maksimumu")
    latest_closed_timestamp: Optional[datetime] = Field(None, description="Analizde kullanılan son kapalı bar zamanı")
    event_close_distance_pct: Optional[float] = Field(None, description="Event kapanışının kırılan seviyeye yüzde mesafesi")
    limit_retest_guard_reason: Optional[str] = Field(None, description="Limit-retest guard karar nedeni")
    body_ratio: Optional[float] = None
    range_atr: Optional[float] = None
    close_beyond_atr: Optional[float] = None
    close_beyond_pct: Optional[float] = None
    close_location: Optional[float] = None
    opposite_wick_ratio: Optional[float] = None
    approach_strength: Optional[float] = None
    escape_strength: Optional[float] = None
    follow_through_score: Optional[float] = None
    reclaim_risk: Optional[bool] = None
    confirmation_status: Optional[str] = None
    confirmation_bars_waited: Optional[int] = None
    reclaim_exit_triggered: Optional[bool] = None
    fts_entry_fib_level: Optional[float] = Field(None, description="Legacy uyumluluk: giriş fib seviyesi")
    fts_bars_waited: Optional[int] = Field(None, description="Legacy uyumluluk: beklenen bar sayısı")
    
    # LEGACY: Eski FTS alanları (geriye dönük uyumluluk için - kullanılmıyor)
    # event_price, event_timestamp, source_mode, trigger_reason vb.
    # Bu alanlar backtest.py tarafından hala kullanılıyor olabilir

    @validator('timestamp', pre=True)
    def _ensure_ts_aware(cls, v: Any) -> Any:
        return ensure_aware_utc(v) if v is not None else v

    @validator('event_timestamp', pre=True)
    def _ensure_event_ts_aware(cls, v: Any) -> Any:
        return ensure_aware_utc(v) if v is not None else v

    @validator('latest_closed_timestamp', pre=True)
    def _ensure_latest_closed_ts_aware(cls, v: Any) -> Any:
        return ensure_aware_utc(v) if v is not None else v

    @validator('direction', pre=True)
    def _normalize_direction(cls, v: Any) -> Any:
        if v is None:
            return v
        return str(getattr(v, 'value', v)).lower()

    @validator('primary_entry', 'stop_loss', 'initial_risk')
    def _validate_positive_prices(cls, v: float) -> float:
        if v is None or not math.isfinite(v) or v <= 0:
            raise ValueError(f"Geçersiz değer: {v}. Pozitif ve sonlu olmalı.")
        return v

    @validator(
        'tp1',
        'stop_level',
        'stop_anchor_high',
        'stop_anchor_low',
        'stop_floor_atr_mult',
        'stop_floor_range_cap_mult',
        'atr_value',
        'base_entry_price',
        'event_candle_range',
        'event_volume_ratio',
        'raw_atr_floor_distance',
        'effective_atr_floor_distance',
        'wick_stop',
        'atr_floor_stop',
        'weak_level',
        'strong_level',
    )
    def _validate_optional_positive(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return v
        if not math.isfinite(v) or v <= 0:
            raise ValueError(f"Geçersiz değer: {v}. Pozitif ve sonlu olmalı.")
        return v

    @validator(
        'entry_buffer_pct_used',
        'entry_touch_tolerance_pct_used',
        'event_candle_range_pct',
        'entry_distance_from_broken_level_pct',
        'base_entry_distance_from_broken_level_pct',
        'base_vs_aggressive_entry_delta_pct',
        'initial_risk_pct',
        'event_close_distance_pct',
    )
    def _validate_optional_non_negative(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return v
        if not math.isfinite(v) or v < 0:
            raise ValueError(f"Geçersiz değer: {v}. Negatif olamaz.")
        return v

    @validator('stop_floor_atr_period')
    def _validate_optional_positive_int(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        if not isinstance(v, int) or v <= 0:
            raise ValueError(f"Geçersiz değer: {v}. Pozitif tam sayı olmalı.")
        return v

    @validator(
        'effective_entry_timeout_bars',
        'bars_waited_index',
        'bars_waited_time',
        'effective_bars_waited',
    )
    def _validate_optional_non_negative_int(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        if not isinstance(v, int) or v < 0:
            raise ValueError(f"Geçersiz değer: {v}. Negatif olmayan tam sayı olmalı.")
        return v


@dataclass
class FTSConfig:
    """
    SMC Market Structure Analyzer konfigürasyonu (Momentum Entry).
    
    Tüm sinyal tipleri için backtest-eşdeğer entry cap limit order kullanılır.
    Pullback bekleme sistemi kaldırıldı.
    """
    # Pivot parametreleri (Market Structure tespiti için)
    pivot_left: int = 20
    pivot_right: int = 1
    
    # REMOVED: Pullback entry parametreleri (artık kullanılmıyor)
    # - fib_level
    # - limit_order_timeout_bars
    # - pending_setup_max_bars
    # - fib_touch_tolerance_ticks
    # - fib_touch_tolerance_pct
    # - require_msb_confirmation
    # - mss_bos_timeout_bars
    
    # Stop ve slippage (Swing momentum entry için)
    stop_mode: str = 'zone_based'  # Pivot seviyesi kullanılır
    stop_buffer_pct: float = 0.0012
    slippage_pct: float = 0.0005
    
    # TP oranı
    tp_r: float = 1.0  # Take Profit R oranı (Risk/Reward)
    
    # Pivot range rapor metrikleri; kalite kararı BreakoutValidator üzerinden verilir.
    min_pivot_range_pct: float = 0.0
    max_pivot_range_pct: float = 0.0
    
    # MSS/BOS Modu (Market Structure Shift / Break of Structure)
    mss_bos_mode_enabled: bool = True
    mss_bos_symbols: Optional[List[str]] = None  # None = tüm semboller
    displacement_tracking_enabled: bool = True  # Displacement takibi (backtest analizi için)
    
    # ICT'ye yakın displacement parametreleri
    disp_body_ratio: float = 0.55
    disp_atr_period: int = 14
    disp_atr_mult: float = 1.2
    disp_level_buffer_atr: float = 0.05
    disp_require_fvg: bool = True
    disp_max_opposite_wick_ratio: float = 0.35
    
    # ===== MOMENTUM ENTRY PARAMETRELERİ =====
    # Tüm sinyal tipleri için backtest-eşdeğer entry cap limit order
    
    # Internal MSS Momentum Entry
    internal_mss_momentum_entry: bool = True
    internal_mss_stop_pct: float = 0.0  # Legacy uyumluluk için tutulur, MSS-only akışta kullanılmaz
    internal_mss_entry_buffer_pct: float = 0.05  # Kırılan seviyeden buffer (%0.05)
    entry_touch_tolerance_pct: float = 0.05  # Backtest-eşdeğer entry cap toleransı
    mss_displacement_aggressive_entry_enabled: bool = True
    mss_displacement_entry_buffer_mult: float = 0.35
    mss_signal_max_age_bars: int = 1
    internal_mss_require_opposite_bos: bool = False  # Internal MSS için zıt BOS önkoşulu
    internal_mss_opposite_bos_max_bars: int = 0  # 0 = bar süresi kısıtı yok
    
    # Internal BOS Momentum Entry
    internal_bos_momentum_entry: bool = False
    internal_bos_stop_pct: float = 0.0  # Legacy uyumluluk için tutulur
    internal_bos_entry_buffer_pct: float = 0.05  # Kırılan seviyeden buffer (%0.05)
    
    # Swing MSS Momentum Entry
    swing_mss_momentum_entry: bool = True
    swing_mss_entry_buffer_pct: float = 0.05  # Kırılan seviyeden buffer (%0.05)

    # MSS stop floor (event mumu wick + ATR floor)
    mss_stop_atr_period: int = 14
    mss_stop_atr_mult: float = 0.35
    mss_stop_atr_range_cap_mult: float = 2.0
    
    # Swing BOS Momentum Entry
    swing_bos_momentum_entry: bool = False
    swing_bos_entry_buffer_pct: float = 0.05  # Kırılan seviyeden buffer (%0.05)
    
    # Sinyal Tipi Anahtarları (Backtest filtreleme için)
    internal_mss_enabled: bool = False  # Internal MSS (CHoCH) - devre dışı
    internal_bos_enabled: bool = False  # Legacy - devre dışı
    swing_mss_enabled: bool = True      # Swing MSS - trend değişimi
    swing_bos_enabled: bool = False     # Legacy - devre dışı
    internal_confluence_filter_enabled: bool = False
    
    # ===== BREAKOUT TESPİT MODU =====
    # Live mumda kapanmamış candle df'ye dahil edilsin mi?
    include_forming_candle: bool = False  # false = LuxAlgo uyumlu (varsayılan)
    
    # Breakout tespiti modu
    breakout_mode: str = 'close'  # 'close' = kapanış teyidi (LuxAlgo), 'intrabar' = high/low
    
    # Intrabar modunda buffer (yanlış tetiklemeleri azaltır)
    breakout_buffer_pct: float = 0.003  # %0.3

    # ===== BREAKOUT QUALITY VALIDATION =====
    breakout_validation_enabled: bool = True
    breakout_entry_mode: str = "balanced"  # aggressive | balanced | conservative
    breakout_min_score: float = 50.0
    breakout_a_score: float = 75.0
    breakout_b_score: float = 60.0
    breakout_c_score: float = 45.0
    breakout_min_body_ratio: float = 0.55
    breakout_min_range_atr: float = 0.80
    breakout_strong_range_atr: float = 1.20
    breakout_min_close_beyond_atr: float = 0.05
    breakout_strong_close_beyond_atr: float = 0.10
    breakout_max_opposite_wick_ratio: float = 0.35
    breakout_min_close_location: float = 0.65
    breakout_confirmation_bars: int = 1
    breakout_reclaim_exit_enabled: bool = True
    breakout_reclaim_exit_bars: int = 2
    breakout_max_candle_range_atr: float = 2.50
    breakout_max_stop_distance_pct: float = 1.20
    breakout_a_entry_timeout_bars: int = 4
    breakout_b_entry_timeout_bars: int = 3
    breakout_c_entry_timeout_bars: int = 2
    breakout_c_max_close_beyond_pct: float = 0.60
    backtest_allow_stale_events_for_analysis: bool = False

    # FTS Line filtresi (DEVRE DIŞI)
    fts_line_filter_enabled: bool = False
    
    # Loglama
    verbose_logging: bool = True
