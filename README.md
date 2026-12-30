# Yume — Proactive Discord Bot

**Yume** adalah bot Discord proaktif berkarakter cewek yang ramah, hangat, dan sigap, dibangun dengan arsitektur **Event-Driven + LLM Tool Calling + Dynamic GitHub Agent Skills** dan 5 modul inti:

1. **Sistem Skill Terintegrasi Langsung dari Repo GitHub Publik (`bot/services/skills.py` & `/skills`)** — Otomatis menyinkronkan & men-cache ~60 skill publik berformat `SKILL.md` langsung dari:
   - **`anthropics/skills`** (`skills/`): `docx`, `pdf`, `pptx`, `xlsx`, `doc-coauthoring`, `internal-comms`, `frontend-design`, `brand-guidelines`, `canvas-design`, `theme-factory`, `mcp-builder`, `web-artifacts-builder`, `webapp-testing`, `skill-creator`, dll.
   - **`obra/superpowers`** (`skills/`): `brainstorming`, `writing-plans`, `executing-plans`, `systematic-debugging`, `test-driven-development`, `requesting-code-review`, `verification-before-completion`, dll.
   - **`addyosmani/agent-skills`** (`skills/`): `documentation-and-adrs`, `api-and-interface-design`, `planning-and-task-breakdown`, `security-and-hardening`, `performance-optimization`, `spec-driven-development`, dll.
   - Admin bisa menambahkan repo skill publik lain secara langsung via `.env` (`SKILL_REPOS`) atau slash command `/skills add_repo`.
2. **Pembuat Dokumen Lengkap (`.docx`, `.xlsx`, `.pptx`, `.pdf`, `.md`, `.csv`, `.txt`, `.html`)** — Bekerja sama dengan skill `docx`/`xlsx`/`pptx`/`pdf`/`frontend-design` untuk menghasilkan file Word ber-tabel & heading, Excel multi-sheet lengkap dengan rumus (`=SUM(...)`), slide PowerPoint 16:9 (tema `light`/`dark` + speaker notes), PDF, hingga halaman HTML, ditambah ringkasan riwayat channel.
3. **Musik Multi-Platform + NLP Anti-Salah** — Didukung **Lavalink v4 + LavaSrc + YouTube Plugin** (YouTube Music, Spotify, SoundCloud, Apple Music, Deezer) dengan *anti-mismatch scoring* dan **Discord Select Menu** disambiguasi.
4. **Moderasi & Server Management Aman (NLP + RBAC + Konfirmasi)** — Buat/hapus channel, timeout/kick/ban, purge pesan, dan kelola role dengan cek izin + hierarki di level kode serta tombol konfirmasi (`Eksekusi` / `Batal`).
5. **Tanya Jawab + Web Search + Page Reader + Proactive Layer** — Multi-provider search (**Tavily -> Brave -> DuckDuckGo gratis**), pembaca website (`r.jina.ai` + BeautifulSoup4, anti-SSRF), auto-delete scam/phishing tanpa membakar token LLM, proteksi flood, dan *Unanswered Question Helper* opsional.

---

## Quick Start (Docker Compose — Siap untuk GCP `e2-micro` & Server Linux)

```bash
git clone https://github.com/ArcVielLouvent/proactive-discord-bot.git
cd proactive-discord-bot
cp .env.example .env
# Edit .env dan isi DISCORD_TOKEN serta LLM_API_KEY (Gemini Free Tier: gemini-helium / gemini-3.5-flash-lite)
docker compose up -d --build
```

> **Tip Discord Developer Portal:** Atur nama aplikasi/bot menjadi **Yume** dan pasang foto profil cewek sesuai gaya servermu di menu **Bot -> Icon / Username**.

## Menjalankan Unit Test

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pytest pytest-asyncio ruff pyyaml
ruff check bot tests
pytest -v
```

---

## Contoh Penggunaan dengan Yume di Discord

- **Dokumen via Skill GitHub:**
  - `@Yume buatkan proposal sponsorship event kampus dalam bentuk file Word (.docx)` *(Yume otomatis memuat skill `docx` + `doc-coauthoring` lalu mengirim `.docx`)*
  - `@Yume buatkan pitch deck 6 slide tema dark untuk produk SaaS analytics (.pptx)` *(memuat skill `pptx`)*
  - `@Yume buatkan tracker anggaran bulanan multi-sheet pakai rumus SUM dalam Excel (.xlsx)` *(memuat skill `xlsx`)*
- **Kelola Skill GitHub:** `/skills list`, `/skills info docx`, `/skills sync`, `/skills add_repo owner/repo:main:skills`
- **Musik:** `@Yume putar lagu opening Frieren yang dinyanyiin Yoasobi` atau `/play https://open.spotify.com/track/...`
- **Web Search & Riset:** `@Yume cari update terbaru Next.js lalu rangkum fitur pentingnya jadi PDF`
- **Server Management & Moderasi:** `@Yume buatkan text channel #riset-ai di kategori Projects` atau `@Yume timeout @user 15 menit karena spam`
