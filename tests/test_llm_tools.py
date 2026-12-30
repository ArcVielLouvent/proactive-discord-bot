from types import SimpleNamespace
import httpx
from openai import InternalServerError
import pytest

from bot.config import Settings
from bot.services.llm import (
    AGENT_TOOLS,
    SYSTEM_PROMPT,
    ChannelMemory,
    LLMAgentClient,
    build_system_prompt,
    format_llm_error,
    serialize_assistant_tool_message,
    split_discord_message,
)


def test_yume_persona_in_system_prompt() -> None:
    assert "Yume" in SYSTEM_PROMPT
    assert "cewek" in SYSTEM_PROMPT.lower()
    assert "'aku'" in SYSTEM_PROMPT
    combined = build_system_prompt("- `docx`: Word docs", "## PRELOADED\nUse clean layout.")
    assert "docx" in combined
    assert "PRELOADED" in combined


def test_serialize_assistant_tool_message_preserves_thought_signature() -> None:
    tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="web_search", arguments='{"query": "test"}'),
        model_extra={"extra_content": {"google": {"thought_signature": "sig_abc123"}}},
    )
    msg = SimpleNamespace(content="", tool_calls=[tc], model_extra={})
    serialized = serialize_assistant_tool_message(msg)
    assert serialized["role"] == "assistant"
    assert serialized["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig_abc123"


def test_agent_tools_schema_integrity() -> None:
    assert len(AGENT_TOOLS) == 18
    names = set()
    for tool in AGENT_TOOLS:
        assert tool["type"] == "function"
        fn = tool["function"]
        assert fn["name"] not in names
        names.add(fn["name"])
        assert fn["description"]
        assert fn["parameters"]["type"] == "object"
        assert "properties" in fn["parameters"]
    assert {
        "list_skills",
        "load_skill",
        "read_skill_resource",
        "sync_skills",
        "search_images",
        "send_web_image",
    }.issubset(names)


def test_split_discord_message_respects_limit() -> None:
    long_text = ("Ini adalah kalimat uji coba yang cukup panjang.\n\n" * 80).strip()
    chunks = split_discord_message(long_text, limit=500)
    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
    assert split_discord_message("") == ["(Tidak ada output)"]


def test_channel_memory_window() -> None:
    mem = ChannelMemory(max_messages=3)
    for i in range(5):
        mem.add(42, "user", f"msg-{i}")
    items = mem.get(42)
    assert [m["content"] for m in items] == ["msg-2", "msg-3", "msg-4"]
    mem.clear(42)
    assert mem.get(42) == []


def test_settings_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    settings = Settings.from_env(load_file=False)
    with pytest.raises(RuntimeError):
        settings.validate_runtime()


@pytest.mark.asyncio
async def test_llm_client_falls_back_on_503() -> None:
    client = LLMAgentClient(
        api_key="test-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        model="gemini-helium",
        fallback_models=("gemini-3.5-flash-lite",),
        max_retries_per_model=2,
        retry_delay_seconds=0.0,
    )
    called_models: list[str] = []

    async def _fake_create(**kwargs):
        model = kwargs["model"]
        called_models.append(model)
        if model == "gemini-helium":
            req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
            resp = httpx.Response(503, request=req, json={"error": {"code": 503, "message": "high demand"}})
            raise InternalServerError("503", response=resp, body=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Halo dari fallback!", tool_calls=None))]
        )

    client.client.chat.completions.create = _fake_create  # type: ignore[method-assign]
    msg = await client.complete([{"role": "user", "content": "halo"}], use_tools=False)
    assert msg.content == "Halo dari fallback!"
    assert called_models == ["gemini-helium", "gemini-helium", "gemini-3.5-flash-lite"]


def test_format_llm_error_friendly() -> None:
    req = httpx.Request("POST", "https://example.com")
    err_503 = InternalServerError("503", response=httpx.Response(503, request=req), body=None)
    assert "503" in format_llm_error(err_503)
    assert "penuh" in format_llm_error(err_503).lower()
