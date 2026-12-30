# Yume — Proactive Discord Bot

**Yume** adalah bot Discord proaktif berkarakter cewek yang ramah, hangat, dan sigap, dibangun dengan arsitektur **Event-Driven + LLM Tool Calling + Agent Skills Registry** dan 5 modul inti:

1. **Sistem Skill Terintegrasi Langsung dari Repo Publik GitHub (`SKILL.md`)** — Yume otomatis menarik dan mengindeks puluhan skill berstandar terbuka dari repositori publik GitHub tanpa terkena rate-limit REST API (via tarball `codeload.github.com` + cache lokal di `data/skills/`):
   - **`anthropics/skills`** (`skills/`): `docx`, `pdf`, `pptx`, `xlsx`, `doc-coauthoring`, `internal-comms`, `brand-guidelines`, `canvas-design`, `frontend-design`, `algorithmic-art`, `mcp-builder`, `skill-creator`, `theme-factory`, `web-artifacts-builder`, `webapp-testing`, `slack-gif-creator`, dll.
   - **`obra/superpowers`** (`skills/`): `brainstorming`, `writing-plans`, `systematic-debugging`, `test-driven-development`, `requesting-code-review`, dll.
   - Dapat ditambah repo publik GitHub lain melalui variabel `SKILL_REPOS` di `.env` atau skill lokal di folder `skills/`.
2. **Engine Pembuat Dokumen & Artefak Lengkap** — Menghasilkan file asli siap unduh langsung ke Discord: **Word (`.docx`)**, **Excel multi-sheet + formula (`.xlsx`)**, **PowerPoint 16:9 + speaker notes (`.pptx`)**, **PDF (`.pdf`)**, **HTML (`.html`)**, **Markdown (`.md`)**, **CSV (`.csv`)**, dan **TXT (`.txt`)**, serta rangkuman riwayat channel.
3. **Musik Multi-Platform + NLP Anti-Salah** — Didukung **Lavalink v4 + LavaSrc + YouTube Plugin** (YouTube Music, Spotify, SoundCloud, Apple Music, Deezer) dengan scoring anti-mismatch dan **Discord Select Menu** disambiguasi.
4. **Moderasi & Server Management Aman (NLP + RBAC + Konfirmasi)** — Pembuatan/penghapusan channel, timeout/kick/ban, purge pesan, dan manajemen role dengan validasi permission + hierarki role di level kode (`bot/services/rbac.py`) serta **tombol Konfirmasi (`Eksekusi` / `Batal`)**.
5. **Tanya Jawab + Web Search + Page Reader + Layer Proaktif** — Multi-provider search (**Tavily -> Brave -> DuckDuckGo gratis**), pembaca isi website (**r.jina.ai** + fallback **BeautifulSoup4** anti-SSRF), auto-delete scam/phishing, proteksi flood, dan *Unanswered Question Helper* opsional untuk `#help`.

---

## Quick Start (Docker Compose — GCP / Server)

```bash
git clone https://github.com/ArcVielLouvent/proactive-discord-bot.git
cd proactive-discord-bot
cp .env.example .env
# Edit .env dan isi DISCORD_TOKEN serta LLM_API_KEY (default: Gemini Free Tier)
docker compose up -d --build
```

## Menjalankan Unit Test Lokal

```bash
pip install -r requirements.txt pytest pytest-asyncio ruff pyyaml
ruff check bot tests
pytest -v
```

---

## Contoh Penggunaan dengan Yume di Discord

- **Cek & Sync Skill:** `/skills list`, `/skills info docx`, `/skills sync`
- **Buat Dokumen Word / Excel / PPT / PDF:**
  - `@Yume buatkan proposal kerja sama komunitas dalam file .docx`
  - `@Yume buatkan tracker anggaran bulanan multi-sheet pakai formula SUM dalam file .xlsx`
  - `@Yume buatkan slide presentasi 6 halaman tentang arsitektur microservices dalam file .pptx`
  - `@Yume rangkum 50 pesan terakhir di channel ini jadi file PDF`
- **Skill Lainnya:** `@Yume pakai skill brainstorming buat bantu aku rancang ide proyek SaaS` atau `@Yume buatkan landing page modern dalam file .html`
- **Musik:** `@Yume putar lagu opening Frieren yang dinyanyiin Yoasobi` atau `/play https://open.spotify.com/track/...`
- **Web Search + Baca Halaman:** `@Yume cari update terbaru Docker lalu rangkum poin pentingnya`
- **Server Management & Moderasi:** `@Yume buatkan text channel #riset-ai di kategori Projects` atau `@Yume timeout @user 15 menit karena spam`
