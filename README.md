# Algo İnceleme — Automaton SMC/MSS-BOS Botu

Bu repo, canlı/paper çalışma yolundaki işlem stratejisi ve mekanizmalarının dış incelemesi için hazırlanmıştır.

Kapsam:

- MSS/BOS piyasa yapısı tespiti ve pivot algoritması
- Breakout kalite skoru ve giriş modu sınıflandırması
- Entry fiyatı, PostOnly LIMIT emir ve pending fill/timeout davranışı
- Stop yapısı (event wick + ATR floor + min/max SL politikaları)
- Risk/pozisyon büyüklüğü ve preflight güvenlik kapıları
- Çıkışlar: SL, fee-inclusive BE, pullback tetikli partial kâr, 7 seviyeli R ratchet, ATR trailing, breakout reclaim exit, maker-exit
- Uygulama akışı, cooldown/gate mekanizmaları ve borsa uzlaştırması

**Dahil edilmeyenler:** backtest ve ilgili modüller, testler, loglar, stats/CSV/JSON çıktıları, veri cache/SQLite, `.env` ve kimlik bilgileri, Telegram/raporlama/docker dosyaları, `market_architecture`/kNN araştırma iskeleti, private WS recorder ve diğer ilgisiz destek dosyaları.

> Snapshot kaynağı: `Automaton_Algo` çalışma ağacı, 2026-12-19. Aktif `.env` dosyası repoya dahil edilmemiştir; güvenli, secret içermeyen aktif konfigürasyon özeti `INCELEME_RAPORU.md` içinde yer alır.

## İnceleme Raporu

Kapsamlı analiz: [`INCELEME_RAPORU.md`](./INCELEME_RAPORU.md)  
Dış inceleme notu (kırılım kalitesi vs kırılım mumu kalitesi, Protected High/Low, Structural Expansion, follow-through, Price Efficiency, MSS/BOS ayrımı): [`docs/dis-inceleme-kirilim-kalitesi-ve-yapi.md`](./docs/dis-inceleme-kirilim-kalitesi-ve-yapi.md)

## Dosya Haritası

| Dosya | Sorumluluk |
|---|---|
| `smc_analyzer.py` | LuxAlgo tarzı SMC motoru: pivotlar, trend state, MSS/BOS tespiti, displacement, breakout doğrulaması, momentum sinyal üretimi |
| `breakout_validator.py` | Kırılım mumu kalite skoru, A/B/C/F sınıfları, entry modu (`immediate`, `confirm_next_close`, `limit_retest`, `skip`) |
| `entry_pricing.py` | Kırılan seviyeye göre entry cap fiyat formülü |
| `execution_policy.py` | Min SL mesafe davranışı (`skip`/`widen`) ve breakout reclaim marjı |
| `utils.py` | ATR hesabı, MSS stop çözümleme (wick + ATR floor), R ratchet seviyeleri, timeframe yardımcıları |
| `schemas.py` | Sinyal, config ve tracked position veri sözleşmeleri |
| `config_provider.py` | ENV tabanlı SSoT config üretimi ve canlı config validasyonu |
| `signal_mapper.py` | `SMCSignalModel` → `FinalSignalModel` dönüşümü |
| `signal_compat.py` | Legacy sinyal alanı uyumluluğu |
| `signal_gate.py` | Aktif sinyal, cooldown, duplicate pattern, max concurrent kapıları |
| `risk_service.py` | Risk USD, qty, notional cap hesabı |
| `trade_planner.py` | Fiyat/stop/qty/exchange kurallarını `OrderPlan` sözleşmesine çevirir |
| `order_contracts.py` | `RiskSizingResult`, `OrderPlan`, preflight context ve guard karar sözleşmeleri |
| `order_lifecycle_service.py` | PostOnly reject sonrası pasif fiyatlı retry kararı |
| `live_execution_guard.py` | Canlı emir öncesi son güvenlik kapısı |
| `trade_executor.py` | Emir yürütme, SL güncelleme, BE, partial kâr, R ratchet, ATR trailing, maker-exit yönetimi |
| `stats_tracker.py` | Sinyal/pozisyon yaşam döngüsü, pending fill/timeout, SL/BE/reclaim değerlendirmesi, kalıcılık |
| `exchange_state_reconciler.py` | Borsa pozisyonları ile iç state uzlaştırması ve fail-closed güvenlik |
| `main.py` | Canlı/paper orkestrasyon: tarama döngüsü, analiz, sinyal kapıları, pozisyon yönetimi |
| `bybit_client.py` | Bybit V5 emir, SL, maker-exit, kaldıraç ve pozisyon API katmanı |
| `data_loader.py` | Kapanmış mum verisi ve close-gated cache davranışı |
| `trade_outcome.py` | R değerine göre WIN/LOSS/BE sınıflandırması |
| `docs/architecture-map.md` | Aktif karar akışı ve modül sahiplik sınırları |
| `docs/luxalgo-smc.txt` | Referans LuxAlgo SMC Pine Script çıktısı |
| `docs/refactor-breakout-quality-plan.md` | Breakout quality refactor kapsam notu |
| `docs/dis-inceleme-kirilim-kalitesi-ve-yapi.md` | Dış inceleme notu: kırılım kalitesi vs kırılım mumu kalitesi, Protected High/Low, Structural Expansion, follow-through sınıfları, Price Efficiency, MSS/BOS ayrımı |
| `analyze-algorithm-repository/` | Dış inceleme için indirilen statik React/Vite analiz uygulaması (kaynak dosyalar) |

## İnceleme Odak Soruları

1. **MSS/BOS tespiti:** Leg-based pivot, çift katman (Internal L=5 / Swing L=50), `close` breakout ve crossover cache mantığı doğru ve lookahead’siz mi? Internal/Swing seviye kapısı ve event dedup mantığı sağlam mı?
2. **Breakout kalite skoru:** Ağırlıklar ve direkt ret eşikleri mantıklı mı? A/B/C sınıflarının `immediate` / `confirm_next_close` / `limit_retest` davranışı ve timeout farkları tutarlı mı?
3. **Giriş mekanizması:** Kırılan seviyeye yakın LIMIT + PostOnly yaklaşımı, displacement agresif entry, orderbook pasif tarafına 1 tick yaklaşma ve `min(market, signal)` / `max(market, signal)` seçimi doğru mu? Pending fill/timeout ve tolerance sezgileri sağlam mı?
4. **Stop yapısı:** Event wick anchor + ATR floor (`ATR×0.35`, range cap `×2.0`) tasarımı, min SL widen (`%0.2`) ve max stop mesafesi (`%1.2`) sınırları mantıklı mı? Stop entry fiyatına göre yeniden çözümlenirken tutarlılık korunuyor mu?
5. **Çıkışlar:** Fee-inclusive BE (`1.0R`), BE sonrası `1.0R` peak → `0.5R` pullback’te %50 partial, 7 seviyeli R ratchet, `4R` sonrası ATR trailing (`2.2×ATR`) ve `1-2` bar içindeki breakout reclaim exit birlikte nasıl davranır? Çakışma/öncelik riskleri nelerdir?
6. **TP’nin kullanılmaması:** `SMC_TP_R=1.5` hesaplanıp raporlanmasına rağmen borsaya TP emri gitmemesi ve TP kontrolünün olmaması stratejik olarak savunulabilir mi?
7. **Aktif profil:** Internal MSS+BOS açık, Swing kapalı; `BE=1.0R`, `TP_R=1.5` (referans), `MAX_CONCURRENT=3`, `LEVERAGE=20`, sabit `3 USD` risk, `MIN_SL_DISTANCE_BEHAVIOR=widen` kombinasyonu risk/ödül açısından nasıl değerlendirilir?

## Not

Bu repo salt inceleme amaçlıdır. Dosyalar çalışan botun kaynak snapshot’ıdır; çalıştırmak için gerekli tüm bağımlılıklar, ortam dosyaları ve destek modülleri kapsam dışı bırakılmıştır.
