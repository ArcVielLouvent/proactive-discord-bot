# Yume — Proactive Discord Bot

**Yume** adalah bot Discord AI proaktif berkarakter cewek yang ramah, hangat, dan sigap, dibangun dengan arsitektur **Event-Driven + LLM Tool Calling + Agent Skills Registry + Proactive Discussion Engine** dengan 6 kemampuan inti:

1. **Proaktif Ikut Nimbrung & Berdiskusi (Tanpa Perlu Di-Tag, Diam Saat Sepi)** — Yume menyimak obrolan aktif di channel (2-layer filter hemat token + debounce 3 detik + keputusan `[PASS]` mandiri). Saat server/channel ramai berdiskusi, ada yang melempar pertanyaan/opini terbuka, atau obrolan nyambung dengan Yume, ia langsung ikut nimbrung singkat dan natural. Saat channel sepi atau cuma pesan receh (`p`, `wkwk`, `ok`), Yume diam 100%. Bisa dikontrol langsung lewat `/proactive status`, `/proactive toggle`, dan `/proactive channel`.
2. **Sistem Skill Terintegrasi Langsung dari Repo Publik GitHub (`SKILL.md`)** — Yume otomatis menarik dan mengindeks **34+ skill** berstandar terbuka dari **`anthropics/skills`** (`pdf`, `docx`, `pptx`, `xlsx`, `theme-factory`, `canvas-design`, `frontend-design`, `doc-coauthoring`, `internal-comms`, dll.) dan **`obra/superpowers`** (`brainstorming`, `writing-plans`, `systematic-debugging`, dll.) tanpa rate-limit REST API, dengan auto-loading wajib sesuai jenis tugas.
3. **Engine Pembuat Dokumen Berdesain + Gambar + Grafik** — Menghasilkan dokumen publikasi siap unduh langsung ke Discord: **PDF via WeasyPrint (HTML+CSS)**, **Word (`.docx`)**, **PowerPoint 16:9 + kartu KPI (`.pptx`)**, **Excel multi-sheet + formula + native chart (`.xlsx`)**, **HTML (`.html`)**, **Markdown (`.md`)**, **CSV (`.csv`)**, dan **TXT (`.txt`)**, lengkap dengan pencarian gambar web (`search_images`) dan grafik visual otomatis.
4. **Musik Multi-Platform + NLP Anti-Salah** — Didukung **Lavalink v4 + youtube-plugin 1.18.2 + LavaSrc 4.8.3** dengan scoring anti-mismatch dan **Discord Select Menu** disambiguasi.
5. **Moderasi & Server Management Aman (NLP + RBAC + Konfirmasi)** — Pembuatan/penghapusan channel, timeout/kick/ban, purge pesan, dan manajemen role dengan validasi permission + hierarki role (`bot/services/rbac.py`) serta **tombol Konfirmasi (`Eksekusi` / `Batal`)**.
6. **Web Search + Page Reader + Auto-Mod Layer 1** — Multi-provider search (**Tavily -> Brave -> DuckDuckGo**), pembaca halaman (**r.jina.ai** + **BeautifulSoup4** anti-SSRF), auto-delete scam/phishing, proteksi flood, dan *Unanswered Question Helper* untuk `#help`.

---

## Quick Start (Docker Compose — GCP / Server)

```bash
git clone https://github.com/ArcVielLouvent/proactive-discord-bot.git
cd proactive-discord-bot
cp .env.example .env
# Edit .env dan isi DISCORD_TOKEN serta LLM_API_KEY (default: Gemini Free Tier)
docker compose up -d --build
```

## Contoh Penggunaan di Discord

- **Ngobrol Proaktif (Tanpa Tag):** Cukup ngobrol seperti biasa di channel bersama teman atau lempar pertanyaan/opini — Yume akan ikut nimbrung otomatis saat relevan, dan diam total saat channel sepi.
- **Atur Mode Proaktif:** `/proactive status`, `/proactive channel mute`, `/proactive channel allow`, `/proactive toggle false`
- **Cek & Sync Skill:** `/skills list`, `/skills info pdf`, `/skills sync`
- **Buat Dokumen Berdesain + Gambar:**
  - `@Yume buatkan laporan PDF tentang energi surya dengan desain menarik, tema emerald, disertai gambar dan grafik`
  - `@Yume buatkan presentasi 5 slide .pptx tentang microservices tema midnight lengkap dengan gambar dan kartu statistik`
- **Musik & Moderasi:** `/play <judul/link>`, `@Yume buatkan text channel #riset-ai`
