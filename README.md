# GRAVES Uydu Yankı Tanımlayıcı

GRAVES’in 143.050 MHz taşıyıcısı çevresindeki yankıları SSB modunda dinleyip sesi bilgisayara verebilen herhangi bir VHF alıcıyla çalışır. Alıcının dahili USB ses aygıtı veya bilgisayarın ses kartına bağlanan analog ses çıkışı kullanılabilir.

Yankıların algılanması, ses girişinde yeterli sinyal/gürültü oranı elde edilmesine bağlıdır. Antenin kazancı ve yönü, istasyonun GRAVES’e uzaklığı ve uydu geçişinin geometrisi alımı etkiler. Uygun bir LNA, özellikle besleme hattı kaybının yüksek olduğu kurulumlarda zayıf yankıların alınmasına yardımcı olabilir.

Program, alınan yankıların şelalede Doppler izlerini çıkarır
ve her izi TLE kataloğundaki bütün cisimlerin tahmini **bistatik** Doppler eğrisiyle karşılaştırır.
Uyan cisimleri aday olarak listeler, uymayanları **UNKNOWN** olarak gösterir.

## Kurulum (Windows)
1. python.org'dan Python 3.10+ kurun ("Add to PATH" ve tcl/tk seçili olsun).
2. Klasörde `baslat.bat`'a çift tıklayın. Paketleri kurar ve programı açar.
3. Saat senkronu önemli: Windows saatinin NTP ile doğru olduğundan emin olun (~0.1 s yeterli).

## Alıcı ve ses girişi ayarı
- Mod **USB**, örnek: telsiz **143.049 MHz** → 1000 Hz ses = 0 Hz Doppler (nominal 143.050 MHz taşıyıcıya göre). Programda alıcı frekansını **143.049 MHz** olarak girin.
- Filtreyi en geniş SSB değerine açın (IC-705 örneği: FIL1, ~3.6 kHz). AGC kapalı/yavaş, NB/NR kapalı.
- Ses kartı listesinde alıcının bağlı olduğu girişi seçin. IC-705 için bu giriş genellikle "USB Audio CODEC" olarak görünür. Windows’ta MME veya WASAPI ile 48000 Hz deneyebilirsiniz.

## Parametreler
| Alan | Anlamı |
|---|---|
| 10 MHz'de ölçülen hata (Hz) | Telsiz 10.000000 MHz gösterirken gerçek frekansı 10 MHz + X ise **X**. 143 MHz'ye ×14.305 ölçeklenir. İşaret ters gelirse Ay çizgisi ya da ISS ile kontrol edin. Kalan küçük hatayı eşleştirici zaten "ofset" olarak çözer (±Maks. ofset). |
| Anten az/el/hüzme/ön-arka | Adayları sıralamada kullanılır. Eksen dışındaki cisimler elenmez, yalnızca puanları düşer. |
| Maks. TLE zaman kayması | Eski TLE'lerde cisim yörüngede birkaç saniye önde/geride olabilir. Bu kadar kaydırarak dener. |
| GRAVES taşıyıcı ofsetleri | Varsayılan `0`. Program aynı cismin sabit Δf ile paralel izini bulursa detayda gösterir. O Δf'yi buraya ekleyin (örn. `0, -45`). |
| Rotor COM | K3NG/GS-232 rotordan azimutu otomatik okur ("C" komutu). Boş bırakılabilir. |
| Space-Track | Ücretsiz hesapla tam katalog (roket gövdeleri, enkaz). UNKNOWN sayısını ciddi azaltır. Şifre kaydedilmez. |

## Durumlar
- **EŞLEŞTİ**: uzun iz (≥8 s), tek ve açık bir aday var.
- **BELİRSİZ**: uzun iz, birden çok aday eşik içinde.
- **UNKNOWN**: uzun iz ama katalogda uyan cisim yok. Detayda en yakın (ama uymayan) cisimler gösterilir.
- **OLASI**: kısa ping, eşik içinde tek ve çok iyi uyan aday var (isim "?" ile gösterilir).
- **KISA**: kısa ping, kesin atama yapılamıyor. Şelalede etiketsiz gri nokta olarak görünür; tabloda varsayılan olarak gizlidir.
- **PARALEL**: başka bir izle aynı şekilde, sabit Δf kaymış iz.
- **PARÇA**: aynı geçişin kısa bir parçası.
- **AY**: Ay yansıması. **METEOR**: kısa patlama.

## Gürültüye karşı korumalar
- Gürültü tabanı her frekans bini için ayrı ölçülür. Filtre kenarları ve sessiz bölgeler sahte tespit üretmez.
- Açılıştan sonraki ilk ~5 s taban öğrenilir, bu sırada tespit yapılmaz.
- Statik tıkırtısı (bantta çok sayıda bin aynı anda yüksek) olan kareler tespitte kullanılmaz.
- Sabit taşıyıcılar (kuşlar) ve filtre dışı bölge maskelenir.
- Eşleştirme yalnızca o anda GRAVES'in aydınlatabileceği bölgedeki cisimlerle yapılır ("Yalnızca GRAVES bölgesi" seçeneği).
- **Öğrenilen ofset**: uzun ve net eşleşmelerden (≥15 s) telsizin kalan frekans hatası otomatik öğrenilir ve kaydedilir. "Öğrenilen ofseti sıfırla" ile sıfırlanır.

## Kayıt ve tekrar oynatma
"Sesi WAV olarak kaydet" seçiliyken ham ses `logs\rec_*.wav` dosyasına yazılır. Yanına başlangıç zamanını ve telsiz ayarlarını içeren bir `.json` konur.
"WAV oynat…" ile bu kayıt sonradan aynı şekilde (istersen 2–8× hızla) yeniden analiz edilir. Böylece ayarları gerçek veride deneyebilirsin.

## Büyüklük (σ)
İlk net **ISS** eşleşmesinden sonra program bir kalibrasyon sabiti (K) hesaplar ve sonraki izler için kaba
bir RCS tahmini (m²) verir. GRAVES hüzme taraması ve dönen cisimlerin parlaması nedeniyle bu değer
±10 dB belirsizdir; bunu "küçük / orta / büyük" sınıfı olarak okuyun.

## Dosyalar
`%APPDATA%\GravesSatID\` altında: `config.json`, `tle\` (önbellek, 12 saatte bir yenilenir),
`logs\echoes_YYYYMMDD.csv` (her kapanan iz için bir satır).

## Test
`python graves_sat_id.py --selftest`: Ses kartı ve internet olmadan sentetik bir katalog ve sentetik ses ile
uçtan uca test yapar. Test sesinde ana iz, paralel iz, IC-705 benzeri filtre, statik tıkırtıları, kısa gürültü patlamaları ve kuş vardır. WAV kaydet → oynat zinciri de test edilir.
