# Automaton_TBR/utils.py
"""
Yardımcı fonksiyonlar
"""

import math
import pandas as pd
import time
from datetime import datetime, timedelta, timezone
from typing import Union, Callable, Any, Optional, Dict, cast
from functools import wraps
from loguru import logger


def _as_series(value: Any) -> pd.Series:
    return cast(pd.Series, value)


def _coerce_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def utcnow():
    """UTC şimdiki zaman (timezone aware)"""
    return datetime.now(timezone.utc)


def ensure_timestamp(ts: Union[pd.Timestamp, datetime, int, float, str]) -> pd.Timestamp:
    """
    Herhangi bir timestamp formatını UTC pd.Timestamp'e çevirir
    
    Args:
        ts: Timestamp (pd.Timestamp, datetime, int/float (ms), veya string)
        
    Returns:
        UTC timezone'lu pd.Timestamp
        
    Examples:
        >>> ensure_timestamp(pd.Timestamp('2024-01-01'))
        Timestamp('2024-01-01 00:00:00+0000', tz='UTC')
        
        >>> ensure_timestamp(1704067200000)  # milliseconds
        Timestamp('2024-01-01 00:00:00+0000', tz='UTC')
    """
    if isinstance(ts, pd.Timestamp):
        normalized_ts = ts if ts.tzinfo else ts.tz_localize('UTC')
        if normalized_ts is pd.NaT:
            raise ValueError("Timestamp cannot be NaT")
        return cast(pd.Timestamp, normalized_ts)
    if isinstance(ts, datetime):
        # Eğer zaten timezone'lu ise, UTC'ye çevir
        if ts.tzinfo is not None:
            converted_ts = pd.Timestamp(ts).tz_convert('UTC')
        else:
            converted_ts = pd.Timestamp(ts, tz='UTC')
        if converted_ts is pd.NaT:
            raise ValueError("Timestamp cannot be NaT")
        return cast(pd.Timestamp, converted_ts)
    if isinstance(ts, (int, float)):
        converted_ts = pd.Timestamp(ts, unit='ms', tz='UTC')
        if converted_ts is pd.NaT:
            raise ValueError("Timestamp cannot be NaT")
        return cast(pd.Timestamp, converted_ts)

    parsed_ts = pd.to_datetime(ts, utc=True)
    if isinstance(parsed_ts, pd.Timestamp):
        if parsed_ts is pd.NaT:
            raise ValueError("Timestamp cannot be NaT")
        return cast(pd.Timestamp, parsed_ts)

    converted_ts = pd.Timestamp(parsed_ts)
    if converted_ts is pd.NaT:
        raise ValueError("Timestamp cannot be NaT")
    return cast(pd.Timestamp, converted_ts)


def build_smc_event_id(
    symbol: str,
    structure_type: str,
    direction: str,
    event_timestamp: Optional[Union[pd.Timestamp, datetime, int, float, str]],
    event_bar_index: Any,
    event_type: str = "MSS",
) -> str:
    """SMC event/signal/trade kayıtlarını bağlamak için deterministik kimlik üretir."""
    normalized_symbol = str(symbol or "").strip().upper() or "UNKNOWN"
    normalized_structure = str(structure_type or "").strip().upper() or "UNKNOWN"
    normalized_event_type = str(event_type or "").strip().upper() or "UNKNOWN"

    raw_direction = str(direction or "").strip().lower()
    if raw_direction in {"bullish", "long"}:
        normalized_direction = "long"
    elif raw_direction in {"bearish", "short"}:
        normalized_direction = "short"
    else:
        normalized_direction = raw_direction or "unknown"

    try:
        normalized_bar_index = int(event_bar_index)
    except (TypeError, ValueError):
        normalized_bar_index = -1

    if event_timestamp is None:
        normalized_timestamp = "na"
    else:
        try:
            normalized_timestamp = ensure_timestamp(event_timestamp).isoformat()
        except Exception:
            normalized_timestamp = str(event_timestamp)

    return (
        f"{normalized_symbol}|{normalized_event_type}|{normalized_structure}|"
        f"{normalized_direction}|{normalized_bar_index}|{normalized_timestamp}"
    )


def rate_limit(calls_per_second: int = 5) -> Callable:
    """
    Thread-safe API rate limiter (monotonic time kullanır).
    
    Args:
        calls_per_second: Saniyede izin verilen maksimum çağrı sayısı
        
    Returns:
        Decorator fonksiyonu
        
    Note:
        Yeni implementasyon için rate_limiter.py modülüne bakın.
        Bu fonksiyon geriye uyumluluk için korunmuştur.
    """
    from rate_limiter import rate_limit as new_rate_limit
    return new_rate_limit(calls_per_second=float(calls_per_second))


def filter_closed_candles(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """
    DataFrame'den kapanmamış (forming) mumları filtreler.
    Sadece tamamen kapanmış mumları döndürür.
    
    Args:
        df: Mum verileri DataFrame'i (timestamp sütunu içermeli)
        interval: Mum zaman dilimi (örn. "60" - 1 saat, "D" - 1 gün)
        
    Returns:
        Sadece kapanmış mumları içeren DataFrame
    """
    if df.empty:
        return df
    
    # Interval'i timedelta'ya çevir
    interval_map = {
        "1": timedelta(minutes=1),
        "3": timedelta(minutes=3),
        "5": timedelta(minutes=5),
        "15": timedelta(minutes=15),
        "30": timedelta(minutes=30),
        "60": timedelta(hours=1),
        "120": timedelta(hours=2),
        "240": timedelta(hours=4),
        "360": timedelta(hours=6),
        "720": timedelta(hours=12),
        "D": timedelta(days=1),
        "W": timedelta(weeks=1),
        "M": timedelta(days=30),  # Yaklaşık
    }
    
    interval_delta = interval_map.get(interval)
    if interval_delta is None:
        logger.warning(f"Bilinmeyen interval: {interval}, tüm mumlar döndürülüyor")
        return df
    
    # Şu anki zaman
    now = pd.Timestamp.now(tz='UTC')
    
    # Son mumun timestamp'i
    last_candle_time = df['timestamp'].iloc[-1]
    
    # Son mum kapanmış mı kontrol et
    # Eğer son mumun başlangıç zamanı + interval < şimdi ise kapanmıştır
    if last_candle_time + interval_delta <= now:
        # Tüm mumlar kapanmış
        return df
    else:
        # Son mum henüz kapanmamış, onu çıkar
        return df.head(max(len(df) - 1, 0)).copy()


def ensure_aware_utc(ts: Union[pd.Timestamp, datetime, int, float, str, None]) -> Optional[pd.Timestamp]:
    """
    Herhangi bir timestamp formatını UTC timezone'lu pd.Timestamp'e çevirir.
    None gelirse None döner.
    
    Args:
        ts: Timestamp (pd.Timestamp, datetime, int/float (ms), string veya None)
        
    Returns:
        UTC timezone'lu pd.Timestamp veya None
    """
    if ts is None:
        return None
    return ensure_timestamp(ts)


def parse_iso_z(iso_str: str) -> pd.Timestamp:
    """
    ISO 8601 formatındaki string'i UTC pd.Timestamp'e çevirir.
    
    Args:
        iso_str: ISO 8601 formatında tarih string'i (örn: "2024-01-01T00:00:00Z")
        
    Returns:
        UTC timezone'lu pd.Timestamp
    """
    return pd.to_datetime(iso_str, utc=True)


def format_price_standard(price: Optional[float]) -> str:
    """
    Fiyatı standart formatta formatlar (dinamik precision).
    Düşük fiyatlı coinler için daha fazla ondalık gösterir.
    
    Args:
        price: Formatlanacak fiyat değeri
        
    Returns:
        Formatlanmış fiyat string'i
    """
    if price is None:
        return "N/A"
    
    p = float(price)
    ap = abs(p)
    
    # Fiyat büyüklüğüne göre dinamik precision
    if ap >= 1000:
        return f"{p:,.2f}"      # 1000+ → 2 ondalık (1,234.56)
    elif ap >= 1:
        return f"{p:.4f}"       # 1-1000 → 4 ondalık (12.3456)
    elif ap >= 0.1:
        return f"{p:.5f}"       # 0.1-1 → 5 ondalık (0.12345)
    elif ap >= 0.01:
        return f"{p:.6f}"       # 0.01-0.1 → 6 ondalık (0.012345)
    else:
        return f"{p:.7f}"       # <0.01 → 7 ondalık (0.0012345) - GALA gibi


def normalize_direction_upper(direction: str) -> str:
    """
    Direction string'ini normalize eder (büyük harfe çevirir).
    
    Args:
        direction: Direction değeri (long, short, LONG, SHORT, vb.)
        
    Returns:
        Normalize edilmiş direction (LONG veya SHORT)
    """
    if not direction:
        return "UNKNOWN"
    return direction.upper().strip()


def normalize_direction(direction: str) -> str:
    """
    Direction string'ini normalize eder (küçük harfe çevirir).
    
    Args:
        direction: Direction değeri (long, short, LONG, SHORT, vb.)
        
    Returns:
        Normalize edilmiş direction (long veya short)
    """
    if not direction:
        return "unknown"
    return direction.lower().strip()


def is_long(direction: str) -> bool:
    """
    Direction'ın LONG olup olmadığını kontrol eder.
    
    Args:
        direction: Direction değeri
        
    Returns:
        True eğer LONG ise
    """
    return normalize_direction(direction) == "long"


def is_short(direction: str) -> bool:
    """
    Direction'ın SHORT olup olmadığını kontrol eder.
    
    Args:
        direction: Direction değeri
        
    Returns:
        True eğer SHORT ise
    """
    return normalize_direction(direction) == "short"


def get_profit_ratchet_levels(risk_management: Any) -> list[tuple[str, str, float, str, float]]:
    """
    Profit ratchet seviyelerini merkezi sözleşmeyle döndürür.

    Dönüş formatı:
    - display_name: Kullanıcı/log dostu seviye adı
    - threshold_key: Konfigürasyon alan adı
    - threshold_value: Tetik R eşiği
    - lock_key: Konfigürasyon alan adı
    - lock_value: Kilitlenecek R miktarı
    """

    def _as_float(name: str, default: float) -> float:
        return _coerce_float(getattr(risk_management, name, None), default)

    return [
        ("Seviye 0", "high_r_threshold_0", _as_float("high_r_threshold_0", 1.5), "lock_r_amount_0", _as_float("lock_r_amount_0", 1.0)),
        ("Seviye 1", "high_r_threshold", _as_float("high_r_threshold", 2.0), "lock_r_amount", _as_float("lock_r_amount", 1.5)),
        ("Seviye 2", "high_r_threshold_1", _as_float("high_r_threshold_1", 2.5), "lock_r_amount_1", _as_float("lock_r_amount_1", 2.0)),
        ("Seviye 3", "high_r_threshold_2", _as_float("high_r_threshold_2", 3.0), "lock_r_amount_2", _as_float("lock_r_amount_2", 2.5)),
        ("Seviye 4", "high_r_threshold_3", _as_float("high_r_threshold_3", 3.5), "lock_r_amount_3", _as_float("lock_r_amount_3", 3.0)),
        ("Seviye 5", "high_r_threshold_4", _as_float("high_r_threshold_4", 4.0), "lock_r_amount_4", _as_float("lock_r_amount_4", 3.5)),
        ("Seviye 6", "super_r_threshold", _as_float("super_r_threshold", 4.0), "super_lock_r", _as_float("super_lock_r", 3.5)),
    ]


def select_profit_ratchet_target(
    directional_r: float,
    risk_management: Any,
) -> tuple[Optional[str], Optional[float], Optional[float]]:
    """
    Verilen R değeri için uygulanacak en yüksek profit ratchet seviyesini seçer.

    Returns:
    - level_name: Seviye adı veya None
    - threshold_value: Eşik değeri veya None
    - lock_value: Kilitlenecek R değeri veya None
    """
    matched_level_name: Optional[str] = None
    matched_threshold: Optional[float] = None
    matched_lock: Optional[float] = None

    for level_name, _, threshold_value, _, lock_value in sorted(
        get_profit_ratchet_levels(risk_management),
        key=lambda item: item[2],
    ):
        if directional_r >= threshold_value:
            matched_level_name = level_name
            matched_threshold = threshold_value
            matched_lock = lock_value

    return matched_level_name, matched_threshold, matched_lock


def to_utc_iso_z(ts: Union[pd.Timestamp, datetime, None]) -> Optional[str]:
    """
    Timestamp'i UTC ISO 8601 formatına çevirir (Z suffix ile).
    
    Args:
        ts: Timestamp (pd.Timestamp, datetime veya None)
        
    Returns:
        ISO 8601 formatında string veya None
    """
    if ts is None:
        return None
    if isinstance(ts, pd.Timestamp):
        return ts.isoformat().replace('+00:00', 'Z')
    elif isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.isoformat().replace('+00:00', 'Z')
    return None


def normalize_timeframe(timeframe: Union[str, int]) -> str:
    """
    Timeframe girişini kanonik formata normalize eder.

    Örnekler:
    - "1D" -> "D"
    - "15m" -> "15"
    - "4h" -> "240"
    - " 60 " -> "60"
    """
    if timeframe is None:
        return ""

    tf = str(timeframe).strip()
    if not tf:
        return ""

    upper_tf = tf.upper()

    alias_map = {
        "1D": "D",
        "1W": "W",
        "1M": "M",
    }
    if upper_tf in alias_map:
        return alias_map[upper_tf]

    if upper_tf in {"D", "W", "M"}:
        return upper_tf

    if upper_tf.endswith("M") and upper_tf[:-1].isdigit():
        return str(int(upper_tf[:-1]))

    if upper_tf.endswith("H") and upper_tf[:-1].isdigit():
        return str(int(upper_tf[:-1]) * 60)

    if upper_tf.endswith("D") and upper_tf[:-1].isdigit():
        days = int(upper_tf[:-1])
        return str(days * 1440)

    if upper_tf.endswith("W") and upper_tf[:-1].isdigit():
        weeks = int(upper_tf[:-1])
        return str(weeks * 10080)

    if upper_tf.isdigit():
        return str(int(upper_tf))

    return upper_tf


def parse_timeframe_minutes(timeframe: str) -> int:
    """
    Timeframe string'ini dakikaya çevirir (genel parser).
    
    Args:
        timeframe: Timeframe string'i (örn: "5m", "15m", "1h", "4h", "1d", "1w")
        
    Returns:
        Dakika cinsinden timeframe
        
    Examples:
        >>> parse_timeframe_minutes("5m")
        5
        >>> parse_timeframe_minutes("15m")
        15
        >>> parse_timeframe_minutes("1h")
        60
        >>> parse_timeframe_minutes("4h")
        240
        >>> parse_timeframe_minutes("1d")
        1440
        >>> parse_timeframe_minutes("1w")
        10080
    """
    timeframe = normalize_timeframe(timeframe).lower()

    if timeframe in {"d", "1d"}:
        return 1440
    if timeframe in {"w", "1w"}:
        return 10080
    if timeframe in {"m", "1m"}:
        return 43200
    
    if timeframe.endswith('m'):
        return int(timeframe[:-1])
    elif timeframe.endswith('h'):
        return int(timeframe[:-1]) * 60
    elif timeframe.endswith('d'):
        return int(timeframe[:-1]) * 1440
    elif timeframe.endswith('w'):
        return int(timeframe[:-1]) * 10080
    else:
        # Sadece sayı ise dakika kabul et
        try:
            return int(timeframe)
        except ValueError:
            logger.warning(f"Bilinmeyen timeframe formatı: {timeframe}, varsayılan 60 dakika kullanılıyor")
            return 60


def timeframe_to_minutes(timeframe: str) -> int:
    """
    Timeframe string'ini dakikaya çevirir (eski format için geriye uyumluluk).
    
    Args:
        timeframe: Timeframe string'i (örn: "1", "5", "60", "D")
        
    Returns:
        Dakika cinsinden timeframe
    """
    normalized = normalize_timeframe(timeframe)
    timeframe_map = {
        "1": 1,
        "3": 3,
        "5": 5,
        "15": 15,
        "30": 30,
        "60": 60,
        "120": 120,
        "240": 240,
        "360": 360,
        "720": 720,
        "D": 1440,
        "W": 10080,
        "M": 43200,
    }
    return timeframe_map.get(normalized, parse_timeframe_minutes(normalized))


def format_timeframe_label(timeframe: Union[str, int]) -> str:
    """
    Timeframe'i kullanıcıya gösterilecek kısa etikete çevirir.

    Örnekler:
    - "240" -> "4h"
    - "15" -> "15m"
    - "D" -> "1d"
    """
    normalized = normalize_timeframe(timeframe)
    if not normalized:
        return ""

    alias_map = {
        "D": "1d",
        "W": "1w",
        "M": "1mo",
    }
    if normalized in alias_map:
        return alias_map[normalized]

    if normalized.isdigit():
        total_minutes = int(normalized)
        if total_minutes > 0 and total_minutes % 1440 == 0:
            return f"{total_minutes // 1440}d"
        if total_minutes > 0 and total_minutes % 60 == 0:
            return f"{total_minutes // 60}h"
        return f"{total_minutes}m"

    return str(timeframe)


def floor_to_timeframe(
    ts: Union[pd.Timestamp, datetime],
    timeframe: str,
) -> pd.Timestamp:
    """
    Timestamp'i belirtilen timeframe'e yuvarlar (floor).
    
    Args:
        ts: Yuvarlanacak timestamp
        timeframe: Timeframe string'i
        
    Returns:
        Yuvarlanmış timestamp
    """
    normalized_ts = ensure_aware_utc(ts)
    if normalized_ts is None:
        raise ValueError("ts cannot be None")

    minutes = timeframe_to_minutes(timeframe)
    if minutes >= 1440:  # Günlük veya daha büyük
        return normalized_ts.floor('D')

    freq = f'{minutes}T'
    return normalized_ts.floor(freq)


def calculate_atr(df: pd.DataFrame, period: int = 14, end_idx: Optional[int] = None) -> float:
    """
    Average True Range (ATR) hesaplar.
    
    Args:
        df: Mum verileri DataFrame'i (high, low, close sütunları içermeli)
        period: ATR periyodu (varsayılan: 14)
        end_idx: Hesaplama için son index (None ise tüm veri kullanılır)
        
    Returns:
        Hesaplanan ATR değeri (float)
        
    Examples:
        >>> atr = calculate_atr(candles, period=14)
        >>> atr = calculate_atr(candles, period=14, end_idx=100)
    """
    if df.empty or 'high' not in df or 'low' not in df or 'close' not in df:
        return 0.0
    
    # Belirli bir index'e kadar slice al
    if end_idx is not None:
        df = df.head(end_idx + 1)
    
    high = _as_series(pd.to_numeric(df["high"], errors="coerce"))
    low = _as_series(pd.to_numeric(df["low"], errors="coerce"))
    close = _as_series(pd.to_numeric(df["close"], errors="coerce"))
    shifted_close = _as_series(close.shift(1))
    prev_close = _as_series(shifted_close.where(shifted_close.notna(), close))

    true_range = _as_series(
        pd.concat(
            [
                high - low,
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
    )

    # ATR hesapla (EMA kullanarak)
    atr = _as_series(true_range.ewm(span=period, adjust=False).mean()).iloc[-1]
    
    return float(atr) if pd.notna(atr) else 0.0


def resolve_mss_stop_details(
    entry_price: float,
    direction: str,
    stop_anchor_high: Optional[float] = None,
    stop_anchor_low: Optional[float] = None,
    atr_value: Optional[float] = None,
    stop_floor_mode: Optional[str] = "atr",
    stop_floor_atr_mult: Optional[float] = 0.35,
    event_candle_range: Optional[float] = None,
    stop_floor_range_cap_mult: Optional[float] = 2.0,
) -> Optional[Dict[str, Any]]:
    """
    MSS event mumu wick seviyesi ve ATR floor kullanarak nihai stop detaylarını döndürür.

    Veri kontratı:
    - LONG için anchor `stop_anchor_low`, SHORT için `stop_anchor_high` kullanılır.
    - ATR floor, gerçek entry fiyatına göre minimum stop mesafesi tanımlar.
    - LONG: daha aşağıdaki seviye seçilir. SHORT: daha yukarıdaki seviye seçilir.
    """
    try:
        entry = float(entry_price)
    except (TypeError, ValueError):
        return None

    if not math.isfinite(entry) or entry <= 0:
        return None

    direction_norm = str(getattr(direction, "value", direction) or "").strip().lower()
    if direction_norm not in {"long", "short"}:
        return None

    candidates: list[float] = []
    raw_floor_distance = None
    effective_floor_distance = None
    atr_floor_capped = False

    try:
        anchor_high = float(stop_anchor_high) if stop_anchor_high is not None else None
    except (TypeError, ValueError):
        anchor_high = None
    try:
        anchor_low = float(stop_anchor_low) if stop_anchor_low is not None else None
    except (TypeError, ValueError):
        anchor_low = None

    if direction_norm == "long":
        if anchor_low is not None and math.isfinite(anchor_low) and anchor_low > 0:
            candidates.append(anchor_low)
    else:
        if anchor_high is not None and math.isfinite(anchor_high) and anchor_high > 0:
            candidates.append(anchor_high)

    floor_mode = str(stop_floor_mode or "").strip().lower()
    try:
        atr_mult = float(stop_floor_atr_mult) if stop_floor_atr_mult is not None else 0.0
    except (TypeError, ValueError):
        atr_mult = 0.0

    try:
        atr = float(atr_value) if atr_value is not None else None
    except (TypeError, ValueError):
        atr = None
    try:
        candle_range = float(event_candle_range) if event_candle_range is not None else None
    except (TypeError, ValueError):
        candle_range = None
    try:
        range_cap_mult = (
            float(stop_floor_range_cap_mult)
            if stop_floor_range_cap_mult is not None
            else 0.0
        )
    except (TypeError, ValueError):
        range_cap_mult = 0.0

    if (
        floor_mode == "atr"
        and atr is not None
        and math.isfinite(atr)
        and atr > 0
        and math.isfinite(atr_mult)
        and atr_mult > 0
    ):
        raw_floor_distance = atr * atr_mult
        effective_floor_distance = raw_floor_distance
        if (
            candle_range is not None
            and math.isfinite(candle_range)
            and candle_range > 0
            and math.isfinite(range_cap_mult)
            and range_cap_mult > 0
        ):
            range_cap_distance = candle_range * range_cap_mult
            if math.isfinite(range_cap_distance) and range_cap_distance > 0:
                effective_floor_distance = min(raw_floor_distance, range_cap_distance)
                atr_floor_capped = effective_floor_distance < raw_floor_distance
        if direction_norm == "long":
            candidates.append(entry - effective_floor_distance)
        else:
            candidates.append(entry + effective_floor_distance)

    if not candidates:
        return None

    stop_level = min(candidates) if direction_norm == "long" else max(candidates)
    if not math.isfinite(stop_level) or stop_level <= 0:
        return None

    if direction_norm == "long" and stop_level >= entry:
        return None
    if direction_norm == "short" and stop_level <= entry:
        return None

    return {
        "stop_level": float(stop_level),
        "raw_atr_floor_distance": float(raw_floor_distance) if raw_floor_distance is not None else None,
        "effective_atr_floor_distance": (
            float(effective_floor_distance)
            if effective_floor_distance is not None
            else None
        ),
        "atr_floor_capped": bool(atr_floor_capped),
    }


def resolve_mss_stop_level(
    entry_price: float,
    direction: str,
    stop_anchor_high: Optional[float] = None,
    stop_anchor_low: Optional[float] = None,
    atr_value: Optional[float] = None,
    stop_floor_mode: Optional[str] = "atr",
    stop_floor_atr_mult: Optional[float] = 0.35,
    event_candle_range: Optional[float] = None,
    stop_floor_range_cap_mult: Optional[float] = 2.0,
) -> Optional[float]:
    details = resolve_mss_stop_details(
        entry_price=entry_price,
        direction=direction,
        stop_anchor_high=stop_anchor_high,
        stop_anchor_low=stop_anchor_low,
        atr_value=atr_value,
        stop_floor_mode=stop_floor_mode,
        stop_floor_atr_mult=stop_floor_atr_mult,
        event_candle_range=event_candle_range,
        stop_floor_range_cap_mult=stop_floor_range_cap_mult,
    )
    if not details:
        return None
    stop_level = details.get("stop_level")
    try:
        return float(stop_level) if stop_level is not None else None
    except (TypeError, ValueError):
        return None


# Pydantic versiyon kontrolü
try:
    import pydantic
    PYDANTIC_V1 = int(pydantic.VERSION.split('.')[0]) < 2
except Exception:
    PYDANTIC_V1 = False
