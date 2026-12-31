# Yume — Multi-Platform Proactive AI Bot (Discord + WhatsApp)

**Yume** adalah asisten AI berkarakter cewek yang ramah, hangat, dan sigap, berjalan **24/7 secara bersamaan di Discord dan WhatsApp** dalam satu deployment Docker hemat RAM (cocok untuk GCP `e2-micro`).

## Fitur Utama

1. **Scoped RAG Memory Anti-Halusinasi (SQLite FTS5)** — Memori percakapan & dokumen **terisolasi ketat per channel Discord dan per chat/grup WhatsApp** (`data/yume_memory.db`). Yume bisa mencari diskusi lama (`search_chat_memory`) serta meringkas chat **hari ini** atau **N hari terakhir** ke chat/PDF/DOCX tanpa pernah mencampur memori antar grup/platform.
2. **Pembaca & Analisis Dokumen Universal + Vision** — Cukup unggah file apa pun di **Discord maupun WhatsApp**: **PDF, Word (`.docx`), Excel (`.xlsx`), PowerPoint (`.pptx`), CSV/TSV, HTML, JSON/YAML/Kode/Teks, arsip `.zip`, dan gambar/screenshot** (dibaca dengan Gemini Vision). Dokumen otomatis terindeks ke RAG channel/chat tersebut sehingga bisa ditanya lanjutan tanpa upload ulang.
3. **WhatsApp Sidecar Ringan (Baileys v7 — Grup & DM)** — Jalan berbarengan dengan Discord tanpa browser Chromium (~50–80 MB RAM), sesi tersimpan di Docker volume `wa-auth` + auto-reconnect 24/7. Mode proaktif **dimatikan total** di WhatsApp:
   - **DM WA:** Langsung chat seperti biasa tanpa perlu tag.
   - **Grup WA:** Cukup awali dengan `yume ...` (tanpa repot tag `@628xxx`) atau reply pesan Yume.
4. **Proaktif Ikut Nimbrung (Khusus Discord)** — Ikut berdiskusi alami saat channel ramai dan diam total saat sepi (`/proactive status|toggle|channel`).
5. **Sistem Skill GitHub + Pembelajaran Terstruktur (`structured-learning`)** — 35+ skill otomatis (`anthropics/skills`, `obra/superpowers`, plus skill lokal `structured-learning`) lengkap dengan generator **kartu visual Kanji/Hiragana/Katakana** (grid latihan menulis 4-kuadran, guratan, bacaan, contoh).
6. **Generator Dokumen Berdesain + Gambar Web/Fandom + Musik Lavalink + Moderasi RBAC** — PDF WeasyPrint HTML/CSS, DOCX/PPTX/XLSX bertema + grafik, pencarian gambar Fandom/Wiki/web, musik Lavalink v4 (`youtube-plugin 2.0.0-rc.1`) + auto-leave voice, serta manajemen channel (`create_channel`, `edit_channel`, `delete_channel`) dengan konfirmasi tombol.

---

## Quick Start (GCP `e2-micro` — Discord + WhatsApp Bersamaan)

```bash
git clone https://github.com/ArcVielLouvent/proactive-discord-bot.git
cd proactive-discord-bot
cp .env.example .env
# Edit .env: isi DISCORD_TOKEN, LLM_API_KEY, dan opsional WA_PHONE_NUMBER (628xxx)
docker compose up -d --build
```

Untuk menautkan nomor WhatsApp (cukup sekali, tersimpan permanen di volume `wa-auth`):
```bash
docker compose logs -f wa-bridge
```
Scan QR (atau masukkan 8-digit Pairing Code jika `WA_PHONE_NUMBER` diisi) lewat **WhatsApp → Perangkat Tertaut (Linked Devices)**.
