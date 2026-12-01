# Changelog

## Unreleased — next version

- **English interface and documentation.** Translate the interface, status labels, and README into clear English. Explain how the app takes audio from a VHF receiver, extracts Doppler tracks from GRAVES echoes, and compares them with bistatic Doppler curves computed from TLEs. Describe candidate matches, ambiguous results, and unmatched echoes.
- **Optional prediction overlay.** Provide a toggle to hide the predicted curves. The number of displayed predictions should control only the overlay. Echo matching should continue to consider eligible candidates from the catalog, even when the overlay is hidden or limited to five predictions.
- **Faster identification of short echoes.** Investigate why pings absent from the five displayed predictions sometimes take a long time to identify or remain unmatched. Compare the same WAV recording with predictions hidden and with different display limits. Measure detection-to-identification latency, inspect geometry filtering and matching thresholds, and preserve confidence labels for short or ambiguous echoes.
- **ISS pass tracking.** Show the next predicted ISS pass from the configured receiver location, including UTC start time, countdown, peak elevation, and end time. Distinguish a local pass from a window in which the ISS also meets the GRAVES illumination criteria.
- **Scrollable results.** Add a horizontal scrollbar to the detected-satellite table so all columns remain accessible on smaller windows. Keep the full record accessible in the details pane.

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
