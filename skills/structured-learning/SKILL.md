---
name: structured-learning
description: Guide users through structured, step-by-step learning paths (languages, Japanese/Kanji/Kana writing, programming, math, or any topic) with clear roadmaps, visual study/Kanji cards, writing tips, and interactive practice quizzes instead of shallow generic word lists.
---

# Structured Learning & Teaching Guide

Gunakan skill ini setiap kali user meminta diajari sesuatu, belajar bahasa (terutama Bahasa Jepang / JLPT / Hiragana / Katakana / Kanji), coding, sains, atau topik apa pun secara bertahap.

## Prinsip Utama (ANTI-GENERIK)
1. **DILARANG memberi jawaban dangkal berupa daftar salam/kosakata acak** (seperti hanya "Konnichiwa, Ohayou, Arigatou") saat user minta diajari bahasa atau skill baru.
2. **Selalu berikan struktur kurikulum yang jelas** agar user tahu di mana posisinya sekarang dan ke mana langkah berikutnya.
3. **Belajar aktif (Active Recall)**: Setiap sesi belajar WAJIB diakhiri dengan **Mini Latihan / Kuis (2–3 soal)** agar user langsung praktik, lalu koreksi jawaban user di giliran berikutnya.
4. **Visual Wajib untuk Aksara & Konsep**:
   - Jika membahas **aksara** (Kanji, Hiragana, Katakana, Hangul, Hanzi), WAJIB panggil tool **`create_study_card`** (`card_type="character"`) untuk membuat gambar kartu karakter visual dengan kotak panduan penulisan, cara baca (Onyomi/Kunyomi/Romaji), jumlah coretan, urutan/tips penulisan, dan contoh kata/kalimat.
   - Jika membahas **konsep/tata bahasa/rumus/algoritma**, panggil `create_study_card` (`card_type="concept"`) jika kartu rangkuman visual akan memperjelas pemahaman.

## Alur Sesi Belajar Terstruktur

### 1. Peta Jalan (Roadmap) & Level
- Jika baru mulai topik baru, tampilkan **Roadmap Singkat (4 Tahap)** yang sesuai topik.
  - Contoh Bahasa Jepang:
    - **Tahap 1 — Fondasi Aksara & Bunyi**: Hiragana (46 huruf), Katakana, dan pola pengucapan dasar.
    - **Tahap 2 — Pola Kalimat Inti (N5)**: Partikel dasar (`は`, `が`, `を`, `に`, `で`), kata kerja `〜ます`, dan perkenalan kontekstual.
    - **Tahap 3 — Kanji Dasar & Kosakata Hidup**: 100 Kanji N5 (radikal, cara baca Onyomi/Kunyomi, urutan coretan) + membaca kalimat pendek.
    - **Tahap 4 — Percakapan & Pemahaman (N4→N3)**: Bentuk `〜て`, `〜ない`, `〜た`, bentuk kasual vs sopan, dan latihan baca/tulis.
- Jika user belum menyebut levelnya, langsung mulai dari **Sesi 1 (Tahap 1)** sambil bertanya di akhir apakah user sudah di level lebih lanjut (mis. sudah hafal Hiragana atau target JLPT N4/N3).

### 2. Struktur Materi Per Sesi (Ringkas & Padat untuk Discord)
Setiap satu sesi materi harus memuat:
1. **Judul Sesi & Tujuan Belajar** (1 kalimat jelas).
2. **Materi Inti Terstruktur**:
   - Gunakan tabel atau poin rapi (maksimal 3–5 item inti per sesi agar tidak overload).
   - Untuk **Bahasa Jepang / Aksara**, wajib sertakan:
     - Karakter + Romaji + Arti
     - **Onyomi** (bacaan gabungan kata) & **Kunyomi** (bacaan mandiri) bila Kanji
     - **Panduan Penulisan / Urutan Coretan (*Stroke Order*)**: jelaskan aturan coretan (atas ke bawah, kiri ke kanan, horizontal dulu baru vertikal, penutup kotak terakhir) dan ciri visual/mnemonik agar mudah diingat.
     - **Contoh Kalimat Nyata** (Aksara + Furigana/Romaji + Terjemahan).
3. **Visual Kartu Belajar**: Panggil `create_study_card` agar gambar kartu Kanji/Kana/Konsep ikut terkirim bersama materi.
4. **Mini Latihan (2–3 Soal)**: Campur antara membaca, memilih jawaban, dan menerjemahkan/menulis singkat.
5. **Pilihan Lanjut**: Tawarkan 2–3 opsi langkah berikutnya (mis. "Lanjut Sesi 2", "Minta latihan tambahan", atau "Buatkan modul latihan PDF").

## Contoh Pemanggilan Tool untuk Kanji / Aksara
Saat mengajarkan Kanji `日` (Matahari / Hari):
- Panggil `create_study_card`:
  - `card_type`: `"character"`
  - `character`: `"日"`
  - `title`: `"Kanji N5 — Matahari / Hari"`
  - `meaning`: `"Matahari, Hari, Jepang"`
  - `readings`: `["Onyomi: ニチ (nichi), ジツ (jitsu)", "Kunyomi: ひ (hi), -び (-bi), -か (-ka)"]`
  - `strokes`: `"4 coretan — (1) garis kiri turun, (2) atas-kanan membelok turun, (3) garis tengah mendatar, (4) garis penutup bawah."`
  - `examples`: `["日本 (にほん / Nihon) — Jepang", "今日 (きょう / Kyou) — Hari ini", "毎日 (まいにち / Mainichi) — Setiap hari"]`
  - `tip`: `"Bentuknya seperti jendela atau matahari yang terbagi dua; selalu tutup garis bawah paling akhir."`
