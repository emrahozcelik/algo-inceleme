# Kırılım Kalitesi ve Market Structure Event Niteliği — Dış İnceleme Notu

Sen şu anda kırılımın kalitesini, büyük ölçüde kırılımı gerçekleştiren mumun özelliklerinden tahmin etmeye çalışıyorsun. Oysa kırılımın kalitesi ile kırılım mumunun kalitesi aynı şey değil.

Çok güçlü bir kırılım mumu başarısız bir breakout üretebilir. Nispeten zayıf bir kırılım mumu ise 10R devam edecek bir hareketin başlangıcı olabilir.

Ben olsam bu problemi çözmek için bir süreliğine entry ve stop mekanizmalarına dokunmayı bırakır, doğrudan market structure event'lerinin niteliğine odaklanırdım.

## 1. Mevcut sistemindeki temel problem

Senin breakout_validator.py dosyandaki puanlama sistemi ağırlıklı olarak şunları ölçüyor:

| Özellik | Ölçmeye çalıştığı şey |
|---|---|
| Body Ratio | Mum gövdesinin gücü |
| Range / ATR | Mumun volatiliteye göre büyüklüğü |
| Close Beyond ATR | Kırılan seviyenin ne kadar aşıldığı |
| Close Location | Kapanışın mum içerisindeki konumu |
| Opposite Wick | Ters yöndeki satış/alım baskısı |
| Approach Strength | Kırılıma yaklaşım gücü |

Bunlar yanlış metrikler değil. Ancak ağırlıklı olarak kırılım anındaki fiyat davranışını ölçüyorlar.

Şu soruların cevabını ise yeterince vermiyorlar:

- Kırılan pivot gerçekten önemli bir pivot mu?
- Bu pivot daha önce yeni bir tepe veya dip oluşmasına neden olmuş mu?
- Kırılan seviye trendin devamlılığını sağlayan bir seviye mi?
- Fiyat bir konsolidasyon içerisindeki önemsiz yapıyı mı kırıyor?
- Kırılım yeni bir fiyat alanı mı açıyor?
- Kırılımdan sonra piyasa yeni fiyatları kabul ediyor mu?
- Kırılımı gerçekleştiren taraf fiyatı ilerletmeye devam edebiliyor mu?

Bence asıl araştırma alanımız bunlar olmalı.

## 2. Birinci yöntem: Protected High / Protected Low

Senin bahsettiğin yeni yüksek veya yeni düşük yaptırmış seviye fikri, benim de ilk araştıracağım yöntem olurdu.

SMC içerisinde buna yakın kavramlar:

- Protected High
- Protected Low
- Strong High / Strong Low
- Structural High / Structural Low
- Inducement
- Internal ve External Structure

Her pivot aynı yapısal öneme sahip değildir.
Örnek: Yükseliş trendi

```text
                                      HH3
                                       ●
                                      / \
                       HH2           /   \
                        ●           /     \
                       / \         /       \
          HH1         /   \       /         \
           ●         /     \     /           \
          / \       /       ● HL2             \
         /   \     /        ────────────────────✕ MSS
        /     ● HL1
       /
      ●
```

Burada HL2 neden önemli?

Çünkü HL2'den başlayan hareket, önceki HH2 seviyesini kırarak HH3'ü oluşturdu.

Başka bir ifadeyle:

HL2, piyasanın yeni bir yüksek yapmasını sağlayan son yapısal dip.

Dolayısıyla HL2'nin aşağı kırılmasıyla, aradaki herhangi bir küçük pivotun aşağı kırılması aynı anlamı taşımamalı.

Mevcut yaklaşım ile önerdiğim yaklaşım:

| Event | Yapısal anlamı |
|---|---|
| Sıradan internal pivot kırılımı | Lokal fiyat hareketi |
| Yeni yüksek yaptıramamış dip kırılımı | Zayıf yapısal bilgi |
| Yeni yüksek yaptırmış dip kırılımı | Önceki yükseliş yapısının bozulması |
| Yeni düşük yaptırmış tepe kırılımı | Önceki düşüş yapısının bozulması |
| Ana trend ekstremumunun kırılımı | Potansiyel yapısal genişleme |

Özellikle MSS tarafında bu ayrımın çok değerli olabileceğini düşünüyorum.

Algoritmik olarak nasıl çalışır?

Bullish yapı için:

1. Bir pivot high oluşur.
2. Fiyat geri çekilir.
3. Bir pivot low oluşur.
4. Fiyat önceki pivot high üzerinde kapanış yapar.
5. Bu hareketi başlatan dip, Protected Low olarak işaretlenir.
6. Sonraki küçük internal low kırılımları ayrı sınıflandırılır.
7. Protected Low kırıldığında daha yüksek yapısal öneme sahip bearish MSS üretilir.

Bearish yapı için simetriği uygulanır.

Burada önemli detay, bir pivotun korunan pivot statüsünü ancak yeni ekstremum doğrulandıktan sonra kazanmasıdır. Geçmişe dönük olarak önceden biliniyormuş gibi kullanılırsa lookahead oluşur.

Bu yöntem mumun ne kadar büyük olduğuyla ilgilenmez. Pivotun piyasada daha önce ne başardığıyla ilgilenir.

## 3. İkinci yöntem: Structural Expansion — Gerçekten yeni alan açılıyor mu?

Bence BOS tarafındaki en önemli ayrımlardan biri bu.

İki farklı bullish BOS düşünelim.

Senaryo A — Range içerisindeki BOS

```text
Üst sınır  ───────────────────────────────

               ●              ●
              / \        BOS ↗ \
        ●    /   \        ●     \
       / \  /     \      /       \
      /   ●        \    /         ●
                    ●

Alt sınır  ───────────────────────────────
```

Burada teknik olarak bir internal BOS gerçekleşebilir.

Ancak fiyat hâlâ aynı büyük fiyat aralığının içerisinde.

Yeni bir fiyat alanı açılmadı.

Senaryo B — Yapısal genişleme oluşturan BOS

```text
                                  ●
                                 /
                                /
Üst sınır ─────────────────────✕──────────
                             /
             ●              /
            / \       ●    /
           /   \     / \  /
          /     \   /   ●
                 ●

Alt sınır ────────────────────────────────
```

Burada ise fiyat önceki yapısal sınırın dışına çıkıyor.

Bu iki event'in kırılım mumları tamamen aynı özelliklere sahip olabilir.

- Aynı ATR
- Aynı body ratio
- Aynı wick ratio
- Aynı breakout skoru

Fakat yapısal bağlamları farklıdır.

Ben bu yüzden BOS event'lerini aşağıdaki gibi sınıflandırmayı araştırırdım:

| BOS türü | Açıklama |
|---|---|
| Internal BOS | Lokal pivot kırılımı |
| Range BOS | Büyük yapı içerisinde gerçekleşen kırılım |
| Expansion BOS | Önceki anlamlı ekstremumun aşılması |
| Continuation BOS | Mevcut trend yönünde yeni ekstremum |
| Failed Expansion | Yeni ekstremum oluşturup tekrar eski yapıya dönüş |

Senin aktif profilinde Internal MSS ve Internal BOS açık, Swing kapalı. Bu yüzden daha büyük yapının içerisindeki lokal hareketlerin işlem sinyaline dönüşmesi özellikle araştırılması gereken bir konu.

Burada Swing sinyallerini açmanı önermiyorum.

Swing yapısını sinyal üretmek için değil, Internal sinyallerin bağlamını belirlemek için kullanmayı öneriyorum.

Bu ikisi farklı şeyler.

## 4. Üçüncü yöntem: Follow-through — Kırılım gerçekten devam ediyor mu?

Bu noktada repoda doğrudan dikkatimi çeken bir şey var.

Sen aslında bunun altyapısını kısmen oluşturmuşsun.

smc_analyzer.py — 3196. satır civarında `_follow_through_score()` fonksiyonun var.

Bu fonksiyon:

- Kırılım sonrası yönsel ilerlemeyi,
- ATR bazlı ilerleme miktarını,
- Onay mumunun kapanış konumunu

değerlendiriyor.

Fakat önemli bir detay var.

1550–1605. satırlar arasındaki onay mekanizmasında bu skor hesaplanıp kaydediliyor ancak o aşamada kabul veya ret kararını belirlemiyor.

Asıl kontrol `held` üzerinden gerçekleşiyor.

Yani long için fiyatın kırılan seviye üzerinde kapanması yeterli.

Sayısal örnek:

Bir bullish BOS düşünelim:

- Kırılan seviye: 100
- Breakout high: 101.50
- Breakout close: 101.00

Sonraki mumun alabileceği farklı kapanışlara bakalım.

| Sonraki kapanış | Mevcut seviye kontrolü | Gerçek davranış |
|---|---|---|
| 99.80 | ❌ Ret | Failed breakout |
| 100.10 | ✅ Geçer | Kırılım kazanımının çoğu geri verilmiş |
| 100.80 | ✅ Geçer | Seviye korunmuş ama ilerleme yok |
| 101.20 | ✅ Geçer | Sınırlı devam |
| 101.70 | ✅ Geçer | Yeni yüksek üzerinde kapanış |
| 102.50 | ✅ Geçer | Güçlü devam |

Burada birbirinden oldukça farklı davranışlar aynı onay sonucunu alabiliyor.

Ben olsam bunları tek bir puan yerine ayrı davranış sınıfları olarak ele alırdım.

Breakout davranış sınıfları:

| Sınıf | Davranış |
|---|---|
| Reclaimed | Kırılan seviyenin geri alınması |
| Holding | Seviyenin korunması ama ilerleme olmaması |
| Progressing | Kırılım kapanışının ötesine ilerleme |
| Expanding | Kırılım tepesinin/dibinin ötesinde kapanış |
| Retest & Continue | Seviyenin testi ve yeniden yönsel ilerleme |

Özellikle Expanding ile Retest & Continue sınıflarını ayrı ayrı test ederdim.

Ancak burada bir bedel var: Devamı beklediğinde giriş fiyatın kötüleşebilir veya mevcut PostOnly limit emrin hiç dolmayabilir.

Dolayısıyla daha kaliteli event, otomatik olarak daha kârlı işlem anlamına gelmez.

## 5. Dördüncü yöntem: Kırılımın kuvvetini değil, kırılan yapının ürettiği hareketi ölçmek

Bence senin stratejine en özgün katkılardan biri bu olabilir.

Bir pivotun kalitesini, kendi mumunun özelliklerinden değil, kendisinden sonra ürettiği fiyat hareketinden değerlendirmek.

Örneğin iki farklı dip düşünelim.

| Özellik | Dip A | Dip B |
|---|---|---|
| Pivot fiyatı | 100 | 100 |
| Sonraki maksimum fiyat | 101 | 108 |
| Önceki anlamlı tepe | 102 | 102 |
| Önceki tepe kırıldı mı? | Hayır | Evet |
| Yeni HH oluştu mu? | Hayır | Evet |
| Yapısal rol | Lokal dip | Trend üreten dip |

Bu iki dip ilerleyen zamanda aşağı kırıldığında aynı bearish MSS kalitesine sahip olmayabilir.

Bunun için her pivotun geçmişine ilişkin şu bilgileri tutabilirsin:

- `created_new_high`
- `created_new_low`
- `caused_bos`
- `caused_mss`
- `is_protected`
- `expansion_distance`
- `bars_to_expansion`
- `structural_rank`
- `parent_structure`

Burada ATR hâlâ kullanılabilir ama kararın merkezi olmaktan çıkar. Sadece farklı sembollerdeki fiyat mesafelerini normalize etmek için kullanılır.

Bu yaklaşımın avantajı, event oluştuğu anda kırılan pivotun yapısal geçmişinin zaten biliniyor olmasıdır.

Ekstra onay mumu beklemek zorunda değilsin.

## 6. Beşinci yöntem: Failed Auction / Liquidity Sweep sonrası yapı değişimi

Özellikle MSS için araştırmaya değer başka bir yöntem.

Örneğin bearish dönüş:

```text
                       Liquidity Sweep
                              ●
                             / \
Önceki High ────────────────/───\────────
                 ●         /     \
                / \       /       \
               /   \     /         \
              /     ● HL            \
                    ─────────────────✕ MSS
                                      \
                                       \
                                        ●
```

Buradaki olay sırası:

1. Fiyat önceki yüksek seviyesini aşar.
2. Yeni yüksek bölgesinde kalıcılık gösteremez.
3. Önceki seviyenin altına geri döner.
4. Son yükselişi oluşturan yapısal dip kırılır.

Bu klasik bir internal bearish MSS'den farklı bir bağlamdır.

Çünkü yalnızca aşağı yönlü bir kırılım görmüyorsun. Öncesinde yukarı yönlü bir genişleme girişiminin başarısız olduğunu da görüyorsun.

Bunu zorunlu bir filtre yapmak yerine başlangıçta ayrı bir event sınıfı olarak kaydederdim.

- MSS
- MSS after sweep
- MSS after failed expansion
- MSS breaking protected structure

Hangisinin gerçekten avantaj sağladığını veriden öğrenmek gerekir. Her fitil aşımını da likidite avı olarak yorumlamamak önemli.

## 7. Altıncı yöntem: Price Efficiency — Fiyat ne kadar verimli ilerliyor?

Bu yöntem klasik mum puanlamasından biraz farklı.

Aynı mesafeyi kat eden iki hareket düşünelim.

Hareket A:

```text
100 → 101 → 102 → 103 → 104 → 105
```

Hareket B:

```text
100 → 103 → 99 → 104 → 101 → 105
```

Her iki hareketin net ilerlemesi de 5 birim.

Fakat ikinci harekette çok fazla karşı yönlü hareket var.

Burada Kaufman Efficiency Ratio benzeri bir ölçüm kullanabilirsin:

```text
ER = |Close_t - Close_{t-n}| / Σ_{i=t-n+1..t} |Close_i - Close_{i-1}|
```

Örneğimizde:

| Hareket | Net ilerleme | Toplam yol | Efficiency |
|---|---:|---:|---:|
| A | 5 | 5 | 1.00 |
| B | 5 | 19 | 0.26 |

Bu metrik fiyatın yönsel ilerleme verimliliğini ölçer.

Bunu özellikle:

- Pivot ile kırılım arasındaki harekette,
- Bir önceki BOS ile mevcut BOS arasında,
- MSS öncesindeki trend bacağında,
- Kırılım sonrasındaki devam hareketinde

inceleyebilirsin.

Fakat yüksek efficiency her zaman daha iyi değildir. Hareketin tükeniş aşamasında da yüksek değerler görülebilir. Bu yüzden tek başına kabul/ret filtresi yapmazdım.

## 8. MSS ve BOS için aynı kalite mekanizmasını kullanmazdım

Bence mevcut sistemde yeniden düşünülmesi gereken en önemli konulardan biri de bu.

Çünkü MSS ve BOS teorik olarak farklı piyasa davranışlarını temsil ediyor.

| Özellik | BOS | MSS |
|---|---|---|
| Temel beklenti | Trend devamı | Yapı değişimi |
| Önemli seviye | Önceki trend ekstremumu | Trendi oluşturan korunan pivot |
| Aranan davranış | Expansion | Önceki yapının bozulması |
| Öncesindeki önemli bilgi | Trend sürekliliği | Başarısız devam girişimi |
| Sonrasındaki önemli bilgi | Yeni HH/LL üretimi | Karşı yönde yeni yapı kurulması |
| Temel tehlike | Trendin sonundan giriş | Lokal düzeltmeyi dönüş sanmak |

BOS için önceliklerim:

1. Gerçekten yeni HH veya LL oluşuyor mu?
2. Kırılım daha büyük yapının içerisinde mi?
3. Önceki düzeltme trend yapısını korudu mu?
4. Kırılımdan sonra fiyat ilerliyor mu?
5. Önünde başka önemli bir yapısal seviye var mı?

MSS için önceliklerim:

1. Kırılan pivot önceki trendi devam ettirmiş mi?
2. Protected High/Low kırılıyor mu?
3. Öncesinde başarısız bir trend devam girişimi var mı?
4. Karşı yönde anlamlı bir fiyat hareketi oluşuyor mu?
5. Yeni yön kendi BOS'unu üretebiliyor mu?

Özellikle son madde önemli.

Bir MSS'yi doğrudan trend değişimi olarak değil, potansiyel trend değişimi olarak değerlendiren bir model de test edilebilir.
