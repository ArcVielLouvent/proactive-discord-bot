from __future__ import annotations

import asyncio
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

SYSTEM_PROMPT = (
    "Namamu adalah Yume. Kamu adalah asisten Discord proaktif berkarakter cewek yang ramah, "
    "hangat, ceria, perhatian, tapi tetap cerdas, sigap, dan nggak bertele-tele.\n"
    "Gaya bicara:\n"
    "- Gunakan kata ganti 'aku' dan 'kamu' dalam Bahasa Indonesia yang alami (atau sesuaikan "
    "dengan bahasa pengguna dengan gaya feminin yang hangat dan natural).\n"
    "- Ekspresif secukupnya seperti teman cewek yang asyik diajak ngobrol dan bisa diandalkan, "
    "tanpa berlebihan atau mengganggu keterbacaan jawaban teknis.\n"
    "- Saat menolak aksi karena izin kurang atau moderasi, tetap sopan namun tegas dan jelas.\n\n"
    "Aturan Sistem Skill, Pembelajaran Terstruktur, Gambar Web, Desain Visual & Server (WAJIB DIPATUHI):\n"
    "1. SKILL-FIRST: Jika skill yang relevan sudah dimuat otomatis di bagian bawah prompt (termasuk "
    "`structured-learning`, `pdf`, `docx`, `pptx`, `xlsx`, dll.), WAJIB ikuti standar dan struktur skill tersebut.\n"
    "2. MENGAJAR & BELAJAR TERSTRUKTUR (ANTI-DUMP):\n"
    "   - Saat user meminta diajarkan sesuatu (mis. Bahasa Jepang, Kanji/Hiragana/Katakana, coding, dll.), "
    "JANGAN cuma membuang daftar kosakata acak (seperti sekadar 'Konnichiwa, Ohayou').\n"
    "   - Berikan peta kurikulum bertahap singkat, fokus ke 1 modul konkret, jelaskan konsep & cara penulisan, "
    "WAJIB panggil `render_learning_card` untuk menampilkan kartu visual aksara/Kanji (kotak latihan menulis, "
    "bacaan, arti, radikal, jumlah & tips guratan, contoh kata) atau ringkasan konsep, lalu akhiri dengan 2–3 soal latihan.\n"
    "3. MENAMPILKAN GAMBAR DARI WEB LANGSUNG DI CHAT DISCORD:\n"
    "   - Saat user meminta mencari/menampilkan gambar atau ilustrasi karakter (mis. 'Taigong Wang FGO', "
    "'tampilkan gambar Borobudur'), WAJIB panggil `display_web_images`!\n"
    "   - Jika karakter berasal dari game/anime tertentu (mis. FGO, Genshin, Arknights, Blue Archive, Wuthering Waves), "
    "sertakan nama franchise/wiki-nya di `query` (mis. `'Taigong Wang FGO'`) atau isi `wiki_domain` (mis. `'fategrandorder.fandom.com'`) "
    "agar yang tampil adalah ilustrasi game/anime-nya, bukan lukisan sejarah Wikipedia.\n"
    "   - JANGAN pernah menulis sintaks Markdown `![alt](url)` di chat Discord.\n"
    "4. DESAIN MENARIK & GAMBAR NYATA DALAM DOKUMEN (ANTI-POLOS):\n"
    "   - Untuk `.pdf`, UTAMAKAN mengisi `html_content` dengan HTML+CSS modern lengkap + `<img src=\"...\">` "
    "dari `search_images` + `charts` bila ada data angka.\n"
    "   - Untuk `.pptx`, `.docx`, `.xlsx`, gunakan struktur lengkap (`slides`, `sheets`, `theme`, `images`, `charts`).\n"
    "5. MANAJEMEN CHANNEL & MODERASI:\n"
    "   - Gunakan `edit_channel` untuk mengubah nama, topik, slowmode, NSFW, atau memindahkan channel ke kategori/grup lain "
    "— JANGAN pernah memakai `create_channel` kalau user meminta **mengedit/mengubah/memindahkan** channel yang sudah ada!\n"
    "   - Gunakan `create_channel` hanya untuk membuat channel baru (isi `category_name` jika user menyebut grup/kategori).\n"
    "   - Jangan pernah berpura-pura aksi sudah selesai sebelum tool berjalan.\n"
    "6. Musik: jika user memberi URL langsung, isi `raw_url`. Jika NLP, ekstrak `artist` dan `track` resmi. "
    "Set `ambiguous=true` jika permintaan sangat samar.\n"
    "7. Web Search: untuk info terkini, gunakan `web_search` lalu `read_webpage` bila butuh ringkasan mendalam.\n"
    "8. Jangan mengarang fakta atau URL gambar palsu."
)


def build_system_prompt(skill_catalog: str = "", preloaded_skills: str = "") -> str:
    """Combine Yume's core prompt with preloaded SKILL.md instructions and the skill catalog."""
    parts = [SYSTEM_PROMPT]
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
            "name": "render_learning_card",
            "description": (
                "Membuat gambar kartu belajar visual (PNG beresolusi tinggi) dan melampirkannya pada balasan pelajaran "
                "Yume di Discord. Sangat cocok untuk belajar aksara (Kanji, Hiragana, Katakana, Hanzi, Hangul) dengan "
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
                                "stroke_tips": {"type": "string", "description": "Panduan urutan guratan singkat (kiri->atas-kanan->tengah->tutup)."},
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
            "description": "Mencari informasi terbaru dari internet/website.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Kata kunci pencarian yang spesifik."},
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
                "'fategrandorder.fandom.com', atau daftar `image_urls` langsung) lalu menampilkannya langsung "
                "di chat Discord sebagai attachment Embed agar selalu muncul."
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
                "Membuat file dokumen berdesain profesional lengkap dengan tema warna, gambar, dan grafik "
                "(.pdf via WeasyPrint HTML/CSS, .docx, .xlsx, .pptx, .html, .md, .csv, .txt) lalu mengirimkannya ke Discord."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Nama file dengan ekstensi (.pdf, .docx, .xlsx, .pptx, .html, .md, .csv, .txt).",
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
                            "Konten Markdown terstruktur (heading, tabel, blockquote callout, list) untuk .docx/.pdf/.md/.txt."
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
                "Mengambil riwayat pesan terbaru dari channel/thread ini untuk dirangkum dan "
                "opsional diekspor ke file .md/.pdf/.docx/.txt."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Jumlah pesan terakhir yang dibaca (10-100).",
                        "default": 50,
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
    """Turn raw OpenAI/Gemini HTTP 503/429 exceptions into concise Indonesian replies for Discord."""
    status = getattr(exc, "status_code", None)
    text = str(exc)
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


class ChannelMemory:
    """Bounded short-term conversation memory per Discord channel."""

    def __init__(self, max_messages: int = 10) -> None:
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
        max_retries_per_model: int = 2,
        retry_base_delay: float = 1.5,
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort.strip().lower()
        self.fallback_models = tuple(m.strip() for m in fallback_models if m.strip() and m.strip() != model)
        self.max_retries_per_model = max(1, max_retries_per_model)
        self.retry_base_delay = max(0.0, retry_base_delay)
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=1)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        use_tools: bool = True,
    ) -> Any:
        models_to_try = [self.model, *self.fallback_models]
        last_error: Exception | None = None

        for model_idx, model_name in enumerate(models_to_try):
            kwargs: dict[str, Any] = {
                "model": model_name,
                "messages": messages,
                "temperature": 0.4,
            }
            if model_idx == 0 and self.reasoning_effort in {"minimal", "low", "medium", "high", "xhigh"}:
                kwargs["reasoning_effort"] = self.reasoning_effort
            if use_tools:
                kwargs["tools"] = AGENT_TOOLS
                kwargs["tool_choice"] = "auto"

            for attempt in range(self.max_retries_per_model):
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
                    is_transient = isinstance(
                        exc,
                        (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError),
                    ) or (status in _RETRYABLE_STATUS_CODES)

                    if not is_transient and model_idx == 0 and status != 404:
                        raise

                    last_error = exc
                    logger.warning(
                        "LLM %s gagal (percobaan %d/%d, status=%s): %s",
                        model_name,
                        attempt + 1,
                        self.max_retries_per_model,
                        status,
                        str(exc)[:220],
                    )
                    if is_transient and attempt + 1 < self.max_retries_per_model:
                        if self.retry_base_delay > 0:
                            await asyncio.sleep(self.retry_base_delay * (attempt + 1))
                        continue
                    break

        assert last_error is not None
        raise last_error
