"""
Bybit API istemcisi.
V5 API'yi kullanarak market verilerini çeker.
"""

import os
import time
import hmac
import hashlib
import json
import random
import uuid
import pandas as pd
import requests
from datetime import datetime, timedelta, timezone
from loguru import logger
from types import SimpleNamespace
from typing import Dict, Any, Optional, List, Tuple
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING, ROUND_FLOOR
from exceptions import APIConnectionError
from utils import filter_closed_candles
from schemas import BybitRuntimeConfig, CopyTradeConfig, ExchangePositionModel
from config_provider import env_bool
from live_execution_guard import LiveExecutionGuard
from order_contracts import OrderPlan


def _coerce_int(value: Any, default: int) -> int:
    """Nullable config/env değerlerini int'e güvenli çevirir."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_optional_float(value: Any) -> Optional[float]:
    """Bybit string/boş sayı alanlarını güvenli float'a çevirir."""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class BybitClient:
    """Bybit API istemcisi."""

    MAX_KLINE_API_LIMIT = 1000
    
    def __init__(
        self,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        base_url: Optional[str] = None,
        runtime_config: Optional[BybitRuntimeConfig] = None,
    ) -> None:
        """Bybit API istemcisini başlatır (DI destekli).
        Parametre verilmezse ENV fallback kullanılır: API_KEY, API_SECRET, BYBIT_BASE_URL
        """
        cfg = runtime_config
        self.api_key: str = (
            api_key
            if api_key is not None
            else (cfg.api_key if cfg is not None else os.getenv("API_KEY", ""))
        )
        self.api_secret: str = (
            api_secret
            if api_secret is not None
            else (cfg.api_secret if cfg is not None else os.getenv("API_SECRET", ""))
        )
        self.base_url: str = (
            base_url
            if base_url is not None
            else (cfg.base_url if cfg is not None else os.getenv("BYBIT_BASE_URL", "https://api.bybit.com"))
        )
        self._position_mode_override = (
            str(getattr(cfg, "position_mode_override", "") or "").upper()
            if cfg is not None
            else os.getenv("BYBIT_POSITION_MODE", "").upper()
        )
        self._instrument_cache: Dict[str, Any] = {}
        self.last_wallet_balance_error: Optional[Dict[str, Any]] = None
        
        # URL güvenlik kontrolü
        if not self.base_url.startswith('https://'):
            logger.critical(f"GÜVENLİK UYARISI: Base URL HTTPS değil: {self.base_url}")
            raise ValueError("Base URL must use HTTPS protocol")
        
        # Timeout ayarları (connect, read)
        self._timeout = (
            float(cfg.timeout_connect if cfg is not None else os.getenv("BYBIT_TIMEOUT_CONNECT", "3.05")),
            float(cfg.timeout_read if cfg is not None else os.getenv("BYBIT_TIMEOUT_READ", "10.0"))
        )
        
        # Connection pooling için requests.Session (performans optimizasyonu)
        self._session = requests.Session()
        self._session.headers.update({
            'Content-Type': 'application/json',
            'User-Agent': 'Automaton-TBR/1.0'
        })
        # Keep-alive ve connection pooling otomatik aktif
        
        # Instance-bazlı rate limiter (tüm API çağrıları için ortak)
        # Bu sayede farklı metodlar aynı limiti paylaşır (Bybit global limit koruması)
        from rate_limiter import RateLimiter
        self._rate_limiter = RateLimiter(
            calls_per_second=float(
                cfg.rate_limit_per_sec
                if cfg is not None
                else os.getenv("BYBIT_RATE_LIMIT_PER_SEC", "10.0")
            )
        )
        
        # ✅ CANLI GÜVENLİK: Hesap pozisyon modunu tespit et (hedge/one-way)
        self._position_mode = self._detect_position_mode()
        if self._position_mode == 'HEDGE':
            logger.warning("⚠️ HEDGE MOD TESPİT EDİLDİ: positionIdx parametresi emirlere eklenecek")
        elif self._position_mode == 'ONE-WAY':
            logger.info("✅ ONE-WAY MOD: positionIdx gerekmez")
        else:
            logger.warning("⚠️ HESAP MODU BELİRLENEMEDİ: Varsayılan ONE-WAY kullanılacak")
        
    def _generate_signature(self, params: Dict[str, Any]) -> str:
        """
        Bybit API için HMAC imzası oluşturur.
        
        Args:
            params (dict): İmzalanacak parametreler
            
        Returns:
            str: HMAC imzası
        """
        # Parametreleri sırala ve birleştir
        sorted_params = sorted(params.items())
        signature_payload = '&'.join([f'{k}={v}' for k, v in sorted_params])
        
        # HMAC imzası oluştur
        signature = hmac.new(
            self.api_secret.encode('utf-8'),
            signature_payload.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        
        return signature

    @staticmethod
    def _build_query_string(params: Optional[Dict[str, Any]]) -> str:
        """Bybit imza uyumu için query string'i alfabetik sırayla oluşturur."""
        if not params:
            return ""
        return "&".join(f"{k}={v}" for k, v in sorted(params.items()))

    def _build_private_auth_headers(
        self,
        signed_payload: str,
        *,
        recv_window: int = 5000,
        include_content_type: bool = False,
    ) -> Dict[str, str]:
        """
        Bybit V5 private endpoint'leri için ortak imza/header üretir.

        signed_payload:
        - GET için query string (örn: "category=linear&symbol=BTCUSDT")
        - POST için JSON body string
        - Boş payload için ""
        """
        timestamp = int(time.time() * 1000)
        sign_input = f"{timestamp}{self.api_key}{recv_window}{signed_payload}"
        signature = hmac.new(
            bytes(self.api_secret, "utf-8"),
            sign_input.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        headers = {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-TIMESTAMP": str(timestamp),
            "X-BAPI-RECV-WINDOW": str(recv_window),
            "X-BAPI-SIGN": signature,
        }
        if include_content_type:
            headers["Content-Type"] = "application/json"
        return headers
    
    def _detect_position_mode(self) -> str:
        """
        ✅ CANLI GÜVENLİK: Hesap pozisyon modunu tespit eder (ONE-WAY | HEDGE).
        
        Tespit sırası:
        1. ENV override (BYBIT_POSITION_MODE)
        2. API'den gerçek tespit (/v5/account/info)
        3. Varsayılan: ONE-WAY
        
        Returns:
            'ONE-WAY' | 'HEDGE' | 'UNKNOWN'
        """
        try:
            # 1. ENV override (en yüksek öncelik)
            mode_override = self._position_mode_override
            if mode_override in ['ONE-WAY', 'HEDGE']:
                logger.info(f"✅ Pozisyon modu ENV'den alındı: {mode_override}")
                return mode_override

            if not self.api_key or not self.api_secret:
                logger.debug("API key/secret yok; hesap modu private API çağrısı atlandı.")
                return 'ONE-WAY'
            
            # 2. API'den gerçek tespit (account info)
            endpoint = "/v5/account/info"
            headers = self._build_private_auth_headers("")
            
            # API çağrısı (timeout + retry yok - init sırasında)
            response = self._session.get(
                f"{self.base_url}{endpoint}",
                headers=headers,
                timeout=self._timeout
            )
            
            if response.status_code == 200:
                data = response.json()
                if data.get("retCode") == 0:
                    # Unified account için marginMode kontrolü
                    margin_mode = data.get("result", {}).get("marginMode")
                    
                    # Bybit V5: marginMode değerleri
                    # - REGULAR_MARGIN: One-way mode
                    # - PORTFOLIO_MARGIN: Portfolio margin (genelde one-way)
                    # Hedge mode tespiti için position list kontrolü gerekli
                    
                    # Alternatif: Position list'ten tespit
                    # Hedge modda positionIdx 1 veya 2 olur, One-way'de 0
                    pos_endpoint = "/v5/position/list"
                    pos_params = {"category": "linear", "limit": 1}
                    pos_query = self._build_query_string(pos_params)
                    pos_headers = self._build_private_auth_headers(pos_query)
                    
                    pos_response = self._session.get(
                        f"{self.base_url}{pos_endpoint}?{pos_query}",
                        headers=pos_headers,
                        timeout=self._timeout
                    )
                    
                    if pos_response.status_code == 200:
                        pos_data = pos_response.json()
                        if pos_data.get("retCode") == 0:
                            positions = pos_data.get("result", {}).get("list", [])
                            if positions:
                                # İlk pozisyonun positionIdx'ini kontrol et
                                pos_idx = positions[0].get("positionIdx", 0)
                                if pos_idx in [1, 2]:
                                    logger.info(f"✅ Pozisyon modu API'den tespit edildi: HEDGE (positionIdx={pos_idx})")
                                    return 'HEDGE'
                                else:
                                    logger.info(f"✅ Pozisyon modu API'den tespit edildi: ONE-WAY (positionIdx={pos_idx})")
                                    return 'ONE-WAY'
            
            # 3. Varsayılan: ONE-WAY (en yaygın)
            logger.info("⚠️ Pozisyon modu API'den tespit edilemedi, varsayılan ONE-WAY kullanılıyor")
            return 'ONE-WAY'
            
        except Exception as e:
            logger.warning(f"⚠️ Hesap modu tespit hatası: {e}, varsayılan ONE-WAY kullanılıyor")
            return 'ONE-WAY'
    
    def _generate_order_link_id(self, prefix: str = "auto", attempt: int = 0) -> str:
        """
        ✅ CANLI GÜVENLİK: Deterministik orderLinkId üretir (idempotency için).
        
        Format: {prefix}_{timestamp}_{uuid}_{attempt}
        Örnek: entry_1737244800_a1b2c3_0
        
        Args:
            prefix: Emir tipi prefix ('entry', 'exit', 'be', 'partial')
            attempt: Retry sayısı (0-based)
            
        Returns:
            str: Unique orderLinkId (max 36 char - Bybit limiti)
        """
        ts = int(datetime.now(timezone.utc).timestamp())
        short_uuid = str(uuid.uuid4())[:8]  # İlk 8 karakter yeterli
        order_link_id = f"{prefix}_{ts}_{short_uuid}_{attempt}"
        return order_link_id[:36]  # Bybit max 36 char

    @staticmethod
    def build_order_link_id(prefix: str, stable_key: str, attempt: int = 0) -> str:
        """
        Stable, Bybit uyumlu orderLinkId üretir.

        Veri kontratı:
        - Aynı prefix + stable_key + attempt her zaman aynı çıktıyı verir.
        - Çıktı en fazla 36 karakterdir.
        """
        clean_prefix = "".join(
            ch for ch in str(prefix or "ord").lower() if ch.isalnum()
        )[:8] or "ord"
        digest = hashlib.sha256(str(stable_key or "").encode("utf-8")).hexdigest()[:20]
        return f"{clean_prefix}_{digest}_{int(attempt)}"[:36]

    @classmethod
    def normalize_order_link_id(
        cls,
        order_link_id: Optional[str],
        *,
        prefix: str,
        stable_key: str,
        attempt: int = 0,
    ) -> str:
        """Var olan orderLinkId uygunsa korur; değilse stable kısa forma çevirir."""
        raw = str(order_link_id or "").strip()
        allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
        if raw and len(raw) <= 36 and all(ch in allowed for ch in raw):
            return raw
        return cls.build_order_link_id(
            prefix=prefix,
            stable_key=stable_key,
            attempt=attempt,
        )
    
    def _safe_retry_order(self, symbol: str, order_link_id: str) -> bool:
        """
        ✅ CANLI GÜVENLİK: Retry öncesi aynı orderLinkId ile emir var mı kontrol et.
        
        Idempotency koruması: Timeout sonrası retry yaparken çift emir açmayı önler.
        
        Args:
            symbol: Sembol adı
            order_link_id: Kontrol edilecek orderLinkId
            
        Returns:
            bool: True = retry güvenli, False = emir zaten mevcut (retry yapma)
        """
        try:
            open_orders = self.get_open_orders(symbol)
            if open_orders:
                for order in open_orders:
                    if order.get('orderLinkId') == order_link_id:
                        logger.warning(f"[{symbol}] ✅ IDEMPOTENCY: orderLinkId={order_link_id} zaten mevcut, retry atlandı")
                        return False  # Retry yapma
            return True  # Retry güvenli
        except Exception as e:
            logger.error(f"[{symbol}] Retry guard hatası: {e}")
            return True  # Hata durumunda retry'a izin ver (güvenli taraf)

    @staticmethod
    def _extract_rate_limit_reset_ts_ms(
        response: Optional[requests.Response],
    ) -> Optional[int]:
        """
        Bybit rate-limit reset timestamp (ms) header'ını okur.

        Data Contract:
            Input:
                response.headers["X-Bapi-Limit-Reset-Timestamp"] -> str(ms)
            Output:
                int (ms) veya None
        """
        if response is None:
            return None

        raw_value = response.headers.get("X-Bapi-Limit-Reset-Timestamp")
        if not raw_value:
            return None

        try:
            return int(float(raw_value))
        except (TypeError, ValueError):
            return None

    def _compute_rate_limit_wait_seconds(
        self,
        response: Optional[requests.Response],
        attempt: int,
    ) -> float:
        """
        Rate-limit sonrası bekleme süresini hesaplar.

        Öncelik:
        1) Bybit reset timestamp header
        2) Exponential backoff + jitter
        """
        reset_ts_ms = self._extract_rate_limit_reset_ts_ms(response)
        if reset_ts_ms:
            now_ms = int(time.time() * 1000)
            remaining_sec = (reset_ts_ms - now_ms) / 1000.0
            if remaining_sec > 0:
                # Reset anına küçük buffer ekle.
                return min(10.0, remaining_sec + 0.12 + random.uniform(0.03, 0.12))

        fallback = min(10.0, 0.5 * (2 ** attempt))
        return fallback + random.uniform(0.05, 0.20)
    
    def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[tuple] = None,
        max_retries: int = 3
    ) -> Optional[Dict[str, Any]]:
        """
        Güvenli HTTP isteği yapar (timeout + retry + validation).
        
        Args:
            method: HTTP metodu ('GET', 'POST')
            endpoint: API endpoint (relative path, örn: '/v5/market/kline')
            params: Query parametreleri
            data: Request body (JSON string)
            headers: Ek headers
            timeout: Özel timeout (None ise default)
            max_retries: Maksimum retry sayısı
            
        Returns:
            Dict: JSON response veya None (hata durumunda)
            
        Security:
            - SSRF koruması: Absolute URL kabul edilmez
            - Sadece self.base_url ile relative endpoint birleştirilir
        """
        # GÜVENLİK: Absolute URL kabul etme (SSRF riski)
        if endpoint.startswith('http://') or endpoint.startswith('https://'):
            logger.critical(f"GÜVENLİK UYARISI: Absolute URL reddedildi: {endpoint[:50]}...")
            raise ValueError("Absolute URL not allowed (SSRF protection)")
        
        # Sadece relative endpoint kabul et
        url = f"{self.base_url}{endpoint}"
        
        request_timeout = timeout or self._timeout
        request_headers: Dict[str, str] = {
            str(key): str(value)
            for key, value in self._session.headers.items()
        }
        if headers:
            request_headers.update(headers)
        
        for attempt in range(max_retries):
            try:
                # Instance-bazlı rate limiting (tüm API çağrıları için ortak limit)
                self._rate_limiter.acquire()
                response = self._session.request(
                    method=method,
                    url=url,
                    params=params,
                    data=data,
                    headers=request_headers,
                    timeout=request_timeout
                )
                
                # HTTP hata kontrolü
                response.raise_for_status()
                
                # JSON parsing (güvenli)
                try:
                    json_data = response.json()
                except ValueError as e:
                    logger.error(f"JSON parse hatası: {e} | URL: {url}")
                    return None
                
                # Response validation
                if not isinstance(json_data, dict):
                    logger.error(f"Geçersiz JSON formatı: {type(json_data)} | URL: {url}")
                    return None
                
                # Bybit API response validation (retCode kontrolü)
                if 'retCode' not in json_data:
                    logger.warning(f"Response'da retCode yok (Bybit API değil mi?): {url}")

                # Bybit business-level rate limit (HTTP 200 + retCode=10006)
                ret_code = json_data.get("retCode")
                if ret_code == 10006:
                    wait_seconds = self._compute_rate_limit_wait_seconds(response, attempt)
                    if attempt < max_retries - 1:
                        logger.warning(
                            "Bybit rate limit (retCode=10006), "
                            f"retry {attempt + 1}/{max_retries}, "
                            f"bekleme={wait_seconds:.2f}s | URL: {url}"
                        )
                        time.sleep(wait_seconds)
                        continue
                    logger.error(
                        "Bybit rate limit (retCode=10006), "
                        f"max retry aşıldı | URL: {url}"
                    )

                return json_data
                
            except requests.exceptions.Timeout as e:
                logger.warning(f"Timeout (attempt {attempt + 1}/{max_retries}): {url}")
                if attempt == max_retries - 1:
                    logger.error(f"Timeout hatası (max retry): {e}")
                    return None
                # Exponential backoff + jitter (thundering herd önleme)
                backoff = (2 ** attempt) + random.uniform(0, 1)
                time.sleep(backoff)
                
            except requests.exceptions.HTTPError as e:
                status_code = e.response.status_code if e.response else 'N/A'

                # 429 (Too Many Requests) için reset-aware retry
                if e.response and e.response.status_code == 429:
                    wait_seconds = self._compute_rate_limit_wait_seconds(
                        e.response,
                        attempt,
                    )
                    if attempt == max_retries - 1:
                        logger.error(
                            f"HTTP 429 (max retry) | URL: {url} | "
                            f"önerilen bekleme={wait_seconds:.2f}s"
                        )
                        return None
                    logger.warning(
                        f"HTTP 429 (attempt {attempt + 1}/{max_retries}) | "
                        f"bekleme={wait_seconds:.2f}s | URL: {url}"
                    )
                    time.sleep(wait_seconds)
                    continue
                
                # 5xx hataları için retry yap
                if e.response and 500 <= e.response.status_code < 600:
                    logger.warning(f"HTTP 5xx hatası (attempt {attempt + 1}/{max_retries}): {status_code} | {url}")
                    if attempt == max_retries - 1:
                        logger.error(f"HTTP 5xx hatası (max retry): {status_code}")
                        return None
                    # Exponential backoff + jitter
                    backoff = (2 ** attempt) + random.uniform(0, 1)
                    time.sleep(backoff)
                    continue
                
                # Diğer HTTP hataları için retry yapma
                logger.error(f"HTTP hatası: {status_code} | URL: {url}")
                return None
                
            except requests.exceptions.RequestException as e:
                logger.warning(f"Request hatası (attempt {attempt + 1}/{max_retries}): {e}")
                if attempt == max_retries - 1:
                    logger.error(f"Request hatası (max retry): {e}")
                    return None
                # Exponential backoff + jitter
                backoff = (2 ** attempt) + random.uniform(0, 1)
                time.sleep(backoff)
                
            except Exception as e:
                logger.error(f"Beklenmedik hata: {e} | URL: {url}", exc_info=True)
                return None
        
        return None
    
    def _request_kline_page(
        self,
        symbol: str,
        interval: str,
        api_limit: int,
        end_timestamp: Optional[int] = None,
    ) -> Tuple[pd.DataFrame, int]:
        """Bybit'ten tek bir kline sayfası çeker ve sıralı DataFrame döndürür."""
        endpoint = "/v5/market/kline"
        params: Dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "interval": interval,
            "limit": api_limit,
        }
        if end_timestamp:
            params["end"] = end_timestamp

        data = self._request("GET", endpoint, params=params)
        if data is None:
            raise APIConnectionError(f"Bybit API isteği başarısız: {symbol} {interval}")

        ret_code = data.get("retCode")
        if ret_code != 0:
            ret_msg = data.get("retMsg", "Bilinmeyen hata")
            raise APIConnectionError(f"Bybit API hatası ({ret_code}): {ret_msg}")

        result = data.get("result", {})
        candle_list = result.get("list", [])
        if not candle_list:
            return pd.DataFrame(), 0

        candles: List[Dict[str, Any]] = []
        for candle in candle_list:
            try:
                timestamp = int(candle[0])
                open_price = float(candle[1])
                high_price = float(candle[2])
                low_price = float(candle[3])
                close_price = float(candle[4])
                volume = float(candle[5])
            except (IndexError, ValueError, TypeError) as e:
                logger.warning(f"Geçersiz mum verisi atlandı: {e}")
                continue

            candles.append({
                "timestamp": pd.Timestamp(timestamp, unit="ms", tz="UTC"),
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": volume,
            })

        if not candles:
            return pd.DataFrame(), len(candle_list)

        df = pd.DataFrame(candles)
        df = df.sort_values("timestamp", ignore_index=True)
        return df, len(candle_list)

    @staticmethod
    def _merge_kline_frames(frames: List[pd.DataFrame]) -> pd.DataFrame:
        """Timestamp bazlı tekilleştirilmiş, sıralı kline DataFrame'i üretir."""
        non_empty_frames = [
            frame.copy(deep=True)
            for frame in frames
            if frame is not None and not frame.empty
        ]
        if not non_empty_frames:
            return pd.DataFrame()

        merged = pd.concat(non_empty_frames, ignore_index=True)
        merged.drop_duplicates(subset="timestamp", keep="last", inplace=True)
        merged.sort_values("timestamp", inplace=True, ignore_index=True)
        return merged

    def _fetch_missing_closed_klines(
        self,
        symbol: str,
        interval: str,
        missing_closed: int,
        end_timestamp: int,
    ) -> pd.DataFrame:
        """
        Kline üst limitine takılınca eksik kapanmış mumları ek sayfalama ile tamamlar.

        Data Contract:
            Input:
                missing_closed: Gereken ek kapanmış mum sayısı
                end_timestamp: Sonraki sorgunun biteceği milisaniye cinsinden zaman
            Output:
                Sadece kapanmış mumları içeren, sıralı DataFrame
        """
        remaining_missing = max(0, int(missing_closed))
        next_end_timestamp = int(end_timestamp)
        top_up_chunks: List[pd.DataFrame] = []

        while remaining_missing > 0:
            top_up_limit = min(self.MAX_KLINE_API_LIMIT, remaining_missing)
            top_up_df, api_data_count = self._request_kline_page(
                symbol=symbol,
                interval=interval,
                api_limit=top_up_limit,
                end_timestamp=next_end_timestamp,
            )
            if top_up_df.empty:
                break

            top_up_closed_df = filter_closed_candles(top_up_df, interval)
            if top_up_closed_df.empty:
                break

            top_up_chunks.append(top_up_closed_df)
            remaining_missing -= len(top_up_closed_df)

            oldest_timestamp_ms = int(top_up_df.iloc[0]["timestamp"].value / 1_000_000)
            next_end_timestamp = oldest_timestamp_ms - 1

            if api_data_count < top_up_limit:
                break

        if not top_up_chunks:
            return pd.DataFrame()

        top_up_chunks.reverse()
        return self._merge_kline_frames(top_up_chunks)


    def fetch_klines(self, symbol: str, interval: str, limit: int = 220, end_timestamp: Optional[int] = None, include_forming_candle: bool = False) -> pd.DataFrame:
        """
        Belirtilen sembol ve zaman dilimi için mum verilerini çeker.
        
        Args:
            symbol (str): Kripto sembolü (örn. "BTCUSDT")
            interval (str): Mum zaman dilimi (örn. "60" - 1 saat, "D" - 1 gün)
            limit (int): Çekilecek maksimum mum sayısı
            end_timestamp (int, optional): Bu timestamp'ten önceki mumları çeker (Bybit 'end' parametresi).
            include_forming_candle (bool): True ise forming candle dahil edilir (anlık kırılım için)
            
        Returns:
            pd.DataFrame: Mum verileri DataFrame'i
        """
        try:
            # Bybit API'nin beklediği interval formatına dönüştür (SSoT canonical -> Bybit)
            bybit_interval = interval  # Dönüştürme kaldırıldı, interval doğrudan kullanılıyor.
            requested_limit = max(1, int(limit or 1))

            # Bybit tek istekte en fazla 1000 kline döndürüyor.
            # Contract: include_forming_candle=False iken mümkünse requested_limit kadar
            # kapanmış mum döndür, gerekiyorsa eksik kalan kısmı ek sayfalama ile tamamla.
            if include_forming_candle:
                api_limit = min(self.MAX_KLINE_API_LIMIT, requested_limit + 2)
            else:
                api_limit = min(self.MAX_KLINE_API_LIMIT, requested_limit + 1)

            df, api_data_count = self._request_kline_page(
                symbol=symbol,
                interval=bybit_interval,
                api_limit=api_limit,
                end_timestamp=end_timestamp,
            )
            if df.empty:
                logger.warning(f"{symbol} {interval} için veri bulunamadı!")
                return pd.DataFrame()

            logger.debug(
                f"Bybit API'den {symbol} {interval} için {api_data_count} mum verisi alındı "
                f"(api_limit: {api_limit}, target_closed: {requested_limit})"
            )

            closed_df = filter_closed_candles(df, bybit_interval)
            closed_count = len(closed_df)
            incomplete_filtered = len(df) - closed_count
            if incomplete_filtered > 0:
                logger.debug(
                    f"{symbol} {interval} için {incomplete_filtered} adet kapanmamış mum filtrelendi."
                )

            missing_closed = max(0, requested_limit - closed_count)
            top_up_closed_df = pd.DataFrame()
            if missing_closed > 0 and not df.empty:
                oldest_timestamp_ms = int(df.iloc[0]["timestamp"].value / 1_000_000)
                top_up_end_timestamp = oldest_timestamp_ms - 1
                logger.debug(
                    f"{symbol} {interval} için {missing_closed} eksik kapanmış mum "
                    "ek sayfalama ile tamamlanmaya çalışılıyor."
                )
                top_up_closed_df = self._fetch_missing_closed_klines(
                    symbol=symbol,
                    interval=bybit_interval,
                    missing_closed=missing_closed,
                    end_timestamp=top_up_end_timestamp,
                )
                if not top_up_closed_df.empty:
                    logger.debug(
                        f"{symbol} {interval} için ek sayfalama ile "
                        f"{len(top_up_closed_df)} kapanmış mum tamamlandı."
                    )

            merged_closed_df = self._merge_kline_frames([top_up_closed_df, closed_df])
            merged_closed_count = len(merged_closed_df)

            if include_forming_candle:
                final_df = self._merge_kline_frames([merged_closed_df, df.tail(1)])
                target_count = requested_limit + 1
                if len(final_df) > target_count:
                    final_df = final_df.tail(target_count).copy()
                logger.debug(
                    f"{symbol} {interval} için forming candle dahil edildi "
                    f"(toplam: {len(final_df)} mum, kapanmış: {merged_closed_count})"
                )
            else:
                if merged_closed_count < requested_limit:
                    logger.warning(
                        f"VERI EKSİKLİĞİ: {symbol} {interval} - "
                        f"Hedef Kapanmış: {requested_limit}, "
                        f"Bulunan Kapanmış: {merged_closed_count} "
                        f"(API'den {api_data_count} adet geldi)"
                    )
                    final_df = merged_closed_df
                else:
                    final_df = merged_closed_df.tail(requested_limit).copy()
                    logger.debug(
                        f"{symbol} {interval} için {requested_limit} kapanmış mum "
                        f"döndürüldü (toplam kapanmış: {merged_closed_count})."
                    )

            return final_df
            
        except requests.exceptions.RequestException as e:
            raise APIConnectionError(f"Bybit API'ye bağlanırken ağ hatası: {e}")
        except Exception as e:
            raise APIConnectionError(f"Veri çekme sırasında beklenmedik hata ({symbol} {interval}): {e}")
    

    def fetch_funding_rate(self, symbol: str) -> Optional[float]:
        """
        Belirtilen sembol için güncel funding oranını çeker.
        
        Args:
            symbol (str): Kripto sembolü (örn. "BTCUSDT")
            
        Returns:
            float: Funding oranı (yüzde olarak)
        """
        try:
            endpoint = "/v5/market/funding/history"
            params = {
                "category": "linear",
                "symbol": symbol,
                "limit": 1
            }
            
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error(f"{symbol} için funding oranı alınamadı: API isteği başarısız")
                return None
            
            # Yanıt kontrolü (güvenli dict access)
            if data.get("retCode") != 0:
                logger.error(f"Bybit API funding oranı hatası ({data.get('retCode')}): {data.get('retMsg')}")
                return None
            
            # Veri yoksa None döndür
            result_list = data.get("result", {}).get("list", [])
            if not result_list:
                logger.warning(f"{symbol} için funding oranı bulunamadı!")
                return None
            
            # Funding oranını al
            funding_rate = float(result_list[0].get("fundingRate", 0))
            
            # Yüzde olarak döndür (örn. 0.0001 -> %0.01)
            return funding_rate * 100
            
        except Exception as e:
            logger.error(f"Funding oranı çekme sırasında beklenmedik hata ({symbol}): {e}")
            return None


    def fetch_funding_history(self, symbol: str, limit: int = 3) -> List[float]:
        """
        Belirtilen sembol için funding history (yüzde) listesini döndürür.
        
        Args:
            symbol: Kripto sembolü (örn. "BTCUSDT")
            limit: Çekilecek kayıt sayısı (varsayılan: 3 ≈ son 24h)
        
        Returns:
            List[float]: Funding oranları (yüzde olarak, en eski -> en yeni)
        """
        try:
            endpoint = "/v5/market/funding/history"
            safe_limit = max(1, min(int(limit), 200))
            params = {
                "category": "linear",
                "symbol": symbol,
                "limit": safe_limit
            }
            
            data = self._request('GET', endpoint, params=params)
            if data is None:
                logger.error(f"{symbol} için funding history alınamadı: API isteği başarısız")
                return []
            
            if data.get("retCode") != 0:
                logger.error(f"Bybit API funding history hatası ({data.get('retCode')}): {data.get('retMsg')}")
                return []
            
            result_list = data.get("result", {}).get("list", [])
            if not result_list:
                logger.warning(f"{symbol} için funding history bulunamadı!")
                return []
            
            # En eski -> en yeni sırala
            result_list = sorted(result_list, key=lambda x: int(x.get("fundingRateTimestamp", x.get("timestamp", 0)) or 0))
            rates = []
            for item in result_list:
                try:
                    rate = float(item.get("fundingRate", 0)) * 100
                    rates.append(rate)
                except Exception:
                    continue
            
            return rates
            
        except Exception as e:
            logger.error(f"Funding history çekme sırasında beklenmedik hata ({symbol}): {e}")
            return []
    

    def fetch_ticker(self, symbol: str) -> Optional[Dict[str, float]]:
        """
        Belirtilen sembol için 24 saatlik fiyat ve hacim değişimi verilerini çeker.
        
        Args:
            symbol (str): Kripto sembolü (örn. "BTCUSDT")
            
        Returns:
            dict: 24 saatlik fiyat ve hacim değişimi verileri
        """
        try:
            endpoint = "/v5/market/tickers"
            params = {
                "category": "linear",
                "symbol": symbol
            }
            
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error(f"{symbol} için ticker alınamadı: API isteği başarısız")
                return None
            
            # Yanıt kontrolü (güvenli dict access)
            if data.get("retCode") != 0:
                logger.error(f"Bybit API ticker hatası: {data.get('retMsg')}")
                return None
            
            # Veri yoksa None döndür
            result_list = data.get("result", {}).get("list", [])
            if not result_list:
                logger.warning(f"{symbol} için ticker verisi bulunamadı!")
                return None
            
            # Ticker verilerini al
            ticker_data = result_list[0]
            logger.debug(f"Ticker verileri: {ticker_data}")
            
            # 24 saatlik fiyat değişimi hesapla
            price_change_24h = float(ticker_data.get("price24hPcnt", "0")) * 100
            volume_24h = float(ticker_data.get("volume24h", "0"))
            turnover_24h = float(ticker_data.get("turnover24h", "0"))
            
            return {
                "price_change_24h": price_change_24h,
                "volume_24h": volume_24h,
                "turnover_24h": turnover_24h,
                "last_price": float(ticker_data.get("lastPrice", "0"))
            }
            
        except Exception as e:
            logger.error(f"Ticker verisi çekme hatası ({symbol}): {str(e)}")
            return None


    def get_current_price(self, symbol: str) -> Optional[float]:
        """
        Sembole ait son işlem fiyatını (LastPrice) döndürür.
        Veri sözleşmesi: float veya None.
        """
        try:
            endpoint = "/v5/market/tickers"
            params = {
                "category": "linear",
                "symbol": symbol
            }
            
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error(f"[{symbol}] Güncel fiyat alınamadı: API isteği başarısız")
                return None

            if data.get("retCode") != 0:
                logger.error(f"[{symbol}] Güncel fiyat alınamadı: {data.get('retMsg')}")
                return None

            items = data.get("result", {}).get("list", [])
            if not items:
                logger.warning(f"[{symbol}] Ticker listesi boş")
                return None

            last_price_str = items[0].get("lastPrice")
            if last_price_str is None:
                logger.error(f"[{symbol}] lastPrice alanı bulunamadı")
                return None

            return float(last_price_str)
        except Exception as e:
            logger.error(f"[{symbol}] Güncel fiyat çekme beklenmedik hata: {e}")
            return None


    def get_current_prices_batch(self, symbols: List[str]) -> Dict[str, float]:
        """
        Bybit V5 API'si /v5/market/tickers endpoint'i ile tüm sembollerin fiyatlarını
        TEK BİR İSTEKTE alır (linear category için symbol opsiyonel).
        
        Performans: 25 istek → 1 istek (büyük kazanç)
        
        Args:
            symbols: Fiyatı alınacak sembol listesi
            
        Returns:
            Dict[symbol, price]: Sembol-fiyat eşleşmeleri
        """
        endpoint = "/v5/market/tickers"
        params = {
            "category": "linear"
            # symbol parametresi YOK → tüm linear tickers gelir
        }
        
        try:
            logger.info(f"🚀 BATCH TICKER: {len(symbols)} sembol için TEK API isteği atılıyor (performans optimizasyonu)")
            
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error("Batch ticker API isteği başarısız")
                return {}
            
            if data.get("retCode") == 0:
                tickers = data.get("result", {}).get("list", [])
                
                # Sadece bizim sembollerimizi filtrele
                symbol_set = set(symbols)
                prices = {}
                
                for ticker in tickers:
                    symbol = ticker.get("symbol")
                    if symbol in symbol_set:
                        try:
                            last_price = float(ticker.get("lastPrice", 0))
                            if last_price > 0:
                                prices[symbol] = last_price
                        except (ValueError, TypeError) as e:
                            logger.warning(f"[{symbol}] Fiyat parse hatası: {e}")
                
                logger.info(f"✅ BATCH TICKER BAŞARILI: {len(prices)}/{len(symbols)} sembol fiyatı alındı (tek istek)")
                
                # Eksik sembolleri logla
                missing = symbol_set - set(prices.keys())
                if missing:
                    logger.warning(f"Batch ticker'da bulunamayan semboller: {missing}")
                
                return prices
            else:
                logger.error(f"Batch ticker API hatası: {data.get('retMsg')}")
                return {}
                
        except Exception as e:
            logger.error(f"Batch ticker beklenmedik hata: {e}", exc_info=True)
            return {}


    def get_open_interest(self, symbol: str, interval: str, limit: int = 200) -> List[Dict[str, Any]]:
        """
        Belirtilen sembol için Open Interest verisini çeker.

        Args:
            symbol (str): Kripto sembolü (örn. "BTCUSDT").
            interval (str): Zaman aralığı ('5min', '15min', '30min', '1h', '4h', '1d').
            limit (int): Çekilecek veri sayısı.

        Returns:
            list: Open Interest verilerini içeren liste.
        """
        endpoint = "/v5/market/open-interest"
        bybit_interval = interval

        params = {
            "category": "linear",
            "symbol": symbol,
            "intervalTime": bybit_interval,
            "limit": limit
        }
        try:
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error(f"[{symbol}] Open Interest API isteği başarısız")
                return []
            
            if data.get("retCode") == 0:
                logger.debug(f"[{symbol} {interval}] Open Interest verisi başarıyla çekildi.")
                result_list = data.get("result", {}).get("list", [])
                return sorted(result_list, key=lambda x: int(x.get('timestamp', 0)))
            else:
                logger.error(f"Open Interest çekilirken API hatası: {data.get('retMsg')}")
                return []
        except Exception as e:
            logger.error(f"Open Interest çekilirken hata: {e}")
            return []


    def get_public_trades(self, symbol: str, limit: int = 1000) -> List[Dict[str, Any]]:
        """
        CVD hesaplaması için son herkese açık işlemleri çeker.

        Args:
            symbol (str): Kripto sembolü (örn. "BTCUSDT").
            limit (int): Çekilecek maksimum işlem sayısı (max 1000).

        Returns:
            list: Ham işlem verilerini içeren liste.
        """
        endpoint = "/v5/market/recent-trade"
        params = {
            "category": "linear",
            "symbol": symbol,
            "limit": min(limit, 1000)
        }
        try:
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error(f"[{symbol}] Public trades API isteği başarısız")
                return []
            
            if data.get("retCode") == 0:
                result_list = data.get("result", {}).get("list", [])
                logger.debug(f"[{symbol}] CVD hesaplaması için {len(result_list)} adet ham işlem verisi çekildi.")
                return result_list
            else:
                logger.error(f"Ham işlem verisi çekilirken API hatası: {data.get('retMsg', 'Bilinmeyen hata')}")
                return []
        except Exception as e:
            logger.error(f"Ham işlem verisi işlenirken beklenmeyen hata: {e}")
            return []


    def get_orderbook(self, symbol: str) -> Optional[Dict[str, float]]:
        """
        Belirtilen sembol için en iyi bid ve ask fiyatını çeker.
        """
        endpoint = "/v5/market/orderbook"
        params = {"category": "linear", "symbol": symbol, "limit": 1}
        try:
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error(f"[{symbol}] Order book API isteği başarısız")
                return None
            
            if data.get("retCode") == 0 and data.get("result"):
                result = data["result"]
                # API'den gelen listelerin boş olmadığını kontrol et
                if result.get("a") and result.get("b") and result["a"][0] and result["b"][0]:
                    return {
                        "best_ask": float(result["a"][0][0]),
                        "best_bid": float(result["b"][0][0])
                    }
            logger.error(f"[{symbol}] Order book verisi alınamadı veya boş.")
            return None
        except Exception as e:
            logger.error(f"[{symbol}] Order book verisi çekilirken hata: {e}")
            return None


    def place_limit_order(self, symbol: str, side: str, qty: float, price: float, trade_mode: Optional[int] = None, stop_loss: Optional[float] = None, sl_trigger_by: Optional[str] = None, tpsl_mode: Optional[str] = "Full", post_only: bool = False, reduce_only: bool = False, order_link_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Bybit'e limit emir gönderir (V5 API).
        
        ✅ CANLI GÜVENLİK: Idempotency (orderLinkId) + Hedge mod (positionIdx) desteği
        
        Args:
            symbol: Sembol adı
            side: 'Buy' veya 'Sell'
            qty: Miktar
            price: Limit fiyatı
            trade_mode: None (varsayılan) | 0=cross | 1=isolated
            stop_loss: Opsiyonel başlangıç SL
            sl_trigger_by: Tetik fiyatı türü ("LastPrice", "MarkPrice")
            tpsl_mode: "Full" veya "Partial"
            post_only: True ise PostOnly (maker-only), False ise GTC
                      PostOnly: Emir sadece maker olarak doldurulur, taker fee ödemez.
                      Emir marketable ise (spread'i geçerse) iptal edilir.
            reduce_only: True ise sadece pozisyon kapatma (yeni pozisyon açmaz)
            order_link_id: Opsiyonel client order ID (idempotency için)
        """
        endpoint = "/v5/order/create"

        # ✅ IDEMPOTENCY: orderLinkId ekle (çift emir önleme)
        order_link_id = self.normalize_order_link_id(
            order_link_id,
            prefix="limit",
            stable_key=f"{symbol}:{side}:{qty}:{price}",
        )
        
        payload: Dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "side": side,
            "orderType": "Limit",
            "qty": self.format_qty_str(symbol, qty),      # Güvenli string format (bilimsel notasyon önlenir)
            "price": self.format_price_str(symbol, price),  # Güvenli string format (tickSize uyumlu)
            "timeInForce": "PostOnly" if post_only else "GTC",  # PostOnly = maker-only
            "orderLinkId": order_link_id  # ✅ IDEMPOTENCY KEY
        }
        
        # ✅ HEDGE MOD: positionIdx ekle (gerekirse)
        if self._position_mode == 'HEDGE':
            position_idx = 1 if side == 'Buy' else 2  # Bybit kuralı: 1=long, 2=short
            payload['positionIdx'] = position_idx
            logger.debug(f"[{symbol}] Hedge mod: positionIdx={position_idx} eklendi")
        
        # ReduceOnly flag (pozisyon kapatma için)
        if reduce_only:
            payload["reduceOnly"] = True
        
        if trade_mode is not None:
            payload["tradeMode"] = trade_mode  # Bybit: 0=cross, 1=isolated
        # Opsiyonel: Stop Loss'u emirle birlikte gönder (TP gönderilmez)
        try:
            if stop_loss is not None and float(stop_loss) > 0:
                payload["stopLoss"] = self.format_price_str(symbol, float(stop_loss))
                if tpsl_mode:
                    payload["tpslMode"] = tpsl_mode
                if sl_trigger_by:
                    payload["slTriggerBy"] = sl_trigger_by
        except Exception as e:
            logger.warning(f"[{symbol}] stopLoss payload'a eklenemedi: {e}")

        try:
            payload_json = json.dumps(payload)
        except Exception as e:
            logger.error(f"[{symbol}] Emir payload'u JSON'a çevrilirken hata: {e}")
            return None

        headers = self._build_private_auth_headers(payload_json, include_content_type=True)

        try:
            logger.info(f"EMİR GÖNDERİLİYOR: {symbol} | {side} | Qty: {qty} | Price: {price} | OrderLinkId: {order_link_id}")
            
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('POST', endpoint, data=payload_json, headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] Emir gönderimi başarısız: API isteği başarısız")
                return None

            if data.get("retCode") == 0:
                order_id = data.get("result", {}).get("orderId")
                logger.success(f"[{symbol}] Emir başarıyla gönderildi. Order ID: {order_id} | OrderLinkId: {order_link_id}")
                return {"status": "success", "orderId": order_id, "orderLinkId": order_link_id, "response": data}
            
            # ✅ POSTONLY RETRY: Idempotency guard ile
            elif data.get('retCode') == 170136 and post_only:  # PostOnly reject
                logger.warning(f"[{symbol}] PostOnly reddedildi (170136)")
                
                # Retry guard: Aynı orderLinkId ile emir var mı kontrol et
                if not self._safe_retry_order(symbol, order_link_id):
                    logger.info(f"[{symbol}] PostOnly retry atlandı: Emir zaten açık (orderLinkId={order_link_id})")
                    # Mevcut emri döndür
                    open_orders = self.get_open_orders(symbol)
                    if open_orders:
                        for order in open_orders:
                            if order.get('orderLinkId') == order_link_id:
                                return {"status": "success", "orderId": order.get('orderId'), "orderLinkId": order_link_id, "response": data, "note": "existing_order"}
                
                logger.info(f"[{symbol}] PostOnly retry güvenli, fiyat ayarlanabilir (çağıran tarafta)")
                return {"status": "error", "response": data, "retryable": True}
            
            else:
                logger.error(f"[{symbol}] Emir gönderimi başarısız. Hata Kodu: {data.get('retCode')}, Mesaj: {data.get('retMsg')}")
                return {"status": "error", "response": data}

        except Exception as e:
            logger.error(f"[{symbol}] Emir gönderilirken beklenmedik hata: {e}", exc_info=True)
            return None


    def get_wallet_balance_snapshot(
        self,
        account_type: str = "UNIFIED",
        coin: str = "USDT",
    ) -> Optional[Dict[str, Optional[float]]]:
        """
        Cüzdan ve kullanılabilir bakiye snapshot'ını çeker.

        SSoT: Bybit V5 wallet-balance yanıtındaki hesap seviyesi
        totalAvailableBalance yeni emir marjini için kullanılır; walletBalance
        toplam cüzdan bakiyesi olarak korunur.
        """
        endpoint = "/v5/account/wallet-balance"

        params = {"accountType": account_type, "coin": coin}
        query_string = self._build_query_string(params)
        headers = self._build_private_auth_headers(query_string, include_content_type=True)
        self.last_wallet_balance_error = None

        try:
            # Güvenli HTTP isteği (timeout + retry)
            # NOT: _request endpoint bekliyor, full URL değil
            data = self._request('GET', f"{endpoint}?{query_string}", headers=headers)
            
            if data is None:
                logger.error("Bakiye çekilemedi: API isteği başarısız")
                self.last_wallet_balance_error = {
                    "retCode": None,
                    "retMsg": "API isteği başarısız",
                    "accountType": account_type,
                    "coin": coin,
                }
                return None

            if data.get("retCode") == 0:
                # Gelen yanıtın yapısını dikkatlice işle (güvenli dict access)
                result_list = data.get("result", {}).get("list", [])
                if not result_list:
                    logger.warning("Bakiye bilgisi bulunamadı. Yanıt boş liste içeriyor.")
                    return None

                for account in result_list:
                    total_available_balance = _coerce_optional_float(
                        account.get("totalAvailableBalance")
                    )
                    total_wallet_balance = _coerce_optional_float(
                        account.get("totalWalletBalance")
                    )
                    total_margin_balance = _coerce_optional_float(
                        account.get("totalMarginBalance")
                    )
                    total_initial_margin = _coerce_optional_float(
                        account.get("totalInitialMargin")
                    )
                    coin_list = account.get("coin", [])
                    for balance_info in coin_list:
                        if balance_info.get("coin") == coin:
                            wallet_balance = _coerce_optional_float(
                                balance_info.get("walletBalance")
                            )
                            if wallet_balance is None:
                                logger.error(
                                    "Bakiye parse hatası: walletBalance boş/geçersiz"
                                )
                                return None

                            coin_available = _coerce_optional_float(
                                balance_info.get("availableToWithdraw")
                            )
                            available_balance = (
                                total_available_balance
                                if total_available_balance is not None
                                else coin_available
                            )
                            logger.info(
                                f"Cüzdan bakiyesi başarıyla çekildi: "
                                f"wallet={wallet_balance:.2f} {coin}, "
                                f"available="
                                f"{available_balance if available_balance is not None else 'N/A'}"
                            )
                            return {
                                "wallet_balance": wallet_balance,
                                "available_balance": available_balance,
                                "total_available_balance": total_available_balance,
                                "total_wallet_balance": total_wallet_balance,
                                "total_margin_balance": total_margin_balance,
                                "total_initial_margin": total_initial_margin,
                            }
                
                logger.warning(f"{coin} için bakiye bilgisi yanıtta bulunamadı.")
                return None
            else:
                logger.error(f"Bakiye çekilemedi. Hata Kodu: {data.get('retCode')}, Mesaj: {data.get('retMsg')}")
                self.last_wallet_balance_error = {
                    "retCode": data.get("retCode"),
                    "retMsg": data.get("retMsg"),
                    "accountType": account_type,
                    "coin": coin,
                }
                return None
        except Exception as e:
            logger.error(f"Bakiye çekilirken beklenmedik hata: {e}", exc_info=True)
            self.last_wallet_balance_error = {
                "retCode": None,
                "retMsg": str(e),
                "accountType": account_type,
                "coin": coin,
            }
            return None
        return None

    def get_wallet_balance(
        self,
        account_type: str = "UNIFIED",
        coin: str = "USDT",
    ) -> Optional[float]:
        """
        Geriye uyumluluk için yalnız cüzdan bakiyesini döndürür.
        """
        snapshot = self.get_wallet_balance_snapshot(
            account_type=account_type,
            coin=coin,
        )
        if not snapshot:
            return None
        wallet_balance = snapshot.get("wallet_balance")
        return float(wallet_balance) if wallet_balance is not None else None

    def get_instrument_info(self, symbol: str) -> Optional[Dict[str, float]]:
        """
        Enstrüman bilgilerini (tickSize, qtyStep, minOrderQty) döndürür.
        Cevap cache'lenir.
        """
        if symbol in self._instrument_cache:
            return self._instrument_cache[symbol]

        endpoint = "/v5/market/instruments-info"
        params = {"category": "linear", "symbol": symbol}
        
        try:
            # Güvenli HTTP isteği
            data = self._request('GET', endpoint, params=params)
            
            if data is None:
                logger.error(f"[{symbol}] Enstrüman bilgisi çekilemedi: API isteği başarısız")
                return None
            
            if data.get("retCode") != 0:
                logger.error(f"[{symbol}] Enstrüman bilgisi çekilemedi: {data.get('retMsg')}")
                return None

            lst = data.get("result", {}).get("list", [])
            if not lst:
                logger.warning(f"[{symbol}] Enstrüman bilgisi bulunamadı.")
                return None

            info = lst[0]
            lot = info.get("lotSizeFilter", {})
            pricef = info.get("priceFilter", {})

            try:
                instrument = {
                    "tickSize": float(pricef.get("tickSize", "0.0")),
                    "qtyStep": float(lot.get("qtyStep", "0.0")),
                    "minOrderQty": float(lot.get("minOrderQty", "0.0")),
                }
                self._instrument_cache[symbol] = instrument
                return instrument
            except (ValueError, TypeError) as e:
                logger.error(f"[{symbol}] Enstrüman bilgisi parse hatası: {e}")
                return None
                
        except Exception as e:
            logger.error(f"[{symbol}] Enstrüman info beklenmedik hata: {e}", exc_info=True)
            return None

    def round_price(self, symbol: str, price: float, direction: Optional[str] = None) -> Optional[float]:
        """
        Fiyatı enstrümanın tickSize'ına göre yuvarlar.
        
        MAKER MANTIK (PostOnly için kritik):
        - LONG limit buy → FLOOR (aşağı yuvarla, spread'i geçme, maker ol)
        - SHORT limit sell → CEILING (yukarı yuvarla, spread'i geçme, maker ol)
        - Yön belirtilmezse varsayılan olarak aşağı (ROUND_DOWN)
        """
        info = self.get_instrument_info(symbol)
        if not info or info["tickSize"] <= 0:
            logger.warning(f"[{symbol}] tickSize bulunamadı, fiyat yuvarlanmadan kullanılacak.")
            return price
        tick = Decimal(str(info["tickSize"]))
        p = Decimal(str(price))
        
        if direction and direction.upper() == 'LONG':
            # LONG limit buy: Aşağı yuvarla (maker, spread'i geçme)
            rounded = (p / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        elif direction and direction.upper() == 'SHORT':
            # SHORT limit sell: Yukarı yuvarla (maker, spread'i geçme)
            rounded = (p / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        else:
            # Varsayılan davranış (eskiyle uyumlu)
            rounded = (p / tick).to_integral_value(rounding=ROUND_DOWN) * tick
            
        return float(rounded)

    def round_qty(self, symbol: str, qty: float) -> Optional[float]:
        """
        Miktarı qtyStep'e göre aşağı yuvarlar ve minOrderQty'yi sağlar.
        """
        info = self.get_instrument_info(symbol)
        if not info or info["qtyStep"] <= 0:
            logger.warning(f"[{symbol}] qtyStep bulunamadı, miktar yuvarlanmadan kullanılacak.")
            return qty
        step = Decimal(str(info["qtyStep"]))
        q = Decimal(str(qty))
        rounded = (q / step).to_integral_value(rounding=ROUND_DOWN) * step
        final_qty = float(rounded)
        if info["minOrderQty"] > 0 and final_qty < info["minOrderQty"]:
            logger.warning(f"[{symbol}] Min. miktar karşılanmıyor: {final_qty} < {info['minOrderQty']}")
            return 0.0
        return final_qty

    def _get_qty_precision(self, symbol: str) -> int:
        """qtyStep'ten ondalık basamak sayısını hesaplar."""
        info = self.get_instrument_info(symbol)
        if not info or info["qtyStep"] <= 0:
            return 8  # Varsayılan güvenli değer
        step = Decimal(str(info["qtyStep"]))
        exponent = step.as_tuple().exponent
        if not isinstance(exponent, int):
            return 8
        return max(0, -exponent)

    def _get_price_precision(self, symbol: str) -> int:
        """tickSize'dan ondalık basamak sayısını hesaplar."""
        info = self.get_instrument_info(symbol)
        if not info or info["tickSize"] <= 0:
            return 8  # Varsayılan güvenli değer
        tick = Decimal(str(info["tickSize"]))
        exponent = tick.as_tuple().exponent
        if not isinstance(exponent, int):
            return 8
        return max(0, -exponent)

    def format_qty_str(self, symbol: str, qty: float) -> str:
        """
        Miktarı Bybit API'nin kabul edeceği güvenli string formatına çevirir.
        Bilimsel notasyon (1e-5) yerine sabit ondalık format kullanır.
        """
        precision = self._get_qty_precision(symbol)
        return f"{qty:.{precision}f}"

    def format_price_str(self, symbol: str, price: float) -> str:
        """
        Fiyatı Bybit API'nin kabul edeceği güvenli string formatına çevirir.
        Bilimsel notasyon yerine sabit ondalık format kullanır.
        """
        precision = self._get_price_precision(symbol)
        return f"{price:.{precision}f}"

    # --- Hizalama yardımcıları (tickSize/qtyStep uyumu) ---
    def is_price_aligned(self, symbol: str, price: float, tol_ticks: int = 0) -> bool:
        """
        Price tick hizalamasını kontrol eder.
        Veri sözleşmesi: True (aligned) | False (misaligned)
        Parametreler:
        - tol_ticks: İzin verilen sapma (tick sayısı). 0 -> eksiksiz hizalama.
        """
        info = self.get_instrument_info(symbol)
        if not info or info["tickSize"] <= 0:
            return True  # Enstrüman bilgisi yoksa esnek davran
        tick = Decimal(str(info["tickSize"]))
        p = Decimal(str(price))
        rounded = (p / tick).to_integral_value(rounding=ROUND_DOWN) * tick
        diff_ticks = (p - rounded) / tick
        try:
            diff_ticks_abs = abs(float(diff_ticks))
        except Exception:
            diff_ticks_abs = 0.0
        return diff_ticks_abs <= float(tol_ticks) + 1e-9

    def is_qty_aligned(self, symbol: str, qty: float, tol_steps: int = 0, enforce_min: bool = True) -> bool:
        """
        Quantity step hizalamasını kontrol eder.
        Veri sözleşmesi: True (aligned) | False (misaligned)
        Parametreler:
        - tol_steps: İzin verilen sapma (step sayısı). 0 -> eksiksiz hizalama.
        - enforce_min: minOrderQty koşulunu da zorunlu kılar.
        """
        info = self.get_instrument_info(symbol)
        if not info or info["qtyStep"] <= 0:
            return True  # Enstrüman bilgisi yoksa esnek davran
        step = Decimal(str(info["qtyStep"]))
        q = Decimal(str(qty))
        rounded = (q / step).to_integral_value(rounding=ROUND_DOWN) * step
        diff_steps = (q - rounded) / step
        try:
            diff_steps_abs = abs(float(diff_steps))
        except Exception:
            diff_steps_abs = 0.0
        if diff_steps_abs > float(tol_steps) + 1e-9:
            return False
        if enforce_min and info.get("minOrderQty", 0) > 0 and float(rounded) < float(info["minOrderQty"]):
            return False
        return True

    def get_position(self, symbol: str) -> Optional[Dict[str, Any]]:
        """
        Belirtilen sembol için mevcut açık pozisyonu döndürür (yoksa None).
        V5 Private: GET /v5/position/list
        """
        endpoint = "/v5/position/list"

        params = {
            "category": "linear",
            "symbol": symbol
        }

        query_string = self._build_query_string(params)
        headers = self._build_private_auth_headers(query_string)

        try:
            data = self._request('GET', f"{endpoint}?{query_string}", headers=headers)
            if data is None:
                logger.error(f"[{symbol}] Pozisyon sorgu hatası: API isteği başarısız")
                return None
            if data.get("retCode") != 0:
                logger.error(f"[{symbol}] Pozisyon sorgu hatası: {data.get('retMsg')}")
                return None

            lst = data.get("result", {}).get("list", [])
            if not lst:
                return None

            # Boyutu sıfır olmayan ilk pozisyonu döndür
            for p in lst:
                try:
                    size = float(p.get("size", "0") or 0)
                except Exception:
                    size = 0.0
                if abs(size) > 0:
                    return p

            return None
        except requests.exceptions.RequestException as e:
            logger.error(f"[{symbol}] Pozisyon sorgu ağ hatası: {e}")
            return None
        except Exception as e:
            logger.error(f"[{symbol}] Pozisyon sorgu beklenmeyen hata: {e}")
            return None


    def get_all_open_positions(self) -> Optional[List[ExchangePositionModel]]:
        """
        Tüm açık pozisyonları getirir.
        V5 Private: GET /v5/position/list
        
        Returns:
            List[ExchangePositionModel]: Açık pozisyonlar listesi (Pydantic modeli)
            None: API hatası durumunda (timestamp, ağ hatası vb.)
        """
        endpoint = "/v5/position/list"
        params = {
            "category": "linear",
            "settleCoin": "USDT"
        }

        query_string = self._build_query_string(params)
        headers = self._build_private_auth_headers(query_string)

        try:
            data = self._request('GET', f"{endpoint}?{query_string}", headers=headers)
            if data is None:
                logger.error("Tüm pozisyonları sorgulama hatası: API isteği başarısız")
                return None
            if data.get("retCode") != 0:
                logger.error(f"Tüm pozisyonları sorgulama hatası: {data.get('retMsg')}")
                return None

            all_positions = data.get("result", {}).get("list", [])
            
            # Ham veriyi ExchangePositionModel'e dönüştür
            open_positions: List[ExchangePositionModel] = []
            for p in all_positions:
                if not p:
                    continue
                try:
                    model = ExchangePositionModel(**p)
                    if model.size > 0:
                        open_positions.append(model)
                except Exception as e:
                    logger.warning(f"Pozisyon parse hatası: {e}, ham veri: {p}")
                    continue
            
            logger.info(f"{len(open_positions)} adet açık pozisyon bulundu.")
            return open_positions
        except requests.exceptions.RequestException as e:
            logger.error(f"Tüm pozisyonları sorgulama ağ hatası: {e}")
            return None
        except Exception as e:
            logger.error(f"Tüm pozisyonları sorgulama beklenmeyen hata: {e}")
            return None
    

    def set_trading_stop(self, symbol: str, stop_loss: float, sl_trigger_by: Optional[str] = None, tpsl_mode: Optional[str] = "Full") -> Optional[Dict[str, Any]]:
        """
        Bybit V5 Position Trading Stop: Pozisyon için Stop Loss günceller.
        
        ✅ CANLI GÜVENLİK: _request kullanımı (timeout + retry + rate limit) + Hedge mod desteği
        
        Notlar:
        - One-way modda positionIdx gerekmez; hedge mod için otomatik eklenir.
        - TP alanları gönderilmez (yalnızca SL yönetiyoruz).
        - Rounding çağıran katmanda yapılmalıdır (tickSize uyumu için round_price kullanın).
        """
        endpoint = "/v5/position/trading-stop"

        payload: Dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "stopLoss": self.format_price_str(symbol, stop_loss)  # Güvenli string format (tickSize uyumlu)
        }
        
        # ✅ HEDGE MOD: positionIdx ekle (gerekirse)
        if self._position_mode == 'HEDGE':
            # SL güncellemesi için mevcut pozisyonu kontrol et
            position = self.get_position(symbol)
            if position:
                size = float(position.get('size', 0))
                if size > 0:  # Long pozisyon
                    payload['positionIdx'] = 1
                elif size < 0:  # Short pozisyon
                    payload['positionIdx'] = 2
                logger.debug(f"[{symbol}] Hedge mod: positionIdx={payload.get('positionIdx')} eklendi (SL update)")
        
        if tpsl_mode:
            payload["tpslMode"] = tpsl_mode
        if sl_trigger_by:
            payload["slTriggerBy"] = sl_trigger_by

        try:
            payload_json = json.dumps(payload)
        except Exception as e:
            logger.error(f"[{symbol}] set_trading_stop payload'u JSON'a çevrilirken hata: {e}")
            return None

        headers = self._build_private_auth_headers(payload_json, include_content_type=True)

        try:
            logger.info(f"SL GÜNCELLEME İSTEĞİ: {symbol} -> {stop_loss}")
            
            # ✅ _request kullan (timeout + retry + rate limit)
            data = self._request('POST', endpoint, data=payload_json, headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] set_trading_stop başarısız: API isteği başarısız")
                return None
            
            if data.get("retCode") == 0:
                logger.success(f"[{symbol}] set_trading_stop başarıyla çağrıldı. Yeni SL: {stop_loss}")
                return {"status": "success", "response": data}
            elif data.get("retCode") == 34040:
                # Already at this SL level
                logger.info(f"[{symbol}] set_trading_stop: Değer değişmedi (not modified) — mevcut SL zaten hedef seviyede.")
                return {"status": "success", "response": data, "note": "not_modified"}
            else:
                logger.error(f"[{symbol}] set_trading_stop başarısız. Kod: {data.get('retCode')} Mesaj: {data.get('retMsg')}")
                return {"status": "error", "response": data}
        except Exception as e:
            logger.error(f"[{symbol}] set_trading_stop beklenmedik hata: {e}", exc_info=True)
            return None


    def place_market_order(self, symbol: str, side: str, qty: float, reduce_only: bool = False, trade_mode: Optional[int] = None, stop_loss: Optional[float] = None, order_link_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Bybit V5 create order endpoint'i üzerinden market emir gönderir.
        
        ✅ CANLI GÜVENLİK: Idempotency (orderLinkId) + Hedge mod (positionIdx) desteği
        
        Args:
            symbol: Sembol adı
            side: 'Buy' veya 'Sell'
            qty: Miktar
            reduce_only: True ise sadece pozisyon kapatma
            trade_mode: None (varsayılan) | 0=cross | 1=isolated
            stop_loss: Opsiyonel başlangıç SL
            order_link_id: Opsiyonel client order ID (idempotency için)
        """
        endpoint = "/v5/order/create"

        rounded_qty = self.round_qty(symbol, qty)
        if not rounded_qty or rounded_qty <= 0:
            logger.warning(f"[{symbol}] place_market_order: Geçersiz yuvarlanmış miktar: {rounded_qty}")
            return None

        # ✅ IDEMPOTENCY: orderLinkId ekle (çift emir önleme)
        order_link_id = self.normalize_order_link_id(
            order_link_id,
            prefix="market",
            stable_key=f"{symbol}:{side}:{qty}:{reduce_only}",
        )

        payload: Dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "side": side,
            "orderType": "Market",
            "qty": self.format_qty_str(symbol, rounded_qty),  # Güvenli string format
            "reduceOnly": reduce_only,
            "orderLinkId": order_link_id  # ✅ IDEMPOTENCY KEY
        }
        
        # ✅ HEDGE MOD: positionIdx ekle (gerekirse)
        if self._position_mode == 'HEDGE':
            position_idx = 1 if side == 'Buy' else 2  # Bybit kuralı: 1=long, 2=short
            payload['positionIdx'] = position_idx
            logger.debug(f"[{symbol}] Hedge mod: positionIdx={position_idx} eklendi")
        
        if trade_mode is not None:
            payload["tradeMode"] = trade_mode
            
        # Stop Loss ekle
        try:
            if stop_loss is not None and float(stop_loss) > 0:
                payload["stopLoss"] = self.format_price_str(symbol, float(stop_loss))
        except Exception as e:
            logger.warning(f"[{symbol}] stopLoss payload'a eklenemedi: {e}")

        try:
            body = json.dumps(payload)
        except Exception as e:
            logger.error(f"[{symbol}] place_market_order payload JSON hatası: {e}")
            return None

        headers = self._build_private_auth_headers(body, include_content_type=True)

        try:
            logger.info(f"MARKET ORDER isteği: {symbol} {side} qty={rounded_qty} reduceOnly={reduce_only} SL={stop_loss} | OrderLinkId: {order_link_id}")
            
            # Güvenli HTTP isteği (timeout + retry)
            data = self._request('POST', endpoint, data=body, headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] Market order başarısız: API isteği başarısız")
                return None
            
            if data.get("retCode") == 0:
                order_id = data.get("result", {}).get("orderId")
                logger.success(f"[{symbol}] Market order başarıyla gönderildi: {side} {rounded_qty} | OrderId: {order_id}")
                return {"status": "success", "orderId": order_id, "orderLinkId": order_link_id, "response": data}
            
            logger.error(f"[{symbol}] Market order başarısız. Kod: {data.get('retCode')} Mesaj: {data.get('retMsg')}")
            return {"status": "error", "response": data}
            
        except Exception as e:
            logger.error(f"[{symbol}] Market order beklenmedik hata: {e}", exc_info=True)
            return None


    def close_partial_position(self, symbol: str, qty: float, order_link_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Mevcut açık pozisyonu reduce-only market emri ile kısmen kapatır.
        
        ✅ CANLI GÜVENLİK: Gerçek filledQty doğrulaması + Deterministik orderLinkId
        
        Args:
            symbol: Sembol adı
            qty: Kapatılacak miktar
            order_link_id: Opsiyonel deterministik client order ID (idempotency için)
        
        Returns:
            Dict[str, Any]: {
                'status': 'success' | 'error',
                'orderId': str (if success),
                'filledQty': float (gerçek dolum miktarı),
                'avgPrice': float (ortalama dolum fiyatı),
                'response': dict (raw API response)
            } or None if validation fails
        """
        try:
            pos = self.get_position(symbol)
            if not pos:
                logger.warning(f"[{symbol}] close_partial_position: Açık pozisyon bulunamadı.")
                return {'status': 'error', 'error': 'No open position found', 'response': None}

            side_field = str(pos.get('side', '') or '').strip()
            size_raw = pos.get('size', '0')
            try:
                size_val = float(size_raw or 0)
            except Exception:
                size_val = 0.0

            if abs(size_val) <= 0:
                logger.warning(f"[{symbol}] close_partial_position: Pozisyon boyutu 0.")
                return {'status': 'error', 'error': 'Position size is zero', 'response': None}

            close_qty = min(abs(qty), abs(size_val))

            if side_field:
                close_side = 'Sell' if side_field.lower() == 'buy' else 'Buy'
            else:
                close_side = 'Sell' if size_val > 0 else 'Buy'

            # ✅ IDEMPOTENCY: orderLinkId geçir
            result = self.place_market_order(
                symbol=symbol, 
                side=close_side, 
                qty=close_qty, 
                reduce_only=True,
                order_link_id=order_link_id  # ✅ Deterministik ID
            )
            if not result:
                return {'status': 'error', 'error': 'Market order failed', 'response': None}
            
            if result.get('status') != 'success':
                return {
                    'status': 'error',
                    'error': 'Market order returned error status',
                    'response': result.get('response')
                }
            
            # ✅ GERÇEK FILLED QTY'Yİ AL (varsayım yapma)
            api_response = result.get('response', {})
            result_data = api_response.get('result', {})
            order_id = result_data.get('orderId', '')
            
            if not order_id:
                logger.error(f"[{symbol}] close_partial: orderId alınamadı")
                return {'status': 'error', 'error': 'No orderId', 'response': api_response}
            
            # Order status'tan gerçek fill bilgisini çek (max 3 retry, 500ms interval)
            filled_qty = 0.0
            avg_price = 0.0
            
            for attempt in range(3):
                time.sleep(0.5)  # Market order fill için kısa bekleme
                order_status = self.get_order_status(symbol, order_id)
                
                if order_status:
                    order_state = order_status.get('orderStatus', '')
                    cum_exec_qty = float(order_status.get('cumExecQty', 0))
                    avg_price = float(order_status.get('avgPrice', 0))
                    
                    if order_state in ['Filled', 'PartiallyFilled']:
                        filled_qty = cum_exec_qty
                        logger.info(f"[{symbol}] Market order fill: {filled_qty}/{close_qty} @ {avg_price}")
                        break
                    elif order_state in ['Cancelled', 'Rejected']:
                        logger.error(f"[{symbol}] Market order reddedildi: {order_state}")
                        return {'status': 'error', 'error': f'Order {order_state}', 'response': order_status}
            
            # Kısmi fill kontrolü
            if filled_qty < close_qty * 0.95:  # %95'ten az dolduysa uyar
                logger.warning(f"[{symbol}] ⚠️ KISMİ FILL: {filled_qty}/{close_qty} (hedefin %{filled_qty/close_qty*100:.1f}'i)")
            
            return {
                'status': 'success',
                'orderId': order_id,
                'filledQty': filled_qty,  # ✅ GERÇEK DEĞER (varsayım değil)
                'avgPrice': avg_price,
                'response': api_response
            }
                
        except Exception as e:
            logger.error(f"[{symbol}] close_partial_position hata: {e}")
            return {'status': 'error', 'error': str(e), 'response': None}


    def set_leverage(self, symbol: str, leverage: int) -> bool:
        """
        Belirtilen sembol için alım ve satım yönünde kaldıraç ayarlar.
        V5 Private: POST /v5/position/set-leverage
        
        ✅ CANLI GÜVENLİK: _request kullanımı (timeout + retry + rate limit)
        """
        endpoint = "/v5/position/set-leverage"

        # Bybit V5, buyLeverage ve sellLeverage'ı string olarak bekler.
        # One-way modda ikisi de aynı olmalıdır.
        payload = {
            "category": "linear",
            "symbol": symbol,
            "buyLeverage": str(leverage),
            "sellLeverage": str(leverage)
        }

        try:
            payload_json = json.dumps(payload)
        except Exception as e:
            logger.error(f"[{symbol}] Leverage payload'u JSON'a çevrilirken hata: {e}")
            return False

        headers = self._build_private_auth_headers(payload_json, include_content_type=True)

        try:
            logger.info(f"Kaldıraç ayarlanıyor: {symbol} -> {leverage}x")
            
            # ✅ _request kullan (timeout + retry + rate limit)
            data = self._request('POST', endpoint, data=payload_json, headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] Kaldıraç ayarlanamadı: API isteği başarısız")
                return False

            ret_code = data.get("retCode")
            if ret_code == 0:
                logger.success(f"[{symbol}] Kaldıraç başarıyla {leverage}x olarak ayarlandı.")
                return True
            elif ret_code == 110043:  # "leverage not modified" hata kodu
                logger.info(f"[{symbol}] Kaldıraç zaten {leverage}x olarak ayarlı, değişiklik yapılmadı.")
                return True  # Bunu bir başarı olarak kabul et
            else:
                logger.error(f"[{symbol}] Kaldıraç ayarlanamadı. Hata Kodu: {ret_code}, Mesaj: {data.get('retMsg')}")
                return False
                
        except Exception as e:
            logger.error(f"[{symbol}] Kaldıraç ayarlanırken beklenmedik hata: {e}", exc_info=True)
            return False


    def switch_margin_mode(self, symbol: str, mode: str, leverage: int = 10) -> bool:
        """
        Belirtilen sembol için margin modunu değiştirir (isolated/cross).
        V5 Private: POST /v5/position/switch-isolated
        
        ✅ CANLI GÜVENLİK: _request kullanımı (timeout + retry + rate limit)
        
        Args:
            symbol: Sembol adı
            mode: 'isolated' veya 'cross'
            leverage: Isolated mod için kaldıraç değeri (sadece isolated modda gerekli)
            
        Returns:
            bool: İşlem başarılıysa True
        """
        endpoint = "/v5/position/switch-isolated"

        # tradeMode: 0=cross, 1=isolated
        trade_mode = 1 if mode.lower() == 'isolated' else 0

        payload = {
            "category": "linear",
            "symbol": symbol,
            "tradeMode": trade_mode,
            "buyLeverage": str(leverage),
            "sellLeverage": str(leverage)
        }

        try:
            payload_json = json.dumps(payload)
        except Exception as e:
            logger.error(f"[{symbol}] Margin mode payload'u JSON'a çevrilirken hata: {e}")
            return False

        headers = self._build_private_auth_headers(payload_json, include_content_type=True)

        try:
            logger.info(f"[{symbol}] Margin modu değiştiriliyor: {mode} (leverage: {leverage}x)")
            
            # ✅ _request kullan (timeout + retry + rate limit)
            data = self._request('POST', endpoint, data=payload_json, headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] Margin modu değiştirilemedi: API isteği başarısız")
                return False

            ret_code = data.get("retCode")
            if ret_code == 0:
                logger.success(f"[{symbol}] Margin modu başarıyla '{mode}' olarak ayarlandı.")
                return True
            elif ret_code == 110026:  # "Cross/isolated margin mode is not modified"
                logger.info(f"[{symbol}] Margin modu zaten '{mode}' olarak ayarlı.")
                return True
            elif ret_code == 110025:  # "Position mode is not modified"
                logger.info(f"[{symbol}] Margin modu zaten '{mode}' olarak ayarlı.")
                return True
            else:
                logger.error(f"[{symbol}] Margin modu değiştirilemedi. Kod: {ret_code}, Mesaj: {data.get('retMsg')}")
                return False
                
        except Exception as e:
            logger.error(f"[{symbol}] Margin modu değiştirilirken beklenmedik hata: {e}", exc_info=True)
            return False


    def cancel_all_orders(self, symbol: str) -> bool:
        """
        Belirtilen semboldeki tüm açık (bekleyen) emirleri iptal eder.
        
        Args:
            symbol (str): İptal edilecek emirlerin sembolü
            
        Returns:
            bool: İşlem başarılıysa True, aksi halde False
        """
        endpoint = "/v5/order/cancel-all"

        payload = {
            "category": "linear",
            "symbol": symbol,
        }

        try:
            payload_json = json.dumps(payload)

            headers = self._build_private_auth_headers(payload_json, include_content_type=True)
            data = self._request('POST', endpoint, data=payload_json, headers=headers)
            if data is None:
                logger.error(f"[{symbol}] Tüm açık emirler iptal edilemedi: API isteği başarısız")
                return False

            if data.get("retCode") == 0:
                logger.info(f"[{symbol}] Tüm açık emirler iptal edildi.")
                return True
            else:
                logger.warning(f"[{symbol}] Emir iptali başarısız: {data.get('retMsg')}")
                return False

        except Exception as e:
            logger.error(f"[{symbol}] Cancel All Orders hatası: {e}")
            return False


    def get_open_orders(self, symbol: str) -> Optional[List[Dict[str, Any]]]:
        """
        Belirtilen sembol için açık (bekleyen) emirleri döndürür.
        
        ✅ CANLI GÜVENLİK: _request kullanımı (timeout + retry + rate limit)
        
        Veri Sözleşmesi (Data Contract):
        - orderId: Emir ID'si
        - orderStatus: 'New', 'PartiallyFilled', 'Filled', 'Cancelled', 'Rejected', 'PartiallyFilledCanceled'
        - side: 'Buy' veya 'Sell'
        - price: Emir fiyatı
        - qty: Emir miktarı
        - cumExecQty: Doldurulan miktar
        - orderType: 'Limit', 'Market'
        - timeInForce: 'GTC', 'PostOnly', vb.
        - createdTime: Oluşturulma zamanı (ms)
        
        Args:
            symbol: Sembol adı
            
        Returns:
            List[Dict]: Açık emirler listesi (boş liste emir yoksa)
        """
        endpoint = "/v5/order/realtime"

        params = {
            "category": "linear",
            "symbol": symbol,
            "orderFilter": "Order"  # Sadece normal emirler (conditional değil)
        }

        query_string = self._build_query_string(params)
        headers = self._build_private_auth_headers(query_string)

        try:
            # ✅ _request kullan (timeout + retry + rate limit)
            data = self._request('GET', f"{endpoint}?{query_string}", headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] Açık emirler sorgulanamadı: API isteği başarısız")
                return None

            if data.get("retCode") != 0:
                logger.error(f"[{symbol}] Açık emirler sorgulanamadı: {data.get('retMsg')}")
                return None

            orders = data.get("result", {}).get("list", [])
            
            # Sadece gerçekten açık olan emirleri filtrele (New, PartiallyFilled)
            open_orders = [
                order for order in orders 
                if order.get('orderStatus') in ['New', 'PartiallyFilled']
            ]
            
            logger.debug(f"[{symbol}] {len(open_orders)}/{len(orders)} adet açık emir bulundu")
            return open_orders

        except Exception as e:
            logger.error(f"[{symbol}] Açık emirler sorgulanırken beklenmedik hata: {e}", exc_info=True)
            return None


    def get_order_status(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        order_link_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Belirli bir emrin durumunu sorgular.
        
        ✅ CANLI GÜVENLİK: _request kullanımı (timeout + retry + rate limit)
        
        Veri Sözleşmesi (Data Contract):
        - orderId: Emir ID'si
        - orderStatus: 'New', 'PartiallyFilled', 'Filled', 'Cancelled', 'Rejected', 'PartiallyFilledCanceled'
        - side: 'Buy' veya 'Sell'
        - price: Emir fiyatı
        - qty: Emir miktarı
        - cumExecQty: Doldurulan miktar
        - avgPrice: Ortalama dolum fiyatı
        - rejectReason: Reddedilme nedeni (varsa)
        
        Args:
            symbol: Sembol adı
            order_id: Emir ID'si
            order_link_id: Client order ID'si
            
        Returns:
            Dict veya None: Emir bilgileri (bulunamazsa None)
        """
        endpoint = "/v5/order/realtime"

        if not order_id and not order_link_id:
            logger.error(f"[{symbol}] Emir durumu için order_id veya order_link_id gerekli.")
            return None

        params = {
            "category": "linear",
            "symbol": symbol,
        }
        if order_id:
            params["orderId"] = order_id
        else:
            params["orderLinkId"] = str(order_link_id)

        query_string = self._build_query_string(params)
        headers = self._build_private_auth_headers(query_string)

        try:
            # ✅ _request kullan (timeout + retry + rate limit)
            data = self._request('GET', f"{endpoint}?{query_string}", headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] Emir durumu sorgulanamadı (ID: {order_id}): API isteği başarısız")
                return None

            if data.get("retCode") != 0:
                logger.error(f"[{symbol}] Emir durumu sorgulanamadı (ID: {order_id}): {data.get('retMsg')}")
                return None

            orders = data.get("result", {}).get("list", [])
            if not orders:
                logger.warning(f"[{symbol}] Emir bulunamadı (ID: {order_id})")
                return None

            return orders[0]

        except Exception as e:
            logger.error(f"[{symbol}] Emir durumu sorgulanırken beklenmedik hata: {e}", exc_info=True)
            return None


    def cancel_order(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        order_link_id: Optional[str] = None,
    ) -> bool:
        """
        Belirli bir emri iptal eder.
        
        ✅ CANLI GÜVENLİK: _request kullanımı (timeout + retry + rate limit)
        
        Args:
            symbol: Sembol adı
            order_id: İptal edilecek emir ID'si
            order_link_id: İptal edilecek client order ID'si
            
        Returns:
            bool: İşlem başarılıysa True
        """
        endpoint = "/v5/order/cancel"

        if not order_id and not order_link_id:
            logger.error(f"[{symbol}] Emir iptali için order_id veya order_link_id gerekli.")
            return False

        payload = {
            "category": "linear",
            "symbol": symbol,
        }
        if order_id:
            payload["orderId"] = order_id
        else:
            payload["orderLinkId"] = str(order_link_id)

        try:
            payload_json = json.dumps(payload)
            headers = self._build_private_auth_headers(payload_json, include_content_type=True)

            # ✅ _request kullan (timeout + retry + rate limit)
            data = self._request('POST', endpoint, data=payload_json, headers=headers)
            
            if data is None:
                logger.error(f"[{symbol}] Emir iptal edilemedi (ID: {order_id}): API isteği başarısız")
                return False

            if data.get("retCode") == 0:
                logger.info(f"[{symbol}] Emir iptal edildi (ID: {order_id})")
                return True
            else:
                logger.error(f"[{symbol}] Emir iptal edilemedi (ID: {order_id}): {data.get('retMsg')}")
                return False

        except Exception as e:
            logger.error(f"[{symbol}] Emir iptal edilirken beklenmedik hata: {e}", exc_info=True)
            return False


    def place_maker_exit_order(
        self, 
        symbol: str, 
        qty: float, 
        exit_type: str,
        max_retries: int = 3,
        retry_state: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Maker-first exit emri açar (reduceOnly + postOnly limit).
        
        Fiyat belirleme (book'un pasif tarafı):
        - LONG kapatma (SELL): limit = best_ask (veya best_ask + 1 tick)
        - SHORT kapatma (BUY): limit = best_bid (veya best_bid - 1 tick)
        
        PostOnly reject olursa state'li retry (ana loop'u bloklamaz).
        
        PERFORMANS OPTİMİZASYONU:
        - Retry sleep kaldırıldı → state'li retry (sonraki döngüde dene)
        - Pozisyon bilgisi cache'den alınabilir (get_position çağrısı opsiyonel)
        
        Args:
            symbol: Sembol adı
            qty: Kapatılacak miktar (pozitif değer)
            exit_type: 'TRAILING' | 'PARTIAL'
            max_retries: PostOnly reject durumunda retry sayısı
            retry_state: Önceki retry state (retry_count, last_price, position_info)
            
        Returns:
            Dict: {
                'status': 'success' | 'error' | 'retry_needed',
                'orderId': str (if success),
                'price': float,
                'retry_state': dict (if retry_needed)
            } or None
        """
        try:
            # Retry state'den bilgi al (varsa)
            retry_count = 0
            position_info = None
            last_retry_price = None
            
            if retry_state:
                retry_count = retry_state.get('retry_count', 0)
                position_info = retry_state.get('position_info')
                last_retry_price = retry_state.get('last_price')
            
            # 1. Pozisyonu al (side belirleme için) - cache'den veya API'den
            if not position_info:
                position = self.get_position(symbol)
                if not position or float(position.get('size', 0)) <= 0:
                    logger.warning(f"[{symbol}] Maker-exit için pozisyon bulunamadı")
                    return {'status': 'error', 'error': 'No position found', 'response': None}
                position_info = position
            else:
                position = position_info
            
            # 2. Side belirleme (pozisyondan - sadece side ile karar ver)
            position_side = str(position.get('side', '')).strip().lower()
            position_size = float(position.get('size', 0))
            
            if position_side == 'buy':
                # Long pozisyon → SELL ile kapat
                close_side = 'Sell'
                direction = 'long'
            elif position_side == 'sell':
                # Short pozisyon → BUY ile kapat
                close_side = 'Buy'
                direction = 'short'
            else:
                logger.error(f"[{symbol}] Pozisyon side belirsiz: {position_side}")
                return {'status': 'error', 'error': 'Unknown position side', 'response': None}
            
            # 3. Qty kontrolü (oversize reddi önleme)
            close_qty = min(abs(qty), abs(position_size))
            close_qty_rounded = self.round_qty(symbol, close_qty)
            
            if not close_qty_rounded or close_qty_rounded <= 0:
                logger.error(f"[{symbol}] Maker-exit qty geçersiz: {close_qty_rounded}")
                return {'status': 'error', 'error': 'Invalid qty', 'response': None}
            
            # 4. Orderbook'tan fiyat belirle (pasif taraf + 1 tick buffer)
            orderbook = self.get_orderbook(symbol)
            instrument_info = self.get_instrument_info(symbol)
            tick_size = float(instrument_info.get('tickSize', 0)) if instrument_info else 0
            
            if not orderbook or 'best_bid' not in orderbook or 'best_ask' not in orderbook:
                logger.error(f"[{symbol}] Orderbook alınamadı, maker-exit iptal")
                return {'status': 'error', 'error': 'No orderbook', 'response': None}
            
            best_bid = float(orderbook['best_bid'])
            best_ask = float(orderbook['best_ask'])
            
            # Retry ise son fiyattan devam et, değilse yeni fiyat hesapla
            if last_retry_price:
                # Retry: 1 tick daha pasif yap
                if close_side == 'Sell':
                    retry_price = last_retry_price + tick_size  # SELL: daha yukarı
                else:
                    retry_price = last_retry_price - tick_size  # BUY: daha aşağı
            else:
                # İlk deneme: Pasif taraf + 1 tick
                if direction == 'long':
                    retry_price = best_ask + tick_size if tick_size > 0 else best_ask
                else:
                    retry_price = best_bid - tick_size if tick_size > 0 else best_bid
            
            # Fiyatı yuvarla (MAKER MANTIK: close_side'a göre)
            round_dir = 'short' if close_side == 'Sell' else 'long'
            retry_price_rounded = self.round_price(symbol, retry_price, direction=round_dir)
            if retry_price_rounded is None:
                logger.error(f"[{symbol}] Maker-exit fiyatı üretilemedi: retry_price={retry_price}")
                return {'status': 'error', 'error': 'Invalid maker exit price', 'response': None}
            
            logger.info(
                f"[{symbol}] Maker-exit deneme {retry_count + 1}/{max_retries + 1}: {exit_type}, "
                f"side={close_side}, qty={close_qty_rounded}, "
                f"price={retry_price_rounded} (book: bid={best_bid}, ask={best_ask})"
            )
            
            # 5. Emir gönder (tek deneme - retry sonraki döngüde)
            # ✅ CANLI GÜVENLİK: Deterministik orderLinkId (symbol + exit_type bazlı)
            maker_exit_order_link_id = f"MX_{symbol}_{exit_type}_{retry_count}"[:36]
            
            result = self.place_limit_order(
                symbol=symbol,
                side=close_side,
                qty=close_qty_rounded,
                price=retry_price_rounded,
                reduce_only=True,
                post_only=True,
                order_link_id=maker_exit_order_link_id  # ✅ Deterministik ID
            )
            
            if result and result.get('status') == 'success':
                order_id = result.get('response', {}).get('result', {}).get('orderId', '')
                logger.success(
                    f"[{symbol}] Maker-exit açıldı: {exit_type}, "
                    f"order_id={order_id}, price={retry_price_rounded}, retry={retry_count}, "
                    f"orderLinkId={maker_exit_order_link_id}"
                )
                return {
                    'status': 'success',
                    'orderId': order_id,
                    'orderLinkId': maker_exit_order_link_id,
                    'price': retry_price_rounded,
                    'qty': close_qty_rounded,
                    'side': close_side,
                    'response': result.get('response')
                }
            
            # PostOnly reject kontrolü (retCode: 170136)
            ret_code = result.get('response', {}).get('retCode') if result else None
            if ret_code == 170136 and retry_count < max_retries:
                # Retry gerekli - state döndür (sonraki döngüde denenecek)
                logger.warning(
                    f"[{symbol}] PostOnly reject, retry {retry_count + 1}/{max_retries} "
                    f"sonraki döngüde denenecek (price: {retry_price_rounded})"
                )
                return {
                    'status': 'retry_needed',
                    'retry_state': {
                        'retry_count': retry_count + 1,
                        'last_price': retry_price_rounded,
                        'position_info': position_info,
                        'exit_type': exit_type,
                        'qty': qty
                    }
                }
            else:
                # Farklı hata veya retry limit
                logger.error(f"[{symbol}] Maker-exit başarısız: {result}")
                return {'status': 'error', 'error': result, 'response': result.get('response') if result else None}
            
        except Exception as e:
            logger.error(f"[{symbol}] Maker-exit hatası: {e}", exc_info=True)
            return {'status': 'error', 'error': str(e), 'response': None}

    def cancel_maker_exit_order(self, symbol: str, order_id: str) -> bool:
        """
        Aktif maker-exit emrini iptal eder.
        
        Args:
            symbol: Sembol adı
            order_id: İptal edilecek emir ID'si
            
        Returns:
            bool: İşlem başarılıysa True
        """
        return self.cancel_order(symbol, order_id)


class CopyTradeManager:
    """
    Copy Trade yöneticisi.
    Master hesaptaki işlemleri follower hesaplara kopyalar.
    
    Sorumluluklar:
    - Follower hesapları yönetmek
    - Master işlemlerini follower'lara kopyalamak
    - Her hesap için bağımsız risk yönetimi
    """
    
    def __init__(
        self,
        master_client: BybitClient,
        copy_config: Optional[CopyTradeConfig] = None,
        trading_config: Optional[Any] = None,
    ):
        """
        CopyTradeManager'ı başlatır.
        
        Args:
            master_client: Ana hesap için BybitClient instance'ı
        """
        self.master_client = master_client
        self.copy_config = copy_config
        self.trading_config = trading_config
        self.follower_clients: List[Dict[str, Any]] = []
        self._initialize_followers()
    
    def _initialize_followers(self):
        """DI config'den follower hesapları yükler; yoksa legacy ENV fallback kullanır."""
        cfg = self.copy_config
        copy_enabled = bool(cfg.enabled) if cfg is not None else env_bool("COPY_TRADE_ENABLED", False)
        if not copy_enabled:
            logger.info("Copy Trade devre dışı.")
            return
        
        copy_api_key = (
            str(cfg.api_key or "").strip()
            if cfg is not None
            else os.getenv("COPY_API_KEY", "").strip()
        )
        copy_api_secret = (
            str(cfg.api_secret or "").strip()
            if cfg is not None
            else os.getenv("COPY_API_SECRET", "").strip()
        )
        
        if not copy_api_key or not copy_api_secret:
            logger.warning("COPY_TRADE_ENABLED=true ancak COPY_API_KEY/COPY_API_SECRET tanımlı değil.")
            return
        
        if cfg is not None:
            follower_name = str(cfg.follower_name or "Follower-1").strip() or "Follower-1"
            copy_risk = cfg.risk_per_trade_usd
            copy_leverage = cfg.leverage
            copy_position_mode = str(cfg.position_mode or "").strip().lower() or None
            copy_max_trades = cfg.max_concurrent_trades
        else:
            # Legacy fallback: doğrudan manager kullanımı kırılmasın.
            copy_risk_str = os.getenv("COPY_RISK_PER_TRADE_USD", "").strip()
            copy_leverage_str = os.getenv("COPY_LEVERAGE", "").strip()
            copy_position_mode_str = os.getenv("COPY_POSITION_MODE", "").strip()
            copy_max_trades_str = os.getenv("COPY_MAX_CONCURRENT_TRADES", "").strip()

            follower_name = "Follower-1"
            copy_risk = float(copy_risk_str) if copy_risk_str else None
            copy_leverage = int(copy_leverage_str) if copy_leverage_str else None
            copy_position_mode = copy_position_mode_str.lower() if copy_position_mode_str else None
            copy_max_trades = int(copy_max_trades_str) if copy_max_trades_str else None
        
        # Follower client oluştur
        follower_client = BybitClient(
            api_key=copy_api_key,
            api_secret=copy_api_secret,
            base_url=self.master_client.base_url
        )
        
        self.follower_clients.append({
            "client": follower_client,
            "name": follower_name,
            "risk_per_trade_usd": copy_risk,
            "leverage": copy_leverage,
            "position_mode": copy_position_mode,  # 'isolated' veya 'cross'
            "max_concurrent_trades": copy_max_trades,
            "active_trades_count": 0  # Runtime tracking
        })
        
        logger.success(f"✅ Copy Trade aktif: 1 follower hesap eklendi")
        if copy_risk:
            logger.info(f"   └─ Follower Risk: ${copy_risk}/trade")
        else:
            logger.info(f"   └─ Follower Risk: Master ile aynı")
        if copy_leverage:
            logger.info(f"   └─ Follower Leverage: {copy_leverage}x")
        else:
            logger.info(f"   └─ Follower Leverage: Mevcut ayar korunacak")
        if copy_position_mode:
            logger.info(f"   └─ Follower Position Mode: {copy_position_mode}")
        else:
            logger.info(f"   └─ Follower Position Mode: Master ile aynı")
        if copy_max_trades:
            logger.info(f"   └─ Follower Max Trades: {copy_max_trades}")
        else:
            logger.info(f"   └─ Follower Max Trades: Limitsiz")
    
    def validate_connections(self) -> bool:
        """
        Tüm follower hesapların API bağlantısını test eder.
        Başlangıçta çağrılmalı - bağlantı sorunlarını erken tespit eder.
        
        Returns:
            bool: Tüm bağlantılar başarılıysa True
        """
        if not self.is_enabled:
            return True
        
        logger.info("🔍 Copy Trade bağlantıları doğrulanıyor...")
        all_valid = True
        
        for follower in self.follower_clients:
            try:
                client: BybitClient = follower["client"]
                name = follower["name"]
                
                # Bakiye sorgulayarak API bağlantısını test et
                balance = client.get_wallet_balance()
                
                if balance is not None:
                    logger.success(f"✅ [{name}] API bağlantısı başarılı | Bakiye: {balance:.2f} USDT")
                    
                    # Açık pozisyonları kontrol et
                    open_positions = client.get_all_open_positions()
                    if open_positions:
                        logger.info(f"   └─ [{name}] Mevcut açık pozisyon: {len(open_positions)} adet")
                    else:
                        logger.info(f"   └─ [{name}] Açık pozisyon yok")
                else:
                    logger.error(f"❌ [{name}] API bağlantısı başarısız: Bakiye alınamadı")
                    all_valid = False
                    
            except Exception as e:
                logger.error(f"❌ [{follower.get('name', 'Unknown')}] Bağlantı doğrulama hatası: {e}")
                all_valid = False
        
        if all_valid:
            logger.success("🎉 Tüm Copy Trade bağlantıları doğrulandı!")
        else:
            logger.warning("⚠️ Bazı Copy Trade bağlantıları başarısız. Lütfen API ayarlarını kontrol edin.")
        
        return all_valid

    def _build_copy_guard_config(
        self,
        *,
        client: BybitClient,
        follower_leverage: Optional[int],
    ) -> Any:
        master_cfg = self.trading_config
        leverage = follower_leverage or _coerce_int(
            getattr(master_cfg, "leverage", 10) or 10,
            10,
        )
        symbols = list(getattr(master_cfg, "symbols", []) or [])
        if not symbols:
            symbols = [
                item.strip()
                for item in os.getenv("SYMBOLS", "").split(",")
                if item.strip()
            ]
        return SimpleNamespace(
            trade_execution_enabled=bool(
                getattr(master_cfg, "trade_execution_enabled", True)
            ),
            allow_live_trading=bool(getattr(master_cfg, "allow_live_trading", True)),
            api_key_present=bool(client.api_key),
            api_secret_present=bool(client.api_secret),
            bybit_base_url=client.base_url,
            symbols=symbols,
            min_sl_distance_pct=float(
                getattr(master_cfg, "min_sl_distance_pct", 0.0) or 0.0
            ),
            max_signal_sl_distance_pct=float(
                getattr(master_cfg, "max_signal_sl_distance_pct", 0.0) or 0.0
            ),
            max_notional_multiplier=float(
                getattr(master_cfg, "max_notional_multiplier", 0.5) or 0.5
            ),
            leverage=leverage,
        )

    def _build_copy_order_plan(
        self,
        *,
        symbol: str,
        side: str,
        order_type: str,
        qty: float,
        price: float,
        stop_loss: Optional[float],
        balance: float,
        follower_leverage: Optional[int],
        trade_mode: Optional[int],
        post_only: bool,
        reduce_only: bool,
        order_link_id: str,
        risk_usd: float,
    ) -> OrderPlan:
        if stop_loss is None:
            raise ValueError("Copy entry stop_loss boş olamaz.")
        initial_risk = abs(float(price) - float(stop_loss))
        if initial_risk <= 0:
            raise ValueError("Copy entry initial_risk pozitif olmalı.")

        leverage = follower_leverage or _coerce_int(
            getattr(self.trading_config, "leverage", 10) or 10,
            10,
        )
        max_notional_multiplier = float(
            getattr(self.trading_config, "max_notional_multiplier", 0.5) or 0.5
        )
        estimated_notional = float(qty) * float(price)
        max_notional = float(balance) * leverage * max_notional_multiplier
        sl_distance_pct = initial_risk / float(price) * 100.0
        direction = "LONG" if side == "Buy" else "SHORT"

        return OrderPlan(
            symbol=symbol,
            side=side,
            direction=direction,
            order_type=order_type,
            qty=float(qty),
            price=float(price),
            stop_loss=float(stop_loss),
            trade_mode=trade_mode if trade_mode is not None else 0,
            post_only=post_only,
            reduce_only=reduce_only,
            order_link_id=order_link_id,
            risk_usd=float(risk_usd),
            initial_risk=initial_risk,
            estimated_notional=estimated_notional,
            max_notional=max_notional,
            sl_distance_pct=sl_distance_pct,
        )

    def _validate_copy_entry_order(
        self,
        *,
        client: BybitClient,
        follower_name: str,
        plan: OrderPlan,
        follower_leverage: Optional[int],
    ) -> Optional[Dict[str, Any]]:
        guard_config = self._build_copy_guard_config(
            client=client,
            follower_leverage=follower_leverage,
        )
        decision = LiveExecutionGuard(guard_config).validate_entry_order(plan)
        if decision.accepted:
            logger.info(f"[{follower_name}] Copy LiveExecutionGuard onayladı: {plan.snapshot()}")
            return None

        logger.critical(
            f"[{follower_name}] {plan.symbol} copy preflight reddedildi: "
            f"{decision.message}"
        )
        return {
            "name": follower_name,
            "status": "skipped",
            "reason": "copy_preflight_rejected",
            "message": decision.message,
            "plan": plan.snapshot(),
            "guard_details": decision.details,
        }
    
    @property
    def is_enabled(self) -> bool:
        """Copy trade aktif mi?"""
        return len(self.follower_clients) > 0

    def _build_copy_order_link_id(
        self,
        follower_name: str,
        symbol: str,
        action: str,
        copy_group_id: Optional[str],
    ) -> str:
        """
        Follower emirleri için deterministik orderLinkId üretir.

        Veri kontratı:
        - copy_group_id master sinyal/order kimliğinden gelmelidir.
        - Aynı follower + symbol + action + copy_group_id aynı follower emrini temsil eder.
        """
        group_id = str(copy_group_id or f"{symbol}:{action}").strip()
        return BybitClient.build_order_link_id(
            prefix=f"copy{action}",
            stable_key=f"{follower_name}:{symbol}:{action}:{group_id}",
        )

    @staticmethod
    def _find_open_order_by_link_id(
        client: BybitClient,
        symbol: str,
        order_link_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Follower'da aynı orderLinkId ile bekleyen emir var mı kontrol eder."""
        try:
            open_orders = client.get_open_orders(symbol)
        except Exception as e:
            logger.warning(f"[{symbol}] Copy orderLinkId kontrolü yapılamadı: {e}")
            return None
        if open_orders is None:
            return None
        for order in open_orders:
            if str(order.get("orderLinkId", "") or "").strip() == order_link_id:
                return order
        return None
    
    def copy_limit_order(
        self,
        symbol: str,
        side: str,
        master_qty: float,
        price: float,
        master_risk_usd: float,
        stop_loss: Optional[float] = None,
        sl_trigger_by: Optional[str] = None,
        tpsl_mode: Optional[str] = "Full",
        post_only: bool = False,
        copy_group_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Master hesaptaki limit emri follower hesaplara kopyalar.
        
        Args:
            symbol: Sembol
            side: 'Buy' veya 'Sell'
            master_qty: Master hesaptaki miktar
            price: Limit fiyatı
            master_risk_usd: Master hesabın risk miktarı (USD)
            stop_loss: Stop loss fiyatı
            sl_trigger_by: SL tetik türü
            tpsl_mode: TP/SL modu
            post_only: PostOnly emir mi?
            
        Returns:
            List[Dict]: Her follower için sonuç listesi
        """
        results = []
        
        for follower in self.follower_clients:
            try:
                client: BybitClient = follower["client"]
                name = follower["name"]
                follower_risk = follower.get("risk_per_trade_usd")
                follower_leverage = follower.get("leverage")
                follower_position_mode = follower.get("position_mode")
                follower_max_trades = follower.get("max_concurrent_trades")
                order_link_id = self._build_copy_order_link_id(
                    follower_name=name,
                    symbol=symbol,
                    action="limit",
                    copy_group_id=copy_group_id,
                )

                existing_order = self._find_open_order_by_link_id(client, symbol, order_link_id)
                if existing_order:
                    logger.info(f"[{name}] {symbol}: Aynı copy limit emri zaten açık, tekrar gönderilmedi.")
                    results.append({
                        "name": name,
                        "status": "success",
                        "reason": "existing_open_order",
                        "orderId": existing_order.get("orderId"),
                        "orderLinkId": order_link_id,
                    })
                    continue
                
                # Max concurrent trades kontrolü
                if follower_max_trades:
                    # Follower'ın açık pozisyon sayısını kontrol et
                    open_positions = client.get_all_open_positions()
                    current_count = len(open_positions) if open_positions else 0
                    if current_count >= follower_max_trades:
                        logger.warning(f"[{name}] Max trade limitine ulaşıldı ({current_count}/{follower_max_trades}), emir atlanıyor")
                        results.append({"name": name, "status": "skipped", "reason": "max_trades_reached"})
                        continue
                
                # Follower için miktar hesapla
                if follower_risk and master_risk_usd > 0:
                    # Risk oranına göre miktar ayarla
                    ratio = follower_risk / master_risk_usd
                    follower_qty = master_qty * ratio
                else:
                    # Aynı miktarı kullan
                    follower_qty = master_qty
                
                # Miktarı yuvarla
                follower_qty = client.round_qty(symbol, follower_qty)
                if not follower_qty or follower_qty <= 0:
                    logger.warning(f"[{name}] {symbol}: Miktar çok küçük, emir atlanıyor")
                    results.append({"name": name, "status": "skipped", "reason": "qty_too_small"})
                    continue
                
                # Bakiye kontrolü
                balance = client.get_wallet_balance()
                if balance is None:
                    logger.warning(f"[{name}] {symbol}: Bakiye alınamadı, emir atlanıyor")
                    results.append({"name": name, "status": "skipped", "reason": "balance_unavailable"})
                    continue
                
                # Tahmini notional değer hesapla
                estimated_notional = follower_qty * price
                leverage = follower_leverage or 10  # Varsayılan leverage
                required_margin = estimated_notional / leverage
                
                # Güvenlik marjı ekle (%20)
                required_margin_with_buffer = required_margin * 1.2
                
                if balance < required_margin_with_buffer:
                    logger.warning(
                        f"[{name}] {symbol}: Yetersiz bakiye! "
                        f"Bakiye: {balance:.2f} USDT, Gerekli: ~{required_margin_with_buffer:.2f} USDT"
                    )
                    results.append({
                        "name": name, 
                        "status": "skipped", 
                        "reason": "insufficient_balance",
                        "balance": balance,
                        "required": required_margin_with_buffer
                    })
                    continue

                trade_mode = None
                if follower_position_mode:
                    trade_mode = 1 if follower_position_mode == 'isolated' else 0

                copy_risk_usd = follower_risk if follower_risk else master_risk_usd
                try:
                    copy_plan = self._build_copy_order_plan(
                        symbol=symbol,
                        side=side,
                        order_type="LIMIT",
                        qty=float(follower_qty),
                        price=float(price),
                        stop_loss=stop_loss,
                        balance=float(balance),
                        follower_leverage=follower_leverage,
                        trade_mode=trade_mode,
                        post_only=post_only,
                        reduce_only=False,
                        order_link_id=order_link_id,
                        risk_usd=float(copy_risk_usd or 0.0),
                    )
                except ValueError as e:
                    logger.warning(f"[{name}] {symbol}: Copy OrderPlan üretilemedi: {e}")
                    results.append({
                        "name": name,
                        "status": "skipped",
                        "reason": "copy_order_plan_invalid",
                        "message": str(e),
                    })
                    continue

                guard_result = self._validate_copy_entry_order(
                    client=client,
                    follower_name=name,
                    plan=copy_plan,
                    follower_leverage=follower_leverage,
                )
                if guard_result is not None:
                    results.append(guard_result)
                    continue
                
                # Margin modu ve Leverage ayarla (opsiyonel)
                if follower_position_mode:
                    follower_lev = follower_leverage or 10
                    client.switch_margin_mode(symbol, follower_position_mode, leverage=follower_lev)
                
                if follower_leverage:
                    client.set_leverage(symbol, follower_leverage)
                
                # Emri gönder
                result = client.place_limit_order(
                    symbol=symbol,
                    side=side,
                    qty=follower_qty,
                    price=price,
                    trade_mode=trade_mode,
                    stop_loss=stop_loss,
                    sl_trigger_by=sl_trigger_by,
                    tpsl_mode=tpsl_mode,
                    post_only=post_only,
                    order_link_id=order_link_id,
                )
                
                if result and result.get("status") == "success":
                    logger.success(f"[{name}] {symbol} {side} {follower_qty} @ {price} - COPY OK")
                    results.append({
                        "name": name,
                        "status": "success",
                        "orderId": result.get("orderId"),
                        "orderLinkId": order_link_id,
                        "qty": follower_qty
                    })
                else:
                    logger.error(f"[{name}] {symbol} copy order başarısız: {result}")
                    results.append({"name": name, "status": "error", "response": result})
                    
            except Exception as e:
                logger.error(f"[{follower.get('name', 'Unknown')}] Copy order hatası: {e}")
                results.append({"name": follower.get("name"), "status": "error", "error": str(e)})
        
        return results
    
    def copy_market_order(
        self,
        symbol: str,
        side: str,
        master_qty: float,
        master_risk_usd: float,
        reduce_only: bool = False,
        stop_loss: Optional[float] = None,
        copy_group_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Master hesaptaki market emri follower hesaplara kopyalar.
        """
        results = []
        
        for follower in self.follower_clients:
            try:
                client: BybitClient = follower["client"]
                name = follower["name"]
                follower_risk = follower.get("risk_per_trade_usd")
                follower_leverage = follower.get("leverage")
                follower_position_mode = follower.get("position_mode")
                follower_max_trades = follower.get("max_concurrent_trades")
                action = "close" if reduce_only else "market"
                order_link_id = self._build_copy_order_link_id(
                    follower_name=name,
                    symbol=symbol,
                    action=action,
                    copy_group_id=copy_group_id,
                )
                
                # Max concurrent trades kontrolü (sadece yeni pozisyon açarken)
                if not reduce_only and follower_max_trades:
                    open_positions = client.get_all_open_positions()
                    current_count = len(open_positions) if open_positions else 0
                    if current_count >= follower_max_trades:
                        logger.warning(f"[{name}] Max trade limitine ulaşıldı ({current_count}/{follower_max_trades}), emir atlanıyor")
                        results.append({"name": name, "status": "skipped", "reason": "max_trades_reached"})
                        continue
                
                # Follower için miktar hesapla
                if follower_risk and master_risk_usd > 0 and not reduce_only:
                    ratio = follower_risk / master_risk_usd
                    follower_qty = master_qty * ratio
                else:
                    follower_qty = master_qty
                
                # Miktarı yuvarla
                follower_qty = client.round_qty(symbol, follower_qty)
                if not follower_qty or follower_qty <= 0:
                    logger.warning(f"[{name}] {symbol}: Miktar çok küçük, emir atlanıyor")
                    results.append({"name": name, "status": "skipped", "reason": "qty_too_small"})
                    continue
                
                # Bakiye kontrolü (sadece yeni pozisyon açarken)
                if not reduce_only:
                    balance = client.get_wallet_balance()
                    if balance is None:
                        logger.warning(f"[{name}] {symbol}: Bakiye alınamadı, emir atlanıyor")
                        results.append({"name": name, "status": "skipped", "reason": "balance_unavailable"})
                        continue
                    
                    # Tahmini notional değer hesapla
                    current_price = client.get_current_price(symbol)
                    if not current_price:
                        logger.warning(f"[{name}] {symbol}: Güncel fiyat alınamadı, emir atlanıyor")
                        results.append({"name": name, "status": "skipped", "reason": "price_unavailable"})
                        continue

                    estimated_notional = follower_qty * current_price
                    leverage = follower_leverage or 10  # Varsayılan leverage
                    required_margin = estimated_notional / leverage

                    # Güvenlik marjı ekle (%20)
                    required_margin_with_buffer = required_margin * 1.2

                    if balance < required_margin_with_buffer:
                        logger.warning(
                            f"[{name}] {symbol}: Yetersiz bakiye! "
                            f"Bakiye: {balance:.2f} USDT, Gerekli: ~{required_margin_with_buffer:.2f} USDT"
                        )
                        results.append({
                            "name": name,
                            "status": "skipped",
                            "reason": "insufficient_balance",
                            "balance": balance,
                            "required": required_margin_with_buffer
                        })
                        continue

                    trade_mode = None
                    if follower_position_mode:
                        trade_mode = 1 if follower_position_mode == 'isolated' else 0

                    copy_risk_usd = follower_risk if follower_risk else master_risk_usd
                    try:
                        copy_plan = self._build_copy_order_plan(
                            symbol=symbol,
                            side=side,
                            order_type="MARKET",
                            qty=float(follower_qty),
                            price=float(current_price),
                            stop_loss=stop_loss,
                            balance=float(balance),
                            follower_leverage=follower_leverage,
                            trade_mode=trade_mode,
                            post_only=False,
                            reduce_only=False,
                            order_link_id=order_link_id,
                            risk_usd=float(copy_risk_usd or 0.0),
                        )
                    except ValueError as e:
                        logger.warning(f"[{name}] {symbol}: Copy OrderPlan üretilemedi: {e}")
                        results.append({
                            "name": name,
                            "status": "skipped",
                            "reason": "copy_order_plan_invalid",
                            "message": str(e),
                        })
                        continue

                    guard_result = self._validate_copy_entry_order(
                        client=client,
                        follower_name=name,
                        plan=copy_plan,
                        follower_leverage=follower_leverage,
                    )
                    if guard_result is not None:
                        results.append(guard_result)
                        continue
                else:
                    trade_mode = None
                
                # Margin modu ve Leverage ayarla (sadece yeni pozisyon açarken)
                if not reduce_only and follower_position_mode:
                    follower_lev = follower_leverage or 10
                    client.switch_margin_mode(symbol, follower_position_mode, leverage=follower_lev)
                
                if not reduce_only and follower_leverage:
                    client.set_leverage(symbol, follower_leverage)
                
                result = client.place_market_order(
                    symbol=symbol,
                    side=side,
                    qty=follower_qty,
                    reduce_only=reduce_only,
                    trade_mode=trade_mode,
                    stop_loss=stop_loss,
                    order_link_id=order_link_id,
                )
                
                if result and result.get("status") == "success":
                    logger.success(f"[{name}] {symbol} {side} {follower_qty} MARKET - COPY OK")
                    results.append({
                        "name": name,
                        "status": "success",
                        "qty": follower_qty,
                        "orderLinkId": order_link_id,
                    })
                else:
                    # Hata detayını logla
                    error_response = result.get("response", {}) if result else {}
                    ret_code = error_response.get("retCode", "N/A")
                    ret_msg = error_response.get("retMsg", "Bilinmeyen hata")
                    logger.error(f"[{name}] {symbol} copy market order başarısız: [{ret_code}] {ret_msg}")
                    results.append({"name": name, "status": "error", "response": result})
                    
            except Exception as e:
                logger.error(f"[{follower.get('name', 'Unknown')}] Copy market order hatası: {e}")
                results.append({"name": follower.get("name"), "status": "error", "error": str(e)})
        
        return results
    
    def copy_set_trading_stop(
        self,
        symbol: str,
        stop_loss: float,
        sl_trigger_by: Optional[str] = None,
        tpsl_mode: Optional[str] = "Full"
    ) -> List[Dict[str, Any]]:
        """
        Master hesaptaki SL güncellemesini follower hesaplara kopyalar.
        """
        results = []
        
        for follower in self.follower_clients:
            try:
                client: BybitClient = follower["client"]
                name = follower["name"]
                
                # Önce follower'da pozisyon var mı kontrol et
                position = client.get_position(symbol)
                if not position or float(position.get("size", 0)) <= 0:
                    logger.debug(f"[{name}] {symbol}: Pozisyon yok, SL güncelleme atlanıyor")
                    results.append({"name": name, "status": "skipped", "reason": "no_position"})
                    continue
                
                result = client.set_trading_stop(
                    symbol=symbol,
                    stop_loss=stop_loss,
                    sl_trigger_by=sl_trigger_by,
                    tpsl_mode=tpsl_mode
                )
                
                if result and result.get("status") == "success":
                    logger.info(f"[{name}] {symbol} SL -> {stop_loss} - COPY OK")
                    results.append({"name": name, "status": "success"})
                else:
                    logger.error(f"[{name}] {symbol} copy SL başarısız: {result}")
                    results.append({"name": name, "status": "error", "response": result})
                    
            except Exception as e:
                logger.error(f"[{follower.get('name', 'Unknown')}] Copy SL hatası: {e}")
                results.append({"name": follower.get("name"), "status": "error", "error": str(e)})
        
        return results
    
    def copy_close_partial_position(
        self,
        symbol: str,
        master_close_qty: float,
        master_total_qty: float,
        copy_group_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Master hesaptaki kısmi kapatmayı follower hesaplara kopyalar.
        Oran bazlı: Master %50 kapatıyorsa, follower da %50 kapatır.
        """
        results = []
        
        if master_total_qty <= 0:
            return results
        
        close_ratio = master_close_qty / master_total_qty
        
        for follower in self.follower_clients:
            try:
                client: BybitClient = follower["client"]
                name = follower["name"]
                order_link_id = self._build_copy_order_link_id(
                    follower_name=name,
                    symbol=symbol,
                    action="partial",
                    copy_group_id=copy_group_id,
                )
                
                # Follower pozisyonunu al
                position = client.get_position(symbol)
                if not position or float(position.get("size", 0)) <= 0:
                    logger.debug(f"[{name}] {symbol}: Pozisyon yok, kısmi kapatma atlanıyor")
                    results.append({"name": name, "status": "skipped", "reason": "no_position"})
                    continue
                
                follower_total = float(position["size"])
                follower_close_qty = follower_total * close_ratio
                follower_close_qty = client.round_qty(symbol, follower_close_qty)
                
                if not follower_close_qty or follower_close_qty <= 0:
                    logger.warning(f"[{name}] {symbol}: Kapatılacak miktar çok küçük")
                    results.append({"name": name, "status": "skipped", "reason": "qty_too_small"})
                    continue
                
                result = client.close_partial_position(
                    symbol=symbol,
                    qty=follower_close_qty,
                    order_link_id=order_link_id,
                )
                
                if result and result.get("status") == "success":
                    logger.success(f"[{name}] {symbol} Kısmi kapatma {follower_close_qty} - COPY OK")
                    results.append({
                        "name": name,
                        "status": "success",
                        "qty": follower_close_qty,
                        "orderLinkId": order_link_id,
                    })
                else:
                    logger.error(f"[{name}] {symbol} copy kısmi kapatma başarısız: {result}")
                    results.append({"name": name, "status": "error", "response": result})
                    
            except Exception as e:
                logger.error(f"[{follower.get('name', 'Unknown')}] Copy kısmi kapatma hatası: {e}")
                results.append({"name": follower.get("name"), "status": "error", "error": str(e)})
        
        return results
    
    def copy_cancel_all_orders(
        self,
        symbol: str,
        order_ids: Optional[List[str]] = None,
        order_link_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Master hesaptaki belirli emir iptalini follower hesaplara kopyalar.

        Kimlik verilmeden semboldeki tüm follower emirleri iptal edilmez.
        """
        results = []
        order_ids = [str(order_id).strip() for order_id in (order_ids or []) if str(order_id).strip()]
        order_link_ids = [
            str(order_link_id).strip()
            for order_link_id in (order_link_ids or [])
            if str(order_link_id).strip()
        ]

        if not order_ids and not order_link_ids:
            logger.warning(
                f"[{symbol}] Copy cancel atlandı: order_id/order_link_id verilmeden "
                "follower emirleri topluca iptal edilmeyecek."
            )
            return [
                {
                    "name": follower.get("name"),
                    "status": "skipped",
                    "reason": "missing_order_identity",
                }
                for follower in self.follower_clients
            ]
        
        for follower in self.follower_clients:
            try:
                client: BybitClient = follower["client"]
                name = follower["name"]

                cancelled = 0
                failed = 0
                for order_id in order_ids:
                    if client.cancel_order(symbol=symbol, order_id=order_id):
                        cancelled += 1
                    else:
                        failed += 1
                for order_link_id in order_link_ids:
                    if client.cancel_order(symbol=symbol, order_link_id=order_link_id):
                        cancelled += 1
                    else:
                        failed += 1
                results.append({
                    "name": name,
                    "status": "success" if failed == 0 else "error",
                    "cancelled": cancelled,
                    "failed": failed,
                })
                
            except Exception as e:
                logger.error(f"[{follower.get('name', 'Unknown')}] Copy cancel orders hatası: {e}")
                results.append({"name": follower.get("name"), "status": "error", "error": str(e)})
        
        return results
