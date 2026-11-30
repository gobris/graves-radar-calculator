# Değişiklik Günlüğü

## 2026-11-30 — VHF alıcı uyumluluğu

- Genel VHF alıcı ve ses girişi desteği açıklandı. IC-705 kurulum örneği olarak belirtildi.
- Yankı tespitinde anten kazancı, geçiş geometrisi ve alım zincirinin etkisi açıklandı.

## 2026-11-30 — İlk depo aktarımı

- Eklendi: GRAVES uydu yankı tanımlayıcı uygulaması (graves_sat_id.py), Türkçe kullanım kılavuzu, bağımlılık listesi ve Windows başlatıcısı.
- Program; alıcı sesinden Doppler izlerini çıkarır, TLE kataloğundaki adaylarla eşleştirir ve WAV kaydetme/tekrar oynatma ile sentetik öz testi destekler.

## 2026-11-30 — Eşleştirme performansı

- Açık izler tekrar eşleştirilirken aynı uydu adaylarının önceki saniyelerdeki bistatik Doppler eğrilerini yeniden hesaplamamak için artımlı SGP4 eğri önbelleği eklendi.
- Önbellek en fazla 8 eğri kümesi ve 64 MiB bellek tutar; katalog değişince veya istasyon geometrisi sıfırlanınca temizlenir.
- Eşleştirme formülleri, eşikler ve sonuç sınıfları değiştirilmedi.
