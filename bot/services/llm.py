from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from typing import Any

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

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
    "Aturan Sistem Skill, Desain Visual & Pembuatan Dokumen (WAJIB DIPATUHI):\n"
    "1. SKILL-FIRST: Jika skill yang relevan sudah dimuat otomatis di bagian bawah prompt, WAJIB ikuti "
    "standar kualitas, desain, dan struktur dari skill tersebut. Jika butuh skill lain dari Daftar Skill, "
    "panggil `load_skill` terlebih dahulu.\n"
    "2. MENAMPILKAN GAMBAR DI CHAT DISCORD:\n"
    "   - Discord TIDAK me-render Markdown gambar `![alt](url)` di pesan chat!\n"
    "   - Saat user meminta mencari, menampilkan, atau mengirim gambar/foto dari web langsung di chat Discord "
    "(tanpa meminta file PDF/DOCX/PPTX), WAJIB panggil `send_web_image` agar bot mengunduh dan melampirkannya "
    "langsung sebagai attachment Embed asli.\n"
    "3. DESAIN MENARIK & GAMBAR NYATA DI DOKUMEN (ANTI-POLOS):\n"
    "   - JANGAN pernah membuat PDF/DOCX/PPTX berupa teks polos atau dump Markdown mentah.\n"
    "   - Saat user meminta dokumen/slide/laporan disertai gambar, ilustrasi, atau desain menarik, "
    "WAJIB panggil `search_images` terlebih dahulu (1-2 query spesifik berbahasa Inggris/Indonesia) "
    "untuk mendapatkan URL gambar publik yang nyata, lalu masukkan URL tersebut ke parameter `images` "
    "(atau `image_url` di tiap slide, atau tag `<img src=\"...\">` pada `html_content`).\n"
    "   - Untuk `.pdf` yang menuntut desain publikasi/majalah/infografis/proposal yang estetik, UTAMAKAN "
    "mengisi `html_content` dengan HTML+CSS modern yang lengkap (cover hero gradient, kartu KPI/insight, "
    "callout box, grid 2 kolom, tabel bergaya, inline `<svg>` diagram bila relevan, dan `<img src=\"...\">` "
    "dari hasil `search_images`) — engine WeasyPrint akan merendernya langsung ke PDF profesional!\n"
    "   - Pilih `theme` yang paling cocok dengan topik (`ocean`, `midnight`, `emerald`, `editorial`, `rose`, `minimal`) "
    "dan sertakan `subtitle` serta `charts` (bar/horizontal_bar/pie/line) jika ada data angka/perbandingan.\n"
    "   - Untuk `.pptx`, WAJIB kirim array `slides` terstruktur lengkap dengan `title`, `bullets`, `stats` (kartu KPI "
    "bila ada angka), `image_url` dari `search_images`, dan `notes`.\n"
    "   - Untuk `.docx`, kirim Markdown bersih terstruktur (heading, tabel, blockquote untuk callout box) "
    "+ `theme`, `subtitle`, `images`, dan `charts`.\n"
    "   - Untuk `.xlsx`, gunakan `sheets` multi-sheet dengan formula Excel asli (`=SUM(...)`, `=AVERAGE(...)`) "
    "dan `charts` bila ada data visual.\n"
    "4. Musik: jika user memberi URL langsung, isi `raw_url`. Jika NLP, ekstrak `artist` dan `track` resmi "
    "seakurat mungkin. Set `ambiguous=true` jika permintaan sangat samar.\n"
    "5. Web Search: untuk info terkini, gunakan `web_search` lalu `read_webpage` bila butuh ringkasan mendalam.\n"
    "6. Moderasi & server management: panggil tool yang sesuai; jangan berpura-pura aksi selesai sebelum tool berjalan.\n"
    "7. Jangan mengarang fakta atau URL gambar palsu—selalu ambil URL gambar dari hasil `search_images` atau `send_web_image`."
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
                        "description": "Kata kunci opsional untuk memfilter skill (mis. 'docx', 'pdf', 'design').",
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
                "pembuatan dokumen, desain, komunikasi, atau engineering."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": "Nama atau skill_id yang ingin dimuat (mis. 'docx', 'pptx', 'xlsx', 'pdf').",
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
                "Mencari gambar publik berkualitas di web (DuckDuckGo Images / Wikipedia / Wikimedia Commons) "
                "untuk disisipkan ke dokumen PDF, DOCX, PPTX, atau HTML."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci visual yang jelas (mis. 'solar energy power plant landscape').",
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
            "name": "send_web_image",
            "description": (
                "Mencari (atau mengunduh dari URL langsung) gambar dari web lalu menampilkannya langsung "
                "di chat Discord sebagai attachment Embed asli. Gunakan tool ini setiap kali user minta "
                "tampilkan/cari/kirim gambar atau foto di Discord."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci gambar yang dicari di web (mis. 'Gunung Bromo sunrise').",
                    },
                    "url": {
                        "type": "string",
                        "description": "URL gambar langsung (opsional, jika user memberikan link gambar tertentu).",
                    },
                    "count": {
                        "type": "integer",
                        "description": "Jumlah gambar yang dikirim ke chat (1-4).",
                        "default": 1,
                    },
                    "caption": {
                        "type": "string",
                        "description": "Keterangan singkat opsional untuk menyertai gambar.",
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
                "Membuat text channel, voice channel, atau category baru "
                "(memerlukan izin Manage Channels + konfirmasi tombol)."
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
                    "category_name": {"type": "string", "description": "Nama kategori tujuan (opsional)."},
                    "topic": {"type": "string", "description": "Topik text channel (opsional)."},
                },
                "required": ["name"],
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
            "description": "Mengambil ringkasan struktur server (jumlah member, daftar channel, daftar role).",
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


def format_llm_error(exc: Exception) -> str:
    """Turn raw provider exceptions (e.g. 503 overload / 429 rate limit) into clean user-facing text."""
    status = getattr(exc, "status_code", None)
    if status == 503:
        return (
            "Maaf ya, server AI sedang penuh (error `503 Service Unavailable`) dan semua model cadangan ikut sibuk. "
            "Coba kirim ulang sebentar lagi ya!"
        )
    if status == 429:
        return (
            "Maaf ya, kuota request API AI lagi kena batas sementara (`429 Rate Limit`). "
            "Tunggu beberapa detik lalu coba lagi ya!"
        )
    if status in {500, 502, 504} or isinstance(exc, (APITimeoutError, APIConnectionError)):
        return "Maaf ya, koneksi ke server AI sempat gangguan sementara. Coba kirim ulang sebentar lagi!"
    return f"Maaf ya, ada kendala waktu aku memproses permintaanmu: `{str(exc)[:220]}`"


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
        fallback_models: tuple[str, ...] = (),
        reasoning_effort: str = "",
        max_retries_per_model: int = 2,
        retry_delay_seconds: float = 1.5,
    ) -> None:
        self.model = model
        self.fallback_models = tuple(m.strip() for m in fallback_models if m and m.strip() and m.strip() != model)
        self.reasoning_effort = reasoning_effort.strip().lower()
        self.max_retries_per_model = max(1, max_retries_per_model)
        self.retry_delay_seconds = max(0.0, retry_delay_seconds)
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=1)

    @property
    def candidate_models(self) -> list[str]:
        return [self.model, *self.fallback_models]

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        use_tools: bool = True,
    ) -> Any:
        models = self.candidate_models
        last_error: Exception | None = None

        for model_idx, model_name in enumerate(models):
            include_reasoning = self.reasoning_effort in {"minimal", "low", "medium", "high", "xhigh"}

            for attempt in range(self.max_retries_per_model):
                kwargs: dict[str, Any] = {
                    "model": model_name,
                    "messages": messages,
                    "temperature": 0.4,
                }
                if include_reasoning:
                    kwargs["reasoning_effort"] = self.reasoning_effort
                if use_tools:
                    kwargs["tools"] = AGENT_TOOLS
                    kwargs["tool_choice"] = "auto"

                try:
                    response = await self.client.chat.completions.create(**kwargs)
                    if model_idx > 0:
                        logger.info("LLM berhasil lewat model cadangan '%s' (utama '%s' sibuk)", model_name, self.model)
                    return response.choices[0].message
                except APIStatusError as exc:
                    last_error = exc
                    status = exc.status_code

                    if status == 400 and include_reasoning and "reasoning" in str(exc).lower():
                        include_reasoning = False
                        continue

                    if status in _RETRYABLE_STATUS_CODES:
                        has_more_attempts = attempt + 1 < self.max_retries_per_model
                        if has_more_attempts:
                            wait = self.retry_delay_seconds * (attempt + 1)
                            logger.warning(
                                "Model LLM '%s' mengembalikan HTTP %s (percobaan %d/%d), coba lagi %.1fs...",
                                model_name,
                                status,
                                attempt + 1,
                                self.max_retries_per_model,
                                wait,
                            )
                            if wait > 0:
                                await asyncio.sleep(wait)
                            continue

                        if model_idx + 1 < len(models):
                            logger.warning(
                                "Model LLM '%s' sibuk (HTTP %s), beralih ke fallback '%s'...",
                                model_name,
                                status,
                                models[model_idx + 1],
                            )
                            break
                        raise

                    if model_idx > 0 and status == 404 and model_idx + 1 < len(models):
                        logger.warning("Model fallback '%s' tidak ditemukan (404), lanjut model berikutnya.", model_name)
                        break
                    raise
                except (APITimeoutError, APIConnectionError) as exc:
                    last_error = exc
                    if attempt + 1 < self.max_retries_per_model:
                        if self.retry_delay_seconds > 0:
                            await asyncio.sleep(self.retry_delay_seconds)
                        continue
                    if model_idx + 1 < len(models):
                        logger.warning(
                            "Koneksi model '%s' timeout/gagal, beralih ke fallback '%s'...",
                            model_name,
                            models[model_idx + 1],
                        )
                        break
                    raise

        assert last_error is not None
        raise last_error
