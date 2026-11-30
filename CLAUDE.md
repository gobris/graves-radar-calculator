# Claude için proje yönergeleri

## Proje

GRAVES (143.050 MHz) yansımalarını alıcı sesinden algılayan ve TLE kataloğuyla bistatik Doppler eşleştirmesi yapan Python masaüstü uygulaması. Alıcının 143.050 MHz çevresini SSB modunda dinleyebilmesi ve sesi bilgisayara aktarabilmesi yeterlidir. IC-705 bir kurulum örneğidir. Arayüz ve kullanıcı dokümanları Türkçedir.

## Dosyalar

- graves_sat_id.py: DSP, SGP4 yayılımı, katalog, eşleştirici ve Tk arayüzü.
- requirements.txt: Python bağımlılıkları.
- baslat.bat: Windows kurulum ve başlatma betiği.
- README.md: Kullanıcı kurulumu, alıcı ayarları ve uygulama davranışı.
- CHANGELOG.md: Kullanıcıya görünen ve performansı etkileyen değişiklikler.

## Geliştirme kuralları

- Değişiklikten önce depodaki güncel dosyaları incele. Başka bir katkıcının eklediği değişiklikleri ezme; işi küçük ve anlaşılır parçalara ayır.
- Arayüz metinlerini, README'yi ve bu yönergeleri Türkçe tut.
- Bistatik Doppler işareti, UTC zaman hesabı, ECEF koordinatları, SGP4/WGS-72 kullanımı ve mevcut eşleştirme eşiklerini gerekçe ve doğrulama olmadan değiştirme.
- Davranış değişikliğini performans iyileştirmesi gibi sunma. Performans değişikliğinde sonuçların aynı kaldığını kontrol et ve önce/sonra ölçümünü donanım, katalog boyutu ve kayıt süresiyle birlikte raporla.
- Önbellek eklerken anahtarın tüm girdileri kapsadığını, katalog/istasyon değişince temizlendiğini ve bellek kullanımının sınırlı olduğunu doğrula.
- Space-Track parolasını veya başka gizli bilgileri kaynak koda, loglara ya da örnek yapılandırmaya koyma. Parola kalıcı yapılandırmaya kaydedilmemelidir.
- Her anlamlı değişiklikte CHANGELOG.md dosyasını güncelle.

## Çalıştırma ve doğrulama

- Arayüz: python graves_sat_id.py
- Sentetik uçtan uca öz test: python graves_sat_id.py --selftest
- Öz test ses kartı ve internet bağlantısı gerektirmez. Fiziksel hesaplama, iz eşleştirme veya WAV zinciri değişikliklerinden sonra çalıştır ve sonucu açıkça bildir.
- Gerçek ses ve büyük TLE kataloglarıyla performans iddiası yaparken sentetik öz test süresini tek başına ölçüt sayma.
- Windows için kullanıcı başlatıcısı baslat.bat dosyasıdır. Python 3.10+ hedeflenir.

## Birlikte çalışma

Bu depo Claude ve diğer katkıcılarla ortak geliştirilecektir. Commit öncesi güncel değişiklikleri gözden geçir; yalnızca kendi görevinle ilgili dosyaları değiştir ve commit mesajında yapılan işi açıkça belirt.