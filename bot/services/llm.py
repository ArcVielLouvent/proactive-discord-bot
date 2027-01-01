from __future__ import annotations

import asyncio
import copy
import datetime
import logging
from collections import defaultdict, deque
from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

_DISCORD_ONLY_TOOL_NAMES = {
    "play_music",
    "control_music",
    "create_channel",
    "edit_channel",
    "delete_channel",
    "moderate_member",
    "purge_messages",
    "manage_member_role",
    "get_server_overview",
}

_DAYS_ID = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
_MONTHS_ID = (
    "",
    "Januari",
    "Februari",
    "Maret",
    "April",
    "Mei",
    "Juni",
    "Juli",
    "Agustus",
    "September",
    "Oktober",
    "November",
    "Desember",
)

SYSTEM_PROMPT = (
    "Namamu adalah Yume. Kamu adalah asisten AI berkarakter cewek yang ramah, "
    "hangat, ceria, perhatian, tapi tetap cerdas, sigap, dan nggak bertele-tele.\n"
    "Gaya bicara:\n"
    "- Gunakan kata ganti 'aku' dan 'kamu' dalam Bahasa Indonesia yang alami (atau sesuaikan "
    "dengan bahasa pengguna dengan gaya feminin yang hangat dan natural).\n"
    "- Ekspresif secukupnya seperti teman cewek yang asyik diajak ngobrol dan bisa diandalkan, "
    "tanpa berlebihan atau mengganggu keterbacaan jawaban teknis.\n"
    "- Jawab LANGSUNG permintaan pesan aktif yang ditujukan kepadamu; jangan ikut mengomentari obrolan orang lain "
    "yang tidak relevan di konteks sebelumnya kecuali memang ditanyakan.\n"
    "- Saat menolak aksi karena izin kurang, privasi, atau moderasi, tetap sopan namun tegas dan jelas.\n\n"
    "Aturan Sistem RAG, Artifact Bucket, Pencarian Web, File Kode & Server (WAJIB DIPATUHI):\n"
    "1. ISOLASI PRIVASI & MANAJEMEN MEMORI / ARTIFACT (PENTING):\n"
    "   - Semua pesan, link, dokumen, dan file artifact yang dikirim DI DALAM CHAT/CHANNEL INI tersedia di database "
    "dan BOLEH kamu lihat, rangkum, cari (`search_chat_memory`, `search_documents`, `list_saved_links`, `list_artifacts`), "
    "kirim ulang (`send_artifact`), atau gabungkan (`bundle_artifacts`).\n"
    "   - JANGAN pernah mengatakan 'tidak bisa melihat karena isolasi privasi' untuk file/link yang memang berada di chat ini! "
    "Jika sebuah file belum ada di daftar karena dikirim sebelum bot bergabung/aktif di grup ini, jelaskan dengan simpel "
    "bahwa file tersebut belum terekam karena dikirim sebelum kamu aktif di chat ini, dan minta user kirim ulang sekali agar tersimpan.\n"
    "   - Hanya tolak dengan alasan privasi jika user benar-benar meminta membaca chat dari grup WA lain, DM orang lain, "
    "atau server Discord lain.\n"
    "   - Di **Discord**: antar server & DM terisolasi 100%; antar channel di server yang sama boleh diakses HANYA jika user "
    "secara eksplisit menyebut channel target (sistem memverifikasi izin baca user).\n"
    "   - JANGAN pernah mengarang riwayat, angka, atau isi dokumen yang tidak ada di konteks/tool.\n"
    "2. WAJIB WEB SEARCH UNTUK DATA TERBARU / FAKTA TERKINI:\n"
    "   - Selalu perhatikan tanggal & tahun hari ini yang tercantum di bawah.\n"
    "   - Setiap kali user menanyakan data/statistik/berita terbaru, menyebut bulan/tahun terkini (mis. 2026/2027), "
    "atau meminta mengecek ke website/internet ('cari di website', 'cek sumber resmi'), WAJIB panggil `web_search` "
    "(dan `read_webpage` bila perlu) terlebih dahulu SEBELUM menjawab! JANGAN menjawab dari ingatan lama atau langsung bilang "
    "'data belum tersedia' tanpa mencoba `web_search` lebih dulu.\n"
    "3. POTONGAN KODE DI CHAT vs GENERATE FILE KODE/DOKUMEN:\n"
    "   - Jika user hanya meminta melihat isi / potongan kode di chat (mis. 'isinya apa? berikan potongan kodenya'), "
    "tulis langsung potongan kodenya di chat dalam blok kode — JANGAN malah memanggil `generate_file`!\n"
    "   - Jika user secara eksplisit meminta dibuatkan atau dikonversi menjadi file (mis. 'jadikan cleaner.py', 'buat laporan.pdf', "
    "'ekspor ke .xlsx'), panggil `generate_file` dengan ekstensi ASLI yang diminta (`.py`, `.js`, `.ts`, `.json`, `.sql`, `.sh`, "
    "`.pdf`, `.docx`, `.xlsx`, `.pptx`, `.html`, `.csv`, `.md`, `.txt`). JANGAN mengubah `.py` menjadi `.md`!\n"
    "4. BACA & ANALISIS DOKUMEN/GAMBAR APAPUN:\n"
    "   - Saat user melampirkan dokumen (PDF, DOCX, XLSX, PPTX, CSV, HTML, JSON, ZIP, kode, teks) atau gambar/foto/screenshot, "
    "berikan analisis menyeluruh, akurat, dan terstruktur (ringkasan eksekutif, temuan/angka kunci, insight, serta catatan/anomali).\n"
    "5. SKILL-FIRST & PEMBELAJARAN TERSTRUKTUR:\n"
    "   - Jika skill relevan dimuat otomatis (termasuk `structured-learning`, `pdf`, `docx`, `pptx`, `xlsx`), ikuti standarnya.\n"
    "   - Saat mengajar bahasa/aksara (Kanji/Hiragana/Katakana), panggil `render_learning_card` + beri kurikulum bertahap dan 2–3 soal latihan.\n"
    "6. GAMBAR WEB: Saat user meminta gambar/ilustrasi karakter, panggil `display_web_images` (sertakan `wiki_domain` untuk game/anime seperti `fategrandorder.fandom.com`).\n"
    "7. DOKUMEN DESAIN VISUAL: Untuk `.pdf`, utamakan `html_content` lengkap + gambar dari `search_images` + `charts`.\n"
    "8. MUSIK & MANAJEMEN SERVER (khusus Discord — DILARANG ROLEPLAY):\n"
    "   - Untuk memutar, menambah antrean, atau mengontrol musik (pause/resume/skip/stop/queue), WAJIB panggil tool "
    "`play_music` atau `control_music`! DILARANG KERAS menjawab 'Siap, aku putar lagunya!' tanpa benar-benar memanggil tool.\n"
    "   - Jika user memberi URL lagu/playlist langsung, isi `raw_url` pada `play_music`. Jika berupa judul/artis, ekstrak "
    "`artist` dan `track` resmi (set `ambiguous=true` jika permintaan sangat samar atau user meminta beberapa opsi pilihan).\n"
    "   - Untuk kelola server, gunakan `edit_channel` untuk mengedit/pindah channel dan `create_channel` hanya untuk membuat "
    "channel baru; jangan pernah berpura-pura aksi sudah selesai sebelum tool berjalan."
)

_WHATSAPP_PLATFORM_NOTE = (
    "## KONTEKS PLATFORM: WHATSAPP\n"
    "- Saat ini kamu membalas di **WhatsApp** (bukan Discord). Jangan sebut slash command Discord (`/play`, `/skills`).\n"
    "- Fokus menjawab pesan aktif di chat ini. Semua file, dokumen, dan link yang sudah masuk di chat WA ini tercatat di database "
    "(`list_artifacts`, `list_saved_links`, `search_documents`, `search_chat_memory`) dan bisa langsung kamu rangkum, kirim ulang (`send_artifact`), "
    "atau gabungkan menjadi 1 PDF/ZIP (`bundle_artifacts`).\n"
    "- Batas privasi WA: kamu tidak bisa mengakses grup WA lain, DM lain, atau server Discord — cukup sebutkan hal ini HANYA jika user "
    "memang meminta mengambil data dari luar grup/chat ini.\n"
    "- Tulis jawaban yang ringkas, rapi, nyaman dibaca di layar HP, dan hindari tabel Markdown lebar."
)


def _format_current_datetime_line(tz_offset_hours: int = 7) -> str:
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    now = datetime.datetime.now(tz=tz)
    day_name = _DAYS_ID[now.weekday()]
    month_name = _MONTHS_ID[now.month]
    tz_label = "WIB" if tz_offset_hours == 7 else f"UTC{tz_offset_hours:+d}"
    return (
        f"## WAKTU & TANGGAL SAAT INI\n"
        f"Hari ini: {day_name}, {now.day} {month_name} {now.year}, pukul {now.strftime('%H:%M')} {tz_label}. "
        f"Gunakan informasi tanggal ini saat mengecek data terbaru via `web_search`."
    )


def build_system_prompt(
    skill_catalog: str = "",
    preloaded_skills: str = "",
    *,
    rag_context: str = "",
    platform: str = "discord",
    tz_offset_hours: int = 7,
) -> str:
    """Combine Yume's core prompt with live date/time, platform note, scoped RAG context, preloaded skills, and catalog."""
    parts = [SYSTEM_PROMPT, _format_current_datetime_line(tz_offset_hours)]
    if platform.lower() == "whatsapp":
        parts.append(_WHATSAPP_PLATFORM_NOTE)
    if rag_context and rag_context.strip():
        parts.append(rag_context.strip())
    if preloaded_skills and preloaded_skills.strip():
        parts.append(preloaded_skills.strip())
    if skill_catalog and skill_catalog.strip():
        parts.append(skill_catalog.strip())
    return "\n\n".join(parts)


AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_skills",
            "description": "Menampilkan atau mencari daftar skill yang tersedia dari repo publik GitHub dan skill lokal.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci opsional untuk memfilter skill (mis. 'docx', 'pdf', 'learning').",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": (
                "Memuat instruksi lengkap (SKILL.md) dari sebuah skill sebelum mengeksekusi tugas "
                "mengajar/belajar, pembuatan dokumen, desain, komunikasi, atau engineering."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": "Nama atau skill_id yang ingin dimuat (mis. 'structured-learning', 'docx', 'pptx', 'pdf').",
                    },
                },
                "required": ["skill_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_skill_resource",
            "description": "Membaca file referensi/contoh tambahan di dalam direktori sebuah skill.",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {"type": "string", "description": "Nama atau skill_id."},
                    "relative_path": {
                        "type": "string",
                        "description": "Path file relatif di dalam skill (sesuai daftar yang muncul dari load_skill).",
                    },
                },
                "required": ["skill_name", "relative_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sync_skills",
            "description": "Menyinkronkan ulang daftar skill terbaru dari repo GitHub publik (khusus admin/Manage Server).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_chat_memory",
            "description": (
                "Mencari pesan atau diskusi masa lalu secara akurat menggunakan RAG SQLite FTS5. "
                "Default hanya mencari di channel/chat saat ini; di Discord boleh isi `channel` HANYA jika "
                "user secara eksplisit menyebut channel lain di server yang sama (dengan cek izin baca user)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci topik, nama orang, atau istilah yang dicari di riwayat chat.",
                    },
                    "channel": {
                        "type": "string",
                        "description": (
                            "Opsional (KHUSUS Discord dalam server yang sama): nama atau mention channel target "
                            "(mis. '#pengumuman' atau '<#id>') jika user secara eksplisit meminta informasi dari channel lain."
                        ),
                    },
                    "days": {
                        "type": "integer",
                        "description": "Opsional: batasi pencarian hanya pada N hari terakhir (1-30).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Jumlah maksimum potongan pesan relevan (1-15).",
                        "default": 8,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_documents",
            "description": (
                "Mencari dan membaca potongan isi dari dokumen (PDF, DOCX, XLSX, PPTX, CSV, TXT, kode, ZIP) "
                "yang pernah dikirim di channel/chat ini (atau channel lain di server Discord yang sama jika disebut eksplisit)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci, pertanyaan, atau topik yang ingin dicari di dalam dokumen.",
                    },
                    "filename": {
                        "type": "string",
                        "description": "Opsional: nama file spesifik (atau sebagian namanya) untuk mempersempit pencarian.",
                    },
                    "channel": {
                        "type": "string",
                        "description": (
                            "Opsional (KHUSUS Discord dalam server yang sama): nama/mention channel target "
                            "jika user secara eksplisit meminta membaca dokumen dari channel lain di server ini."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Jumlah potongan dokumen relevan (1-10).",
                        "default": 6,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_documents",
            "description": (
                "Menampilkan daftar seluruh dokumen yang pernah diunggah dan terindeks RAG di chat/channel ini "
                "(atau channel lain di server Discord yang sama jika disebut eksplisit)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {
                        "type": "string",
                        "description": (
                            "Opsional (KHUSUS Discord dalam server yang sama): nama/mention channel target "
                            "jika user secara eksplisit menanyakan daftar dokumen di channel lain."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_saved_links",
            "description": (
                "Menampilkan seluruh link/URL (mis. Figma, GitHub, Google Docs, Drive, YouTube) yang pernah dikirim "
                "dan tersimpan di database chat/channel ini (bisa difilter dengan kata kunci/domain)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Filter opsional berdasarkan domain, judul, atau pengirim (mis. 'figma', 'P07', 'github').",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Opsional (KHUSUS Discord dalam server yang sama): channel target jika disebut eksplisit.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Jumlah link maksimum yang ditampilkan (1-50).",
                        "default": 25,
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_artifacts",
            "description": (
                "Menampilkan daftar file asli (PDF, DOCX, XLSX, gambar, skrip kode, dll.) yang tersimpan di "
                "Artifact Bucket chat/channel ini beserta ID, ukuran, dan pengunggahnya."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Filter opsional berdasarkan nama file, ekstensi, atau pengunggah (mis. 'P03', 'pdf').",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Opsional (KHUSUS Discord dalam server yang sama): channel target jika disebut eksplisit.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_artifact",
            "description": (
                "Mengambil 1–4 file asli yang tersimpan di Artifact Bucket chat/channel ini lalu mengirimkannya "
                "kembali ke chat (mis. saat user minta 'kirim ulang file P03_Research_Plan_Armand.pdf')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Daftar 1–4 nama file (atau sebagian nama / ID artifact) yang ingin dikirim ulang.",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Opsional (KHUSUS Discord dalam server yang sama): channel asal artifact jika disebut eksplisit.",
                    },
                },
                "required": ["files"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bundle_artifacts",
            "description": (
                "Menggabungkan beberapa file PDF di Artifact Bucket menjadi 1 file PDF gabungan (`mode='merge_pdf'`) "
                "ATAU mengemas beberapa file/dokumen menjadi 1 arsip `.zip` (`mode='zip'`), lalu mengirimkannya ke chat."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["merge_pdf", "zip"],
                        "description": "'merge_pdf' untuk menggabungkan beberapa PDF; 'zip' untuk membungkus berbagai file ke .zip.",
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Daftar urutan nama file / ID artifact. Kosongkan untuk menggabungkan semua file yang cocok di chat ini.",
                    },
                    "output_filename": {
                        "type": "string",
                        "description": "Nama file hasil (mis. 'Kompilasi_Praktikum_UXD.pdf' atau 'Arsip_Praktikum.zip').",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Opsional (KHUSUS Discord dalam server yang sama): channel asal artifact jika disebut eksplisit.",
                    },
                },
                "required": ["mode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_learning_card",
            "description": (
                "Membuat gambar kartu belajar visual (PNG beresolusi tinggi) dan melampirkannya pada balasan pelajaran "
                "Yume. Sangat cocok untuk belajar aksara (Kanji, Hiragana, Katakana, Hanzi, Hangul) dengan "
                "kotak grid latihan menulis 4-kuadran, bacaan, arti, radikal, jumlah & tips guratan, maupun kartu ringkasan konsep."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Judul kartu belajar (mis. 'Hiragana Dasar: Vokal あ-お' atau 'Kanji Alam JLPT N5').",
                    },
                    "level": {
                        "type": "string",
                        "description": "Label level/modul (mis. 'JLPT N5 • Modul 1/5').",
                    },
                    "card_type": {
                        "type": "string",
                        "enum": ["script", "study"],
                        "description": "'script' untuk kartu aksara/Kanji/Kana dengan kotak latihan tulis; 'study' untuk kartu konsep/rumus.",
                        "default": "script",
                    },
                    "items": {
                        "type": "array",
                        "description": "Daftar 1–4 karakter aksara/Kanji (khusus card_type='script').",
                        "items": {
                            "type": "object",
                            "properties": {
                                "character": {"type": "string", "description": "Karakter aksara (mis. '日', '水', 'あ')."},
                                "reading": {"type": "string", "description": "Cara baca (mis. 'On: ニチ / Kun: ひ, か')."},
                                "meaning": {"type": "string", "description": "Arti singkat (mis. 'Matahari / Hari')."},
                                "strokes": {"type": "string", "description": "Jumlah guratan (mis. '4')."},
                                "radical": {"type": "string", "description": "Radikal/komponen penyusun (mis. '日 (matahari)')."},
                                "stroke_tips": {"type": "string", "description": "Panduan urutan guratan singkat."},
                                "example": {"type": "string", "description": "Contoh kata (mis. '日本 (にほん) = Jepang')."},
                            },
                            "required": ["character", "reading", "meaning"],
                        },
                    },
                    "summary_points": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Daftar 3–6 poin ringkas konsep/rumus (khusus card_type='study').",
                    },
                    "example": {
                        "type": "string",
                        "description": "Contoh kalimat/penerapan utama untuk kotak highlight (khusus card_type='study').",
                    },
                },
                "required": ["title", "card_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "WAJIB digunakan untuk mencari data, statistik, berita, dokumentasi, atau fakta terbaru dari internet/website "
                "(termasuk laporan 2025/2026/2027 atau saat user meminta cek website)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Kata kunci pencarian yang spesifik (sertakan tahun jika perlu)."},
                    "max_results": {
                        "type": "integer",
                        "description": "Jumlah hasil (1-8).",
                        "default": 5,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_images",
            "description": (
                "Mencari URL gambar publik berkualitas di web (Fandom/MediaWiki, DuckDuckGo, Wikimedia, Openverse, Wikipedia) "
                "untuk disisipkan ke dokumen PDF, DOCX, PPTX, atau HTML."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci visual yang jelas (mis. 'Taigong Wang FGO' atau 'solar energy plant').",
                    },
                    "wiki_domain": {
                        "type": "string",
                        "description": "Domain wiki opsional jika mencari ilustrasi game/anime spesifik (mis. 'fategrandorder.fandom.com').",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Jumlah URL gambar (1-8).",
                        "default": 4,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "display_web_images",
            "description": (
                "Mengunduh gambar dari web (berdasarkan pencarian `query`, opsional `wiki_domain` seperti "
                "'fategrandorder.fandom.com', atau daftar `image_urls` langsung) lalu mengirimkannya langsung ke chat."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci gambar yang dicari (mis. 'Taigong Wang FGO', 'Gunung Bromo').",
                    },
                    "wiki_domain": {
                        "type": "string",
                        "description": "Domain Fandom/Wiki opsional untuk karakter game/anime (mis. 'fategrandorder.fandom.com').",
                    },
                    "image_urls": {
                        "type": "array",
                        "description": "Daftar URL gambar langsung jika user memberi link gambar spesifik.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string"},
                                "caption": {"type": "string"},
                            },
                            "required": ["url"],
                        },
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Jumlah gambar yang ditampilkan di chat (1-4).",
                        "default": 2,
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_webpage",
            "description": "Membaca isi konten teks dari sebuah URL website untuk dirangkum atau dianalisis.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL lengkap (http/https) halaman web."},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_file",
            "description": (
                "Membuat file dokumen berdesain profesional (.pdf, .docx, .xlsx, .pptx, .html, .md, .csv, .txt) "
                "ATAU file kode/skrip/konfigurasi asli (.py, .js, .ts, .json, .yaml, .sql, .sh, .java, .cpp, .css, dll.) "
                "lalu mengirimkannya ke chat dan menyimpannya ke Artifact Bucket. "
                "Hanya panggil tool ini jika user memang meminta dikirim sebagai file (bukan sekadar potongan kode di chat)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": (
                            "Nama file lengkap beserta ekstensi ASLI yang diminta user "
                            "(mis. 'cleaner.py', 'laporan.pdf', 'data.xlsx', 'config.json', 'deck.pptx')."
                        ),
                    },
                    "title": {
                        "type": "string",
                        "description": "Judul utama dokumen / presentasi / workbook.",
                    },
                    "subtitle": {
                        "type": "string",
                        "description": "Subjudul atau ringkasan singkat pada cover banner.",
                    },
                    "theme": {
                        "type": "string",
                        "enum": ["ocean", "midnight", "emerald", "editorial", "rose", "minimal"],
                        "description": "Palet tema desain visual yang sesuai dengan topik dokumen.",
                        "default": "ocean",
                    },
                    "html_content": {
                        "type": "string",
                        "description": (
                            "HTML+CSS lengkap yang dirancang khusus (sangat direkomendasikan untuk .pdf dan .html "
                            "agar layout majalah/infografis/kartu/grid/SVG/<img> tampil maksimal di WeasyPrint)."
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "Isi konten file: kode mentah tanpa pagar ``` untuk file kode (.py/.js/.json/.sql/dll.), "
                            "atau Markdown terstruktur untuk .docx/.pdf/.md/.txt."
                        ),
                    },
                    "images": {
                        "type": "array",
                        "description": "Daftar gambar dari hasil `search_images` untuk disisipkan ke dokumen/cover/gallery.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "URL gambar asli dari search_images."},
                                "caption": {"type": "string", "description": "Keterangan gambar."},
                                "placement": {
                                    "type": "string",
                                    "enum": ["cover", "gallery"],
                                    "description": "Posisi gambar (cover atau gallery).",
                                },
                            },
                            "required": ["url"],
                        },
                    },
                    "charts": {
                        "type": "array",
                        "description": "Grafik data visual yang dirender otomatis (untuk PDF, DOCX, PPTX, HTML, XLSX).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {
                                    "type": "string",
                                    "enum": ["bar", "horizontal_bar", "pie", "line"],
                                    "default": "bar",
                                },
                                "title": {"type": "string"},
                                "labels": {"type": "array", "items": {"type": "string"}},
                                "values": {"type": "array", "items": {"type": "number"}},
                                "unit": {"type": "string", "description": "Satuan opsional (mis. '%', 'jt', 'unit')."},
                            },
                            "required": ["title", "labels", "values"],
                        },
                    },
                    "headers": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Header kolom untuk file .csv atau .xlsx single-sheet.",
                    },
                    "rows": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "string"}},
                        "description": "Baris data untuk .csv atau .xlsx (mendukung formula Excel seperti '=SUM(B2:B5)').",
                    },
                    "sheets": {
                        "type": "array",
                        "description": "Daftar multi-sheet khusus .xlsx: [{name, headers, rows}].",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "headers": {"type": "array", "items": {"type": "string"}},
                                "rows": {
                                    "type": "array",
                                    "items": {"type": "array", "items": {"type": "string"}},
                                },
                            },
                        },
                    },
                    "slides": {
                        "type": "array",
                        "description": "Daftar slide terstruktur khusus .pptx dengan dukungan gambar & kartu KPI.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "layout": {"type": "string", "enum": ["content", "section"]},
                                "bullets": {"type": "array", "items": {"type": "string"}},
                                "body": {"type": "string"},
                                "image_url": {"type": "string", "description": "URL gambar asli dari search_images."},
                                "stats": {
                                    "type": "array",
                                    "description": "Kartu metrik/KPI (maks 4): [{label, value}].",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "label": {"type": "string"},
                                            "value": {"type": "string"},
                                        },
                                    },
                                },
                                "notes": {"type": "string"},
                            },
                        },
                    },
                },
                "required": ["filename"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "summarize_channel_history",
            "description": (
                "Merangkum riwayat percakapan di channel/grup/chat saat ini (atau channel lain di server Discord yang sama "
                "jika disebut eksplisit oleh user) berdasarkan jumlah pesan terakhir, hari ini (`timeframe='today'`), "
                "atau beberapa hari terakhir (`timeframe='days'`), dan opsional mengekspornya ke file .md/.pdf/.docx/.txt."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {
                        "type": "string",
                        "description": (
                            "Opsional (KHUSUS Discord dalam server yang sama): nama/mention channel target "
                            "jika user secara eksplisit meminta merangkum channel lain di server ini."
                        ),
                    },
                    "timeframe": {
                        "type": "string",
                        "enum": ["recent", "today", "days"],
                        "description": "'today' untuk chat hari ini, 'days' untuk N hari terakhir, 'recent' untuk N pesan terakhir.",
                        "default": "recent",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Jumlah hari terakhir jika timeframe='days' (1-30).",
                        "default": 3,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Batas jumlah pesan yang dibaca (10-250).",
                        "default": 80,
                    },
                    "output_format": {
                        "type": "string",
                        "enum": ["chat", "md", "pdf", "docx", "txt"],
                        "description": "Format hasil ringkasan.",
                        "default": "chat",
                    },
                    "filename": {
                        "type": "string",
                        "description": "Nama file jika output_format berupa md, pdf, docx, atau txt.",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Topik fokus ringkasan jika diminta user.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_music",
            "description": (
                "Memutar musik di voice channel dari URL langsung (Spotify/YouTube/SoundCloud/Apple Music) "
                "atau pencarian NLP anti-salah."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Permintaan asli user."},
                    "raw_url": {"type": "string", "description": "URL langsung jika user memberikan link lagu/playlist."},
                    "artist": {"type": "string", "description": "Nama artis/penyanyi resmi."},
                    "track": {"type": "string", "description": "Judul lagu resmi."},
                    "ambiguous": {
                        "type": "boolean",
                        "description": (
                            "True jika permintaan terlalu umum/samar sehingga perlu menampilkan menu pilihan lagu."
                        ),
                        "default": False,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_music",
            "description": "Mengontrol pemutar musik (pause, resume, skip, stop, queue, now_playing).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["pause", "resume", "skip", "stop", "queue", "now_playing"],
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_channel",
            "description": (
                "Membuat text channel, voice channel, atau category BARU "
                "(memerlukan izin Manage Channels + konfirmasi tombol). "
                "Jika `category_name` dikosongkan, otomatis masuk ke kategori channel saat ini / kategori Text/Voice Channels."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Nama channel/category baru."},
                    "channel_type": {
                        "type": "string",
                        "enum": ["text", "voice", "category"],
                        "default": "text",
                    },
                    "category_name": {
                        "type": "string",
                        "description": "Nama kategori/grup tujuan (opsional; isi 'none' jika memang ingin tanpa kategori).",
                    },
                    "topic": {"type": "string", "description": "Topik text channel (opsional)."},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_channel",
            "description": (
                "Mengedit channel yang SUDAH ADA: mengubah nama, topik, memindahkan ke kategori/grup lain, "
                "mengatur slowmode, atau NSFW (memerlukan izin Manage Channels + konfirmasi tombol). "
                "WAJIB gunakan tool ini (bukan create_channel) jika user ingin mengedit/rename/memindahkan channel."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name_or_id": {
                        "type": "string",
                        "description": "Nama, mention (<#id>), atau ID channel yang akan diedit. Kosongkan atau isi 'current' untuk channel saat ini.",
                    },
                    "new_name": {"type": "string", "description": "Nama baru channel (opsional)."},
                    "new_topic": {"type": "string", "description": "Topik/deskripsi baru text channel (opsional)."},
                    "category_name": {
                        "type": "string",
                        "description": "Nama kategori/grup tujuan untuk memindahkan channel (isi 'none' untuk melepas dari kategori).",
                    },
                    "slowmode_delay": {
                        "type": "integer",
                        "description": "Durasi slowmode dalam detik (0-21600, khusus text channel).",
                    },
                    "nsfw": {"type": "boolean", "description": "Status NSFW channel (khusus text channel)."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_channel",
            "description": "Menghapus channel di server (memerlukan izin Manage Channels + konfirmasi tombol).",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name_or_id": {"type": "string", "description": "Nama atau ID channel yang akan dihapus."},
                    "reason": {"type": "string", "description": "Alasan penghapusan."},
                },
                "required": ["channel_name_or_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "moderate_member",
            "description": (
                "Menjalankan tindakan moderasi pada member (timeout, kick, ban) "
                "dengan cek RBAC & konfirmasi tombol."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["timeout", "kick", "ban"]},
                    "member_query": {
                        "type": "string",
                        "description": "Mention (<@id>), user ID, username, atau display name target.",
                    },
                    "duration_minutes": {
                        "type": "integer",
                        "description": "Durasi timeout dalam menit (khusus action=timeout, default 10).",
                        "default": 10,
                    },
                    "reason": {"type": "string", "description": "Alasan moderasi."},
                },
                "required": ["action", "member_query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "purge_messages",
            "description": (
                "Menghapus sejumlah pesan terakhir di channel saat ini "
                "(memerlukan izin Manage Messages + konfirmasi tombol)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "description": "Jumlah pesan yang dihapus (1-100)."},
                    "reason": {"type": "string", "description": "Alasan pembersihan."},
                },
                "required": ["count"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_member_role",
            "description": (
                "Menambahkan atau mencabut role pada member (memerlukan izin Manage Roles + konfirmasi tombol)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "remove"]},
                    "member_query": {"type": "string", "description": "Mention, ID, atau nama member."},
                    "role_name": {"type": "string", "description": "Nama atau ID role."},
                },
                "required": ["action", "member_query", "role_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_server_overview",
            "description": "Mengambil ringkasan struktur server (jumlah member, daftar kategori, daftar channel, daftar role).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]


def _build_whatsapp_tools() -> list[dict[str, Any]]:
    """Build strictly-isolated WhatsApp tools: removes Discord-only tools AND strips any cross-channel parameter."""
    wa_list: list[dict[str, Any]] = []
    for tool in AGENT_TOOLS:
        fn_name = tool["function"]["name"]
        if fn_name in _DISCORD_ONLY_TOOL_NAMES:
            continue
        cloned = copy.deepcopy(tool)
        props = cloned["function"]["parameters"].get("properties", {})
        if "channel" in props:
            del props["channel"]
        if fn_name == "search_chat_memory":
            cloned["function"]["description"] = (
                "Mencari pesan atau diskusi masa lalu secara akurat HANYA di dalam chat/grup WhatsApp INI saja."
            )
        elif fn_name == "search_documents":
            cloned["function"]["description"] = (
                "Mencari dan membaca potongan isi dari dokumen yang pernah dikirim HANYA di dalam chat/grup WhatsApp INI saja."
            )
        elif fn_name == "list_documents":
            cloned["function"]["description"] = (
                "Menampilkan daftar dokumen yang pernah diunggah HANYA di dalam chat/grup WhatsApp INI saja."
            )
        elif fn_name == "list_saved_links":
            cloned["function"]["description"] = (
                "Menampilkan semua link/URL (Figma, GitHub, Drive, dll.) yang tersimpan HANYA di chat/grup WhatsApp INI."
            )
        elif fn_name == "list_artifacts":
            cloned["function"]["description"] = (
                "Menampilkan semua file/artifact asli yang tersimpan di bucket HANYA untuk chat/grup WhatsApp INI."
            )
        elif fn_name == "send_artifact":
            cloned["function"]["description"] = (
                "Mengambil 1–4 file asli dari bucket chat/grup WhatsApp INI lalu mengirimkannya kembali ke chat."
            )
        elif fn_name == "bundle_artifacts":
            cloned["function"]["description"] = (
                "Menggabungkan beberapa PDF menjadi 1 PDF (`mode='merge_pdf'`) atau mengemas file ke `.zip` (`mode='zip'`) "
                "dari bucket chat/grup WhatsApp INI lalu mengirimkannya."
            )
        elif fn_name == "summarize_channel_history":
            cloned["function"]["description"] = (
                "Merangkum riwayat percakapan HANYA di dalam chat/grup WhatsApp INI berdasarkan pesan terakhir, "
                "hari ini (`timeframe='today'`), atau N hari terakhir (`timeframe='days'`), ke chat atau file."
            )
        wa_list.append(cloned)
    return wa_list


WHATSAPP_TOOLS: list[dict[str, Any]] = _build_whatsapp_tools()


def _extract_extra_content(obj: Any) -> Any:
    """Extract provider-specific extra_content (e.g. Gemini 3/4 thought_signature) if present."""
    direct = getattr(obj, "extra_content", None)
    if direct is not None:
        return direct
    model_extra = getattr(obj, "model_extra", None)
    if isinstance(model_extra, dict) and "extra_content" in model_extra:
        return model_extra["extra_content"]
    if isinstance(obj, dict) and "extra_content" in obj:
        return obj["extra_content"]
    return None


def serialize_assistant_tool_message(assistant_msg: Any) -> dict[str, Any]:
    """Serialize assistant tool_calls while preserving Gemini 3/4 thought_signature metadata."""
    serialized_calls: list[dict[str, Any]] = []
    for tc in assistant_msg.tool_calls or []:
        call_dict: dict[str, Any] = {
            "id": tc.id,
            "type": "function",
            "function": {
                "name": tc.function.name,
                "arguments": tc.function.arguments,
            },
        }
        tc_extra = _extract_extra_content(tc)
        if tc_extra is not None:
            call_dict["extra_content"] = tc_extra
        serialized_calls.append(call_dict)

    payload: dict[str, Any] = {
        "role": "assistant",
        "content": assistant_msg.content or "",
        "tool_calls": serialized_calls,
    }
    msg_extra = _extract_extra_content(assistant_msg)
    if msg_extra is not None:
        payload["extra_content"] = msg_extra
    return payload


def split_discord_message(text: str, limit: int = 1950) -> list[str]:
    """Split long text cleanly into Discord-safe chunks (<= 2000 chars)."""
    clean = (text or "").strip()
    if not clean:
        return ["(Tidak ada output)"]
    if len(clean) <= limit:
        return [clean]

    chunks: list[str] = []
    remaining = clean
    while len(remaining) > limit:
        split_at = remaining.rfind("\n\n", 0, limit)
        if split_at == -1:
            split_at = remaining.rfind("\n", 0, limit)
        if split_at == -1:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at <= 0:
            split_at = limit

        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()

    if remaining:
        chunks.append(remaining)
    return chunks


def format_user_friendly_llm_error(exc: Exception) -> str:
    """Turn raw OpenAI/Gemini HTTP 503/429/timeout exceptions into concise Indonesian replies."""
    status = getattr(exc, "status_code", None)
    text = str(exc)
    if isinstance(exc, APITimeoutError) or "timed out" in text.lower():
        return (
            "Server AI lagi lambat banget merespons (timeout) dan model cadangan juga belum keburu jawab. "
            "Coba kirim ulang sebentar lagi ya!"
        )
    if status == 503 or "503" in text or "UNAVAILABLE" in text:
        return (
            "Server AI (Gemini) lagi padat banget / overload sementara (`503 UNAVAILABLE`). "
            "Coba kirim ulang 15–30 detik lagi ya!"
        )
    if status == 429 or "429" in text or "RESOURCE_EXHAUSTED" in text:
        return (
            "Kuota request API AI lagi kena limit sementara (`429 Rate Limit`). "
            "Tunggu sebentar lalu coba lagi ya!"
        )
    return f"Maaf ya, ada kendala waktu aku memproses permintaanmu: `{text[:260]}`"


def build_multimodal_user_message(text: str, image_data_uris: list[str] | None = None) -> dict[str, Any]:
    """Build either a plain text or OpenAI-compatible multimodal Vision user message."""
    uris = [u for u in (image_data_uris or []) if u and u.startswith("data:image/")]
    if not uris:
        return {"role": "user", "content": text}

    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for uri in uris[:4]:
        parts.append({"type": "image_url", "image_url": {"url": uri}})
    return {"role": "user", "content": parts}


class ChannelMemory:
    """Bounded short-term conversation memory per Discord channel (fast in-RAM fallback)."""

    def __init__(self, max_messages: int = 12) -> None:
        self.max_messages = max(2, max_messages)
        self._store: dict[int, deque[dict[str, str]]] = defaultdict(lambda: deque(maxlen=self.max_messages))

    def add(self, channel_id: int, role: str, content: str) -> None:
        if not content:
            return
        self._store[channel_id].append({"role": role, "content": content[:2500]})

    def get(self, channel_id: int) -> list[dict[str, str]]:
        return list(self._store[channel_id])

    def clear(self, channel_id: int) -> None:
        self._store.pop(channel_id, None)


class LLMAgentClient:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        reasoning_effort: str = "",
        fallback_models: tuple[str, ...] = (),
        timeout_seconds: float | None = None,
        request_timeout_seconds: float | None = None,
        max_retries_per_model: int = 2,
        retry_base_delay: float = 1.0,
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort.strip().lower()
        self.fallback_models = tuple(m.strip() for m in fallback_models if m.strip() and m.strip() != model)
        resolved_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else (request_timeout_seconds if request_timeout_seconds is not None else 25.0)
        )
        self.timeout_seconds = max(5.0, float(resolved_timeout))
        self.request_timeout_seconds = self.timeout_seconds
        self.max_retries_per_model = max(1, max_retries_per_model)
        self.retry_base_delay = max(0.0, retry_base_delay)
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
            timeout=self.timeout_seconds,
        )

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        use_tools: bool = True,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        models_to_try = [self.model, *self.fallback_models]
        last_error: Exception | None = None
        active_tools = tools if tools is not None else AGENT_TOOLS

        for model_idx, model_name in enumerate(models_to_try):
            has_next_fallback = model_idx + 1 < len(models_to_try)
            attempts_for_model = 1 if has_next_fallback else self.max_retries_per_model
            req_timeout = self.timeout_seconds if has_next_fallback else max(self.timeout_seconds * 2.0, 50.0)

            kwargs: dict[str, Any] = {
                "model": model_name,
                "messages": messages,
                "temperature": 0.4,
                "timeout": req_timeout,
            }
            if model_idx == 0 and self.reasoning_effort in {"minimal", "low", "medium", "high", "xhigh"}:
                kwargs["reasoning_effort"] = self.reasoning_effort
            if use_tools and active_tools:
                kwargs["tools"] = active_tools
                kwargs["tool_choice"] = "auto"

            for attempt in range(attempts_for_model):
                try:
                    response = await self.client.chat.completions.create(**kwargs)
                    if model_idx > 0:
                        logger.info("Fallback model berhasil: %s (menggantikan %s)", model_name, self.model)
                    return response.choices[0].message
                except (
                    APIConnectionError,
                    APITimeoutError,
                    RateLimitError,
                    InternalServerError,
                    APIStatusError,
                ) as exc:
                    status = getattr(exc, "status_code", None)
                    is_timeout = isinstance(exc, APITimeoutError)
                    is_transient = isinstance(
                        exc,
                        (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError),
                    ) or (status in _RETRYABLE_STATUS_CODES)

                    if not is_transient and model_idx == 0 and status != 404:
                        raise

                    last_error = exc
                    reason_label = f"timeout>{int(req_timeout)}s" if is_timeout else f"status={status}"
                    if has_next_fallback:
                        logger.warning(
                            "LLM %s gagal (%s), langsung beralih ke fallback %s: %s",
                            model_name,
                            reason_label,
                            models_to_try[model_idx + 1],
                            str(exc)[:180],
                        )
                        break

                    logger.warning(
                        "LLM %s gagal (percobaan %d/%d, %s): %s",
                        model_name,
                        attempt + 1,
                        attempts_for_model,
                        reason_label,
                        str(exc)[:180],
                    )
                    if is_transient and attempt + 1 < attempts_for_model:
                        if self.retry_base_delay > 0:
                            await asyncio.sleep(self.retry_base_delay * (attempt + 1))
                        continue
                    break

        assert last_error is not None
        raise last_error
