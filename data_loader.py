# data_loader.py

import pandas as pd
from loguru import logger
import time
from typing import Optional, Dict, Any, Tuple
from threading import RLock

from bybit_client import BybitClient
from exceptions import APIConnectionError, InvalidDataError
from historical_bar_store import HistoricalBarStore
from schemas import DataLoaderConfig
from utils import normalize_timeframe

class DataLoader:
    """
    Farklı veri kaynaklarından (borsalar, dosyalar vb.) mum verilerini
    çekmek ve standart bir formatta sunmak için sorumlu olan sınıf.
    """

    def __init__(
        self,
        bybit_client: BybitClient,
        config: Optional[DataLoaderConfig] = None,
        historical_bar_store: Optional[HistoricalBarStore] = None,
    ):
        """
        DataLoader'ı bir Bybit istemcisi ile başlatır.

        Args:
            bybit_client (BybitClient): Bybit borsası ile iletişim kuracak istemci.
        """
        if not bybit_client:
            raise ValueError("BybitClient örneği sağlanmalıdır.")
        self.bybit_client = bybit_client
        self.config = config or DataLoaderConfig()
        self.historical_bar_store = historical_bar_store

        # Mum cache (symbol, timeframe, include_forming_candle) -> cache entry
        self._candle_cache: Dict[Tuple[str, str, bool], Dict[str, Any]] = {}
        self._cache_lock = RLock()
        self._cache_enabled = bool(self.config.cache_enabled)
        self._cache_incremental_limit = max(3, int(self.config.cache_incremental_limit))
        self._cache_min_refresh_sec = max(0.0, float(self.config.cache_min_refresh_sec))
        self._cache_close_only = bool(self.config.cache_close_only)
        self._cache_close_grace_sec = max(0.0, float(self.config.cache_close_grace_sec))
        jitter_min = max(0, int(getattr(self.config, "per_symbol_fetch_jitter_min_ms", 0)))
        jitter_max = max(0, int(getattr(self.config, "per_symbol_fetch_jitter_max_ms", 0)))
        self._fetch_jitter_min_ms = min(jitter_min, jitter_max)
        self._fetch_jitter_max_ms = max(jitter_min, jitter_max)

        logger.info(
            "DataLoader başlatıldı "
            f"(cache={'on' if self._cache_enabled else 'off'}, "
            f"incremental_limit={self._cache_incremental_limit}, "
            f"close_only={'on' if self._cache_close_only else 'off'}, "
            f"fetch_jitter={self._fetch_jitter_min_ms}-{self._fetch_jitter_max_ms}ms, "
            f"persistent_store={'on' if self.historical_bar_store else 'off'})"
        )

    def _cache_key(self, symbol: str, timeframe: str, include_forming_candle: bool) -> Tuple[str, str, bool]:
        return (symbol, normalize_timeframe(timeframe), bool(include_forming_candle))

    def _timeframe_to_seconds(self, timeframe: str) -> Optional[int]:
        normalized = normalize_timeframe(timeframe)
        minutes_map = {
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
        }
        minutes = minutes_map.get(normalized)
        if minutes is None:
            return None
        return minutes * 60

    @staticmethod
    def _extract_last_candle_ts(df: pd.DataFrame) -> Optional[pd.Timestamp]:
        if df is None or df.empty or "timestamp" not in df.columns:
            return None
        try:
            return pd.to_datetime(df["timestamp"].iloc[-1], utc=True)
        except Exception:
            return None

    @staticmethod
    def _closed_candle_count(df: pd.DataFrame, include_forming_candle: bool) -> int:
        total = len(df)
        if include_forming_candle:
            return max(0, total - 1)
        return total

    @staticmethod
    def _slice_for_return(df: pd.DataFrame, effective_limit: int, include_forming_candle: bool) -> pd.DataFrame:
        target_count = effective_limit + 1 if include_forming_candle else effective_limit
        if len(df) <= target_count:
            return df.copy(deep=True)
        return df.tail(target_count).copy(deep=True)

    @staticmethod
    def _series_to_str_dict(row: pd.Series) -> Dict[str, Any]:
        """Series satırını string anahtarlı sözlüğe dönüştürür."""
        return {str(key): value for key, value in row.items()}

    @staticmethod
    def _finalize_result_df(df: pd.DataFrame, symbol: str, timeframe: str) -> pd.DataFrame:
        result = df.copy(deep=True)
        result.attrs["symbol"] = symbol
        result.attrs["timeframe"] = normalize_timeframe(timeframe)
        return result

    def _validate_minimum_bars(
        self,
        df: pd.DataFrame,
        symbol: str,
        timeframe: str,
        min_required: int,
        include_forming_candle: bool,
    ) -> None:
        actual_count = len(df)
        closed_count = self._closed_candle_count(df, include_forming_candle)
        if closed_count < min_required:
            raise InvalidDataError(
                f"Analiz için kritik veri eksikliği: {symbol} {timeframe} - "
                f"Alınan (Kapanmış): {closed_count}, Gerekli: {min_required}. "
                f"(Toplam Ham Veri: {actual_count}, Forming Dahil: {include_forming_candle})"
            )

    @staticmethod
    def _merge_candle_frames(base_df: pd.DataFrame, incoming_df: pd.DataFrame) -> pd.DataFrame:
        merged = pd.concat([base_df, incoming_df], ignore_index=True)
        merged.drop_duplicates(subset="timestamp", keep="last", inplace=True)
        merged.sort_values("timestamp", inplace=True, ignore_index=True)
        return merged

    @staticmethod
    def _trim_cache_df(df: pd.DataFrame, max_limit: int, include_forming_candle: bool) -> pd.DataFrame:
        keep_count = max_limit + 1 if include_forming_candle else max_limit
        if len(df) <= keep_count:
            return df.copy(deep=True)
        return df.tail(keep_count).copy(deep=True)

    def _resolve_incremental_limit(self, effective_limit: int) -> int:
        return max(3, min(effective_limit, self._cache_incremental_limit))

    def _apply_fetch_jitter(self, symbol: str, timeframe: str, reason: str) -> None:
        if self._fetch_jitter_max_ms <= 0:
            return

        span = max(0, self._fetch_jitter_max_ms - self._fetch_jitter_min_ms)
        if span > 0:
            seed = sum(ord(ch) for ch in f"{symbol}:{normalize_timeframe(timeframe)}")
            jitter_ms = self._fetch_jitter_min_ms + (seed % (span + 1))
        else:
            jitter_ms = self._fetch_jitter_min_ms

        if jitter_ms <= 0:
            return
        logger.debug(
            f"{symbol} {timeframe} API fetch jitter uygulanıyor: "
            f"{jitter_ms}ms (reason={reason})"
        )
        time.sleep(jitter_ms / 1000.0)

    def _evaluate_close_gate(
        self,
        cache_entry: Dict[str, Any],
        include_forming_candle: bool,
    ) -> Tuple[bool, str]:
        if include_forming_candle:
            return False, "forming_included"

        if not self._cache_close_only:
            return False, "close_gate_disabled"

        timeframe_seconds = cache_entry.get("timeframe_seconds")
        last_candle_ts = cache_entry.get("last_candle_ts")
        if not timeframe_seconds:
            return False, "timeframe_unknown"
        if last_candle_ts is None:
            return False, "last_candle_ts_missing"

        try:
            last_ts = pd.to_datetime(last_candle_ts, utc=True).timestamp()
        except Exception:
            return False, "last_candle_ts_invalid"

        # Bybit kline timestamp'i mumun açılış zamanıdır.
        # Son kapanmış mumun open_ts'i üzerinden "yeni kapanmış mumun hazır olacağı an"
        # bir sonraki mumun kapanışında oluşur: last_open + 2 * timeframe.
        next_closed_ts = last_ts + (2.0 * float(timeframe_seconds))
        gate_until_ts = next_closed_ts + self._cache_close_grace_sec
        now_ts = time.time()
        remaining_sec = gate_until_ts - now_ts

        if now_ts < gate_until_ts:
            return (
                True,
                f"wait_new_close(remaining={remaining_sec:.1f}s, "
                f"next_closed={pd.to_datetime(next_closed_ts, unit='s', utc=True).isoformat()})",
            )

        return (
            False,
            f"new_close_ready(delay={abs(remaining_sec):.1f}s, "
            f"next_closed={pd.to_datetime(next_closed_ts, unit='s', utc=True).isoformat()})",
        )

    def _can_serve_recent_cache(
        self,
        cache_entry: Dict[str, Any],
        include_forming_candle: bool,
    ) -> bool:
        if include_forming_candle:
            return False
        last_fetch = float(cache_entry.get("last_fetch_monotonic", 0.0) or 0.0)
        if last_fetch <= 0:
            return False
        return (time.monotonic() - last_fetch) < self._cache_min_refresh_sec

    def _read_cache_entry(self, key: Tuple[str, str, bool]) -> Optional[Dict[str, Any]]:
        with self._cache_lock:
            entry = self._candle_cache.get(key)
            if entry is None:
                return None
            copied = dict(entry)
            cached_df = entry.get("df")
            if isinstance(cached_df, pd.DataFrame):
                copied["df"] = cached_df.copy(deep=True)
            return copied

    def _write_cache_entry(
        self,
        key: Tuple[str, str, bool],
        df: pd.DataFrame,
        max_limit: int,
        timeframe: str,
    ) -> None:
        timeframe_seconds = self._timeframe_to_seconds(timeframe)
        with self._cache_lock:
            self._candle_cache[key] = {
                "df": df.copy(deep=True),
                "max_limit": int(max_limit),
                "timeframe_seconds": timeframe_seconds,
                "last_fetch_monotonic": time.monotonic(),
                "last_candle_ts": self._extract_last_candle_ts(df),
            }

    def get_candles(self, symbol: str, timeframe: str, limit: Optional[int] = None, max_retries: int = 3,
                   backoff_factor: float = 0.5, enforce_min_bars: bool = True,
                   minimum_required_bars: int = 3, include_forming_candle: bool = False) -> Optional[pd.DataFrame]:
        """
        Belirtilen sembol ve zaman dilimi için mum verilerini Bybit'ten alır.
        Hata durumunda yeniden deneme mekanizması içerir.

        Args:
            symbol (str): Alınacak sembol (örn. 'BTCUSDT').
            timeframe (str): Zaman dilimi (örn. '15', '240').
            limit (int): Alınacak mum sayısı.
            max_retries (int): Hata durumunda maksimum yeniden deneme sayısı.
            backoff_factor (float): Yeniden denemeler arasındaki bekleme süresi çarpanı.
            enforce_min_bars (bool): Minimum bar sayısını zorunlu kıl.
            minimum_required_bars (int): Gerekli minimum bar sayısı.
            include_forming_candle (bool): True ise forming candle dahil edilir (anlık kırılım için).

        Returns:
            pd.DataFrame: Mum verilerini içeren bir DataFrame veya hata durumunda None.
        """
        for attempt in range(max_retries):
            try:
                # 4h çalışma modunda varsayılan mum limiti 220'dir.
                # Eğer dışarıdan bir limit belirtilmemişse, bu varsayılanı kullan.
                effective_limit = limit if limit is not None else 220
                effective_limit = max(1, int(effective_limit))
                min_required = minimum_required_bars if enforce_min_bars else 1

                log_message = (
                    f"Mum verileri alınıyor: Sembol={symbol}, Zaman Dilimi={timeframe}, "
                    f"Limit={effective_limit} (Deneme {attempt + 1}/{max_retries})"
                )
                logger.debug(log_message)

                cache_key = self._cache_key(symbol, timeframe, include_forming_candle)
                cache_entry = self._read_cache_entry(cache_key) if self._cache_enabled else None

                if cache_entry and isinstance(cache_entry.get("df"), pd.DataFrame):
                    cached_df = cache_entry["df"]
                    if not cached_df.empty:
                        cache_limit = max(int(cache_entry.get("max_limit", effective_limit) or effective_limit), effective_limit)
                        cached_has_enough = len(cached_df) >= effective_limit
                        close_gate_allowed = False
                        close_gate_reason = "cache_not_ready"

                        # Yeni mum kapanmadan aynı cache'i kullan (close-only mod)
                        if cached_has_enough:
                            close_gate_allowed, close_gate_reason = self._evaluate_close_gate(
                                cache_entry,
                                include_forming_candle,
                            )
                            logger.debug(
                                f"Close-gated cache kontrolü: {symbol} {timeframe} "
                                f"(allowed={close_gate_allowed}, reason={close_gate_reason})"
                            )

                        if cached_has_enough and close_gate_allowed:
                            cached_slice = self._slice_for_return(cached_df, effective_limit, include_forming_candle)
                            self._validate_minimum_bars(
                                cached_slice,
                                symbol,
                                timeframe,
                                min_required,
                                include_forming_candle,
                            )
                            if len(cached_slice) < effective_limit:
                                logger.warning(
                                    f"VERİ EKSİKLİĞİ TESPİT EDİLDİ: {symbol} {timeframe} - "
                                    f"İstenen: {effective_limit}, Alınan: {len(cached_slice)}"
                                )
                            logger.debug(
                                f"Mum verileri cache'den döndürüldü: {symbol} {timeframe} "
                                f"(mode=close_gated, count={len(cached_slice)}, reason={close_gate_reason})"
                            )
                            return self._finalize_result_df(cached_slice, symbol, timeframe)

                        # Çok kısa sürede tekrar çağrıldıysa API yerine cache kullan
                        if cached_has_enough and self._can_serve_recent_cache(cache_entry, include_forming_candle):
                            cached_slice = self._slice_for_return(cached_df, effective_limit, include_forming_candle)
                            self._validate_minimum_bars(
                                cached_slice,
                                symbol,
                                timeframe,
                                min_required,
                                include_forming_candle,
                            )
                            if len(cached_slice) < effective_limit:
                                logger.warning(
                                    f"VERİ EKSİKLİĞİ TESPİT EDİLDİ: {symbol} {timeframe} - "
                                    f"İstenen: {effective_limit}, Alınan: {len(cached_slice)}"
                                )
                            logger.debug(
                                f"Mum verileri cache'den döndürüldü: {symbol} {timeframe} "
                                f"(mode=min_refresh, count={len(cached_slice)})"
                            )
                            return self._finalize_result_df(cached_slice, symbol, timeframe)

                        if cached_has_enough and not close_gate_allowed:
                            logger.debug(
                                f"Close-gated cache API fetch'e izin verdi: {symbol} {timeframe} "
                                f"(reason={close_gate_reason})"
                            )

                        if not cached_has_enough:
                            logger.debug(
                                f"{symbol} {timeframe} cache yetersiz ({len(cached_df)} < {effective_limit}), "
                                "full fetch ile tamamlanacak."
                            )

                        # Incremental fetch: cache'e küçük parça ekle
                        if cached_has_enough:
                            incremental_limit = self._resolve_incremental_limit(effective_limit)
                            logger.debug(
                                f"{symbol} {timeframe} incremental fetch başlatılıyor "
                                f"(limit={incremental_limit}, reason={close_gate_reason})"
                            )
                            self._apply_fetch_jitter(
                                symbol,
                                timeframe,
                                f"incremental:{close_gate_reason}",
                            )
                            incremental_df = self.bybit_client.fetch_klines(
                                symbol=symbol,
                                interval=timeframe,
                                limit=incremental_limit,
                                include_forming_candle=include_forming_candle,
                            )

                            if incremental_df is not None and not incremental_df.empty:
                                merged_df = self._merge_candle_frames(cached_df, incremental_df)
                                merged_df = self._trim_cache_df(merged_df, cache_limit, include_forming_candle)
                                self._write_cache_entry(cache_key, merged_df, cache_limit, timeframe)

                                result_df = self._slice_for_return(merged_df, effective_limit, include_forming_candle)
                                self._validate_minimum_bars(
                                    result_df,
                                    symbol,
                                    timeframe,
                                    min_required,
                                    include_forming_candle,
                                )

                                actual_count = len(result_df)
                                if actual_count < effective_limit:
                                    logger.warning(
                                        f"VERİ EKSİKLİĞİ TESPİT EDİLDİ: {symbol} {timeframe} - "
                                        f"İstenen: {effective_limit}, Alınan: {actual_count}"
                                    )

                                logger.info(
                                    f"Başarıyla {actual_count} adet mum verisi alındı: "
                                    f"Sembol={symbol}, Zaman Dilimi={timeframe} (cache+append)"
                                )
                                return self._finalize_result_df(result_df, symbol, timeframe)
                            else:
                                logger.debug(
                                    f"{symbol} {timeframe} incremental fetch boş döndü, full fetch fallback uygulanacak."
                                )

                # Cache yoksa veya incremental yetersizse tam fetch yap
                self._apply_fetch_jitter(symbol, timeframe, "full_fetch")
                df = self.bybit_client.fetch_klines(
                    symbol=symbol,
                    interval=timeframe,
                    limit=effective_limit,
                    include_forming_candle=include_forming_candle,
                )

                if df is not None and not df.empty:
                    actual_count = len(df)
                    self._validate_minimum_bars(
                        df,
                        symbol,
                        timeframe,
                        min_required,
                        include_forming_candle,
                    )

                    if actual_count < effective_limit:
                        logger.warning(
                            f"VERİ EKSİKLİĞİ TESPİT EDİLDİ: {symbol} {timeframe} - "
                            f"İstenen: {effective_limit}, Alınan: {actual_count}"
                        )

                    if self._cache_enabled:
                        previous_limit = 0
                        if cache_entry:
                            previous_limit = int(cache_entry.get("max_limit", 0) or 0)
                        cache_limit = max(effective_limit, previous_limit)
                        cache_df = self._trim_cache_df(df, cache_limit, include_forming_candle)
                        self._write_cache_entry(cache_key, cache_df, cache_limit, timeframe)

                    logger.info(f"Başarıyla {actual_count} adet mum verisi alındı: Sembol={symbol}, Zaman Dilimi={timeframe}")
                    return self._finalize_result_df(df, symbol, timeframe)
                else:
                    # API'den boş ama hatasız bir yanıt gelmesi durumu
                    raise InvalidDataError(f"Veri bulunamadı (API boş yanıt döndü): Sembol={symbol}, Zaman Dilimi={timeframe}")

            except APIConnectionError as e:
                logger.warning(f"Veri bağlantı hatası (Deneme {attempt + 1}/{max_retries}): {e}")
                if attempt >= max_retries - 1:
                    logger.critical(f"Maksimum deneme sayısına ulaşıldı. Veri alınamıyor: {symbol}")
                    raise  # Orijinal APIConnectionError'ı yeniden fırlat
                
                sleep_time = backoff_factor * (2 ** attempt)
                logger.info(f"{sleep_time} saniye sonra yeniden denenecek...")
                time.sleep(sleep_time)

            except Exception as e:
                # Diğer beklenmedik hatalar için
                logger.error(f"Mum verileri alınırken beklenmedik bir hata oluştu: {e}", exc_info=True)
                raise InvalidDataError(f"Veri işlenirken beklenmedik hata: {e}")

        # Döngüden bir şekilde çıkılırsa (normalde olmamalı), bu bir hata durumudur.
        raise RuntimeError(f"Veri alma döngüsü beklenmedik bir şekilde sonlandı: {symbol}")

    def get_historical_data_for_backtest(self, symbols: list[str], timeframe: str, start_timestamp: int, end_timestamp: int, max_iterations: int = 15) -> Dict[str, pd.DataFrame]:
        """
        Backtesting için belirtilen sembol listesindeki her bir sembol için
        tarih aralığındaki tüm mum verilerini çeker.

        Args:
            symbols (list[str]): Verisi çekilecek sembollerin listesi.
            timeframe (str): Mum zaman dilimi.
            start_timestamp (int): Başlangıç timestamp (ms).
            end_timestamp (int): Bitiş timestamp (ms).
            max_iterations (int): Her sembol için maksimum sayfalama iterasyonu.

        Returns:
            Dict[str, pd.DataFrame]: Sembol adlarını anahtar, DataFrame'leri değer olarak içeren bir sözlük.
        """
        all_symbols_data = {}
        for symbol in symbols:
            logger.info(f"Backtest için geçmiş veri çekiliyor: {symbol} [{timeframe}] (Max iterasyon: {max_iterations})")
            all_chunks = []
            current_end_timestamp = end_timestamp

            for i in range(max_iterations):
                try:
                    logger.debug(f"Iterasyon {i + 1}/{max_iterations}. Parça çekiliyor, bitiş: {pd.to_datetime(current_end_timestamp, unit='ms', utc=True)}")
                    df_chunk = self.bybit_client.fetch_klines(
                        symbol=symbol,
                        interval=timeframe,
                        limit=1000,
                        end_timestamp=current_end_timestamp
                    )
                    if df_chunk is None or df_chunk.empty:
                        logger.info(f"[{symbol}] API daha fazla veri döndürmedi. Veri çekme tamamlandı.")
                        break
                    all_chunks.append(df_chunk)
                    
                    # Not: Bybit veriyi en yeniden en eskiye doğru döndürür, ancak bybit_client
                    # bunu en eskiden en yeniye doğru sıralar. Bu yüzden iloc[0] en eski mumdur.
                    oldest_timestamp_in_chunk = int(df_chunk.iloc[0]['timestamp'].value / 1_000_000)
                    
                    if oldest_timestamp_in_chunk <= start_timestamp:
                        logger.info(f"[{symbol}] İstenen tarih aralığının başlangıcına ulaşıldı.")
                        break
                        
                    # === SAYFALAMA DÜZELTMESİ ===
                    # Bir sonraki isteğin aynı mumu içermemesi için zaman damgasını 1ms geri alıyoruz.
                    current_end_timestamp = oldest_timestamp_in_chunk - 1
                except Exception as e:
                    logger.error(f"[{symbol}] Geçmiş veri çekilirken hata (Iterasyon {i + 1}): {e}", exc_info=True)
                    break
            else:
                logger.warning(f"[{symbol}] Maksimum iterasyon sayısına ({max_iterations}) ulaşıldı. Veri eksik olabilir.")

            if not all_chunks:
                logger.error(f"[{symbol}] Belirtilen aralık için hiçbir veri çekilemedi.")
                all_symbols_data[symbol] = pd.DataFrame() # Boş DF ekle
                continue

            all_chunks.reverse()
            final_df = pd.concat(all_chunks, ignore_index=True)
            final_df.drop_duplicates(subset='timestamp', keep='first', inplace=True)
            final_df.sort_values('timestamp', inplace=True, ignore_index=True)
            final_df = final_df[final_df['timestamp'] >= pd.to_datetime(start_timestamp, unit='ms', utc=True)]
            final_df['symbol'] = symbol
            
            logger.info(f"[{symbol}] Toplam {len(final_df)} adet benzersiz geçmiş veri çekildi.")
            all_symbols_data[symbol] = final_df

        return all_symbols_data

    def get_historical_data_cached_for_backtest(
        self,
        symbols: list[str],
        timeframe: str,
        start_timestamp: int,
        end_timestamp: int,
        max_iterations: int = 15,
        price_type: str = "last",
        prefer_local: bool = True,
        fill_missing: bool = True,
    ) -> Dict[str, pd.DataFrame]:
        """Persistent store destekli backtest historical data fetch."""
        store = self.historical_bar_store
        normalized_timeframe = normalize_timeframe(timeframe)
        if store is None:
            return self.get_historical_data_for_backtest(
                symbols=symbols,
                timeframe=normalized_timeframe,
                start_timestamp=start_timestamp,
                end_timestamp=end_timestamp,
                max_iterations=max_iterations,
            )

        all_symbols_data: Dict[str, pd.DataFrame] = {}
        for symbol in symbols:
            local_df = pd.DataFrame()
            if prefer_local:
                local_df = store.read_range(
                    symbol=symbol,
                    timeframe=normalized_timeframe,
                    start_ms=start_timestamp,
                    end_ms=end_timestamp,
                    price_type=price_type,
                )

            missing_ranges = store.missing_ranges(
                symbol=symbol,
                timeframe=normalized_timeframe,
                start_ms=start_timestamp,
                end_ms=end_timestamp,
                price_type=price_type,
            )
            fetched_bar_count = 0

            if missing_ranges and fill_missing:
                for missing_start, missing_end in missing_ranges:
                    fetched = self.get_historical_data_for_backtest(
                        symbols=[symbol],
                        timeframe=normalized_timeframe,
                        start_timestamp=missing_start,
                        end_timestamp=missing_end,
                        max_iterations=max_iterations,
                    ).get(symbol, pd.DataFrame())
                    if fetched is None or fetched.empty:
                        continue
                    fetched_bar_count += len(fetched)
                    store.upsert_bars(
                        symbol=symbol,
                        timeframe=normalized_timeframe,
                        df=fetched,
                        price_type=price_type,
                    )

            final_df = store.read_range(
                symbol=symbol,
                timeframe=normalized_timeframe,
                start_ms=start_timestamp,
                end_ms=end_timestamp,
                price_type=price_type,
            )
            if final_df.empty and not fill_missing:
                final_df = local_df
            if not final_df.empty:
                final_df["symbol"] = symbol

            logger.info(
                f"[{symbol}] Persistent cache: hit_bars={len(local_df)}, "
                f"api_fetch_bars={fetched_bar_count}, "
                f"missing_ranges={len(missing_ranges)}, final_bars={len(final_df)}"
            )
            all_symbols_data[symbol] = final_df

        return all_symbols_data

    def get_latest_candle(self, symbol: str, timeframe: str = '240') -> Optional[Dict[str, Any]]:
        """
        Belirtilen sembol için sadece en son mumu çeker.
        """
        # Tek mum amaçlı çağrılarda minimum bar zorunluluğunu devre dışı bırak
        df = self.get_candles(symbol, timeframe, limit=3, enforce_min_bars=False)
        if df is not None and not df.empty:
            return self._series_to_str_dict(df.iloc[-1])
        return None
