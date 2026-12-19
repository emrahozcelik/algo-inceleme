# Automaton SMC — BOS/MSS kırılım kalitesi, giriş ve stop tasarımı

[İncelenen depo: emrahozcelik/algo-inceleme · 68f0894](https://github.com/emrahozcelik/algo-inceleme/tree/68f0894b28489e9fb02e0d32f9d1b7b03a462594)

Bu belge iki soruyu birlikte ele alır: Hangi BOS/MSS olayları işlem araştırmasına değer? Bu olaylarda giriş ve stop nasıl seçilmeli? Örnek fiyatlar temsilidir. Depoda geçmiş işlem verisi ve backtest sonuçları bulunmadığından öneriler doğrulanmış performans sonuçları değil, sınanacak hipotezlerdir.

**İlk öneri:** Giriş ve stopu sabit tutarak önce kırılan seviyenin önemini ölç. Ardından aynı olaylarda kırılan seviyeye dönüşü, FVG girişini ve ilk düzeltme sonrası devam girişini karşılaştır. Fibonacci’yi başlangıçta emir fiyatı belirlemekten çok düzeltme derinliğini ölçmek için kullan.

## İçindekiler

1. [Mevcut sistem ve temel sorun](#1-mevcut-sistem-ve-temel-sorun)
2. [Kırılan seviyenin önemi](#2-kırılan-seviyenin-önemi)
3. [Kırılım sonrası devam](#3-kırılım-sonrası-devam)
4. [Giriş yöntemleri](#4-giriş-yöntemleri)
5. [Stop ve pozisyon büyüklüğü](#5-stop-ve-pozisyon-büyüklüğü)
6. [15 dakika yapı ve 5 dakika giriş](#6-15-dakika-yapı-ve-5-dakika-giriş)
7. [Araştırma ve karşılaştırma planı](#7-araştırma-ve-karşılaştırma-planı)
8. [Kod referansları](#8-kod-referansları)

## 1. Mevcut sistem ve temel sorun

Kırılım mumunun kalitesi ile kırılımın yapısal önemi aynı şey değildir. Büyük gövdeli bir mum, yatay bir aralığın içindeki küçük bir tepeyi kırabilir. Daha küçük bir mum ise önceki trendi taşıyan son önemli seviyenin ötesinde kapanabilir.

Üç soruyu ayrı ayrı yanıtlamak gerekir:

| Soru | İncelenecek bilgi | Ne zaman bilinir? |
|---|---|---|
| Neresi kırıldı? | Pivotun geçmişi, ana aralık, önceki tepe/dip | Kırılım kapanışında, yalnızca o ana kadar doğrulanmış yapılar için |
| Nasıl kırıldı? | Gövde, fitil, ATR, kapanış konumu | Kırılım mumu kapandığında |
| Sonrasında ne oldu? | Seviyeyi koruma, ilerleme, yeniden test, geri alma | İlgili sonraki mumlar kapandığında |

### Kodda görülen davranış

`breakout_validator.py` gövde oranını, mum aralığının ATR’ye oranını, seviyenin ötesindeki kapanış mesafesini, kapanış konumunu, karşı fitili ve yaklaşım gücünü değerlendiriyor. Doğrudan ret koşulları da var. Dengeli modda geçerli A sınıfı doğrudan giriş sürecine, B sonraki kapanış onayına, C limit ile yeniden teste yönleniyor. Doğrudan giriş süreci emrin kesin dolacağı anlamına gelmiyor.

`smc_analyzer.py` içindeki B onayında `follow_through_score` hesaplanıp kaydediliyor. İncelenen onay adımında ret kararını bu skor değil, `held` belirliyor: long için kapanış kırılan seviyenin üstünde, short için altında kalmalı. Bu kontrol, kırılım mumunun kapanışının veya ekstremumunun aşılmasını gerektirmiyor.

`entry_pricing.py` kırılan seviyeden bir giriş fiyat sınırı türetiyor. Stop çözümünde event mumunun fitili ve gerçek giriş fiyatına göre ATR tabanlı minimum mesafe kullanılıyor. `trade_planner.py` stopu planlanan emir fiyatı üzerinden çözüp miktarı borsa adımına göre yuvarlıyor.

### Raporda belirtilen profil

| Parametre | Bildirilen değer |
|---|---|
| Ana periyot | 15 dakika |
| Sinyaller | Internal MSS ve Internal BOS açık, Swing sinyalleri kapalı |
| Kırılım doğrulama | Balanced |
| Giriş | PostOnly limit; A/B/C bekleme süreleri 6/3/2 bar |
| Minimum stop | %0,2; dar stopu genişlet |
| İşlem başına risk | 3 USD |
| Başa baş / ATR takip | 1R / 4R sonrası 2,2 × ATR |
| Kırılım geri alımı | İlk iki takip barı; giriş barı muaf |

Bunlar rapordaki profil değerleridir. Aktif `.env` depoda bulunmadığı için güncel canlı ayarlar bağımsız olarak doğrulanmadı.

## 2. Kırılan seviyenin önemi

### 2.1. Protected High / Protected Low

Temel fikir, pivotu yalnızca oluştuğu mumla değil, ardından ürettiği yapısal sonuçla tanımlamaktır. Aşağıdaki tanım araştırma için önerilen işlem kuralıdır; tek evrensel SMC tanımı değildir.

**Yükseliş örneği:**

1. Önceden doğrulanmış anlamlı tepe 102 olsun.
2. Düzeltmede 100 seviyesinde bir dip doğrulansın.
3. Bu dipten başlayan hareket 102 üzerinde kapansın ve 108’e ulaşsın.
4. 100 dibi, önceki tepenin aşıldığı kapanıştan itibaren korunan dip adayıdır.
5. Sonraki küçük diplerin kırılmasını, 100 altındaki kapanıştan ayrı sınıflandır. İkincisi bearish Protected MSS adayıdır.

Düşüşte simetriğini uygula: Önceki anlamlı dibin altında kapanış üreten hareketin kaynak tepesi korunan tepe adayıdır. Bu tepenin üzerinde kapanış bullish Protected MSS adayıdır.

| Aynı fiyattaki iki dip | Dip A | Dip B |
|---|---:|---:|
| Dip | 100 | 100 |
| Önceki anlamlı tepe | 102 | 102 |
| Sonraki hareketin tepesi | 101 | 108 |
| 102 üzerinde kapanış | Hayır | Evet |
| Rol | Lokal dip | Korunan dip adayı |

**Uygulama ayrıntısı:** Birden fazla kaynak pivot varsa seçim kuralını önceden sabitle. Örneğin önceki anlamlı tepenin oluşumu ile kırılım kapanışı arasındaki doğrulanmış en düşük dibi seç; eşitlikte sonuncuyu kullan. Uygun pivot yoksa etiketi boş bırak. Kırılımdan sonra doğrulanan pivotu geriye dönük olarak o anda biliniyormuş gibi kullanma. Pivotun oluşma ve doğrulanma zamanlarını ayrı sakla.

Önerilen kayıt alanları: `pivot_id`, `pivot_time`, `confirmed_at`, `protected_at`, `created_new_high`, `created_new_low`, `caused_bos`, `is_protected`, `expansion_distance`, `bars_to_expansion`, `parent_structure`.

### 2.2. Structural Expansion: Yeni fiyat alanı açıldı mı?

Bir internal tepenin kırılması her zaman ana fiyat aralığının aşıldığı anlamına gelmez. Örneğin 95–105 arasındaki bir piyasada 101 üzerindeki kapanış lokal BOS olabilir. 105’in üzerinde kapanmak ise aynı referans aralığına göre genişlemedir.

| Etiket | Anlamı |
|---|---|
| Internal BOS | Lokal pivot aşıldı. |
| Range BOS | Lokal kırılım daha büyük aralığın içinde kaldı. |
| Expansion BOS | Kapanış, olaydan önce bilinen anlamlı dış sınırı aştı. |
| Continuation BOS | Mevcut trend yönünde yeni yapısal ekstremum üretildi. |
| Failed Expansion | Sınır aşıldıktan sonra tanımlı süre içinde eski aralığa dönüldü. |

Etiketler aynı ekseni ölçmez; bir BOS hem trend devamı hem genişleme olabilir. `Failed Expansion` ise ancak dönüş görüldüğünde bilinir. Ana yapıyı, Swing sinyallerini işleme açmadan da Internal sinyallere bağlam vermek için izleyebilirsin.

### 2.3. Başarısız genişleme ve sweep sonrası MSS

Örnek bearish sıra: Fiyat önceki tepeyi aşar, üzerinde kalamaz, eski aralığa döner ve son yükselişi üreten korunan dibi kırar. Bunu sıradan bearish MSS’den ayrı kaydet. Yalnızca fitil aşımıyla gerçekleşen dönüşü, önce dışarıda kapanıp daha sonra aralığa dönen hareketten ayır. Mum verisi tek başına piyasa katılımcılarının niyetini göstermez.

### 2.4. Yönsel verimlilik

Kaufman Efficiency Ratio benzeri bir ölçüm, net hareketi fiyatın katettiği toplam yola böler:

`ER = |C[t] − C[t−n]| / toplam(|C[i] − C[i−1]|)`

| Kapanış dizisi | Net mesafe | Toplam yol | ER |
|---|---:|---:|---:|
| 100 → 101 → 102 → 103 → 104 → 105 | 5 | 5 | 1,00 |
| 100 → 103 → 99 → 104 → 101 → 105 | 5 | 19 | 0,26 |

Toplam yol sıfırsa oranı tanımsız kaydet. ER yönü değil, yolun verimliliğini ölçer. Hareketin sonunda da yüksek olabilir. Önceki trend bacağı, kırılıma yaklaşım ve kırılım sonrası hareket için ayrı hesapla. Sonuncuyu olay anında filtre olarak kullanma.

## 3. Kırılım sonrası devam

Örnek long: kırılan seviye **100**, kırılım kapanışı **101**, kırılım tepesi **101,50**.

| Sonraki kapanış | Mevcut seviye kontrolü | Önerilen yorum |
|---:|---|---|
| 99,80 | Ret | Seviye geri alındı. |
| 100,10 | Geçer | Kazanımın büyük kısmı geri verildi. |
| 100,80 | Geçer | Seviye korundu, kapanıştan kapanışa ilerleme yok. |
| 101,20 | Geçer | İlerleme var, tepe üzerinde kapanış yok. |
| 101,70 | Geçer | Kırılım tepesi üzerinde kapanış var. |
| 102,50 | Geçer | Tepe ötesinde daha fazla mesafe alındı. |

Long için `L` kırılan seviye, `C0` olay kapanışı, `H0` olay tepesi ve `C1` takip kapanışı olsun:

- `C1 ≤ L`: seviye korunmadı.
- `L < C1 ≤ C0`: seviye korundu, ilerleme yok.
- `C0 < C1 ≤ H0`: yönsel ilerleme var.
- `C1 > H0`: tepe üzerinde kapanış var.

Short için eşitsizlikler tersine çevrilir ve olay tepesi yerine olay dibi kullanılır. Yeniden test ve devam, temas ile devamın sırasını gerektirdiğinden ayrı bir alan olarak tutulmalı. Tek bir kapanıştan bu sıra çıkarılamaz.

### BOS ve MSS neden ayrı incelenmeli?

| Soru | BOS | MSS |
|---|---|---|
| Beklenti | Mevcut trendin devamı | Önceki yapının değişmesi |
| Öncelikli referans | Önceki anlamlı ekstremum | Trendi devam ettiren korunan pivot |
| Aranan kanıt | Yeni fiyat alanı ve devam | Eski yapının bozulması, yeni yönde yapı kurulması |
| Başlıca hata | Trendin sonunda giriş | Lokal düzeltmeyi dönüş sanmak |

MSS için daha geç bir alternatif: Düşüş trendi → bullish MSS → ilk yüksek dip → bullish BOS → giriş değerlendirmesi. Daha fazla onay, daha iyi fiyat anlamına gelmez. Bekleme süresi, kaçan hareketler ve emir dolumları birlikte ölçülmeli.

## 4. Giriş yöntemleri

| Yöntem | Giriş fikri | Başlıca maliyet veya risk |
|---|---|---|
| Kırılım kapanışı | Kapanıştan sonra ilk uygulanabilir fiyat | Fiyatı kovalamak, kayma |
| Break & Retest | Kırılan anlamlı seviyeye ilk dönüş | Fiyat geri dönmeyebilir |
| FVG | Hızlı yönsel hareketin bıraktığı bölgeye dönüş | Bölge geç kesinleşebilir veya hiç oluşmayabilir |
| Fibonacci | İmpulsun belirli oranda geri alınması | Sonuç referans noktalarına bağlı |
| Order Block | Hareketi başlatan bölgeye dönüş | Kaynak mumun seçimi belirsiz olabilir |
| İlk düzeltme | Düzeltme sonrası yönün yeniden doğrulanması | Geç giriş ve daha düşük dolum oranı |
| Alt periyot onayı | 5 dakikalık lokal yapı kırılımı | Daha fazla gürültü ve işlem maliyeti |

### 4.1. Kırılan seviyenin yeniden testi

İlk karşılaştırma için en basit aday: Protected MSS veya Expansion BOS kesinleşince kırılan seviyeye ilk dönüşü izle. İki farklı kuralı birbirine karıştırma:

- **Pasif giriş:** Onaydan sonra seviyeye PostOnly limit bırak. Temas, dolum garantisi değildir.
- **Onaylı retest:** Önce seviyenin test edilmesini ve yön lehine kapanışı bekle. Emri ancak bunun ardından gönder. Daha önceki temas fiyatından dolum yazma.

Long için ana fikir, eski direncin destek olarak korunmasıdır. Short için eski desteğin direnç olarak korunması beklenir. Bekleme sınırını ve emir dolmadan yapı bozulursa iptal kuralını önceden belirle.

### 4.2. FVG: Hareketin bıraktığı fiyat aralığı

Üç kapanmış mum için standart tanım:

- Bullish FVG: `Low[i] > High[i−2]`. Bölge: `High[i−2]` ile `Low[i]` arası.
- Bearish FVG: `High[i] < Low[i−2]`. Bölge: `High[i]` ile `Low[i−2]` arası.
- Orta nokta: `(alt sınır + üst sınır) / 2`.

Örnek: Kırılan tepe 101,00; impuls başlangıcı 99,80; karar anında bilinen tepe 104,00; bullish FVG 101,50–102,50 olsun.

| Giriş adayı | Fiyat |
|---|---:|
| FVG üst sınırı | 102,50 |
| FVG orta noktası | 102,00 |
| FVG alt sınırı | 101,50 |
| Kırılan seviye | 101,00 |
| İmpulsun %50 geri çekilmesi | 101,90 |

FVG orta noktası ile impulsun %50’si farklı referanslardan hesaplanır. Yakın olmaları bağımsız iki kanıt değildir.

**Zamanlama:** BOS ikinci mumda 10.15’te kesinleşirse 15 dakikalık üçüncü mum 10.30’da kapanır. Bu tanımla FVG’ye dayalı ilk emir 10.30’dan sonra mümkündür. Önceki teması dolum saymak gelecek bilgisi kullanmaktır.

Yalnızca ilgili kırılım hareketine ait, doğrulanmış ve tamamen doldurulmamış bölgeleri değerlendir. Birden fazla bölge varsa seçim sırasını baştan tanımla. FVG oluşmayan olayları veri setinden çıkarma; o model için giriş fırsatı oluşmadığını kaydet.

### 4.3. Fibonacci: Önce ölçüm, sonra emir kuralı

Long için `A` impuls başlangıcı, `B` karar anında bilinen tepe, `P` düzeltme fiyatı olsun. Geri çekilme oranı `(B − P) / (B − A)` olur. Short için `A` başlangıç tepesi, `B` dip olmak üzere oran `(P − B) / (A − B)` olur. Sıfır genişlikte oran hesaplanmaz.

| 100 → 110 impulsunda geri çekilme | Fiyat |
|---|---:|
| %23,6 | 107,64 |
| %38,2 | 106,18 |
| %50 | 105,00 |
| %61,8 | 103,82 |
| %70,5 | 102,95 |
| %78,6 | 102,14 |

Araştırmada düzeltmeleri %0–25, %25–40, %40–60, %60–80, %80–100 ve %100 üzeri olarak gruplayabilirsin. Başlangıcı 98, 101 veya 105 seçmek aynı 110 tepesi için farklı emir fiyatları üretir. Kaynak pivotu ve ölçümün ne zaman sabitleneceğini önceden belirle. Sonradan oluşan nihai tepeyi geçmişteki giriş için kullanma.

### 4.4. İlk düzeltme sonrası devam

1. Anlamlı BOS/MSS kapanışta kesinleşir.
2. Fiyat kırılım yönünde ilerler ve ilk düzeltmeye girer.
3. Ana yapının geçersizleşip geçersizleşmediği izlenir.
4. Long için düzeltmedeki son doğrulanmış lokal tepenin üzerinde kapanış, short için lokal dibin altında kapanış beklenir.
5. Onaydan sonra ilk uygulanabilir fiyat veya ayrı bir modelde ilk uygun limit dönüşü değerlendirilir.
6. Stop, onay anına kadar görülen düzeltme ekstremumunun ötesine yerleştirilir.

Bu yöntemde giriş ve stop aynı fiyat davranışına dayanır. Bedeli, düzeltmesiz devam eden hareketleri kaçırma ihtimalidir.

## 5. Stop ve pozisyon büyüklüğü

Önce hangi fiyatın işlem gerekçesini geçersiz kıldığını belirle. Ardından parasal risk bütçesine göre miktarı hesapla. Sırf daha büyük pozisyon açmak için stopu yapının içine çekme.

| Stop referansı | Sınanan işlem fikri | Sınırlama |
|---|---|---|
| Olay mumunun fitili | Kırılım momentumu korunmalı | Mum geometrisine duyarlı |
| Korunan pivot | Ana trend yapısı korunmalı | Çok uzak kalabilir |
| İmpuls başlangıcı | Kırılımı başlatan hareket bozulmamalı | Referans seçimi gerekir |
| FVG karşı sınırı | Bölgeden doğrudan tepki bekleniyor | Bölge aşılırken ana yapı korunabilir |
| Doğrulanmış düzeltme ekstremumu | İlk düzeltme sonrası devam bekleniyor | Onay gecikmesi ve lokal gürültü |
| ATR toleransı | Olağan oynaklık için mesafe bırakılmalı | Tek başına yapısal geçersizlik tanımlamaz |

### Fitil stopu neden bütün çıkışları etkiliyor?

Giriş 100, ATR 1 olsun. İki long kırılım da 100,70’te kapanıyor. Birinin dibi 99,70, diğerinin 98,30. Basitleştirilmiş 0,35 ATR minimumuyla stop mesafeleri yaklaşık %0,35 ve %1,70 olur. İkinci işlem %1,2 maksimum stop politikası uygulanıyorsa elenebilir.

Fiyat 102’ye ulaştığında, komisyon öncesinde aynı hareketin R karşılığı şöyledir:

| Giriş | Stop | Başlangıç riski / birim | Ulaşılan R |
|---:|---:|---:|---:|
| 100 | 99,75 | 0,25 | 8R |
| 100 | 99,50 | 0,50 | 4R |
| 100 | 99,00 | 1,00 | 2R |
| 100 | 98,00 | 2,00 | 1R |

Sonuç olarak stop değişince başa baş, kısmi kâr, R kademeleri ve ATR takip tetiklerinin fiyat karşılıkları da değişir. Bu yüzden önce olay kalitesini ATR gibi sabit bir referansla, sonra işlemi R ve net parasal sonuçla değerlendir.

### İki ayrı çıkış kuralı

- **Erken çıkış:** Kırılan seviyenin tersinde anlamlı kapanış, tanımlı sürede ilerleyememe veya ters lokal yapı gibi önceden tarif edilmiş bir koşul. Mevcut `breakout reclaim exit` bunun bir örneğidir.
- **Koruyucu stop:** Borsaya iletilen, yapısal veya lokal geçersizlik seviyesinin ötesindeki gerçek stop. Erken çıkış bunun yerine geçmez.

Örnek long: giriş 100, erken değerlendirme seviyesi 99,75, koruyucu stop 99,20. Miktar 0,25 değil, 0,80 birim fiyat riski üzerinden hesaplanır. Lineer sözleşmede yaklaşık miktar, risk bütçesinin birim başına stop mesafesi ve tahmini işlem maliyetleri toplamına bölünmesiyle bulunur. Borsa adımı, minimum tutar, pozisyon sınırı ve yuvarlama sonrası risk tekrar kontrol edilir. Kayma nedeniyle gerçekleşen zarar bütçeyi aşabilir.

Yapısal stop izin verilen maksimum mesafeyi aşıyorsa ilk testte işlemi atla ve nedeni kaydet. Daha yakın bir lokal stop kullanmak istiyorsan bunu ayrı giriş gerekçesine sahip ayrı bir model olarak değerlendir.

## 6. 15 dakika yapı ve 5 dakika giriş

Bu, mevcut 15 dakikalık sisteme karşı sınanacak bir alternatiftir. Alt zaman diliminin daha iyi sonuç verdiği varsayılmaz.

| Görev | 15 dakika | 5 dakika |
|---|---|---|
| Yön ve ana aralık | Protected MSS / Expansion BOS | — |
| Giriş bölgesi | Kırılan seviye veya kesinleşmiş FVG | Temas ve düzeltme |
| Tetikleyici | Ana yapı hâlâ geçerli mi? | Lokal devam kapanışı |
| Geçersizlik | Ana işlem fikri | Tek giriş denemesi |

**Long örneği:** 15 dakikada 100 seviyesindeki korunan tepe kırılıyor. Fiyat 101,50’ye çıkıyor. Ardından 5 dakikada 100,10’a geri çekiliyor ve son doğrulanmış lokal tepe 100,60 üzerinde kapanıyor. Bu kapanıştan sonra yeni bir giriş değerlendirilebilir. Lokal stop 100,10 altına önceden tanımlanmış toleransla konur. Lokal stopun çalışması 15 dakikalık trendin mutlaka bozulduğu anlamına gelmez.

15 dakikalık onaydan önce kapanan 5 dakikalık mumları sonradan giriş fırsatı sayma. Aynı olayda kaç giriş denemesine izin verildiğini ve sinyalin ne zaman sona erdiğini önceden tanımla.

| Karar | Expansion BOS | Protected MSS |
|---|---|---|
| Temel beklenti | Trend devamı | Yeni yapının kurulması |
| İlk giriş adayı | İlk sığ düzeltme veya seviye testi | Korunan seviyenin testi veya ilk yeni yön BOS’u |
| İkinci aday | Kırılım hareketinin FVG’si | Dönüş hareketinin FVG’si |
| Stop adayı | İlk doğrulanmış düzeltme ekstremumu | Dönüşün kaynak ekstremumu veya doğrulanmış lokal pivot |

## 7. Araştırma ve karşılaştırma planı

### Aşama 1 — Giriş ve stopu değiştirmeden olay kalitesini ölç

Her BOS/MSS olayını, işlem açılmasa bile kaydet. Olay anındaki özelliklerle sonradan hesaplanan sonuçları ayrı tut. İlk deneyde mevcut sınıflandırmayı değiştirmeden `protected`, `expansion`, `range`, `sweep` ve `follow_through` alanlarını ekle. Tek bir toplam puana hemen geçme.

Olay kapanışından itibaren 1, 2, 4, 8, 12 ve 24 bar için ölç:

| Metrik | Yanıtladığı soru |
|---|---|
| MFE / ATR | Fiyat en fazla ne kadar lehe gitti? |
| MAE / ATR | Fiyat en fazla ne kadar aleyhe gitti? |
| Yönsel getiri | Ufuk sonunda fiyat hangi yönde ve ne kadar ilerledi? |
| Reclaim oranı | Kırılan seviye hangi sıklıkla geri alındı? |
| HH/LL devam oranı | Yeni anlamlı ekstremum oluştu mu? |
| Genişlemeye kadar süre | Devam kaç bar sonra geldi? |
| İlk ulaşım sırası | Önce lehte mi aleyhte mi eşik görüldü? |
| Retest oranı | Fiyat beklenen giriş bölgesine döndü mü? |

Olay çalışmasında referans olay kapanışı ve o anda bilinen ATR olsun. Takip ölçümünü bir sonraki mumdan başlat. İşlem çalışmasında referans gerçekçi dolum zamanı ve fiyatıdır. Bir mum içinde hem hedef hem stop görülüyor ve sıra bilinmiyorsa düşük periyot verisi kullan veya sonucu belirsiz işaretleyip muhafazakâr senaryoyu da raporla.

### Aşama 2 — Doğal geri çekilme profilini çıkar

Örnek araştırma sorusu: **İlk 8 bar içinde 2 ATR lehte hareket eden olaylar, bu eşiğe ilk ulaşmadan önce ne kadar geri çekildi?** Bu sayılar örnek araştırma parametreleridir, canlı filtre önerisi değildir.

Başarılı olayların düzeltme dağılımı tek başına yeterli değildir. Aynı derinliğe dönen fakat devam etmeyen olayları da say. Her giriş bölgesi için şunları birlikte raporla:

1. Tüm uygun olayların ne kadarı bölgeye döndü?
2. Dönenlerin ne kadarı temastan **sonra** devam etti?
3. Bölgeye dönmeden devam eden kaç olay kaçırıldı?
4. Emir gerçekten gönderilebildi mi ve gerçekçi olarak doldu mu?

### Aşama 3 — Dört modeli karşılaştır

| Model | Giriş | Stop |
|---|---|---|
| M0 — Mevcut | Mevcut PostOnly planı | Olay fitili + ATR minimumu |
| M1 — Yapısal | Korunan veya genişleme seviyesine dönüş | Yapısal impuls başlangıcı |
| M2 — FVG | Kesinleşmiş FVG’nin orta noktası | Aynı impuls başlangıcı |
| M3 — Devam | İlk düzeltme sonrası 5 dakika onayı | Düzeltme ekstremumu |

Bu tablo model paketlerini karşılaştırır. Farkı yalnızca girişe veya stopa bağlamak için ikinci turda tek değişkeni değiştir: aynı stopla farklı girişler, aynı girişle farklı stoplar. Gerekli referansı henüz oluşmamış bir stopu geçmişe taşıma.

### Aşama 4 — İşlem sonucunu gerçekçi ölç

- Aynı olay havuzu, semboller, zaman aralığı, risk bütçesi, eşzamanlı pozisyon sınırı ve çıkış kurallarını kullan.
- Komisyon, spread, kayma, uygun olduğunda fonlama, PostOnly retleri, kısmi dolum ve zaman aşımını hesaba kat. OHLC teması tek başına emir dolumunu kanıtlamaz.
- İşlem başına net beklentinin yanı sıra **olay başına net beklentiyi** hesapla: toplam net sonuç / ortak uygun olay sayısı. İşlem açılmayan olaylar bu paydada kalır.
- Dolum oranını, kaçan genişlemeleri, komisyonun başlangıç riskine oranını, maksimum düşüşü ve stop sonrası devam sıklığını raporla.
- Stop sonrası devamı ölçerken devam eşiğini ve süreyi deneye başlamadan belirle. Örneğin stop sonrası kalan gözlem süresinde olay kapanışına göre 2 ATR lehte eşik görülmesi.
- Sonuçları BOS/MSS, long/short, sembol ve dönem bazında ayır. Örnek sayısını göster. Kuralları eski dönemde seç, sonraki dokunulmamış dönemde test et. Birbiriyle örtüşen olayların bağımsız olmayabileceğini dikkate al.

### Sonuç tablosu şablonu

| Grup | Olay | Dolum | 8 bar MFE/ATR | 8 bar MAE/ATR | Reclaim | Net sonuç/olay | Maks. düşüş |
|---|---:|---:|---:|---:|---:|---:|---:|
| Tüm Internal BOS | — | — | — | — | — | — | — |
| Expansion BOS | — | — | — | — | — | — | — |
| Range BOS | — | — | — | — | — | — | — |
| Tüm Internal MSS | — | — | — | — | — | — | — |
| Protected MSS | — | — | — | — | — | — | — |
| Sweep sonrası MSS | — | — | — | — | — | — | — |

**Karar sırası:** Önce hangi seviyelerin kırılmasının anlamlı olduğunu belirle. Sonra giriş yöntemini, en son stop ve R bazlı çıkışların birlikte nasıl davrandığını ölç. FVG veya Fibonacci ancak daha basit seviye testine kıyasla maliyetlerden sonra ve dönem dışında tutarlı fayda sağlıyorsa eklenmeli.

## 8. Kod referansları

- [README — inceleme kapsamı ve eksik bileşenler](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/README.md)
- [İnceleme raporu — özellikle bölüm 9, profil ve varsayılanlar](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/INCELEME_RAPORU.md)
- [Kırılım skoru ve giriş sınıfları](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/breakout_validator.py#L259-L328)
- [Bekleyen kırılımın onay kararı](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/smc_analyzer.py#L1550-L1605)
- [Follow-through skoru](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/smc_analyzer.py#L3196-L3246)
- [Giriş fiyat sınırı](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/entry_pricing.py) · [Stop ve ATR yardımcıları](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/utils.py)
- [Emir planı ve miktar hesabı](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/trade_planner.py#L59-L123)
- [Kırılım geri alımında çıkış](https://github.com/emrahozcelik/algo-inceleme/blob/68f0894b28489e9fb02e0d32f9d1b7b03a462594/stats_tracker.py#L1757-L1810)
