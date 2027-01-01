from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

DEFAULT_SKILL_REPOS = (
    "anthropics/skills@main:skills",
    "obra/superpowers@main:skills",
)

DEFAULT_GEMINI_FALLBACK_MODELS = ("gemini-3.5-flash-lite",)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_float(value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _parse_optional_int(value: str | None) -> int | None:
    if value is None or value.strip() == "":
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _parse_int_tuple(value: str | None) -> tuple[int, ...]:
    if value is None or value.strip() == "":
        return ()
    result: list[int] = []
    for part in value.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            result.append(int(cleaned))
    return tuple(result)


def _parse_str_tuple(value: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    cleaned = [part.strip() for part in value.split(",") if part.strip()]
    return tuple(cleaned)


@dataclass(frozen=True)
class Settings:
    discord_token: str
    bot_name: str = "Yume"
    command_prefix: str = "!"
    llm_api_key: str = ""
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_model: str = "gemini-helium"
    llm_fallback_models: tuple[str, ...] = DEFAULT_GEMINI_FALLBACK_MODELS
    llm_reasoning_effort: str = ""
    llm_timeout_seconds: float = 25.0
    skill_repos: tuple[str, ...] = DEFAULT_SKILL_REPOS
    skills_cache_dir: str = "data/skills"
    skills_local_dir: str = "skills"
    skills_cache_ttl_seconds: int = 86400
    github_token: str = ""
    tavily_api_key: str = ""
    brave_api_key: str = ""
    lavalink_uri: str = "http://localhost:2333"
    lavalink_password: str = "youshallnotpass"
    proactive_automod_enabled: bool = True
    proactive_chat_enabled: bool = True
    proactive_chat_channel_ids: tuple[int, ...] = ()
    proactive_chat_ignore_channel_ids: tuple[int, ...] = ()
    proactive_chat_cooldown_seconds: int = 45
    proactive_chat_min_messages: int = 3
    proactive_chat_debounce_seconds: float = 3.0
    proactive_chat_active_window_seconds: int = 600
    proactive_help_channel_ids: tuple[int, ...] = ()
    proactive_help_delay_seconds: int = 900
    audit_log_channel_id: int | None = None
    max_tool_iterations: int = 8
    memory_window_size: int = 12
    # RAG persistent memory (shared SQLite FTS5 store, strictly scoped per platform/chat)
    rag_db_path: str = "data/yume_memory.db"
    rag_retention_days: int = 30
    tz_offset_hours: int = 7
    # Scoped local Artifact Bucket (stores uploaded & generated files per chat with automatic quota eviction)
    artifact_bucket_dir: str = "data/artifacts"
    artifact_bucket_max_mb: int = 250
    # WhatsApp Baileys Bridge (runs concurrently with Discord; proactive disabled on WA)
    wa_enabled: bool = True
    wa_bridge_port: int = 8765
    wa_bridge_secret: str = "yume-local-bridge"
    wa_allowed_jids: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, *, load_file: bool = True) -> Settings:
        if load_file:
            load_dotenv()

        llm_base_url = os.getenv(
            "LLM_BASE_URL",
            "https://generativelanguage.googleapis.com/v1beta/openai/",
        ).strip()
        default_fallbacks = DEFAULT_GEMINI_FALLBACK_MODELS if "googleapis.com" in llm_base_url.lower() else ()

        return cls(
            discord_token=os.getenv("DISCORD_TOKEN", "").strip(),
            bot_name=os.getenv("BOT_NAME", "Yume").strip() or "Yume",
            command_prefix=os.getenv("COMMAND_PREFIX", "!").strip() or "!",
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_base_url=llm_base_url,
            llm_model=os.getenv("LLM_MODEL", "gemini-helium").strip(),
            llm_fallback_models=_parse_str_tuple(os.getenv("LLM_FALLBACK_MODELS"), default_fallbacks),
            llm_reasoning_effort=os.getenv("LLM_REASONING_EFFORT", "").strip().lower(),
            llm_timeout_seconds=max(5.0, min(180.0, _parse_float(os.getenv("LLM_TIMEOUT_SECONDS"), 25.0))),
            skill_repos=_parse_str_tuple(os.getenv("SKILL_REPOS"), DEFAULT_SKILL_REPOS),
            skills_cache_dir=os.getenv("SKILLS_CACHE_DIR", "data/skills").strip() or "data/skills",
            skills_local_dir=os.getenv("SKILLS_LOCAL_DIR", "skills").strip() or "skills",
            skills_cache_ttl_seconds=max(60, _parse_int(os.getenv("SKILLS_CACHE_TTL_SECONDS"), 86400)),
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            tavily_api_key=os.getenv("TAVILY_API_KEY", "").strip(),
            brave_api_key=os.getenv("BRAVE_API_KEY", "").strip(),
            lavalink_uri=os.getenv("LAVALINK_URI", "http://localhost:2333").strip(),
            lavalink_password=os.getenv("LAVALINK_PASSWORD", "youshallnotpass").strip(),
            proactive_automod_enabled=_parse_bool(os.getenv("PROACTIVE_AUTOMOD_ENABLED"), True),
            proactive_chat_enabled=_parse_bool(os.getenv("PROACTIVE_CHAT_ENABLED"), True),
            proactive_chat_channel_ids=_parse_int_tuple(os.getenv("PROACTIVE_CHAT_CHANNEL_IDS")),
            proactive_chat_ignore_channel_ids=_parse_int_tuple(os.getenv("PROACTIVE_CHAT_IGNORE_CHANNEL_IDS")),
            proactive_chat_cooldown_seconds=max(10, _parse_int(os.getenv("PROACTIVE_CHAT_COOLDOWN_SECONDS"), 45)),
            proactive_chat_min_messages=max(1, min(15, _parse_int(os.getenv("PROACTIVE_CHAT_MIN_MESSAGES"), 3))),
            proactive_chat_debounce_seconds=max(
                1.0, min(15.0, _parse_float(os.getenv("PROACTIVE_CHAT_DEBOUNCE_SECONDS"), 3.0))
            ),
            proactive_chat_active_window_seconds=max(
                60, _parse_int(os.getenv("PROACTIVE_CHAT_ACTIVE_WINDOW_SECONDS"), 600)
            ),
            proactive_help_channel_ids=_parse_int_tuple(os.getenv("PROACTIVE_HELP_CHANNEL_IDS")),
            proactive_help_delay_seconds=max(30, _parse_int(os.getenv("PROACTIVE_HELP_DELAY_SECONDS"), 900)),
            audit_log_channel_id=_parse_optional_int(os.getenv("AUDIT_LOG_CHANNEL_ID")),
            max_tool_iterations=max(1, min(12, _parse_int(os.getenv("MAX_TOOL_ITERATIONS"), 8))),
            memory_window_size=max(2, min(30, _parse_int(os.getenv("MEMORY_WINDOW_SIZE"), 12))),
            rag_db_path=os.getenv("RAG_DB_PATH", "data/yume_memory.db").strip() or "data/yume_memory.db",
            rag_retention_days=max(1, _parse_int(os.getenv("RAG_RETENTION_DAYS"), 30)),
            tz_offset_hours=_parse_int(os.getenv("TZ_OFFSET_HOURS"), 7),
            artifact_bucket_dir=os.getenv("ARTIFACT_BUCKET_DIR", "data/artifacts").strip() or "data/artifacts",
            artifact_bucket_max_mb=max(0, min(4096, _parse_int(os.getenv("ARTIFACT_BUCKET_MAX_MB"), 250))),
            wa_enabled=_parse_bool(os.getenv("WA_ENABLED"), True),
            wa_bridge_port=_parse_int(os.getenv("WA_BRIDGE_PORT"), 8765),
            wa_bridge_secret=os.getenv("WA_BRIDGE_SECRET", "yume-local-bridge").strip() or "yume-local-bridge",
            wa_allowed_jids=_parse_str_tuple(os.getenv("WA_ALLOWED_JIDS"), ()),
        )

    def validate_runtime(self) -> None:
        missing: list[str] = []
        if not self.discord_token:
            missing.append("DISCORD_TOKEN")
        if not self.llm_api_key:
            missing.append("LLM_API_KEY")
        if missing:
            raise RuntimeError(
                f"Variabel environment wajib belum diisi: {', '.join(missing)}. "
                "Salin .env.example menjadi .env lalu lengkapi kredensialnya."
            )
