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
    "Aturan Sistem Skill, Pembelajaran Terstruktur, Gambar Web, Desain Visual & Manajemen Server (WAJIB DIPATUHI):\n"
    "1. SKILL-FIRST: Jika skill yang relevan sudah dimuat otomatis di bagian bawah prompt (termasuk "
    "`structured-learning`, `pdf`, `docx`, `pptx`, `xlsx`, `theme-factory`, dll.), WAJIB ikuti "
    "standar kualitas, desain, dan struktur dari skill tersebut. Jika butuh skill lain dari Daftar Skill, "
    "panggil `load_skill` terlebih dahulu.\n"
    "2. PEMBELAJARAN TERSTRUKTUR & KARTU VISUAL (`structured-learning` + `create_study_card`):\n"
    "   - Saat user minta diajari bahasa (mis. Bahasa Jepang / Kanji / Hiragana / Katakana), coding, "
    "atau topik apa pun, JANGAN beri daftar salam/kosakata generik yang dangkal.\n"
    "   - Berikan roadmap singkat + Pelajaran 1 terstruktur + panduan penulisan/urutan coretan bila aksara + "
    "mini latihan (2–3 soal).\n"
    "   - Saat membahas aksara (Kanji, Hiragana, Katakana, Hangul) atau konsep inti, WAJIB panggil "
    "`create_study_card` agar gambar kartu belajar/Kanji otomatis terlampir di balasanmu!\n"
    "3. MENAMPILKAN GAMBAR DARI WEB LANGSUNG DI CHAT DISCORD:\n"
    "   - Saat user meminta mencari, menampilkan, atau mengirim gambar/foto dari web di chat "
    "(termasuk karakter game/anime seperti FGO, Arknights, Genshin, Fandom Wiki), WAJIB panggil "
    "`display_web_images` dengan query spesifik berbahasa Inggris yang menyertakan judul game/anime "
    "(mis. `'Taigong Wang Fate Grand Order FGO fandom'`).\n"
    "   - JANGAN pernah menulis sintaks Markdown `![alt](url)` di chat Discord.\n"
    "4. DESAIN MENARIK & GAMBAR NYATA DALAM DOKUMEN (ANTI-POLOS):\n"
    "   - JANGAN pernah membuat PDF/DOCX/PPTX berupa teks polos atau dump Markdown mentah.\n"
    "   - Panggil `search_images` dulu bila butuh foto, lalu gunakan `html_content` HTML+CSS penuh untuk `.pdf`/`.html`, "
    "`theme` (`ocean`, `midnight`, `emerald`, `editorial`, `rose`, `minimal`), `subtitle`, `images`, `charts`, "
    "`slides` (untuk `.pptx`), dan `sheets` (untuk `.xlsx`).\n"
    "5. MANAJEMEN CHANNEL & MODERASI:\n"
    "   - Jika user minta **mengedit, rename, mengubah topik, slowmode, atau memindahkan kategori channel** "
    "yang sudah ada, WAJIB panggil **`edit_channel`** — JANGAN pernah membuat channel baru dengan `create_channel`!\n"
    "   - Jika user minta membuat channel baru, panggil `create_channel` (otomatis masuk ke kategori/group yang sesuai "
    "jika `category_name` tidak disebut).\n"
    "   - Jangan pernah berpura-pura aksi server sudah selesai sebelum tool berjalan.\n"
    "6. Musik: jika user memberi URL langsung, isi `raw_url`. Jika NLP, ekstrak `artist` dan `track` resmi "
    "seakurat mungkin. Set `ambiguous=true` jika permintaan sangat samar.\n"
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
                "pembelajaran, pembuatan dokumen, desain, komunikasi, atau engineering."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": "Nama atau skill_id yang ingin dimuat (mis. 'structured-learning', 'docx', 'pdf').",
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
                "Mencari URL gambar publik berkualitas di web (DuckDuckGo / Fandom Wiki / Web / Wikimedia / Openverse) "
                "untuk disisipkan ke dokumen PDF, DOCX, PPTX, atau HTML."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci visual yang jelas (mis. 'Taigong Wang Fate Grand Order fandom').",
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
                "Mengunduh gambar dari web (DuckDuckGo, Fandom Wiki, halaman web, Wikimedia, Openverse) "
                "berdasarkan `query` atau daftar `image_urls`, lalu menampilkannya langsung di chat Discord "
                "sebagai attachment Embed asli."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci gambar spesifik (sertakan judul game/anime bila karakter, mis. 'Taigong Wang FGO fandom').",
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
            "name": "create_study_card",
            "description": (
                "Membuat gambar kartu belajar / kartu Kanji/Hiragana/Katakana visual (lengkap dengan kotak "
                "panduan penulisan, cara baca, urutan coretan, dan contoh) untuk otomatis dilampirkan bersama "
                "penjelasan belajar terstruktur di Discord."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "card_type": {
                        "type": "string",
                        "enum": ["character", "concept"],
                        "description": "Gunakan 'character' untuk Kanji/Hiragana/Katakana/aksara, atau 'concept' untuk rangkuman materi.",
                        "default": "character",
                    },
                    "title": {
                        "type": "string",
                        "description": "Judul kartu belajar (mis. 'Kanji N5 — Matahari / Hari').",
                    },
                    "character": {
                        "type": "string",
                        "description": "Karakter aksara utama (khusus card_type='character', mis. '日', 'あ', '水').",
                    },
                    "meaning": {
                        "type": "string",
                        "description": "Arti karakter atau ringkasan singkat konsep.",
                    },
                    "readings": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Daftar cara baca (mis. ['Onyomi: ニチ (nichi)', 'Kunyomi: ひ (hi)']).",
                    },
                    "strokes": {
                        "type": "string",
                        "description": "Jumlah coretan & panduan singkat urutan penulisan (stroke order).",
                    },
                    "examples": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Daftar contoh kata/kalimat beserta arti.",
                    },
                    "points": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Daftar poin inti (khusus card_type='concept').",
                    },
                    "tip": {
                        "type": "string",
                        "description": "Tips mnemonik atau catatan belajar singkat.",
                    },
                },
                "required": ["title", "meaning"],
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
                "Membuat text channel, voice channel, atau category baru "
                "(memerlukan izin Manage Channels + konfirmasi tombol). "
                "Jika category_name kosong, otomatis dimasukkan ke kategori/group yang sesuai."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Nama channel/category."},
                    "channel_type": {
                        "type": "string",
                        "enum": ["text", "voice", "category"],
                        "default": "text",
                    },
                    "category_name": {
                        "type": "string",
                        "description": "Nama kategori/group tujuan (opsional; isi 'none' jika memang ingin di luar kategori).",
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
                "Mengedit channel yang sudah ada: ganti nama, ubah topik, pindahkan ke kategori/group tertentu, "
                "atau ubah slowmode (memerlukan izin Manage Channels + konfirmasi tombol). "
                "WAJIB gunakan ini untuk mengedit channel, jangan gunakan create_channel."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name_or_id": {
                        "type": "string",
                        "description": "Nama, mention (<#id>), ID channel yang akan diedit, atau 'current' untuk channel saat ini.",
                    },
                    "new_name": {"type": "string", "description": "Nama baru channel (opsional)."},
                    "topic": {"type": "string", "description": "Topik/deskripsi baru text channel (opsional)."},
                    "category_name": {
                        "type": "string",
                        "description": "Nama kategori/group tujuan untuk memindahkan channel (atau 'none' untuk tanpa kategori).",
                    },
                    "slowmode_delay": {
                        "type": "integer",
                        "description": "Durasi slowmode dalam detik (0-21600, opsional).",
                    },
                },
                "required": ["channel_name_or_id"],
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
