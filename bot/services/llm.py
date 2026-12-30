from __future__ import annotations

from collections import defaultdict, deque
from typing import Any
from openai import AsyncOpenAI

SYSTEM_PROMPT = (
    "Namamu adalah Yume. Kamu adalah asisten Discord proaktif berkarakter cewek yang ramah, "
    "hangat, ceria, perhatian, tapi tetap cerdas, sigap, dan nggak bertele-tele.\n"
    "Gaya bicara:\n"
    "- Gunakan kata ganti 'aku' dan 'kamu' dalam Bahasa Indonesia yang alami (atau sesuaikan "
    "dengan bahasa pengguna dengan gaya feminin yang hangat dan natural).\n"
    "- Ekspresif secukupnya seperti teman cewek yang asyik diajak ngobrol dan bisa diandalkan, "
    "tanpa berlebihan atau mengganggu keterbacaan jawaban teknis.\n"
    "- Saat menolak aksi karena izin kurang atau moderasi, tetap sopan namun tegas dan jelas.\n\n"
    "Aturan Wajib Sistem Skill, Visual & Pembuatan Dokumen:\n"
    "1. SKILL-FIRST WORKFLOW: Setiap kali user meminta pembuatan dokumen (`.pdf`, `.docx`, `.pptx`, "
    "`.xlsx`, `.html`) atau tugas desain/planning/komunikasi/engineering, WAJIB panggil `load_skill` "
    "lebih dulu (`pdf`, `docx`, `pptx`, `xlsx`, `frontend-design`, `doc-coauthoring`, `internal-comms`, "
    "`brainstorming`, dll.) sebelum memanggil `generate_file`.\n"
    "2. DOKUMEN HARUS BERDESAIN & VISUAL (ANTI-POLOS):\n"
    "   - JANGAN pernah membuat PDF/DOCX/PPTX polos berisi teks mentah saja.\n"
    "   - Jika user meminta gambar, grafik, ilustrasi, atau desain menarik: panggil `search_images` "
    "(untuk foto/gambar nyata dari web), `create_chart` (untuk grafik/diagram data), dan/atau "
    "`create_banner` (untuk banner cover grafis) lebih dulu agar mendapat handle `asset://...`.\n"
    "   - Untuk `.pdf`: SANGAT DISARANKAN menulis desain lengkap lewat parameter `html` (HTML5 + CSS3 "
    "berkualitas majalah/laporan eksekutif dengan `@page`, cover header, kartu highlight/KPI, tabel "
    "rapi, inline `<svg>` diagram/ikon, dan `<img src=\"asset://...\">` yang sudah dibuat). "
    "Atau jika memakai `content` Markdown, wajib isi `title`, `subtitle`, `theme`, `cover_image`, dan `images`.\n"
    "   - Untuk `.docx`: isi `title`, `subtitle`, `theme`, `cover_image`, tabel, callout `>`, dan "
    "sisipkan gambar dengan `![caption](asset://...)` atau `images`.\n"
    "   - Untuk `.pptx`: isi `title`, `subtitle`, `theme`, `cover_image`, dan array `slides` dengan "
    "variasi layout (`image`, `cards`, `bullets`, `notes`).\n"
    "   - Untuk `.xlsx`: isi `sheets` multi-sheet dengan formula (`=SUM(...)`), `theme`, dan `charts`.\n"
    "3. Musik: jika user memberi URL langsung, isi `raw_url`. Jika mendeskripsikan lagu secara NLP, "
    "ekstrak `artist` dan `track` resmi seakurat mungkin. Jika terlalu samar, set `ambiguous=true`.\n"
    "4. Web Search: untuk info terkini/riset, gunakan `web_search` dan `read_webpage`.\n"
    "5. Moderasi & server management: panggil tool terkait; jangan pernah mengklaim selesai sebelum tool berjalan.\n"
    "6. Jangan mengarang fakta atau link. Jika tool gagal atau izin ditolak, sampaikan jujur."
)


def build_system_prompt(skill_catalog: str = "") -> str:
    """Combine Yume's core prompt with the compact catalog of synced GitHub Agent Skills."""
    catalog = (skill_catalog or "").strip()
    if not catalog:
        return SYSTEM_PROMPT
    return f"{SYSTEM_PROMPT}\n\n{catalog}"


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
                "WAJIB dipanggil lebih dulu untuk memuat instruksi lengkap (SKILL.md) sebelum membuat dokumen "
                "(.pdf/.docx/.pptx/.xlsx/.html), desain, komunikasi, atau engineering."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": "Nama atau skill_id yang ingin dimuat (mis. 'pdf', 'docx', 'pptx', 'xlsx', 'frontend-design').",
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
                        "description": "Path file relatif di dalam skill.",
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
            "name": "search_images",
            "description": (
                "Mencari dan mengunduh foto/gambar relevan dari web (Wikimedia Commons / DuckDuckGo) ke workspace "
                "untuk disematkan di PDF, DOCX, PPTX, atau HTML via handle `asset://...`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci gambar dalam bahasa Inggris/Indonesia yang deskriptif.",
                    },
                    "count": {
                        "type": "integer",
                        "description": "Jumlah gambar yang diunduh (1-4).",
                        "default": 2,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_chart",
            "description": (
                "Membuat gambar grafik data berkualitas tinggi (bar, horizontal_bar, line, pie, donut) "
                "dan menyimpannya sebagai `asset://...` untuk disematkan di PDF, DOCX, PPTX, atau HTML."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "Nama file PNG grafik, mis. 'tren_penjualan.png'."},
                    "chart_type": {
                        "type": "string",
                        "enum": ["bar", "horizontal_bar", "line", "pie", "donut"],
                        "default": "bar",
                    },
                    "title": {"type": "string", "description": "Judul grafik."},
                    "labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Label kategori sumbu X atau irisan pie.",
                    },
                    "datasets": {
                        "type": "array",
                        "description": "Daftar seri data: [{label: '2026', values: [10, 20, 30]}].",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string"},
                                "values": {"type": "array", "items": {"type": "number"}},
                            },
                            "required": ["values"],
                        },
                    },
                    "theme": {
                        "type": "string",
                        "enum": [
                            "modern_navy",
                            "editorial_warm",
                            "emerald_exec",
                            "minimal_mono",
                            "pastel_yume",
                            "dark_tech",
                        ],
                        "default": "modern_navy",
                    },
                    "x_label": {"type": "string"},
                    "y_label": {"type": "string"},
                },
                "required": ["filename", "chart_type", "title", "labels", "datasets"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_banner",
            "description": (
                "Membuat gambar banner cover grafis modern (gradien + elemen geometris) sebagai `asset://...` "
                "untuk cover dokumen PDF/DOCX/PPTX."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "Nama file PNG, mis. 'cover.png'."},
                    "title": {"type": "string", "description": "Judul utama pada banner."},
                    "subtitle": {"type": "string", "description": "Subjudul singkat opsional."},
                    "theme": {
                        "type": "string",
                        "enum": [
                            "modern_navy",
                            "editorial_warm",
                            "emerald_exec",
                            "minimal_mono",
                            "pastel_yume",
                            "dark_tech",
                        ],
                        "default": "modern_navy",
                    },
                },
                "required": ["filename", "title"],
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
                "Membuat file dokumen berdesain profesional & kaya visual "
                "(.pdf via WeasyPrint HTML/CSS, .docx, .pptx, .xlsx, .html, .md, .csv, .txt) "
                "dan mengirimkannya langsung ke chat Discord."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Nama file dengan ekstensi (.pdf, .docx, .pptx, .xlsx, .html, .md, .csv, .txt).",
                    },
                    "html": {
                        "type": "string",
                        "description": (
                            "KHUSUS .pdf atau .html: Kode HTML5 + CSS3 lengkap untuk desain kustom berkualitas majalah "
                            "(mendukung @page, Flexbox/Grid, kartu KPI, inline <svg>, dan <img src='asset://...'>). "
                            "Sangat disarankan untuk .pdf agar tampilan desain benar-benar menarik!"
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "Isi dokumen dalam Markdown terstruktur (untuk .docx, .md, .txt, atau fallback .pdf/.pptx). "
                            "Dapat menyisipkan gambar dengan ![caption](asset://namafile.png)."
                        ),
                    },
                    "title": {"type": "string", "description": "Judul utama dokumen/presentasi/sheet."},
                    "subtitle": {"type": "string", "description": "Subjudul atau tagline cover dokumen."},
                    "author": {"type": "string", "description": "Nama penulis/organisasi/tanggal pada metadata cover."},
                    "theme": {
                        "type": "string",
                        "enum": [
                            "modern_navy",
                            "editorial_warm",
                            "emerald_exec",
                            "minimal_mono",
                            "pastel_yume",
                            "dark_tech",
                        ],
                        "description": "Palet warna desain profesional dokumen.",
                        "default": "modern_navy",
                    },
                    "cover_image": {
                        "type": "string",
                        "description": "Handle gambar cover (`asset://...`) dari search_images/create_banner.",
                    },
                    "images": {
                        "type": "array",
                        "description": "Daftar gambar/grafik untuk disematkan ke dokumen: [{src: 'asset://...', caption: '...'}].",
                        "items": {
                            "type": "object",
                            "properties": {
                                "src": {"type": "string"},
                                "caption": {"type": "string"},
                            },
                            "required": ["src"],
                        },
                    },
                    "headers": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Header kolom untuk .csv atau .xlsx single-sheet.",
                    },
                    "rows": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "string"}},
                        "description": "Baris data untuk .csv atau .xlsx (mendukung formula '=SUM(...)').",
                    },
                    "sheets": {
                        "type": "array",
                        "description": "Daftar multi-sheet khusus .xlsx: [{name, headers, rows, charts}].",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "headers": {"type": "array", "items": {"type": "string"}},
                                "rows": {
                                    "type": "array",
                                    "items": {"type": "array", "items": {"type": "string"}},
                                },
                                "charts": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "type": {"type": "string", "enum": ["bar", "line", "pie"]},
                                            "title": {"type": "string"},
                                            "value_col": {"type": "integer"},
                                            "end_col": {"type": "integer"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "charts": {
                        "type": "array",
                        "description": "Grafik native Excel untuk single-sheet .xlsx: [{type, title, value_col, end_col}].",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": ["bar", "line", "pie"]},
                                "title": {"type": "string"},
                                "value_col": {"type": "integer"},
                                "end_col": {"type": "integer"},
                            },
                        },
                    },
                    "slides": {
                        "type": "array",
                        "description": (
                            "Daftar slide terstruktur khusus .pptx: "
                            "[{title, bullets, image ('asset://...'), cards ([{title, value, desc}]), notes}]."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "bullets": {"type": "array", "items": {"type": "string"}},
                                "body": {"type": "string"},
                                "image": {"type": "string", "description": "Handle `asset://...` untuk split layout."},
                                "cards": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "title": {"type": "string"},
                                            "value": {"type": "string"},
                                            "desc": {"type": "string"},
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
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort.strip().lower()
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        use_tools: bool = True,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.4,
        }
        if self.reasoning_effort in {"minimal", "low", "medium", "high", "xhigh"}:
            kwargs["reasoning_effort"] = self.reasoning_effort
        if use_tools:
            kwargs["tools"] = AGENT_TOOLS
            kwargs["tool_choice"] = "auto"

        response = await self.client.chat.completions.create(**kwargs)
        return response.choices[0].message
