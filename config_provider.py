"""
ConfigProvider: ENV tabanlı SSoT konfigürasyon yükleyici.
Tüm modüllerde (canlı ve backtest) ortak konfigürasyonlar bu modülden DI ile alınır.
"""

from __future__ import annotations

import os
import logging
import math
from typing import Optional, Dict, Any, List, Sequence

from execution_policy import normalize_min_sl_distance_behavior
from schemas import (
    AppRuntimeConfig,
    BacktestRuntimeConfig,
    BybitRuntimeConfig,
    CopyTradeConfig,
    DataLoaderConfig,
    TradingConfig,
    RiskManagementConfig,
    FTSConfig,
)
from utils import get_profit_ratchet_levels, normalize_timeframe


DEFAULT_MAIN_TIMEFRAME = "15"
DEFAULT_BACKTEST_TIMEFRAMES = DEFAULT_MAIN_TIMEFRAME
DEFAULT_HTF_TIMEFRAMES = "60,240"
DEFAULT_TRIGGER_TIMEFRAME = "5"


def _env_str(key: str, default: str, context: Optional[str] = None) -> str:
    """Context-aware string environment variable fetcher."""
    if context:
        ctx_key = f"{context.upper()}_{key}"
        val = os.getenv(ctx_key)
        if val is not None:
            return val
    return os.getenv(key, default)


def _env_source(key: str, context: Optional[str] = None) -> str:
    """Bir değerin hangi ENV anahtarından geldiğini döndürür."""
    if context:
        ctx_key = f"{context.upper()}_{key}"
        if os.getenv(ctx_key) is not None:
            return ctx_key
    if os.getenv(key) is not None:
        return key
    return "default"


def env_bool(name: str, default: bool, context: Optional[str] = None) -> bool:
    """
    Uygulama genelinde kullanılacak merkezi boolean ENV parser'ı.
    Önce CONTEXT_NAME, sonra NAME anahtarını kontrol eder.
    """
    raw_val = _env_str(name, "", context)
    if raw_val == "":
        return default
    return raw_val.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_bool(name: str, default: bool, context: Optional[str] = None) -> bool:
    """Geriye uyumluluk için iç kullanım alias'ı."""
    return env_bool(name=name, default=default, context=context)

def _env_int(name: str, default: int, context: Optional[str] = None) -> int:
    """Context-aware integer environment variable fetcher."""
    raw_val = _env_str(name, "", context)
    if raw_val == "":
        return default
    try:
        return int(raw_val)
    except (ValueError, TypeError):
        return default

def _env_float(name: str, default: float, context: Optional[str] = None) -> float:
    """Context-aware float environment variable fetcher."""
    raw_val = _env_str(name, "", context)
    if raw_val == "":
        return default
    try:
        return float(raw_val)
    except (ValueError, TypeError):
        return default


def _hours_to_seconds(hours: float, default_seconds: int) -> int:
    if not math.isfinite(hours) or hours <= 0:
        return default_seconds
    return max(1, int(hours * 3600))


def build_trading_config(context: str = "backtest") -> TradingConfig:
    """
    TradingConfig (SSoT) oluşturur - SMC stratejisi için sadeleştirilmiş versiyon.
    """
    normalized_context = (context or "").strip().lower() or "backtest"
    default_risk_per_trade_usd = 0.0 if normalized_context == "live" else 5.0

    # RiskManagementConfig'i ENV parametreleriyle besle (SSoT)
    be_trigger_r_val = _env_float("BE_TRIGGER_R", 1.8, context=normalized_context)

    risk_management = RiskManagementConfig(
        enabled=_env_bool("RISK_MANAGEMENT_ENABLED", True, context=normalized_context),
        breakeven_enabled=_env_bool("RISK_MANAGEMENT_BREAKEVEN_ENABLED", True, context=normalized_context),
        be_trigger_r=be_trigger_r_val,
        
        # ATR Trailing Stop
        atr_trailing_enabled=_env_bool("ATR_TRAILING_ENABLED", True, context=normalized_context),
        atr_trailing_multiplier=_env_float("ATR_TRAILING_MULTIPLIER", 2.2, context=normalized_context),
        atr_period=_env_int("ATR_PERIOD", 14, context=normalized_context),
        
        # High R Profit Ratchet (7 Seviyeli)
        high_r_threshold_0=_env_float("HIGH_R_THRESHOLD_0", 1.5, context=normalized_context),
        lock_r_amount_0=_env_float("LOCK_R_AMOUNT_0", 1.0, context=normalized_context),
        high_r_threshold=_env_float("HIGH_R_THRESHOLD", 2.0, context=normalized_context),
        lock_r_amount=_env_float("LOCK_R_AMOUNT", 1.5, context=normalized_context),
        high_r_threshold_1=_env_float("HIGH_R_THRESHOLD_1", 2.5, context=normalized_context),
        lock_r_amount_1=_env_float("LOCK_R_AMOUNT_1", 2.0, context=normalized_context),
        high_r_threshold_2=_env_float("HIGH_R_THRESHOLD_2", 3.0, context=normalized_context),
        lock_r_amount_2=_env_float("LOCK_R_AMOUNT_2", 2.5, context=normalized_context),
        high_r_threshold_3=_env_float("HIGH_R_THRESHOLD_3", 3.5, context=normalized_context),
        lock_r_amount_3=_env_float("LOCK_R_AMOUNT_3", 3.0, context=normalized_context),
        high_r_threshold_4=_env_float("HIGH_R_THRESHOLD_4", 4.0, context=normalized_context),
        lock_r_amount_4=_env_float("LOCK_R_AMOUNT_4", 3.5, context=normalized_context),
        super_r_threshold=_env_float("SUPER_R_THRESHOLD", 4.0, context=normalized_context),
        super_lock_r=_env_float("SUPER_LOCK_R", 3.5, context=normalized_context),
        
        # Kısmi Kar Alma (Partial Profit)
        partial_profit_enabled=_env_bool("PARTIAL_PROFIT_ENABLED", True, context=normalized_context),
        partial_profit_after_be_r=_env_float("PARTIAL_PROFIT_AFTER_BE_R", 0.5, context=normalized_context),
        partial_profit_fraction=_env_float("PARTIAL_PROFIT_FRACTION", 0.5, context=normalized_context),
        
        # Maker-Exit Ayarları
        # BE_MAKER_EXIT_ENABLED geriye uyumluluk için okunur; TradeExecutor BE'de exit açmaz.
        be_maker_exit_enabled=_env_bool("BE_MAKER_EXIT_ENABLED", False, context=normalized_context),
        atr_maker_exit_enabled=_env_bool("ATR_MAKER_EXIT_ENABLED", True, context=normalized_context),
    )
    _validate_risk_management_values(risk_management)

    entry_timeout_bars_val = _env_int("ENTRY_TIMEOUT_BARS", 2, context=normalized_context)
    symbols = _parse_symbol_list(_env_str("SYMBOLS", "", context=normalized_context)) or []
    min_sl_distance_behavior = normalize_min_sl_distance_behavior(
        _env_str(
            "MIN_SL_DISTANCE_BEHAVIOR",
            "skip",
            context=normalized_context,
        )
    )

    return TradingConfig(
        risk_management=risk_management,

        leverage=_env_int("LEVERAGE", 10, context=normalized_context),

        # Runtime risk/execution settings (SSoT)
        risk_percentage_per_trade=_env_float("RISK_PERCENTAGE_PER_TRADE", 0.0, context=normalized_context),
        risk_per_trade_usd=_env_float("RISK_PER_TRADE_USD", default_risk_per_trade_usd, context=normalized_context),
        default_risk_factor=_env_float("DEFAULT_RISK_FACTOR", 1.0, context=normalized_context),
        max_concurrent_trades=_env_int("MAX_CONCURRENT_TRADES", 1, context=normalized_context),
        trade_execution_enabled=_env_bool("TRADE_EXECUTION_ENABLED", False, context=normalized_context),
        slippage_pct=_env_float("SLIPPAGE_PCT", 0.0005, context=normalized_context),
        maker_fee_rate=_env_float("MAKER_FEE_RATE", 0.0002, context=normalized_context),
        taker_fee_rate=_env_float("TAKER_FEE_RATE", 0.00055, context=normalized_context),
        use_computed_breakeven_for_sl=_env_bool("USE_COMPUTED_BREAKEVEN_FOR_SL", True, context=normalized_context),
        position_mode=_env_str("POSITION_MODE", "cross", context=normalized_context).strip().lower(),
        max_signal_sl_distance_pct=_env_float("MAX_SIGNAL_SL_DISTANCE_PCT", 6.0, context=normalized_context),
        breakout_reclaim_exit_enabled=_env_bool(
            "BREAKOUT_RECLAIM_EXIT_ENABLED",
            True,
            context=normalized_context,
        ),
        breakout_reclaim_exit_bars=_env_int(
            "BREAKOUT_RECLAIM_EXIT_BARS",
            2,
            context=normalized_context,
        ),
        pattern_dedup_window_bars=max(
            0,
            _env_int("PATTERN_DEDUP_WINDOW_BARS", 0, context=normalized_context),
        ),
        
        # Pozisyon büyüklüğü güvenlik limitleri
        # NOT: MIN_SL_DISTANCE_PCT (execute_signal'deki stop düzeltme) ile FARKLI!
        # Bu parametre pozisyon büyüklüğü hesabında kullanılır (güvenlik limiti)
        min_sl_distance_pct=_env_float("MIN_SL_DISTANCE_PCT", 0.5, context=normalized_context),
        # Dar SL davranışı: "skip" (canlı default) | "widen" (ortak min-SL policy)
        min_sl_distance_behavior=min_sl_distance_behavior,
        max_notional_multiplier=_env_float("MAX_NOTIONAL_MULTIPLIER", 0.5, context=normalized_context),

        # Bar-bazlı timeout (SMC için)
        entry_timeout_bars=entry_timeout_bars_val,
        entry_fill_tolerance_pct=_env_float("SMC_TOLERANCE_PCT", 0.15, context=normalized_context),
        entry_fill_tolerance_ticks=_env_int("SMC_TOLERANCE_TICKS", 3, context=normalized_context),
        
        # PostOnly Limit Emirleri (Maker-Only)
        entry_post_only=_env_bool("ENTRY_POST_ONLY", True, context=normalized_context),
        maker_exit_update_interval_ms=max(
            0,
            _env_int(
                "MAKER_EXIT_UPDATE_INTERVAL_MS",
                500,
                context=normalized_context,
            ),
        ),
        maker_exit_max_retries=max(
            0,
            _env_int(
                "MAKER_EXIT_MAX_RETRIES",
                3,
                context=normalized_context,
            ),
        ),
        paper_maker_exit_fill_policy=_env_str(
            "PAPER_MAKER_EXIT_FILL_POLICY",
            "immediate",
            context=normalized_context,
        ).strip().lower(),
        paper_maker_exit_fill_delay_seconds=max(
            0,
            _env_int(
                "PAPER_MAKER_EXIT_FILL_DELAY_SECONDS",
                0,
                context=normalized_context,
            ),
        ),
        
        # Yabancı Pozisyon Sahiplenme Koruması
        # False: Bot dışında açılan pozisyonları yoksay (hibrit hesap güvenliği)
        # True: Borsadaki tüm pozisyonları sahiplen (tek bot kullanımı)
        adopt_external_positions=_env_bool("ADOPT_EXTERNAL_POSITIONS", False, context=normalized_context),
        cancel_orphan_entry_orders=_env_bool(
            "CANCEL_ORPHAN_ENTRY_ORDERS",
            True,
            context=normalized_context,
        ),

        # Canlı güvenlik validasyonu için runtime alanları
        allow_live_trading=_env_bool("ALLOW_LIVE_TRADING", False, context=normalized_context),
        bybit_base_url=_env_str("BYBIT_BASE_URL", "https://api.bybit.com", context=normalized_context).strip(),
        api_key_present=bool(_env_str("API_KEY", "", context=normalized_context).strip()),
        api_secret_present=bool(_env_str("API_SECRET", "", context=normalized_context).strip()),
        symbols=symbols,
    )


def _env_optional_int(key: str, context: Optional[str] = None) -> Optional[int]:
    raw_value = _env_str(key, "", context=context).strip()
    if raw_value == "":
        return None
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return None


def _env_optional_float(key: str, context: Optional[str] = None) -> Optional[float]:
    raw_value = _env_str(key, "", context=context).strip()
    if raw_value == "":
        return None
    try:
        return float(raw_value)
    except (TypeError, ValueError):
        return None


def build_data_loader_config(context: str = "live") -> DataLoaderConfig:
    """DataLoader cache ayarlarını ENV'den SSoT olarak üretir."""
    normalized_context = (context or "").strip().lower() or "live"
    return DataLoaderConfig(
        cache_enabled=_env_bool(
            "CANDLE_CACHE_ENABLED",
            True,
            context=normalized_context,
        ),
        cache_incremental_limit=max(
            3,
            _env_int(
                "CANDLE_INCREMENTAL_LIMIT",
                20,
                context=normalized_context,
            ),
        ),
        cache_min_refresh_sec=max(
            0.0,
            _env_float(
                "CANDLE_CACHE_MIN_REFRESH_SEC",
                2.0,
                context=normalized_context,
            ),
        ),
        cache_close_only=_env_bool(
            "CANDLE_CACHE_ON_CANDLE_CLOSE",
            True,
            context=normalized_context,
        ),
        cache_close_grace_sec=max(
            0.0,
            _env_float(
                "CANDLE_CACHE_CLOSE_GRACE_SEC",
                2.0,
                context=normalized_context,
            ),
        ),
        per_symbol_fetch_jitter_min_ms=max(
            0,
            _env_int(
                "PER_SYMBOL_FETCH_JITTER_MIN_MS",
                150,
                context=normalized_context,
            ),
        ),
        per_symbol_fetch_jitter_max_ms=max(
            0,
            _env_int(
                "PER_SYMBOL_FETCH_JITTER_MAX_MS",
                350,
                context=normalized_context,
            ),
        ),
    )


def build_copy_trade_config(context: str = "live") -> CopyTradeConfig:
    """
    CopyTradeManager için DI config üretir.

    Veri kontratı:
    - Secret değerler yalnız follower client başlatmak için döner.
    - Context-aware ENV desteklenir: LIVE_COPY_API_KEY, COPY_API_KEY vb.
    """
    normalized_context = (context or "").strip().lower() or "live"
    position_mode = _env_str(
        "COPY_POSITION_MODE",
        "",
        context=normalized_context,
    ).strip().lower()

    return CopyTradeConfig(
        enabled=_env_bool("COPY_TRADE_ENABLED", False, context=normalized_context),
        api_key=_env_str("COPY_API_KEY", "", context=normalized_context).strip(),
        api_secret=_env_str("COPY_API_SECRET", "", context=normalized_context).strip(),
        follower_name=_env_str(
            "COPY_FOLLOWER_NAME",
            "Follower-1",
            context=normalized_context,
        ).strip() or "Follower-1",
        risk_per_trade_usd=_env_optional_float(
            "COPY_RISK_PER_TRADE_USD",
            context=normalized_context,
        ),
        leverage=_env_optional_int("COPY_LEVERAGE", context=normalized_context),
        position_mode=position_mode or None,
        max_concurrent_trades=_env_optional_int(
            "COPY_MAX_CONCURRENT_TRADES",
            context=normalized_context,
        ),
    )


def build_bybit_runtime_config(context: str = "live") -> BybitRuntimeConfig:
    """
    BybitClient için DI runtime config üretir.

    Veri kontratı:
    - Secret değerler yalnız client başlatmak için döner; log/rapor satırlarına yazılmaz.
    - LIVE_API_KEY/LIVE_API_SECRET, live context'te API_KEY/API_SECRET üstüne önceliklidir.
    """
    normalized_context = (context or "").strip().lower() or "live"
    if normalized_context == "live":
        api_key = os.getenv("LIVE_API_KEY") or os.getenv("API_KEY", "")
        api_secret = os.getenv("LIVE_API_SECRET") or os.getenv("API_SECRET", "")
    else:
        api_key = _env_str("API_KEY", "", context=normalized_context)
        api_secret = _env_str("API_SECRET", "", context=normalized_context)

    position_mode_override = _env_str(
        "BYBIT_POSITION_MODE",
        "",
        context=normalized_context,
    ).strip().upper()

    return BybitRuntimeConfig(
        api_key=str(api_key or ""),
        api_secret=str(api_secret or ""),
        base_url=_env_str(
            "BYBIT_BASE_URL",
            "https://api.bybit.com",
            context=normalized_context,
        ).strip(),
        timeout_connect=_env_float(
            "BYBIT_TIMEOUT_CONNECT",
            3.05,
            context=normalized_context,
        ),
        timeout_read=_env_float(
            "BYBIT_TIMEOUT_READ",
            10.0,
            context=normalized_context,
        ),
        rate_limit_per_sec=_env_float(
            "BYBIT_RATE_LIMIT_PER_SEC",
            10.0,
            context=normalized_context,
        ),
        position_mode_override=position_mode_override or None,
    )


def validate_live_execution_config(
    trading_config: TradingConfig,
    symbols: Optional[Sequence[str]] = None,
) -> None:
    """
    Canlı emir açmadan önce tek fail-fast güvenlik kapısı.

    Veri kontratı:
    - `trading_config`, build_trading_config(context="live") çıktısı olmalıdır.
    - Secret değerler bu fonksiyona taşınmaz; sadece varlık bilgisi doğrulanır.
    """
    if not bool(getattr(trading_config, "trade_execution_enabled", False)):
        return

    errors: List[str] = []
    symbol_list = [
        str(symbol).strip()
        for symbol in (symbols or trading_config.symbols or [])
        if str(symbol).strip()
    ]
    position_mode = (
        str(getattr(trading_config, "position_mode", "") or "")
        .strip()
        .lower()
    )
    base_url = str(getattr(trading_config, "bybit_base_url", "") or "").strip()

    def _finite_number(value: Any) -> Optional[float]:
        if not isinstance(value, (int, float)):
            return None
        numeric_value = float(value)
        return numeric_value if math.isfinite(numeric_value) else None

    def _coerce_finite_float(value: Any, default: float = 0.0) -> float:
        if value is None:
            return default
        try:
            numeric_value = float(value)
        except (TypeError, ValueError):
            return default
        return numeric_value if math.isfinite(numeric_value) else default

    if not bool(getattr(trading_config, "allow_live_trading", False)):
        errors.append("ALLOW_LIVE_TRADING=true olmadan canlı emir açılmaz.")
    if not bool(getattr(trading_config, "api_key_present", False)):
        errors.append("API_KEY eksik.")
    if not bool(getattr(trading_config, "api_secret_present", False)):
        errors.append("API_SECRET eksik.")
    if not base_url.startswith("https://"):
        errors.append("BYBIT_BASE_URL https:// ile başlamalı.")
    if not symbol_list:
        errors.append("SYMBOLS boş olamaz.")

    leverage = getattr(trading_config, "leverage", None)
    if not isinstance(leverage, int) or leverage < 1 or leverage > 125:
        errors.append("LEVERAGE 1 ile 125 arasında bir tam sayı olmalı.")
    if position_mode not in {"cross", "isolated"}:
        errors.append("POSITION_MODE yalnızca cross veya isolated olabilir.")

    risk_pct = _coerce_finite_float(
        getattr(trading_config, "risk_percentage_per_trade", 0.0),
    )
    risk_usd = _coerce_finite_float(
        getattr(trading_config, "risk_per_trade_usd", 0.0),
    )
    if risk_pct <= 0 and risk_usd <= 0:
        errors.append("RISK_PERCENTAGE_PER_TRADE veya RISK_PER_TRADE_USD değerlerinden en az biri > 0 olmalı.")

    default_risk_factor = _coerce_finite_float(
        getattr(trading_config, "default_risk_factor", 1.0),
        default=1.0,
    )
    if default_risk_factor <= 0:
        errors.append("DEFAULT_RISK_FACTOR pozitif ve sonlu olmalı.")

    numeric_limits = {
        "MAX_CONCURRENT_TRADES": getattr(trading_config, "max_concurrent_trades", None),
        "MIN_SL_DISTANCE_PCT": getattr(trading_config, "min_sl_distance_pct", None),
        "MAX_NOTIONAL_MULTIPLIER": getattr(trading_config, "max_notional_multiplier", None),
        "MAX_SIGNAL_SL_DISTANCE_PCT": getattr(trading_config, "max_signal_sl_distance_pct", None),
    }
    for name, value in numeric_limits.items():
        numeric_value = _finite_number(value)
        if numeric_value is None or numeric_value <= 0:
            errors.append(f"{name} pozitif ve sonlu olmalı.")

    for name in ("slippage_pct", "maker_fee_rate", "taker_fee_rate"):
        value = getattr(trading_config, name, None)
        numeric_value = _finite_number(value)
        if numeric_value is None or numeric_value < 0 or numeric_value > 0.01:
            errors.append(f"{name.upper()} 0 ile 0.01 arasında olmalı.")

    if errors:
        msg = " ".join(errors)
        logging.critical(f"Canlı işlem konfigürasyonu geçersiz: {msg}")
        raise ValueError(msg)


def describe_config_sources(
    context: str,
    trading_config: Optional[TradingConfig] = None,
    smc_config: Optional[FTSConfig] = None,
) -> List[Dict[str, Any]]:
    """Live/backtest parity raporu için config değerlerini ENV kaynaklarıyla döndürür."""
    normalized_context = (context or "").strip().lower() or "backtest"
    rows: List[Dict[str, Any]] = []

    def _append(
        section: str,
        field_name: str,
        env_key: str,
        value: Any,
        env_context: Optional[str],
    ) -> None:
        rows.append(
            {
                "section": section,
                "field": field_name,
                "value": value,
                "source": _env_source(env_key, env_context),
            }
        )

    if trading_config is not None:
        trading_fields = [
            ("risk_per_trade_usd", "RISK_PER_TRADE_USD"),
            ("risk_percentage_per_trade", "RISK_PERCENTAGE_PER_TRADE"),
            ("default_risk_factor", "DEFAULT_RISK_FACTOR"),
            ("max_concurrent_trades", "MAX_CONCURRENT_TRADES"),
            ("trade_execution_enabled", "TRADE_EXECUTION_ENABLED"),
            ("allow_live_trading", "ALLOW_LIVE_TRADING"),
            ("leverage", "LEVERAGE"),
            ("position_mode", "POSITION_MODE"),
            ("slippage_pct", "SLIPPAGE_PCT"),
            ("maker_fee_rate", "MAKER_FEE_RATE"),
            ("taker_fee_rate", "TAKER_FEE_RATE"),
            ("use_computed_breakeven_for_sl", "USE_COMPUTED_BREAKEVEN_FOR_SL"),
            ("entry_timeout_bars", "ENTRY_TIMEOUT_BARS"),
            ("entry_fill_tolerance_pct", "SMC_TOLERANCE_PCT"),
            ("entry_fill_tolerance_ticks", "SMC_TOLERANCE_TICKS"),
            ("entry_post_only", "ENTRY_POST_ONLY"),
            ("maker_exit_update_interval_ms", "MAKER_EXIT_UPDATE_INTERVAL_MS"),
            ("maker_exit_max_retries", "MAKER_EXIT_MAX_RETRIES"),
            ("paper_maker_exit_fill_policy", "PAPER_MAKER_EXIT_FILL_POLICY"),
            ("paper_maker_exit_fill_delay_seconds", "PAPER_MAKER_EXIT_FILL_DELAY_SECONDS"),
            ("adopt_external_positions", "ADOPT_EXTERNAL_POSITIONS"),
            ("cancel_orphan_entry_orders", "CANCEL_ORPHAN_ENTRY_ORDERS"),
            ("min_sl_distance_pct", "MIN_SL_DISTANCE_PCT"),
            ("min_sl_distance_behavior", "MIN_SL_DISTANCE_BEHAVIOR"),
            ("max_notional_multiplier", "MAX_NOTIONAL_MULTIPLIER"),
            ("max_signal_sl_distance_pct", "MAX_SIGNAL_SL_DISTANCE_PCT"),
            ("breakout_reclaim_exit_enabled", "BREAKOUT_RECLAIM_EXIT_ENABLED"),
            ("breakout_reclaim_exit_bars", "BREAKOUT_RECLAIM_EXIT_BARS"),
            ("bybit_base_url", "BYBIT_BASE_URL"),
            ("symbols", "SYMBOLS"),
        ]
        for field_name, env_key in trading_fields:
            _append(
                "trading",
                field_name,
                env_key,
                getattr(trading_config, field_name, None),
                normalized_context,
            )
        _append(
            "trading",
            "api_key_present",
            "API_KEY",
            trading_config.api_key_present,
            normalized_context,
        )
        _append(
            "trading",
            "api_secret_present",
            "API_SECRET",
            trading_config.api_secret_present,
            normalized_context,
        )

        risk_management = getattr(trading_config, "risk_management", None)
        if risk_management is not None:
            risk_management_fields = [
                ("enabled", "RISK_MANAGEMENT_ENABLED"),
                ("breakeven_enabled", "BREAKEVEN_ENABLED"),
                ("be_trigger_r", "BE_TRIGGER_R"),
                ("atr_trailing_enabled", "ATR_TRAILING_ENABLED"),
                ("atr_trailing_multiplier", "ATR_TRAILING_MULTIPLIER"),
                ("atr_period", "ATR_PERIOD"),
                ("partial_profit_enabled", "PARTIAL_PROFIT_ENABLED"),
                ("partial_profit_after_be_r", "PARTIAL_PROFIT_AFTER_BE_R"),
                ("partial_profit_fraction", "PARTIAL_PROFIT_FRACTION"),
            ]
            for field_name, env_key in risk_management_fields:
                _append(
                    "risk_management",
                    field_name,
                    env_key,
                    getattr(risk_management, field_name, None),
                    normalized_context,
                )

    if smc_config is not None:
        prefix = "SMC" if normalized_context == "live" else "BACKTEST_SMC"
        prefixed_fields = [
            ("pivot_left", f"{prefix}_PIVOT_LEFT"),
            ("stop_mode", f"{prefix}_STOP_MODE"),
            ("stop_buffer_pct", f"{prefix}_STOP_BUFFER_PCT"),
            ("tp_r", f"{prefix}_TP_R"),
            ("min_pivot_range_pct", f"{prefix}_MIN_PIVOT_RANGE_PCT"),
            ("max_pivot_range_pct", f"{prefix}_MAX_PIVOT_RANGE_PCT"),
        ]
        for field_name, env_key in prefixed_fields:
            _append("smc", field_name, env_key, getattr(smc_config, field_name, None), None)

        smc_fields = [
            ("mss_bos_mode_enabled", "MSS_BOS_MODE_ENABLED"),
            ("internal_mss_enabled", "INTERNAL_MSS_ENABLED"),
            ("swing_mss_enabled", "SWING_MSS_ENABLED"),
            ("internal_bos_enabled", "INTERNAL_BOS_ENABLED"),
            ("swing_bos_enabled", "SWING_BOS_ENABLED"),
            ("include_forming_candle", "INCLUDE_FORMING_CANDLE"),
            ("breakout_mode", "BREAKOUT_MODE"),
            ("breakout_validation_enabled", "BREAKOUT_VALIDATION_ENABLED"),
            ("breakout_entry_mode", "BREAKOUT_ENTRY_MODE"),
            ("breakout_min_score", "BREAKOUT_MIN_SCORE"),
            ("breakout_a_score", "BREAKOUT_A_SCORE"),
            ("breakout_b_score", "BREAKOUT_B_SCORE"),
            ("breakout_c_score", "BREAKOUT_C_SCORE"),
            ("breakout_min_body_ratio", "BREAKOUT_MIN_BODY_RATIO"),
            ("breakout_min_range_atr", "BREAKOUT_MIN_RANGE_ATR"),
            ("breakout_strong_range_atr", "BREAKOUT_STRONG_RANGE_ATR"),
            ("breakout_min_close_beyond_atr", "BREAKOUT_MIN_CLOSE_BEYOND_ATR"),
            ("breakout_strong_close_beyond_atr", "BREAKOUT_STRONG_CLOSE_BEYOND_ATR"),
            ("breakout_max_opposite_wick_ratio", "BREAKOUT_MAX_OPPOSITE_WICK_RATIO"),
            ("breakout_min_close_location", "BREAKOUT_MIN_CLOSE_LOCATION"),
            ("breakout_confirmation_bars", "BREAKOUT_CONFIRMATION_BARS"),
            ("breakout_max_candle_range_atr", "BREAKOUT_MAX_CANDLE_RANGE_ATR"),
            ("breakout_max_stop_distance_pct", "BREAKOUT_MAX_STOP_DISTANCE_PCT"),
            ("breakout_a_entry_timeout_bars", "BREAKOUT_A_ENTRY_TIMEOUT_BARS"),
            ("breakout_b_entry_timeout_bars", "BREAKOUT_B_ENTRY_TIMEOUT_BARS"),
            ("breakout_c_entry_timeout_bars", "BREAKOUT_C_ENTRY_TIMEOUT_BARS"),
            ("breakout_c_max_close_beyond_pct", "BREAKOUT_C_MAX_CLOSE_BEYOND_PCT"),
            ("breakout_reclaim_exit_enabled", "BREAKOUT_RECLAIM_EXIT_ENABLED"),
            ("breakout_reclaim_exit_bars", "BREAKOUT_RECLAIM_EXIT_BARS"),
            ("backtest_allow_stale_events_for_analysis", "BACKTEST_ALLOW_STALE_EVENTS_FOR_ANALYSIS"),
            ("displacement_tracking_enabled", "DISPLACEMENT_TRACKING_ENABLED"),
            (
                "mss_displacement_aggressive_entry_enabled",
                "MSS_DISPLACEMENT_AGGRESSIVE_ENTRY_ENABLED",
            ),
            ("mss_displacement_entry_buffer_mult", "MSS_DISPLACEMENT_ENTRY_BUFFER_MULT"),
            ("entry_touch_tolerance_pct", "ENTRY_TOUCH_TOLERANCE_PCT"),
            ("internal_mss_entry_buffer_pct", "INTERNAL_MSS_ENTRY_BUFFER_PCT"),
            ("internal_bos_entry_buffer_pct", "INTERNAL_BOS_ENTRY_BUFFER_PCT"),
            ("swing_mss_entry_buffer_pct", "SWING_MSS_ENTRY_BUFFER_PCT"),
            ("swing_bos_entry_buffer_pct", "SWING_BOS_ENTRY_BUFFER_PCT"),
        ]
        for field_name, env_key in smc_fields:
            value = getattr(smc_config, field_name, None)
            _append("smc", field_name, env_key, value, normalized_context)

    return rows


def format_config_source_summary(rows: Sequence[Dict[str, Any]]) -> str:
    """Config kaynak satırlarını log/markdown için kısa tabloya çevirir."""
    lines = ["section | field | value | source", "--- | --- | --- | ---"]
    for row in rows:
        lines.append(
            f"{row.get('section', '')} | {row.get('field', '')} | "
            f"{row.get('value', '')} | {row.get('source', '')}"
        )
    return "\n".join(lines)


def _validate_risk_management_values(risk_management: RiskManagementConfig) -> None:
    """
    Risk yönetimi ENV parametreleri için aralık ve geçerlilik kontrolleri.
    Hatalı durumda kullanıcı dostu mesajı logger.error ile loglar ve ValueError fırlatır (fail-fast).
    Kurallar:
      - BE_TRIGGER_R: 0 veya daha büyük ve sonlu olmalı
      - Partial/High-R/ATR sıralaması BE fazını bozmayacak şekilde monotonik olmalı
    """
    errors: list[str] = []

    def _finite(name: str, val: float) -> bool:
        return isinstance(val, (int, float)) and math.isfinite(float(val))

    be_trigger_r = float(getattr(risk_management, "be_trigger_r", 0.0) or 0.0)
    partial_profit_after_be_r = float(getattr(risk_management, "partial_profit_after_be_r", 0.0) or 0.0)
    partial_profit_fraction = float(getattr(risk_management, "partial_profit_fraction", 0.0) or 0.0)
    breakeven_enabled = bool(getattr(risk_management, "breakeven_enabled", True))
    partial_profit_enabled = bool(getattr(risk_management, "partial_profit_enabled", True))

    if not _finite("BE_TRIGGER_R", be_trigger_r) or be_trigger_r < 0:
        errors.append(f"BE_TRIGGER_R geçersiz: {be_trigger_r}. 0 veya daha büyük ve sonlu bir sayı olmalı (örn. 1.8).")

    if not _finite("PARTIAL_PROFIT_AFTER_BE_R", partial_profit_after_be_r) or partial_profit_after_be_r < 0:
        errors.append(
            "PARTIAL_PROFIT_AFTER_BE_R geçersiz: "
            f"{partial_profit_after_be_r}. 0 veya daha büyük ve sonlu bir sayı olmalı."
        )

    if not _finite("PARTIAL_PROFIT_FRACTION", partial_profit_fraction) or not (0.0 < partial_profit_fraction <= 1.0):
        errors.append(
            "PARTIAL_PROFIT_FRACTION geçersiz: "
            f"{partial_profit_fraction}. 0'dan büyük ve 1'den küçük/eşit olmalı."
        )

    if breakeven_enabled and partial_profit_enabled and partial_profit_after_be_r > be_trigger_r:
        errors.append(
            "PARTIAL_PROFIT_AFTER_BE_R, BE_TRIGGER_R değerinden büyük olamaz. "
            "Aksi halde partial profit BE ile aynı fazda, pullback oluşmadan tetiklenebilir."
        )

    previous_threshold_key = "BE_TRIGGER_R"
    previous_threshold_value = be_trigger_r
    for _, threshold_key, threshold_value, lock_key, lock_value in get_profit_ratchet_levels(risk_management):
        env_threshold_key = threshold_key.upper()
        env_lock_key = lock_key.upper()

        if not _finite(env_threshold_key, threshold_value) or threshold_value < 0:
            errors.append(
                f"{env_threshold_key} geçersiz: {threshold_value}. "
                "0 veya daha büyük ve sonlu bir sayı olmalı."
            )
            continue

        if not _finite(env_lock_key, lock_value) or lock_value < 0:
            errors.append(
                f"{env_lock_key} geçersiz: {lock_value}. "
                "0 veya daha büyük ve sonlu bir sayı olmalı."
            )

        if threshold_value < previous_threshold_value:
            errors.append(
                f"{env_threshold_key} ({threshold_value}), {previous_threshold_key} "
                f"({previous_threshold_value}) değerinden küçük olamaz. "
                "Profit management sırası monotonik kalmalı."
            )

        if lock_value > threshold_value:
            errors.append(
                f"{env_lock_key} ({lock_value}), {env_threshold_key} ({threshold_value}) "
                "değerinden büyük olamaz."
            )

        previous_threshold_key = env_threshold_key
        previous_threshold_value = threshold_value

    if errors:
        msg = " ".join(errors)
        logging.error(f"RiskManagementConfig doğrulama hatası: {msg}")
        raise ValueError(msg)


def _parse_symbol_list(symbols_str: str) -> Optional[list]:
    """Virgülle ayrılmış sembol listesini parse eder."""
    if not symbols_str or not symbols_str.strip():
        return None
    return [s.strip() for s in symbols_str.split(",") if s.strip()]


def parse_timeframe_list(raw: str) -> List[str]:
    """Virgülle ayrılmış timeframe listesini kanonik sözleşmeye çevirir."""
    if raw is None or not str(raw).strip():
        raise ValueError("Timeframe listesi boş olamaz.")

    parsed: List[str] = []
    invalid: List[str] = []
    for item in str(raw).split(","):
        candidate = item.strip()
        if not candidate:
            continue
        normalized = normalize_timeframe(candidate)
        if not normalized:
            invalid.append(candidate)
            continue
        if normalized not in parsed:
            parsed.append(normalized)

    if invalid:
        raise ValueError(
            "Geçersiz timeframe değeri: "
            + ", ".join(invalid)
            + ". Örnek geçerli değerler: 15,30,60,240."
        )
    if not parsed:
        raise ValueError("Timeframe listesi en az bir geçerli değer içermeli.")
    return parsed


def build_app_runtime_config(context: str = "live") -> AppRuntimeConfig:
    """
    Canlı entrypoint için runtime config üretir.

    Secret alanları loglanmamalıdır; tüketici yalnız ilgili servis init'ine geçirir.
    """
    normalized_context = (context or "").strip().lower() or "live"
    symbols = (
        _parse_symbol_list(
            _env_str("SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT", context=normalized_context)
        )
        or ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    )
    main_timeframe = (
        normalize_timeframe(
            _env_str("MAIN_TIMEFRAME", DEFAULT_MAIN_TIMEFRAME, context=normalized_context)
        )
        or DEFAULT_MAIN_TIMEFRAME
    )

    return AppRuntimeConfig(
        log_level=_env_str("LOG_LEVEL", "INFO", context=normalized_context),
        symbols=symbols,
        analysis_interval=_env_int("ANALYSIS_INTERVAL", 6, context=normalized_context),
        active_trade_heartbeat_seconds=max(
            1,
            _env_int(
                "ACTIVE_TRADE_HEARTBEAT_SECONDS",
                10,
                context=normalized_context,
            ),
        ),
        candle_close_aligned_scan=_env_bool(
            "CANDLE_CLOSE_ALIGNED_SCAN",
            False,
            context=normalized_context,
        ),
        candle_close_scan_grace_seconds=max(
            0,
            _env_int(
                "CANDLE_CLOSE_SCAN_GRACE_SECONDS",
                5,
                context=normalized_context,
            ),
        ),
        main_timeframe=main_timeframe,
        stats_dir=_env_str("STATS_DIR", "stats", context=normalized_context),
        telegram_enabled=_env_bool("TELEGRAM_ENABLED", False, context=normalized_context),
        telegram_bot_token=_env_str("TELEGRAM_BOT_TOKEN", "", context=normalized_context),
        telegram_chat_id=_env_str("TELEGRAM_CHAT_ID", "", context=normalized_context),
        telegram_active_summary_interval_seconds=_hours_to_seconds(
            _env_float("TELEGRAM_ACTIVE_SUMMARY_INTERVAL_HOURS", 1.0, context=normalized_context),
            3600,
        ),
        telegram_active_summary_align_to_interval=_env_bool(
            "TELEGRAM_ACTIVE_SUMMARY_ALIGN_TO_INTERVAL",
            True,
            context=normalized_context,
        ),
        telegram_status_summary_interval_seconds=_hours_to_seconds(
            _env_float("TELEGRAM_STATUS_SUMMARY_INTERVAL_HOURS", 3.0, context=normalized_context),
            3 * 3600,
        ),
        telegram_status_summary_interval_cycles=max(
            0,
            _env_int("TELEGRAM_STATUS_SUMMARY_INTERVAL_CYCLES", 0, context=normalized_context),
        ),
        telegram_decision_summary_reset_seconds=_hours_to_seconds(
            _env_float("TELEGRAM_DECISION_SUMMARY_RESET_HOURS", 4.0, context=normalized_context),
            4 * 3600,
        ),
        telegram_performance_summary_interval_seconds=_hours_to_seconds(
            _env_float("TELEGRAM_PERFORMANCE_SUMMARY_INTERVAL_HOURS", 6.0, context=normalized_context),
            6 * 3600,
        ),
        telegram_performance_summary_interval_cycles=max(
            0,
            _env_int("TELEGRAM_PERFORMANCE_SUMMARY_INTERVAL_CYCLES", 0, context=normalized_context),
        ),
        maker_fee_rate=_env_float("MAKER_FEE_RATE", 0.0002, context=normalized_context),
        taker_fee_rate=_env_float("TAKER_FEE_RATE", 0.00055, context=normalized_context),
        entry_post_only=_env_bool("ENTRY_POST_ONLY", True, context=normalized_context),
        leverage=_env_int("LEVERAGE", 10, context=normalized_context),
        circuit_breaker_threshold=_env_int(
            "CIRCUIT_BREAKER_THRESHOLD",
            5,
            context=normalized_context,
        ),
        circuit_breaker_cooldown_seconds=_env_int(
            "CIRCUIT_BREAKER_COOLDOWN_SECONDS",
            300,
            context=normalized_context,
        ),
        warmup_fetch_limit=_env_int("WARMUP_FETCH_LIMIT", 300, context=normalized_context),
        main_fetch_limit=_env_int("MAIN_FETCH_LIMIT", 220, context=normalized_context),
    )


def build_backtest_runtime_config(context: str = "backtest") -> BacktestRuntimeConfig:
    """Backtest entrypoint için runtime config üretir."""
    normalized_context = (context or "").strip().lower() or "backtest"
    symbols = (
        _parse_symbol_list(_env_str("SYMBOLS", "", context=normalized_context))
        or _parse_symbol_list(_env_str("SYMBOLS_TO_TEST", "", context=None))
        or ["BTCUSDT", "ETHUSDT", "XRPUSDT"]
    )
    main_timeframe = (
        normalize_timeframe(
            _env_str("MAIN_TIMEFRAME", DEFAULT_MAIN_TIMEFRAME, context=normalized_context)
        )
        or DEFAULT_MAIN_TIMEFRAME
    )
    raw_timeframes = _env_str("TIMEFRAMES", "", context=normalized_context) or _env_str(
        "TIMEFRAMES_TO_TEST",
        "",
        context=None,
    )
    raw_timeframes = raw_timeframes or DEFAULT_BACKTEST_TIMEFRAMES

    return BacktestRuntimeConfig(
        symbols=symbols,
        main_timeframe=main_timeframe,
        timeframes=parse_timeframe_list(raw_timeframes),
        htf_timeframes=parse_timeframe_list(
            _env_str("HTF_TIMEFRAMES", DEFAULT_HTF_TIMEFRAMES, context=normalized_context)
        ),
        trigger_timeframe=(
            normalize_timeframe(
                _env_str("TRIGGER_TIMEFRAME", DEFAULT_TRIGGER_TIMEFRAME, context=normalized_context)
            )
            or DEFAULT_TRIGGER_TIMEFRAME
        ),
        start_date=_env_str("START_DATE", "2024-09-15", context=normalized_context),
        end_date=_env_str("END_DATE", "2024-12-15", context=normalized_context),
        initial_balance_usd=_env_float(
            "INITIAL_BALANCE_USD",
            250.0,
            context=normalized_context,
        ),
        risk_per_trade_usd=_env_float(
            "RISK_PER_TRADE_USD",
            5.0,
            context=normalized_context,
        ),
        volatility_slippage_enabled=_env_bool(
            "VOLATILITY_SLIPPAGE_ENABLED",
            False,
            context=normalized_context,
        ),
        correlation_filter_enabled=_env_bool(
            "CORRELATION_FILTER_ENABLED",
            False,
            context=normalized_context,
        ),
        max_correlated_positions=_env_int(
            "MAX_CORRELATED_POSITIONS",
            3,
            context=normalized_context,
        ),
        smc_atr_period=_env_int("SMC_ATR_PERIOD", 14, context=normalized_context),
        cooldown_seconds=_env_int("COOLDOWN_SECONDS", 1000, context=normalized_context),
        persistent_bar_cache_enabled=_env_bool(
            "PERSISTENT_BAR_CACHE_ENABLED",
            False,
            context=normalized_context,
        ),
        bar_cache_path=_env_str(
            "BAR_CACHE_PATH",
            "data/market_cache/ohlcv.sqlite",
            context=normalized_context,
        ),
        micro_replay_enabled=_env_bool(
            "MICRO_REPLAY_ENABLED",
            False,
            context=normalized_context,
        ),
        micro_timeframe=(
            normalize_timeframe(
                _env_str("MICRO_TIMEFRAME", "1", context=normalized_context)
            )
            or "1"
        ),
        micro_price_type=_env_str(
            "MICRO_PRICE_TYPE",
            "last",
            context=normalized_context,
        ).strip().lower(),
        micro_fetch_missing=_env_bool(
            "MICRO_FETCH_MISSING",
            True,
            context=normalized_context,
        ),
        micro_strict_coverage=_env_bool(
            "MICRO_STRICT_COVERAGE",
            False,
            context=normalized_context,
        ),
    )


def build_smc_config(context: str = "live") -> FTSConfig:
    """
    SMCConfig (SSoT) oluşturur - SMC (Smart Money Concepts) Analyzer için merkezi konfigürasyon.
    
    LuxAlgo SMC uyumlu: Internal (L=5) ve Swing (L=pivot_left) yapıları.
    Tüm sinyal tipleri için MOMENTUM ENTRY kullanılır.
    
    Context-aware: "live" veya "backtest" prefix'i ile ENV değişkenleri okunur.
    """
    normalized_context = (context or "").strip().lower() or "live"
    # Context prefix belirleme (SMC prefix kullanılıyor)
    prefix = "SMC" if normalized_context == "live" else "BACKTEST_SMC"
    internal_mss_require_opposite_bos = _env_bool(
        "INTERNAL_MSS_REQUIRE_OPPOSITE_BOS",
        False,
        context=normalized_context,
    )
    
    return FTSConfig(
        # Pivot parametreleri (Swing Structure için - Internal L=5 sabit)
        pivot_left=_env_int(f"{prefix}_PIVOT_LEFT", 50, context=None),
        pivot_right=1,
        
        # REMOVED: Pullback entry parametreleri (artık kullanılmıyor)
        # - fib_level
        # - limit_order_timeout_bars
        # - pending_setup_max_bars
        # - fib_touch_tolerance_ticks
        # - fib_touch_tolerance_pct
        # - require_msb_confirmation
        # - mss_bos_timeout_bars
        
        # Stop ve slippage (Swing momentum entry için)
        stop_mode=_env_str(f"{prefix}_STOP_MODE", "zone_based", context=None),
        stop_buffer_pct=_env_float(f"{prefix}_STOP_BUFFER_PCT", 0.0012, context=None),
        slippage_pct=_env_float("SLIPPAGE_PCT", 0.0005, context=normalized_context),
        
        # TP oranı
        tp_r=_env_float(f"{prefix}_TP_R", 1.0, context=None),
        
        # Pivot range filtreleri
        min_pivot_range_pct=_env_float(f"{prefix}_MIN_PIVOT_RANGE_PCT", 0.0, context=None),
        max_pivot_range_pct=_env_float(f"{prefix}_MAX_PIVOT_RANGE_PCT", 0.0, context=None),
        
        # MSS/BOS Modu
        mss_bos_mode_enabled=_env_bool("MSS_BOS_MODE_ENABLED", True, context=normalized_context),
        mss_bos_symbols=_parse_symbol_list(_env_str("MSS_BOS_SYMBOLS", "", context=normalized_context)),
        displacement_tracking_enabled=_env_bool("DISPLACEMENT_TRACKING_ENABLED", True, context=normalized_context),
        
        # ICT'ye yakın displacement parametreleri
        disp_body_ratio=_env_float("DISPLACEMENT_BODY_RATIO", 0.55, context=normalized_context),
        disp_atr_period=_env_int("DISPLACEMENT_ATR_PERIOD", 14, context=normalized_context),
        disp_atr_mult=_env_float("DISPLACEMENT_ATR_MULT", 1.2, context=normalized_context),
        disp_level_buffer_atr=_env_float("DISPLACEMENT_LEVEL_BUFFER_ATR", 0.05, context=normalized_context),
        disp_require_fvg=_env_bool("DISPLACEMENT_REQUIRE_FVG", True, context=normalized_context),
        disp_max_opposite_wick_ratio=_env_float(
            "DISPLACEMENT_MAX_OPPOSITE_WICK_RATIO",
            0.35,
            context=normalized_context,
        ),
        
        # ===== MOMENTUM ENTRY PARAMETRELERİ =====
        # Internal MSS Momentum Entry
        internal_mss_momentum_entry=_env_bool("INTERNAL_MSS_MOMENTUM_ENTRY", True, context=normalized_context),
        internal_mss_stop_pct=_env_float("INTERNAL_MSS_STOP_PCT", 0.0, context=normalized_context),
        internal_mss_entry_buffer_pct=_env_float("INTERNAL_MSS_ENTRY_BUFFER_PCT", 0.05, context=normalized_context),
        entry_touch_tolerance_pct=_env_float("ENTRY_TOUCH_TOLERANCE_PCT", 0.05, context=normalized_context),
        mss_displacement_aggressive_entry_enabled=_env_bool(
            "MSS_DISPLACEMENT_AGGRESSIVE_ENTRY_ENABLED",
            True,
            context=normalized_context,
        ),
        mss_displacement_entry_buffer_mult=_env_float(
            "MSS_DISPLACEMENT_ENTRY_BUFFER_MULT",
            0.35,
            context=normalized_context,
        ),
        mss_signal_max_age_bars=_env_int(
            "MSS_SIGNAL_MAX_AGE_BARS",
            1,
            context=normalized_context,
        ),
        internal_mss_require_opposite_bos=internal_mss_require_opposite_bos,
        internal_mss_opposite_bos_max_bars=_env_int(
            "INTERNAL_MSS_OPPOSITE_BOS_MAX_BARS",
            0,
            context=normalized_context,
        ),
        
        # Internal BOS Momentum Entry
        internal_bos_momentum_entry=_env_bool("INTERNAL_BOS_MOMENTUM_ENTRY", False, context=normalized_context),
        internal_bos_stop_pct=_env_float("INTERNAL_BOS_STOP_PCT", 0.0, context=normalized_context),
        internal_bos_entry_buffer_pct=_env_float("INTERNAL_BOS_ENTRY_BUFFER_PCT", 0.05, context=normalized_context),
        
        # Swing MSS Momentum Entry
        swing_mss_momentum_entry=_env_bool("SWING_MSS_MOMENTUM_ENTRY", True, context=normalized_context),
        swing_mss_entry_buffer_pct=_env_float("SWING_MSS_ENTRY_BUFFER_PCT", 0.05, context=normalized_context),
        mss_stop_atr_period=_env_int("MSS_STOP_ATR_PERIOD", 14, context=normalized_context),
        mss_stop_atr_mult=_env_float("MSS_STOP_ATR_MULT", 0.35, context=normalized_context),
        mss_stop_atr_range_cap_mult=_env_float(
            "MSS_STOP_ATR_RANGE_CAP_MULT",
            2.0,
            context=normalized_context,
        ),
        
        # Swing BOS Momentum Entry
        swing_bos_momentum_entry=_env_bool("SWING_BOS_MOMENTUM_ENTRY", False, context=normalized_context),
        swing_bos_entry_buffer_pct=_env_float("SWING_BOS_ENTRY_BUFFER_PCT", 0.05, context=normalized_context),
        
        # Sinyal Tipi Anahtarları
        internal_mss_enabled=_env_bool("INTERNAL_MSS_ENABLED", False, context=normalized_context),
        internal_bos_enabled=_env_bool("INTERNAL_BOS_ENABLED", False, context=normalized_context),
        swing_mss_enabled=_env_bool("SWING_MSS_ENABLED", True, context=normalized_context),
        swing_bos_enabled=_env_bool("SWING_BOS_ENABLED", False, context=normalized_context),
        internal_confluence_filter_enabled=_env_bool(
            "INTERNAL_CONFLUENCE_FILTER_ENABLED",
            False,
            context=normalized_context,
        ),
        
        # Breakout Tespiti Modu
        include_forming_candle=_env_bool("INCLUDE_FORMING_CANDLE", False, context=normalized_context),
        breakout_mode=_env_str("BREAKOUT_MODE", "close", context=normalized_context).lower(),
        breakout_buffer_pct=_env_float("BREAKOUT_BUFFER_PCT", 0.003, context=normalized_context),
        breakout_validation_enabled=_env_bool(
            "BREAKOUT_VALIDATION_ENABLED",
            True,
            context=normalized_context,
        ),
        breakout_entry_mode=_env_str(
            "BREAKOUT_ENTRY_MODE",
            "balanced",
            context=normalized_context,
        ).strip().lower(),
        breakout_min_score=_env_float("BREAKOUT_MIN_SCORE", 50.0, context=normalized_context),
        breakout_a_score=_env_float("BREAKOUT_A_SCORE", 75.0, context=normalized_context),
        breakout_b_score=_env_float("BREAKOUT_B_SCORE", 60.0, context=normalized_context),
        breakout_c_score=_env_float("BREAKOUT_C_SCORE", 45.0, context=normalized_context),
        breakout_min_body_ratio=_env_float("BREAKOUT_MIN_BODY_RATIO", 0.55, context=normalized_context),
        breakout_min_range_atr=_env_float("BREAKOUT_MIN_RANGE_ATR", 0.80, context=normalized_context),
        breakout_strong_range_atr=_env_float("BREAKOUT_STRONG_RANGE_ATR", 1.20, context=normalized_context),
        breakout_min_close_beyond_atr=_env_float("BREAKOUT_MIN_CLOSE_BEYOND_ATR", 0.05, context=normalized_context),
        breakout_strong_close_beyond_atr=_env_float("BREAKOUT_STRONG_CLOSE_BEYOND_ATR", 0.10, context=normalized_context),
        breakout_max_opposite_wick_ratio=_env_float(
            "BREAKOUT_MAX_OPPOSITE_WICK_RATIO",
            0.35,
            context=normalized_context,
        ),
        breakout_min_close_location=_env_float("BREAKOUT_MIN_CLOSE_LOCATION", 0.65, context=normalized_context),
        breakout_confirmation_bars=_env_int("BREAKOUT_CONFIRMATION_BARS", 1, context=normalized_context),
        breakout_reclaim_exit_enabled=_env_bool(
            "BREAKOUT_RECLAIM_EXIT_ENABLED",
            True,
            context=normalized_context,
        ),
        breakout_reclaim_exit_bars=_env_int("BREAKOUT_RECLAIM_EXIT_BARS", 2, context=normalized_context),
        breakout_max_candle_range_atr=_env_float("BREAKOUT_MAX_CANDLE_RANGE_ATR", 2.50, context=normalized_context),
        breakout_max_stop_distance_pct=_env_float("BREAKOUT_MAX_STOP_DISTANCE_PCT", 1.20, context=normalized_context),
        breakout_a_entry_timeout_bars=_env_int("BREAKOUT_A_ENTRY_TIMEOUT_BARS", 4, context=normalized_context),
        breakout_b_entry_timeout_bars=_env_int("BREAKOUT_B_ENTRY_TIMEOUT_BARS", 3, context=normalized_context),
        breakout_c_entry_timeout_bars=_env_int("BREAKOUT_C_ENTRY_TIMEOUT_BARS", 2, context=normalized_context),
        breakout_c_max_close_beyond_pct=_env_float("BREAKOUT_C_MAX_CLOSE_BEYOND_PCT", 0.60, context=normalized_context),
        backtest_allow_stale_events_for_analysis=_env_bool(
            "BACKTEST_ALLOW_STALE_EVENTS_FOR_ANALYSIS",
            False,
            context=normalized_context,
        ),

        # FTS Line filtresi (DEVRE DIŞI)
        fts_line_filter_enabled=False,
        
        # Loglama (backtest'te kapalı)
        verbose_logging=normalized_context != "backtest",
    )


# Geriye uyumluluk için alias
build_fts_config = build_smc_config
