# Yume — Proactive Discord Bot

**Yume** adalah bot Discord proaktif berkarakter cewek yang ramah, hangat, dan sigap, dibangun dengan arsitektur **Event-Driven + LLM Tool Calling** dan 4 modul inti:

1. **Musik Multi-Platform + NLP Anti-Salah** — Didukung **Lavalink v4 + LavaSrc + YouTube Plugin** (YouTube Music, Spotify, SoundCloud, Apple Music, Deezer). Link langsung diteruskan tanpa LLM; permintaan bahasa alami diekstrak menjadi `artist` + `track`, dinilai dengan scoring anti-mismatch (menghindari *nightcore/cover/live/remix* kecuali diminta), dan menampilkan **Discord Select Menu** bila hasil ambigu.
2. **Moderasi & Server Management Aman (NLP + RBAC + Konfirmasi)** — Pembuatan/penghapusan channel, timeout/kick/ban, purge pesan, dan manajemen role via bahasa alami. Setiap aksi melewati validasi permission + hierarki role di level kode (`bot/services/rbac.py`) serta **tombol Konfirmasi (`Eksekusi` / `Batal`)** sebelum dieksekusi.
3. **Tanya Jawab + Web Search + Page Reader** — Multi-provider search (**Tavily -> Brave -> DuckDuckGo gratis**) plus pembaca isi website (**r.jina.ai** dengan fallback **BeautifulSoup4**) lengkap dengan proteksi anti-SSRF.
4. **Pembuat File (`.md`, `.pdf`, `.csv`, `.txt`) & Ringkasan Channel** — Ekspor riset atau rangkum 10–100 pesan terakhir channel/thread langsung menjadi file yang bisa diunduh di Discord.

Plus **Proactive Layer (Zero-Token Layer 1)**: auto-delete pesan scam/phishing, proteksi flood, dan *Unanswered Question Helper* opsional untuk channel `#help`.

---

## Quick Start (Docker Compose — Direkomendasikan)

```bash
git clone https://github.com/ArcVielLouvent/proactive-discord-bot.git
cd proactive-discord-bot
cp .env.example .env
# Edit .env dan isi DISCORD_TOKEN serta LLM_API_KEY
docker compose up -d --build
```

> **Tip Discord Developer Portal:** Atur nama aplikasi/bot menjadi **Yume** dan pasang foto profil cewek sesuai gaya servermu di menu **Bot -> Icon / Username**.

## Menjalankan Lokal (Tanpa Docker untuk Bot)

1. Jalankan Lavalink v4 (bisa lewat Docker saja: `docker compose up -d lavalink`).
2. Buat virtual environment & install dependensi:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. Set `LAVALINK_URI=http://localhost:2333` di `.env`, lalu jalankan:
   ```bash
   python -m bot.main
   ```

## Menjalankan Unit Test Lokal

```bash
pip install pytest pytest-asyncio ruff pyyaml
ruff check bot tests
pytest -v
```

*(Opsional)* Untuk mengaktifkan GitHub Actions CI, salin `docs/ci.yml.example` ke `.github/workflows/ci.yml` lalu push dari lokal.

---

## Contoh Penggunaan dengan Yume di Discord

- **Musik:** `@Yume putar lagu opening Frieren yang dinyanyiin Yoasobi` atau `/play https://open.spotify.com/track/...`
- **Web Search + Baca Halaman:** `@Yume cari update terbaru Next.js 16 lalu rangkum fitur pentingnya`
- **Buat File:** `@Yume rangkum 50 pesan terakhir di channel ini jadi file PDF` atau `@Yume buatkan tabel perbandingan PostgreSQL vs MySQL dalam format CSV`
- **Server Management & Moderasi:** `@Yume buatkan text channel #riset-ai di kategori Projects` atau `@Yume timeout @user 15 menit karena spam`
