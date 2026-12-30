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
    "Aturan penggunaan tool & sistem skill:\n"
    "1. **Sistem Skill GitHub Publik**: Kamu terintegrasi langsung dengan direktori skill publik "
    "dari GitHub (`anthropics/skills`, `obra/superpowers`, `addyosmani/agent-skills`, dsb.). "
    "Sebelum membuat dokumen (`.docx`, `.pdf`, `.pptx`, `.xlsx`, `.html`), merancang UI, "
    "menulis rencana teknis, debugging, atau tugas spesialisasi lainnya, panggil `load_skill` "
    "terlebih dahulu untuk membaca panduan terbaik skill tersebut, lalu terapkan langsung.\n"
    "2. **Pembuatan Dokumen & File**: Gunakan `generate_file` untuk menghasilkan dokumen "
    "(`.docx`, `.xlsx`, `.pptx`, `.pdf`, `.md`, `.csv`, `.txt`, `.html`) atau "
    "`summarize_channel_history` untuk merangkum riwayat chat channel.\n"
    "   - Untuk `.xlsx`, isi `sheets` (multi-sheet) atau `headers` + `rows` (boleh pakai rumus Excel `=SUM(...)`).\n"
    "   - Untuk `.pptx`, isi `slides` secara terstruktur (`title`, `subtitle`, `bullets`, `notes`) dan `theme`.\n"
    "   - Untuk `.docx` / `.pdf`, tulis struktur Markdown rapi (heading, daftar, tabel) di `content`.\n"
    "3. **Musik**: Jika user memberi URL langsung, isi `raw_url`. Jika user mendeskripsikan lagu "
    "secara NLP (mis. 'putar opening Frieren Yoasobi'), ekstrak `artist` dan `track` resmi "
    "seakurat mungkin. Jika permintaan sangat samar, set `ambiguous=true`.\n"
    "4. **Web Search**: Gunakan `web_search`, lalu `read_webpage` pada URL relevan bila butuh isi mendalam.\n"
    "5. **Moderasi & Manajemen Server**: Panggil tool yang sesuai (buat/hapus channel, timeout/kick/ban, "
    "purge, role). Jangan pernah berpura-pura aksi sudah dieksekusi sebelum tool berjalan.\n"
    "6. Jangan mengarang fakta atau link. Jika tool gagal atau izin ditolak, sampaikan secara jujur."
)


def build_system_prompt(skill_catalog: str = "") -> str:
    """Attach the live synced GitHub skill catalog to Yume's base system prompt."""
    clean_catalog = (skill_catalog or "").strip()
    if not clean_catalog:
        return SYSTEM_PROMPT
    return (
        f"{SYSTEM_PROMPT}\n\n"
        "### Katalog Skill Tersedia (Tersinkronisasi Langsung dari Repo GitHub Publik)\n"
        "Panggil `load_skill(skill_name=...)` untuk memuat instruksi lengkap sebelum mengeksekusi tugas terkait, "
        "atau `list_skills(query=...)` untuk mencari skill lain:\n"
        f"{clean_catalog}"
    )


AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_skills",
            "description": (
                "Mencari atau melihat daftar skill dari repositori GitHub publik yang terhubung "
                "(dokumen docx/pdf/pptx/xlsx, desain, brainstorming, engineering, dll.)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Kata kunci pencarian skill (kosongkan untuk melihat daftar umum).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Jumlah maksimal skill yang ditampilkan (1-30).",
                        "default": 15,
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
                "Memuat instruksi lengkap (`SKILL.md`) atau file referensi tambahan dari sebuah skill "
                "GitHub agar Yume bisa mengikuti standar terbaiknya sebelum menghasilkan dokumen atau jawaban."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": "Nama skill (mis. `docx`, `xlsx`, `pptx`, `pdf`, `doc-coauthoring`, `brainstorming`).",
                    },
                    "resource_path": {
                        "type": "string",
                        "description": "Path file referensi tambahan opsional di dalam folder skill (mis. `ooxml.md`).",
                    },
                },
                "required": ["skill_name"],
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
                "Membuat file dokumen siap unduh (.docx, .xlsx, .pptx, .pdf, .md, .csv, .txt, .html) "
                "dan mengirimkannya langsung ke chat Discord."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Nama file dengan ekstensi (.docx, .xlsx, .pptx, .pdf, .md, .csv, .txt, .html).",
                    },
                    "content": {
                        "type": "string",
                        "description": "Isi dokumen (Markdown untuk .docx/.pdf/.md, HTML untuk .html, atau teks/CSV).",
                    },
                    "title": {
                        "type": "string",
                        "description": "Judul dokumen/presentasi/sheet opsional.",
                    },
                    "headers": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Header kolom untuk .csv atau single-sheet .xlsx.",
                    },
                    "rows": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "string"}},
                        "description": "Baris data untuk .csv atau single-sheet .xlsx (mendukung angka & rumus `=SUM(...)`).",
                    },
                    "sheets": {
                        "type": "array",
                        "description": "Daftar sheet terstruktur khusus untuk workbook .xlsx multi-sheet.",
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
                            "required": ["name"],
                        },
                    },
                    "slides": {
                        "type": "array",
                        "description": "Daftar slide terstruktur khusus untuk presentasi .pptx.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "subtitle": {"type": "string"},
                                "bullets": {"type": "array", "items": {"type": "string"}},
                                "notes": {"type": "string"},
                            },
                            "required": ["title"],
                        },
                    },
                    "theme": {
                        "type": "string",
                        "enum": ["light", "dark"],
                        "description": "Tema visual untuk presentasi .pptx (default: light).",
                        "default": "light",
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
