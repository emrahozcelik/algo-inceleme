# Automaton Algo — Strateji ve Mekanizma İnceleme Raporu

> Kapsam: Canlı/paper çalışma yolu. Backtest, testler, raporlama/Telegram, veri cache ve kNN/market architecture araştırma katmanı hariçtir.  
> Snapshot tarihi: 2026-12-19.

---

## 1. Kısa Özet

Uygulama, Bybit USDT perpetual (linear) üzerinde çalışan **LuxAlgo tarzı SMC / Market Structure (MSS-BOS) momentum stratejisi** kullanan bir trading botudur.

Temel karakter:

- **Sinyal kaynağı:** Fiyat yapısı kırılımları
  - MSS/CHoCH → trend dönüşü
  - BOS → trend devamı
- **Giriş:** Pullback/Fibonacci 0.50 mantığı **artık yok**. Kırılan seviyeye yakın, PostOnly pasif LIMIT emirle **momentum girişi**.
- **Stop:** Kırılımı yapan event mumunun wick seviyesi + ATR tabanlı minimum stop mesafesi.
- **Risk:** Sabit USD risk veya bakiyenin yüzdesi; notional cap ve marj ön kontrolü.
- **Çıkış:** Başlangıçta borsaya native SL; sonrasında BE, pullback tetikli kısmi kâr, 7 seviyeli R ratchet, ATR trailing, breakout reclaim exit.
- **TP:** Hesaplanan `tp_r` seviyesi sinyalde ve bildirimlerde referans olarak taşınıyor; ancak **canlı/paper modda TP emri borsaya gönderilmiyor ve TP’ye ulaşma kontrolü yapılmıyor**. Yani sabit TP bir çıkış mekanizması değil; çıkışlar SL, BE, ratchet, trailing, partial maker-exit ve reclaim üzerinden yönetiliyor.
- **Aktif `market_architecture` / kNN katmanı yok.** `market_architecture.py` ve ilgili dokümanlar araştırma iskeleti olarak izole durumda; karar akışına bağlı değil.

Mevcut `.env` profili kod varsayılanlarından farklı: **sadece INTERNAL MSS ve INTERNAL BOS açık, SWING sinyalleri kapalı**. Kod varsayılanı ise Swing MSS’nin açık olduğu bir profildir.

---

## 2. Aktif Karar Akışı

```text
main.py
  -> DataLoader (kapanmış 15m mumlar, close-gated cache)
  -> SMCAnalyzer
       -> SMCSignalModel
  -> signal_mapper.map_smc_to_final_signal
       -> FinalSignalModel
  -> SignalGate
       -> aktif sinyal var mı?
       -> cooldown var mı?
  -> finalize_signal
       -> potansiyel sinyal cooldown'u başlatılır
  -> TradeExecutor
       -> max concurrent gate
       -> [paper] OrderPlan -> StatsTracker
       -> [live] bakiye -> TradePlanner
            -> RiskService
            -> BybitClient fiyat/miktar yuvarlama
            -> OrderPlan
         -> LiveExecutionGuard preflight
         -> kaldıraç ayarı
         -> borsaya LIMIT/MARKET emir + native SL
         -> StatsTracker kaydı
  -> StatsTracker.check_active_signals / reconcile
  -> TradeExecutor.apply_profit_management
  -> AlertManager / Telegram / PaperReporting
```

Mimari ayrım:

- **`SMCAnalyzer`**: yapı, trend, MSS/BOS ve sinyal adayı üretimi.
- **`signal_mapper`**: analyzer çıktısını `FinalSignalModel` sözleşmesine dönüştürür.
- **`SignalGate`**: aktif sinyal, cooldown, max concurrent, duplicate pattern kapıları.
- **`RiskService`**: risk USD, qty, notional cap.
- **`TradePlanner`**: fiyat, stop, miktar, emir tipi ve `OrderPlan` üretimi.
- **`LiveExecutionGuard`**: canlı emir öncesi son güvenlik kapısı.
- **`TradeExecutor`**: emir yürütme, SL güncelleme, BE/partial/ratchet/trailing, maker-exit yönetimi.
- **`StatsTracker`**: sinyal/pozisyon yaşam döngüsü, cooldown, CSV/JSON kalıcılığı, outcome metrikleri.
- **`ExchangeStateReconciler`**: borsa pozisyonu ile iç state uzlaştırması ve fail-closed güvenlik.

---

## 3. Strateji Motoru: SMC / Market Structure

### 3.1 Çift katmanlı yapı ve pivotlar

`smc_analyzer.py` içinde iki yapı katmanı vardır:

| Yapı | Pivot derinliği | Rol |
|---|---:|---|
| Internal Structure | `L=5` (sabit) | Kısa vadeli MSS/BOS |
| Swing Structure | `SMC_PIVOT_LEFT`, aktif `50` | Ana trend/yapı ve internal confluence referansı |

Not: `schemas.py` içindeki doğrudan `FTSConfig` varsayılanı `20`, ancak `config_provider.build_smc_config()` varsayılanı `50`; aktif `.env` de `SMC_PIVOT_LEFT=50`.

Pivot tespiti:

- Leg-based pivot mantığı kullanılır: bir pivot, kendisinden sonra gelen `size` bar boyunca aşılmadığında **gecikmeli** olarak onaylanır.
- Volatilite filtresi: ATR(200) hesaplanır; bar range’i `>= 2 × ATR` ise `parsed_high` ve `parsed_low` yer değiştirir. Pivot tespiti bu `parsed` değerlerle yapılır.
- Pivotlar `HH / HL / LH / LL` olarak sınıflandırılır ve trend state içinde son 6 swing sırası tutulur.
- Live/paper veri penceresinde index kaydığı için pivot cache kullanılmaz; büyük veri/backtest yolunda cache devreye girer. Bu raporun kapsamındaki canlı yolda her analizde pencere yeniden değerlendirilir.

### 3.2 Trend durumu ve MSS/BOS

Her yapı için ayrı `TrendState` tutulur:

- `bullish`
- `bearish`
- `undefined`

Kurallar:

- **Bullish MSS:** Bearish veya undefined trendde swing high kırılırsa → trend bullish olur.
- **Bearish MSS:** Bullish veya undefined trendde swing low kırılırsa → trend bearish olur.
- **Bullish BOS:** Bullish trendde swing high tekrar kırılırsa → trend devam sinyali.
- **Bearish BOS:** Bearish trendde swing low tekrar kırılırsa → trend devam sinyali.

Kırılım tespiti:

- Varsayılan/aktif mod `breakout_mode="close"`: kapanış fiyatı seviyeyi geçmelidir.
- Aktif `BREAKOUT_BUFFER_PCT=0`, yani seviyeye ek tampon yok.
- `include_forming_candle=false`: yalnızca kapanmış mumlar kullanılır.
- Crossed flag’ler aynı seviyenin tekrar tekrar sinyal üretmesini engeller.
- Event dedup: `symbol + structure_type + event_type + event timestamp` bazında aynı event tekrar işlenmez.
- Tazelik kontrolü: aktif `MSS_SIGNAL_MAX_AGE_BARS=1`; event yaşı 1 barı aşarsa sinyal atlanır.

Warmup:

- Sistem başlangıcında `warmup_system()` her sembol için sinyal üretmeden analiz çalıştırır.
- Trend `undefined` ise geçmiş pivotlar ve kapanışlar taranarak son kırılıma göre trend başlatılır.
- Warmup modunda sinyal üretilmez, yalnızca state kurulur.

Event önceliği:

1. Internal MSS
2. Internal BOS (aynı analizde MSS event’i oluşmadıysa)
3. Internal event yoksa Swing MSS/BOS

Aktif `.env` profili:

- `INTERNAL_MSS_ENABLED=true`
- `INTERNAL_BOS_ENABLED=true`
- `INTERNAL_MSS_MOMENTUM_ENTRY=true`
- `INTERNAL_BOS_MOMENTUM_ENTRY=true`
- `SWING_MSS_ENABLED=false`
- `SWING_BOS_ENABLED=false`
- `SWING_MSS_MOMENTUM_ENTRY=false`
- `SWING_BOS_MOMENTUM_ENTRY=false`

Yani mevcut canlı yapılandırmada **işlem üreten sinyaller Internal MSS ve Internal BOS’tur**. Swing yapısı yine hesaplanır ve internal seviye kapısında referans olarak kullanılabilir; ancak swing sinyalleri trade üretmez.

Internal filtreler:

- `internal_confluence_filter_enabled=false` aktifte kapalı. Açılırsa bullish kırılımda üst wick > alt wick, bearish kırılımda üst wick < alt wick şartı aranır.
- `_passes_internal_swing_level_gate`: internal kırılım seviyesi swing seviyesiyle birebir aynıysa internal event engellenir. Bu kapı kod yolunda her zaman çağrılır.

### 3.3 Breakout kalite doğrulaması

`breakout_validator.py` her MSS/BOS event’inin kırılım mumunu puanlar.

Aktif ayarlar:

| Parametre | Aktif değer |
|---|---:|
| `breakout_validation_enabled` | `true` |
| `breakout_entry_mode` | `balanced` |
| `breakout_min_score` | `50` |
| A / B / C eşikleri | `75 / 60 / 45` |
| `breakout_min_body_ratio` | `0.55` |
| `breakout_min_range_atr` | `0.80` |
| `breakout_strong_range_atr` | `1.20` |
| `breakout_min_close_beyond_atr` | `0.05` |
| `breakout_strong_close_beyond_atr` | `0.10` |
| `breakout_max_opposite_wick_ratio` | `0.35` |
| `breakout_min_close_location` | `0.65` |
| `breakout_max_candle_range_atr` | `2.50` |
| `breakout_max_stop_distance_pct` | `1.20` |

Skor bileşenleri:

- Gövde oranı: maks. 20 puan
- Mum range’inin ATR’ye oranı: maks. 20 puan
- Kapanışın kırılan seviyeyi ATR cinsinden aşması: maks. 25 puan
- Kapanışın mum içindeki güçlü konumu: maks. 15 puan
- Ters wick oranının düşüklüğü: maks. 10 puan
- Önceki 10 barın yaklaşma gücü: maks. 5 puan

Direkt ret nedenleri:

- `breaker_candle_too_large`
- `close_beyond_too_small`
- `body_ratio_too_low`
- `range_atr_too_low`
- `close_location_too_weak`
- `opposite_wick_too_large`
- `grade_too_low`

Sınıf ve giriş modu eşlemesi (`balanced`):

| Sınıf | Giriş modu |
|---|---|
| A (`>=75`) | `immediate` |
| B (`60-74.99`) | `confirm_next_close` |
| C (`50-59.99`) | `limit_retest` |
| F / düşük skor | `skip` |

Not: `min_score=50` olduğu için 45-50 arası “C” sınıfı sayılsa da geçerli sayılmaz ve elenir.

Giriş zaman aşımı sınıfa göre belirlenir:

| Sınıf | Aktif entry timeout |
|---|---:|
| A | `6` bar |
| B | `3` bar |
| C | `2` bar |
| Genel fallback | `entry_timeout_bars=4` |

B sınıfı onay mantığı:

- Event sonrası bir sonraki mumun kapanışı beklenir (`breakout_confirmation_bars=1`).
- Onay mumu kırılan seviyenin doğru tarafında kapatmazsa `rejected_reclaimed` olur.
- Seviyeyi korursa sinyal üretilir.

C sınıfı limit-retest koruması:

- Event tazeliği `bars_waited == 0` olmalı.
- Kapanışın kırılan seviyeden uzaklığı `<= %0.60` olmalı.
- Aksi halde `rejected_limit_retest_guard` ile atlanır.

### 3.4 Displacement

Displacement kontrolü şartları:

- Gövde oranı `>= 0.55`
- Yön doğru (bullish mumda close > open, bearish’te close < open)
- Ters wick oranı `<= 0.35`
- Mum range’i `>= 1.2 × ATR(14)`
- Kapanış, kırılan seviyeyi en az `0.05 × ATR` geçmeli
- FVG şartı açık: bullish’te `high[i-2] < low[i]`, bearish’te `low[i-2] > high[i]`

Displacement sinyali tek başına kabul/red filtresi değildir. Etkisi:

- Event yaşı `<= 1` bar ise ve config açıksa agresif entry uygulanır.
- Entry buffer’ı `mss_displacement_entry_buffer_mult` ile çarpılır.
  - Aktif: `0.05 × 0.75 = %0.0375` buffer.
- Bu, girişin kırılan seviyeye göre biraz daha erken/agresif konumlanmasını sağlar.

---

## 4. Giriş Yapısı

### 4.1 Sinyal giriş fiyatı

Tüm sinyaller `entry_type="MOMENTUM"`, `order_type="LIMIT"` üretir.

Temel entry cap formülü (`entry_pricing.py`):

```text
LONG:  broken_level × (1 - buffer%) × (1 + tolerance%)
SHORT: broken_level × (1 + buffer%) × (1 - tolerance%)
```

Aktif değerler:

- `entry_buffer_pct = 0.05%`
- `entry_touch_tolerance_pct = 0.05%`

Bu iki oran aktifte yaklaşık birbirini götürür; sinyal entry fiyatı **kırılan seviyeye çok yakın** olur. Displacement agresif entry’de buffer `0.0375%` olduğundan giriş kırılım yönünde hafifçe daha agresif hale gelir.

### 4.2 Canlı smart limit fiyatı

`TradeExecutor._get_smart_limit_price()` sinyal fiyatını doğrudan göndermez:

- Orderbook’tan `best_bid` / `best_ask` alınır.
- **LONG:** `best_bid - 1 tick`
- **SHORT:** `best_ask + 1 tick`

Sonra sinyal entry fiyatıyla karşılaştırılır:

- LONG: `smart_price = min(market_price, signal_entry)` → daha düşük (daha iyi) fiyat tercih edilir.
- SHORT: `smart_price = max(market_price, signal_entry)` → daha yüksek (daha iyi) fiyat tercih edilir.

Fiyat tick’e yön duyarlı yuvarlanır ve emir **PostOnly** gönderilir:

- Aktif `ENTRY_POST_ONLY=true`
- Maker-only; spread’i geçerse Bybit `170136` ile reddeder.
- PostOnly reddinde fiyat 1 tick daha pasif hale getirilerek en fazla 3 retry denenir; denemeler arasında 300-800 ms jitter vardır.
- Retry sırasında `tracked_signal.entry_price` güncellenir; ancak emir planındaki stop seviyesi ilk plan üzerinden korunur.

Alternatif piyasa fiyatı yolu (`_get_smart_entry_price`) MARKET emirler için `best_ask/best_bid ± slippage_pct` uygular; ancak SMC momentum sinyalleri `LIMIT` üretir.

### 4.3 Emir bekleme ve timeout

- LIMIT emir `PENDING_ENTRY` olarak takip edilir.
- Live’da emir durumu 10 saniyelik throttle ile `_check_pending_limit_orders()` üzerinden kontrol edilir:
  - `Filled` → `ACTIVE`, gerçek `avgPrice` ve `cumExecQty` modele yazılır.
  - `PartiallyFilled` → `ACTIVE`, gerçek dolan miktar modele yazılır.
  - `Cancelled` / `Rejected` → sinyal başarısız kapanır.
  - Açık emir yok ama pozisyon varsa → dolmuş kabul edilir.
  - Açık emir yok ve pozisyon yoksa → `LIMIT order not found` ile kapanır.
- Timeout, `entry_time`’dan itibaren kapanmış bar sayısına göre hesaplanır.
- Timeout dolunca live’da bekleyen emir iptal edilir, sinyal `MISSED_ENTRY_TIMEOUT` olur.
- Paper modda dolum simülasyonu:
  - LONG: bar low’u `entry × (1 + tolerance)` seviyesine inerse dolmuş sayılır.
  - SHORT: bar high’ı `entry × (1 - tolerance)` seviyesine çıkarsa dolmuş sayılır.
  - Tolerans: yüzde ve tick toleransının maksimumu. Aktif `SMC_TOLERANCE_PCT=0`, `SMC_TOLERANCE_TICKS=3`, yani tick tabanlı tolerans baskın.
  - Pending oluşturulmadan önce/kapanmış aynı bar OHLC’si dolum kanıtı olarak kullanılmaz; intrabar `current_price` ile devam edilir.
- Paper maker-exit dolum politikası aktifte `immediate`; `delayed` ve `manual` seçenekleri destekleniyor.

---

## 5. Stop Yapısı

### 5.1 İlk stop

Aktif momentum modelinde `stop_mode` pratikte her zaman **`mss_event_candle`** olarak üretilir. `stop_mode=zone_based` ve `stop_buffer_pct` gibi eski alanlar config’te dursa da güncel momentum sinyalinde kullanılmaz.

Stop hesabı `resolve_mss_stop_details()` içinde:

| Yön | Wick anchor | ATR floor adayı | Nihai stop |
|---|---|---|---|
| LONG | Event mumunun `low` değeri | `entry - effective_floor_distance` | İki adaydan **daha düşük** olan |
| SHORT | Event mumunun `high` değeri | `entry + effective_floor_distance` | İki adaydan **daha yüksek** olan |

ATR floor:

- ATR periyodu: `14`
- Çarpan: `0.35`
- Ham mesafe: `ATR × 0.35`
- Range cap: event mumu range’i `× 2.0`
- Etkin mesafe: `min(ham ATR floor, range cap)`

Yani stop her zaman event wick’inin ötesinde veya en azından entry’den ATR tabanlı minimum mesafe kadar uzakta olur.

Önemli detay:

- TradePlanner’da stop, sinyalin ilk fiyatıyla değil **gerçek execution/limit fiyatıyla** yeniden çözülür.
- Bu nedenle smart limit fiyatı sinyal fiyatından farklıysa stop da entry’ye göre yeniden konumlanır.
- Stop tick’e yön duyarlı yuvarlanır.

### 5.2 Stop mesafesi güvenlik limitleri

| Kural | Aktif değer | Davranış |
|---|---:|---|
| Maksimum breakout stop mesafesi | `%1.20` | Analyzer sinyali `stop_distance_too_wide` ile reddeder |
| Maksimum sinyal SL mesafesi | `%6.00` | StatsTracker kayıt öncesi üst sınır kontrolü |
| Minimum SL mesafesi | `%0.20` | Aktif davranış `widen` |
| `min_sl_distance_behavior` | `widen` | Stop minimum mesafeye genişletilir; TP `tp_r` korunarak yeniden hesaplanır |
| Live guard widen toleransı | `%99.5` alt sınır | Tick yuvarlaması sonrası küçük sapma kabul edilir |

Kod varsayılanı `min_sl_distance_pct=0.5` ve `behavior=skip`; aktif `.env` ise `0.2` ve `widen`.

### 5.3 TP’nin durumu

- Sinyal modelinde TP: `entry ± risk × SMC_TP_R`
- Aktif `SMC_TP_R=1.5`; `config_provider` varsayılanı `1.0`’dır.
- TP fiyatı sinyal modelinde, CSV’de, Telegram mesajlarında ve raporlarda tutulur.
- Ancak `BybitClient.place_limit_order` ve `set_trading_stop` yalnızca `stopLoss` gönderir; **TP gönderilmez**.
- `StatsTracker._evaluate_signal_status` içinde TP’ye ulaşma kontrolü yoktur; yalnızca SL, timeout ve breakout reclaim exit değerlendirilir.
- Sonuç: Canlı/paper yolda TP **bilgilendirme/referans alanıdır**, aktif çıkış emri veya tetikleyicisi değildir. Kâr yönetimi BE, partial, R ratchet, ATR trailing ve reclaim mekanizmalarıyla yapılır.

---

## 6. Risk ve Pozisyon Büyüklüğü

### 6.1 Hesaplama

`RiskService.calculate_entry_sizing()`:

1. Risk USD:
   - `risk_percentage_per_trade > 0` ise `balance × yüzde / 100`
   - aksi halde sabit `risk_per_trade_usd`
   - aktif: `%0` yüzde, sabit **3 USD**
2. `risk_usd × default_risk_factor` (aktif `1.0`)
3. `raw_qty = risk_usd / |entry - stop|`
4. Notional cap:
   - `max_notional = balance × leverage × max_notional_multiplier`
   - aktif: `balance × 20 × 0.5 = balance × 10`
5. `estimated_notional > max_notional` ise qty cap’e çekilir.
6. Qty borsa lot step/min qty kurallarına yuvarlanır.

Risk/ölçek özeti:

| Parametre | Aktif |
|---|---:|
| Risk modeli | Sabit USD |
| Risk/işlem | `3 USD` |
| Risk faktörü | `1.0` |
| Kaldıraç | `20x` |
| Pozisyon modu | `isolated` |
| Max eşzamanlı sinyal/pozisyon | `3` |
| Max notional çarpanı | `0.5` |
| Max tek emir notional | Bakiye × 10 |
| Marj ön kontrolü | `notional / leverage × 1.05` |
| `ADOPT_EXTERNAL_POSITIONS` | `false` |
| `CANCEL_ORPHAN_ENTRY_ORDERS` | `true` |

Maksimum toplam exposure:

- `ExecutionPreflightContext.max_total_exposure_notional = plan.max_notional × max_concurrent_trades`
- Aktif mevcut sinyallerin `qty × entry` toplamı ile yeni emir toplamı bu limiti aşamaz.
- Tek emir notional’ı zaten `plan.max_notional` ile sınırlıdır.

### 6.2 Kapılar ve cooldown

`SignalGate`:

- Sembolde aktif/pending sinyal varsa yeni sinyal kabul edilmez.
- Sembol cooldown’daysa kabul edilmez.
- `finalize_signal` sinyal bulunduğunda **execution’dan önce** ilgili timeframe kadar (15m) cooldown başlatır.
- Başarılı/aktif işlem tamamlandığında `main_timeframe` kadar (15m) yeniden cooldown başlatılır.
- `MISSED_ENTRY_TIMEOUT`, `MISSED_ENTRY_MARGIN`, `MISSED_ENTRY_BAND`, `MISSED_ENTRY_REPLACED`, `ORDER_FAILED` durumları completion cooldown’una girmez.
- Cooldown `stats/signal_cooldowns.json` dosyasında kalıcıdır.
- Pattern dedup penceresi aktifte `0` bar; pratikte aynı zaman dilimi/pattern kombinasyonu için pencere kapalıdır.
- Executor içindeki max concurrent kapısı, cooldown başlatıldıktan sonra çalışır; yani max concurrent nedeniyle reddedilen sinyalde bile potansiyel sinyal cooldown’u başlamış olur.

### 6.3 LiveExecutionGuard preflight

Canlı emir öncesi son kapı şunları kontrol eder:

- `TRADE_EXECUTION_ENABLED=true`
- `ALLOW_LIVE_TRADING=true`
- API key/secret varlığı
- `BYBIT_BASE_URL` HTTPS olmalı
- Sembol whitelist içinde olmalı
- Geçerli `order_type`, `side`, `order_link_id`
- Tüm numerik alanlar pozitif ve sonlu olmalı
- Min/max SL mesafesi politikası
- Emir notional’ı `max_notional` içinde olmalı
- `live_execution_unsafe` durumu false olmalı
- Max concurrent aşılmamalı
- Toplam exposure aşılmamalı

Ek canlı güvenlik:

- Bybit hesabı `HEDGE` modundaysa emir reddedilir; ONE-WAY beklenir.
- Kaldıraç emirden önce ayarlanır; ayarlanamazsa sinyal iptal edilir.
- Available balance yetersizse `MISSED_ENTRY_MARGIN` olarak kapanır.
- API key süresi dolmuşsa kritik Telegram uyarısı gönderilir.

---

## 7. Pozisyon Yönetimi ve Çıkış Mekanizmaları

Ana döngüde sıra:

1. `StatsTracker.check_active_signals()` → pending dolum, SL, reclaim, exchange reconcile
2. `TradeExecutor.apply_profit_management()` → BE, partial, ratchet, ATR trailing

Bu sıralama nedeniyle SL kontrolü her zaman ilk önceliktir.

### 7.1 Native SL ve yerel SL kontrolü

- Giriş emriyle birlikte borsaya `stopLoss` alanı gönderilir.
- SL güncellemeleri `set_trading_stop` ile borsaya yansıtılır.
- Yerel değerlendirmede:
  - LONG: `current_price <= sl_price`
  - SHORT: `current_price >= sl_price`
  - → SL tetiklenmiş sayılır.
- Fiyat kaynağı: Bybit ticker `lastPrice` (paper’da mevcut fiyat / OHLC fallback).
- Sonuç status’ları:
  - `SL` (BE öncesi)
  - `BREAKEVEN_STOP` (BE çizgisine yakın stop)
  - `TRAILING_SL` (BE çizgisinin ötesinde kilitli kâr stopu)

### 7.2 Fee-inclusive Breakeven

Aktif tetik: `BE_TRIGGER_R=1.0`

Formül (`StatsTracker._compute_fee_inclusive_breakeven_sl`):

```text
LONG:  entry × (1 + maker_fee) / (1 - (taker_fee + slippage))
SHORT: entry × (1 - maker_fee) / (1 + (taker_fee + slippage))
```

Aktif oranlarla:

- Maker: `0.0002`
- Taker: `0.00055`
- Slippage: `0.0005`

Bu, BE seviyesini girişin hemen üstüne/altına fee ve slippage maliyetini karşılayacak şekilde koyar (yaklaşık LONG `+%0.125`, SHORT `-%0.125`).

BE tetiklendiğinde:

- SL borsada `set_trading_stop` ile güncellenir.
- `is_breakeven=True`, status `BREAKEVEN`.
- `be_maker_exit_enabled` artık yok sayılır; BE sadece SL günceller, pozisyonu kapatmaz.
- Copy trade açıksa follower’lara da SL güncellemesi kopyalanır (aktif `.env`’de copy trade kapalı).

### 7.3 Pullback tetikli kısmi kâr

Bu mekanizma sabit bir kâr hedefine ulaşınca değil, **BE sonrası geri çekilmede** çalışır.

Koşullar:

- `partial_profit_enabled=true`
- BE gerçekleşmiş olmalı
- BE sonrası peak R takip edilir
- `peak_r_after_be >= be_trigger_r` (aktif `1.0`)
- Anlık R `<= partial_profit_after_be_r` (aktif `0.5`)
- → pozisyonun `partial_profit_fraction` kadarı kapatılır (aktif `%50`)

Örnek:

- Fiyat BE sonrası en az `1.0R`’a çıkmış,
- sonra `0.5R` seviyesine geri çekilmişse,
- pozisyonun %50’si kapatılır.

Live yürütme:

- `reduceOnly + PostOnly` maker-exit emri açılır (SELL/BUY pasif tarafta).
- Emir fill’i 2 saniyelik periyodik `check_maker_exit_fills()` ile takip edilir.
- Kısmi fill’de `remaining_qty_after_partial` güncellenir; partial state güncellemeleri yapılır.
- Maker-exit PostOnly reddedilirse retry state kalıcı dosyaya yazılır ve sonraki döngüde daha pasif fiyatla tekrar denenir.
- Restart sonrası açık `MX_` maker-exit emirleri kurtarılır.

Paper yürütme:

- Aktif politika `immediate`: kısmi kâr anında deterministik olarak uygulanır.

### 7.4 Yüksek R koruması / Profit Ratchet

Sadece BE aktifken çalışır. Amaç, fiyat yüksek R seviyelerine ulaşınca stopu agresif şekilde kâr kilidine almaktır.

Aktif `.env` seviyeleri:

| Tetik R | Kilitlenen R |
|---:|---:|
| 1.5R | 1.0R |
| 1.8R | 1.5R |
| 2.0R | 1.8R |
| 2.5R | 2.0R |
| 3.0R | 2.5R |
| 3.5R | 3.0R |
| 4.0R | 3.5R |

Kod içi varsayılanlar daha farklıdır (ör. `BE_TRIGGER_R=1.8`, 2.0R→1.5R, 2.5R→2.0R, 4.0R→3.5R). Aktif config bu seviyeleri özelleştirmiştir.

Davranış:

- En yüksek tetik eşiğine göre hedef stop: `entry ± initial_risk × lock_R`
- `_update_sl_hard()` monotonik kural uygular:
  - LONG’da SL düşürülmez
  - SHORT’ta SL yükseltilmez
- Borsada `set_trading_stop` ile güncellenir, CSV/state kaydedilir, Telegram SL güncelleme bildirimi gönderilir.

### 7.5 ATR Trailing Stop

Koşullar:

- BE aktif
- `ATR_TRAILING_ENABLED=true`
- Anlık R `>= SUPER_R_THRESHOLD` (aktif `4.0`)

Parametreler:

- ATR periyodu: `14`
- ATR çarpanı: `2.2`
- ATR, sinyal timeframe’inde hesaplanır.
- Aynı mum içinde tekrar hesaplanmaması için ATR cache kullanılır.
- Peak fiyat:
  - LONG: highest price
  - SHORT: lowest price
- Aday SL:
  - LONG: `peak - 2.2 × ATR`
  - SHORT: `peak + 2.2 × ATR`
- Sadece mevcut SL’den daha iyi yönde günceller.
- Canlıda borsadaki SL ile karşılaştırır; kullanıcı manuel olarak daha iyi SL koymuşsa ona saygı duyar.
- Anlamlı değişim eşiği: `%0.1` veya en az `2 tick`.
- Güncelleme `set_trading_stop` ile borsaya gider.

Ek olarak aktif `ATR_MAKER_EXIT_ENABLED=true`:

- Trailing SL anlamlı biçimde değiştiğinde, tam pozisyon için `reduceOnly + PostOnly` pasif tarafta maker-exit emri açılır/güncellenir.
- LONG kapatma: SELL, `best_ask + 1 tick`
- SHORT kapatma: BUY, `best_bid - 1 tick`
- Bu emir, stopun alternatifi değil, daha iyi fiyattan pasif çıkış denemesidir; fill olduğunda pozisyon kapanır ve sonraki reconcile döngüsünde state tamamlanır.

### 7.6 Breakout Reclaim Exit

Aktif `BREAKOUT_RECLAIM_EXIT_ENABLED=true`, `BREAKOUT_RECLAIM_EXIT_BARS=2`.

Amaç: Girişten sonra fiyat kırılan seviyenin gerisine, yeterli marjla kapanırsa setup’ın geçersizleştiğini kabul edip çıkmak.

Kurallar:

- İlk bar muafiyeti: `bars_since_entry == 0` ise kontrol edilmez.
- `1 <= bars_since_entry <= 2` aralığında yalnızca **kapanmış setup timeframe mumunun close’u** kullanılır.
- Marj:

```text
reclaim_margin = max(|entry - broken_level| × 0.5,
                     initial_risk × 0.5)
```

- LONG: close < `broken_level - reclaim_margin`
- SHORT: close > `broken_level + reclaim_margin`
- → status `BREAK_RECLAIM_EXIT`

Yürütme:

- Live: `close_partial_position()` ile reduce-only MARKET emirle pozisyonun tamamı kapatılır.
- Gerçek `filledQty` ve `avgPrice` alınır; exit fiyatı bu fill’den gelir.
- Market kapatma başarısız olursa sinyal tamamlanmaz, sonraki döngüde tekrar denenir.
- Paper: tetikleyen kapanmış bar close fiyatı exit fiyatı olarak kullanılır.

### 7.7 Sonuç sınıflandırması

`trade_outcome.py`:

- `r_value > 0` → `WIN`
- `r_value < 0` → `LOSS`
- `r_value == 0` → `BE`
- `exit_reason == "BE_STOP"` → özel olarak `BE`
- PnL/outcome para biriminden bağımsız olarak R üzerinden sınıflandırılır.

---

## 8. Borsa Uzlaştırması, Kalıcılık ve Operasyonel Mekanizmalar

### 8.1 Exchange reconciliation

`ExchangeStateReconciler` aktif live modda her döngüde ve başlangıçta çalışır.

- **Exchange pozisyonları alınamazsa:** `live_execution_unsafe=True` → yeni canlı girişler bloklanır (fail-closed).
- **Bot dışı pozisyon varsa ve `ADOPT_EXTERNAL_POSITIONS=false`:** pozisyon yok sayılır, ortam unsafe işaretlenir ve yeni girişler bloklanır.
- **Sahipsiz bot entry emri varsa:**
  - `CANCEL_ORPHAN_ENTRY_ORDERS=true` ise iptal edilir.
  - İptal başarısızsa veya config kapalıysa unsafe işaretlenir.
- **İç state’te açık görünen pozisyon borsada yoksa:** `EXTERNAL_CLOSE` olarak tamamlanır.
  - Private WS `execution/order/position` event kayıtları (`stats/exchange_events.csv`) varsa gerçek fill fiyatı karşılaştırması için kullanılır.
- **Exchange’de zıt yönde pozisyon varsa:** `EXTERNAL_REVERSE` olarak işlenir ve sinyal tamamlanır.
- **Exchange SL ile local SL farklıysa:** BE değilse exchange SL’i local state’e senkron edilir; BE ise exchange SL senkronu atlanır.

### 8.2 Kalıcılık

- `stats/trade_signals.csv`: aktif sinyaller ve sinyal metrikleri
- `stats/trade_results.csv`: tamamlanan işlem sonuçları
- `stats/trade_events.csv`: olay günlüğü
- `stats/positions_state.json`: pozisyon/maker-exit state
- `stats/signal_cooldowns.json`: cooldown state
- `stats/performance_metrics.json`: performans metrikleri
- Restart sonrası:
  - aktif sinyaller CSV’den yüklenir,
  - positions_state geri yüklenir,
  - maker-exit state geri yüklenir ve açık `MX_` emirleri borsadan kurtarılır,
  - cooldown’lar geri yüklenir,
  - analyzer trend state’i warmup ile yeniden kurulur.

### 8.3 Veri ve döngü

- Aktif ana timeframe: `15` dakika.
- Veri kaynağı: Bybit linear klines.
- Yalnızca kapanmış mumlar (`INCLUDE_FORMING_CANDLE=false`).
- DataLoader:
  - bellek içi cache,
  - `CANDLE_CACHE_ON_CANDLE_CLOSE=true` ile mum kapanışına kadar cache’den servis,
  - incremental fetch,
  - `CANDLE_INCREMENTAL_LIMIT=20`,
  - minimum refresh / close grace süreleri,
  - sembol bazlı fetch jitter.
- Aktif `CANDLE_CLOSE_ALIGNED_SCAN=true`:
  - full scan her 15m mum kapanışı + 5s grace sonrası
  - aktif sinyal varsa 10s heartbeat
  - idle durumda `ANALYSIS_INTERVAL=60s` üst sınır
- Her analizden önce yeni kapanmış bar kontrol edilir; aynı kapanmış bar tekrar analiz edilmez.
- `warmup_fetch_limit=300`, `main_fetch_limit=220`.
- Circuit breaker: sembolde 5 ardışık hata → 300s analiz duraklatma.
- Docker: `python main.py`, `TZ=Europe/Istanbul`, logs/stats/data volume mount’ları, restart unless-stopped.

### 8.4 Bildirim ve raporlama

- Telegram: sinyal, bekleyen limit, fill, SL güncelleme, BE, partial/maker-exit fill, missed entry, trade kapanışı, sistem başlangıç/kapanış, periyodik performans/aktif sinyal özetleri.
- Aktif özet: varsayılan 1 saat; durum özeti 3 saat; performans özeti 6 saat; karar özeti 4 saatlik pencere.
- Paper modda `paper_reporting.py` günlük trade/event/active snapshot ve markdown rapor üretir.
- Copy trade altyapısı mevcut ancak aktif `.env`’de `COPY_TRADE_ENABLED=false`.

---

## 9. Aktif `.env` Profili vs Kod Varsayılanları (Önemli Farklar)

| Alan | Kod/config_provider varsayılanı | Aktif `.env` |
|---|---|---|
| Ana timeframe | `15` | `15` |
| Aktif sinyaller | Swing MSS açık; Internal’lar kapalı | **Internal MSS + Internal BOS açık, Swing kapalı** |
| Swing pivot | `50` | `50` |
| TP R | `1.0` | **`1.5`** (referans TP) |
| BE tetiği | `1.8R` | **`1.0R`** |
| Partial | açık, `0.5R` sonrası `%50` | aynı |
| ATR trailing | açık, `2.2×ATR`, R eşiği `4.0` | aynı |
| Displacement agresif entry | açık, buffer çarpanı `0.35` | açık, **`0.75`** |
| Breakout mod | `close`, buffer `%0.3` | `close`, buffer **`%0`** |
| Breakout validation | açık, `balanced` | açık, `balanced` |
| A timeout | `4` bar | **`6` bar** |
| B / C timeout | `3 / 2` bar | aynı |
| Genel entry timeout | `2` bar | **`4` bar** |
| Kaldıraç | `10x` | **`20x`** |
| Pozisyon modu | `cross` | **`isolated`** |
| Risk | Varsayılan sabit USD `5` (backtest) / live `0` | **`3 USD`** |
| Max concurrent | `1` | **`3`** |
| Min SL mesafesi | `%0.5`, `skip` | **`%0.2`, `widen`** |
| Entry tolerance | `%0.15` + 3 tick | **`%0` + 3 tick** |
| Entry PostOnly | açık | açık |
| Breakout reclaim exit | açık, 2 bar | açık, 2 bar |
| Live execution | kapalı | **açık** (`ALLOW_LIVE_TRADING=true`) |
| Copy trade | kapalı | kapalı |

Aktif `.env` ayrıca 12 sembol içeriyor: `AAVEUSDT, PEOPLEUSDT, POLUSDT, TRUMPUSDT, SOLUSDT, GALAUSDT, 1000PEPEUSDT, POPCATUSDT, SANDUSDT, CCUSDT, WLDUSDT, XRPUSDT`.

> Secret değerler (API key/secret/token) rapora dahil edilmedi.

---

## 10. Kritik Tespitler ve Dikkat Edilmesi Gereken Noktalar

1. **Doküman/yorumlar ile gerçek kod farkı**  
   `smc_analyzer.py` başlığında hâlâ “pullback → Fib 0.50 → zone stop” anlatılıyor; ancak kodda pullback setup tamamen kaldırılmış. Güncel gerçek: **momentum limit girişi + wick/ATR floor stop**. `entry_fib_level` yalnızca geriye uyumluluk alanı olarak `0.0` taşınıyor.

2. **TP aktif çıkış değil**  
   `SMC_TP_R=1.5` hesaplanıyor ve gösteriliyor; fakat borsaya TP emri gitmiyor, canlı/paper status değerlendirmesinde TP kontrolü yok. Sabit TP bekleniyorsa bu önemli bir davranış farkıdır.

3. **Aktif profil varsayılanın tersi yapı**  
   Kod varsayılanı Swing MSS ağırlıklıyken `.env` Internal MSS/BOS’u açıp Swing’i kapatıyor. Bu, sinyal sıklığı ve gürültü profilini ciddi biçimde değiştirir. Swing pivot L=50 yine yapı bağlamı için hesaplanıyor olabilir; ancak trade üretimi Internal tarafta.

4. **Partial kâr sabit hedef değil**  
   Kısmi kâr, belirli bir TP seviyesine gelince değil; BE sonrası fiyatın en az `1R` görüp `0.5R`’a geri çekilmesiyle tetikleniyor. Bu bir “pullback koruması” gibi çalışır.

5. **Stop parametrelerinin bir kısmı legacy**  
   `stop_mode=zone_based`, `stop_buffer_pct` gibi ayarlar config’te taşınıyor fakat aktif momentum sinyalinde stop her zaman `mss_event_candle` olarak üretiliyor; wick anchor + ATR floor kullanılıyor.

6. **Canlı/paper çıkış fiyatı farkı**  
   Normal SL/BE tamamlanmasında canlı tarafta local sonuç fiyatı çoğunlukla `current_price` üzerinden hesaplanıyor; `BREAK_RECLAIM_EXIT` market close’ta gerçek `avgPrice` kullanılıyor, external close’ta WS fill karşılaştırması devreye giriyor. Yani canlı normal stop kapanışında gerçek borsa fill fiyatı ile lokal rapor fiyatı arasında küçük farklar oluşabilir.

7. **Cooldown execution’dan önce başlıyor**  
   `finalize_signal()` sinyal bulunduğunda cooldown başlatıyor; sonradan executor/max-concurrent/guard reddi olsa dahi cooldown kalmış oluyor.

8. **Tek zaman dilimi**  
   Canlı/paper karar akışı yalnızca `MAIN_TIMEFRAME` (aktif 15m) kullanıyor. Live path’te HTF/MTF onay katmanı yok. `HTF_TIMEFRAMES` gibi alanlar backtest runtime config’inde yer alıyor, bu raporun kapsamındaki canlı karar yolunda kullanılmıyor.

9. **SMC öğelerinin kapsamı**  
   Kodda OB bölgeleri, equal high/low, likidite sweep, premium/discount zone gibi ayrı trade filtreleri yok. FVG yalnızca displacement kontrolünde kullanılıyor. kNN/Market Architecture katmanı karar dışı.

10. **Entry seviyesi buffer/tolerance dengesi**  
    Aktif `%0.05` buffer ve `%0.05` tolerance birbirini neredeyse nötrlüyor; sinyal entry’si kırılan seviyeye çok yakın. Displacement agresif entry’de buffer `%0.0375` olduğu için giriş kırılım yönünde hafifçe öne alınıyor. Canlı smart limit ise orderbook pasif tarafı ve sinyal entry’sinin daha iyisini seçiyor.

11. **`min_sl_distance_behavior=widen` aktif**  
    SL `%0.2`’den darsa stop genişletiliyor ve TP `tp_r` korunarak yeniden hesaplanıyor; ancak TP çıkışta kullanılmadığı için bu yeniden hesaplama yalnızca referans/rapor alanını etkiliyor.

---

## Sonuç

Uygulama; **SMC yapı kırılımı (MSS/BOS) + breakout kalite skoru + kırılan seviyeye pasif PostOnly limit girişi + event wick/ATR tabanlı stop + R bazlı kademeli kâr kilidi** üzerine kurulu, operasyonel güvenlik katmanları güçlü bir canlı işlem botudur. En kritik davranışsal noktalar:

- Aktif profilde **Internal MSS/BOS** işlem üretiyor.
- Giriş **momentum limit**; Fib pullback yok.
- Stop **event wick + ATR floor**.
- **TP hesaplanıyor ama canlı/paper’da çıkış tetikleyicisi olarak kullanılmıyor.**
- Çıkışlar **SL, fee-inclusive BE, pullback-triggered partial, 7 seviyeli R ratchet, 4R sonrası ATR trailing ve 1-2 bar içindeki breakout reclaim** üzerinden yönetiliyor.
- Runtime config kod varsayılanlarından önemli ölçüde farklılaştırılmış; bu nedenle strateji davranışını değerlendirirken varsayılanlar yerine aktif `.env` değerleri esas alınmalıdır.
