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
