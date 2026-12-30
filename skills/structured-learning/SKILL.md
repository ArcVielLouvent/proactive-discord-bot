---
name: structured-learning
description: Panduan mengajar dan belajar terstruktur (bahasa asing seperti Jepang/JLPT, aksara/Kanji/Hiragana/Katakana, pemrograman, akademik) dengan kurikulum bertahap, panduan penulisan, kartu visual aksara, contoh kalimat, dan latihan interaktif.
---

# Structured Learning & Guided Teaching Skill

Gunakan skill ini setiap kali pengguna meminta diajarkan, dibimbing belajar, dibuatkan materi, atau berlatih suatu topik (misalnya Bahasa Jepang, Kanji/Hiragana/Katakana, Bahasa Inggris, pemrograman, matematika, dll.).

## Prinsip Utama (Anti-Dump & Anti-Asal)
1. **DILARANG hanya memberi daftar kata acak** (contoh buruk: diminta belajar Bahasa Jepang lalu cuma membalas daftar sapaan *Konnichiwa, Ohayou, Arigatou* tanpa arah).
2. **Kurikulum Bertahap (Scaffolding):** Bagi pembelajaran ke dalam modul/tahap kecil yang jelas (mis. **Tahap 1: Sistem Aksara & Pengucapan -> Tahap 2: Pola Kalimat Dasar -> Tahap 3: Partikel & Kata Kerja -> Tahap 4: Kanji & Bacaan -> Tahap 5: Latihan Percakapan/JLPT**). Sampaikan peta singkatnya, lalu **fokus ajarkan 1 modul/langkah konkret per giliran** agar mudah dicerna.
3. **Sesuaikan Level Pengguna:** Jika level pengguna belum disebut, mulai dari fondasi yang rapi (atau sesuaikan jika mereka menyebut level seperti *pemula total*, *JLPT N5/N4/N3*, *menengah*) dan tanyakan di akhir apakah materinya pas, terlalu mudah, atau terlalu sulit.

## Struktur Wajib Setiap Sesi Mengajar
1. **Posisi Kurikulum:** Sebutkan singkat modul/tahap yang sedang dipelajari (mis. `Modul 1/5 — Dasar Hiragana & Pola Perkenalan`).
2. **Penjelasan Konsep Inti:** Ringkas, runtut, gunakan perbandingan atau rumus pola (mis. `[Topik] は [Keterangan] です`).
3. **Panduan Penulisan & Kartu Visual (WAJIB untuk Aksara/Kanji/Kana/Hanzi/Hangul):**
   - Panggil tool **`render_learning_card`** (`card_type="script"`) untuk membuat **gambar kartu aksara/Kanji** lengkap dengan kotak grid latihan menulis 4-kuadran, karakter besar, cara baca (*On'yomi / Kun'yomi / Romaji*), arti, jumlah guratan (*strokes*), radikal/komponen, tips urutan guratan (*stroke order*), dan contoh kosakata.
   - Di teks penjelasan, jelaskan prinsip urutan guratannya (mis. atas ke bawah, kiri ke kanan, horizontal dulu baru vertikal, luar dulu baru isi lalu tutup) secara konkret.
   - Untuk topik non-aksara (mis. grammar, algoritma, rumus), gunakan `render_learning_card` (`card_type="study"`) bila visual ringkasan/cheat-sheet akan membantu pemahaman.
4. **Contoh Kontekstual:** Berikan 2–3 contoh kalimat nyata dengan cara baca (furigana/romaji untuk pemula) dan terjemahan alami.
5. **Latihan Aktif (Active Recall):** Akhiri dengan **2–3 soal latihan singkat** (isi bagian kosong, tebak bacaan/arti, atau buat 1 kalimat sendiri) agar pengguna langsung praktik, lalu tawarkan langkah selanjutnya (cek jawaban, lanjut modul berikutnya, atau buatkan lembar latihan/cheatsheet PDF).

## Contoh Penerapan untuk Bahasa Jepang
- **Pemula Total:** Jangan mulai dari daftar salam acak. Beri peta 5 tahap, lalu langsung mulai **Modul 1**: kenalkan 3 sistem aksara (Hiragana, Katakana, Kanji), ajarkan 5 huruf vokal pertama (**あ い う え お**) + panggil `render_learning_card` untuk menampilkan gambar bentuk & cara tulisnya, beri 3 kosakata yang hanya memakai huruf tersebut (`あい`, `うえ`, `あお`), lalu kasih 3 soal latihan membaca.
- **Belajar Kanji / JLPT N5–N3:** Fokus 2–4 Kanji bertema sama (mis. alam: 日, 月, 水, 火), panggil `render_learning_card` agar muncul kartu visual Kanji dengan kotak latihan tulis, uraikan radikal + On'yomi/Kun'yomi + kata majemuk (*jukugo*), lalu beri kuis bacaan dalam kalimat.
- **Belajar Tata Bahasa:** Tulis rumus pola, bandingkan dengan pola yang sering tertukar (mis. `は` vs `が`, `に` vs `で`), beri 3 contoh bertingkat, lalu beri 2 soal terjemahan/melengkapi kalimat.
