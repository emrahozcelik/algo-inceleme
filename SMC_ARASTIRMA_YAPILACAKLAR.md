# Automaton SMC — Araştırma yapılacaklar listesi

**Durum: planlandı; yeni backtest, paper ve canlı kabul yapılmadı.** Mevcut giriş, stop, filtre ve kırılım puanı deneysel. Mevcut PostOnly + olay mumu fitili/ATR tabanı **M0 karşılaştırma kolu**, hedef tasarım değil. Bu dosya canlı ayar değişikliği, emir veya strateji onayı değildir.

Kaynak: [Kırılım, giriş ve stop incelemesi](./SMC_kirilim_giris_stop.md#7-araştırma-ve-karşılaştırma-planı) · [Önceki BOS/MSS tartışması](./docs/codex-oturumu-2026-11-18-choch-mss-bos.md).

## 1. Önce veri ve zaman doğruluğu

- [ ] Deney sürümünü sabitle: uygulama revizyonu, varsa çalışma ağacı farkları için gizli bilgi içermeyen kayıt, veri aralığı ve etkili test ayarları. İnceleme snapshot’ını canlı sürüm sayma.
- [ ] Aynı kapanmış sentetik OHLCV dizisini canlı veri yolunun izole taklidine ve backtest yoluna ver. ATR, mum/ATR oranı, puan ve ret nedenleri aynı mumda uyuşsun. Dar, normal, geniş mum ve eksik/NaN ATR testleri ekle; eksik ATR’nin sessizce `range_atr=1` üretmesine izin verme. Eksik veri durumunu ayrı kaydet.
- [ ] Gelecek mumlar eklendiğinde, eski karar anında bilinen ATR, volatilite etiketi ve teyitli pivot sonuçları değişmesin. Pivotun oluşma ve teyit zamanlarını ayrı sakla; henüz teyit edilmemiş pivotu geçmişe taşıma.
- [ ] Kayan mum penceresinde sonraki kapanış onayını göreli satır numarası yerine kapanış zamanıyla doğrula. Yeni kapanış, yinelenen mum ve eksik mum vakalarını kapsa. Her sinyal için olay kapanışını ve sinyalin ilk gerçekten bilinebildiği zamanı ayır.

**Çıkış ölçütü:** Üç hata sınıfı için tekrar üretilebilir testler ve mum bazında karar izi. Bu ölçüt geçmeden strateji performansı kıyaslanmaz.

## 2. Giriş ve stop olmadan kırılım kalitesini ölç

- [ ] Puan veya kalite filtresi uygulanmadan önceki ham BOS/MSS adaylarının tamamını, elenenler dahil, sabit olay kimliğiyle kaydet. BOS, MSS ve başlangıç yönü belirsiz olayları ayrı raporla. Veri düzeltmesi aday havuzunu değiştirirse önce/sonra ortak, eklenen ve kaybolan olayları açıkça say.
- [ ] Aynı düzeltilmiş havuzda kıyasla: **A)** puansız ölçüm, **B)** mevcut puan ve filtreler (yalnız veri/zaman hataları düzeltilmiş), **C)** dış swing ve korunan pivot etiketleri. İlk turda C sadece etiket; kural değil. Bir bileşenin katkısını ölçmek için diğerlerini sabit tutarak tek tek çıkar.
- [ ] Yapısal etiketleri karıştırma: lokal kırılım, daha önce teyitli dış aralığın kapanışla aşılması ve daha önce anlamlı genişlemeye yol açmış korunan pivotun kırılması ayrı. Pivot seçme ve eşitlik kurallarını önceden sabitle. Olay *sonrasında* yeni HH/LL oluşması ve eski aralığa dönüş sonuç alanlarıdır; karar girdisi değildir.
- [ ] Önceden belirlenmiş sürelerde lehe/aleyhe hareketi (MFE/MAE), ilk eşik sırasını, seviyenin geri alınmasını ve yeni tepe/dip devamını raporla. Filtrelerin elediği gürültüyü, kaçırdığı iyi adayları ve işlem fırsatı kapsamını birlikte göster. BOS/MSS, yön, sembol ve dönem kırılımlarını ayrı ver; dönem ve sembol bazında ayrılmış doğrulama kümesini kural seçiminde kullanma.

**Çıkış ölçütü:** Hiçbir etiketi başarı varsayma. Aynı havuzda tekrarlanabilir katkı yoksa bileşeni aday listesinde tut veya çıkar; yeni bileşenleri de puansız kola karşı sınamadan ekleme.

## 3. Giriş ve stopu ayrı deneyler olarak karşılaştır

- [ ] Mevcut M0, yapısal seviyeye geri dönüş, kesinleşmiş FVG ve ilk düzeltme sonrası devam seçeneklerini belgeye göre kıyasla. Aynı stopla girişleri; aynı girişle kapanmış olay mumu fitili, teyitli yapısal pivot ve sabit/ATR tabanlı stop varyantlarını ayrı karşılaştır.
- [ ] Emir ve dolum simülasyonu, sinyalin gerçekten bilinebildiği andan önce başlamasın. Fiyat teması kesin dolum sayılmaz. PostOnly reddi, kayma, komisyon, ilgiliyse fonlama ve süresi dolan emirleri hesaba kat. Aynı mumda hedef ve stop sırası bilinmiyorsa belirsizliği raporla.
- [ ] Ortak uygun olay başına net sonucu, işlem başına net sonucu, dolum oranını, kaçırılan hareketi ve azami düşüşü birlikte göster. Emirsiz/dolumsuz adaylar olay paydasında kalsın. Aynı risk bütçesi, çıkış ve eşzamanlı pozisyon kuralları kullanılmadıysa farkı girişe veya stopa bağlama.

## Karar kaydı

Her deneyde: revizyon, veri ve ayar kapsamı, önceden belirlenen hipotez, aday sayısı, sonuç ve sınır. Bileşen başına **tut / çıkar / yeni kanıt gerek** önerisi yaz. Ayrı onay olmadan paper veya canlı kullanıma geçme. Ham veri, özel çalışma ağacı içeriği ve kimlik bilgileri bu inceleme reposuna eklenmez.

## 24 Aralık 2026 — devam, fake ve kayıp kök nedenleri

**Araştırma önceliği, canlı strateji değil.** Yerel Automaton_Algo tabanı 1f87933 + 24 Aralık çalışma ağacı değişikliklerinde ATR/zaman/replay ve işlem kayıt düzeltmeleri yazıldı, syntax kontrolü geçti; kullanıcı kabulü/backtest henüz NOT_RUN. Deney başlangıcı bu kesin çalışma ağacının kullanıcı kabulünden sonraki exact revizyonu olacak. Farklı EMA ısınma geçmişlerinin etkisini ayrıca ölç; aynı geçmiş ve periyot karşılaştır. Eski kayıt sadece hipotez girdisi.

### A. Ön gözlem (önceki sürüm, yeni deney değil)
21 Haziran tarihli yerel 15m event ledger `fts_hybrid_event_ledger_15_20260621_173745.csv` (9 Mayıs 21:30–10 Haziran 23:45 UTC; SHA/git sürümü ve etkili ayarları bu araştırmada kesinleştirilmedi), salt okunur toplulaştırma:
- 2.138 benzersiz olay; 612 dolmuş INTERNAL işlem, 167 net negatif, 445 net pozitif; 252 SWING yapı-devre dışı, 817 breakout kalite reddi. Reddedilen kayıtların gelecekteki sonucu ortak ham olay etiketleriyle ölçülmedi.
- Dolan 612 işlemin hepsi A/immediate, 539 puan=100 (%88,1); 7 pozitif R ücret sonrası zarar. Grade/sonuç karşılaştırması ve canlı başarı çıkarımı mümkün değil. Eski ATR, pivot lookahead, zaman ve replay hataları nedeniyle kârlılık/filtre ispatı değil.
- BOS 277 / 77 net negatif (%27,8), MSS 335 / 90 (%26,9). BOS long 95/39, BOS short 182/38, MSS long 167/46, MSS short 168/44. Yön, sembol, dönem ve seçilim karışmış; herhangi bir yönü/ürünü tercih etme kararı değil.
- Dolmuş negatif/pozitif kayıtların medyanları:

| Ölçüm | Negatif | Pozitif |
|---|---:|---:|
| Kapanışın seviye ötesinde mesafesi / ATR | 0,2637 | 0,4493 |
| Ters fitil oranı | 0,0769 | 0,0588 |
| Olay hacim oranı | 1,1534 | 1,3282 |
| Mum aralığı / ATR | 1,3207 | 1,3466 |
| Gövde oranı | 0,7736 | 0,7632 |

Kapanış mesafesi ve karşı fitil yön farkı BOS/MSS × long/short dört grubunda da aynı işaretli; hacimde BOS long farkı çok küçük. Erken hipotez, eşik değil. Bütün dolmuş işlemlerin A sınıfı olması skorun tavan etkisini düşündürüyor, ancak eski ağırlıklardan düzeltilmiş güncel skora genellenmez.

### B. Olay atlası — giriş/stop bağımsız
- Kimlik, sembol/periyot, event close/available time, BOS/MSS, yön, internal/swing, trend öncesi durum. Lokal aralık içi, teyitli dış sınır kırılımı, önceden teyitli ve genişleme yaratmış korunan pivot ayrı eksen; bilinmeyen/başlangıç yapısı ayrı. Sadece yeni HH/LL üretmesi bir sonuç, olay öncesinde bilinen dış sınır ise girdi. Sweep ve dışarıda kapanış sonrası reclaim ayrımı; niyet veya manipülasyon iddiası yok.
- Ham olay evreninde adayın filtre geçmesi, sonraki yönsel devamı, fake ve sıkışma üç farklı sonuç; fake = önceden tanımlı seviye geri alma/geri kapanma; devam = önceden belirlenen yönsel genişleme koşulu; iki eşik sıra belirsizse UNKNOWN; veri sonu/boşluk ayrı. Ufuklar önceden sabit, örnek 1/3/6/12 kapanmış bar; ATR başlangıçta dondurulur. MFE/MAE dağılımı ve ilk temas sırası; olayın sonraki extremumunu geçmişte sinyal olarak kullanma.
- Kaybeden nedenleri ayrı: yapı bozuldu, valid yapı ama dar stop önce tetiklendi ve sonra yön devam etti, giriş geç/kötü fiyat, maliyetle negatif, dolum belirsiz/kaçtı, veriden dolayı UNKNOWN. Sınıflama nedenleri birden çok olabilir; bir kapanış nedeni tek başına fake demek değil.
- Filtre haritası: güncel kaynakta body, range ATR alt/üst, close beyond ATR, close location, opposite wick, score/grade; yaklaşım ve displacement (FVG koşulu), isteğe bağlı confluence/zıt BOS; pivot range yüzdesi rapor alanı. Commit 1771144 ile volume ratio score/gate kaldırılıp skor eşikleri değişti; olay hacmi ayrı ölçülüyor. Eski OB/Fib veya pivot range, hacim, önceki yapı/ER sadece hipotez kolu. Aktif .env okunmadı; tablo kaynak varsayılanı/özellik varlığıdır. Veri geçerliliği, zaman ve kimlik korumaları ablation'da kaldırılmaz.
- Puan filtresiz ham kontrol; düzeltilmiş mevcut filtreler; tek tek çıkarma ve ayrı ekleme (hacim/pivot genişliği/bağlam vs); ölç: doğru devam payı, eleyip kaçırdığı devamlar, false-positive, kapsam, yön/örnek sayısı ve belirsiz olaylar. Grade dağılımında tavan/yığılma; sınıf üretimi ve gate geçişi ayrı. Aynı veri/horizon. Filtro eklenmesi veya çıkarılması ancak ayrılmış dönem/sembolde tutarlıysa araştırma adayı.

### C. Stop ve giriş karşılaştırması, pivot hipotezi
- Long BOS için olay mumu low veya kırılım öncesinde kesinleşmiş, önceki anlamlı yükselişi taşıyan kaynak pivot low (short simetri high) farklı geçersizleşme hipotezidir. Lokal dip ile ana korunan dip aynı şey değil; BOS/MSS ve lokal/expansion dizisi ayrı. Pivotun yakın/uzak oluşu ATR ve fiyat yüzdesi ile ölçülür. Dönem sonunda bilinen dip kullanılmaz. Hiç teyitli pivot yoksa uygun değil, aday paydasında tutulur.
- Giriş sabitken S0 güncel olay mumu+ATR tabanı, S1 teyitli kaynak pivot, S2 ilk düzeltmenin teyitli ekstremumu (ancak onay zamanından sonra kullanılabilir; aynı olay girişinde mevcut değilse N/A) ve S3 volatilite normalizasyonu. Stopu genişletmenin zorunlu etkileri (mesafe, risk normalize miktar ve R, maliyet) ayrı. Aynı risk bütçesi ile aynı pozisyon yönetimi; stop iyileşti sanırken değişen giriş/size etkisini karıştırma. Doğal devam etiketi sabit; stop seçimi etiketi değiştirmez.
- Stop sabitken M0, retest, kapanmış FVG, ilk düzeltme sonrası onay ve ilk uygulanabilir fiyat adayları; bulunmayan veya geç onaylanan girişlerin paydada kalması. Dokunuş kesin fill değil; 1m sıra belirsizse ve veri eksikse kesin PnL yok. Bütün kombinasyonları birden arayıp en yüksek sonucu seçme.
- Veri kronolojik geliştirme/validasyon/son ayrılmış dönem ile sembol grupları; sonuç ufku tamamlanmamış örneği sınırda ayır. Kural seçimi sonrası son test kümesini yeniden ayarlamada kullanma. Denenen varyant sayısı ve güven aralığı (blok/olay kümeli) saklanır. Eski tüm denemeler de raporlanır; [Bailey vd., The Probability of Backtest Overfitting](https://scholarworks.wmich.edu/math_pubs/42/). Test sonucu görülmeden stop veya filtre seçimi, büyüklük ve canlı işlem kararı yok.

**Sonraki somut kabul:** 24 Aralık düzeltme revizyonu için kullanıcı regression testi; ham aday ledger ve kapanmış OHLCV + exact config snapshot; olay atlası ilk. Önce aynı evren üzerinde devam/fake/unknown ve eksik kapsam, sonra S0–S1 stop hipotezi; giriş değişikliği ayrı. Çalıştırılmadı, performans ve canlı sonuç UNKNOWN.
