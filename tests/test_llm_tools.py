from types import SimpleNamespace
import httpx
import pytest
from openai import APITimeoutError, InternalServerError

from bot.config import Settings
from bot.services.llm import (
    AGENT_TOOLS,
    SYSTEM_PROMPT,
    WHATSAPP_TOOLS,
    ChannelMemory,
    LLMAgentClient,
    build_multimodal_user_message,
    build_system_prompt,
    format_user_friendly_llm_error,
    serialize_assistant_tool_message,
    split_discord_message,
)


def test_yume_persona_and_live_date_in_system_prompt() -> None:
    assert "Yume" in SYSTEM_PROMPT
    assert "cewek" in SYSTEM_PROMPT.lower()
    assert "'aku'" in SYSTEM_PROMPT
    combined = build_system_prompt(
        "- `docx`: Word docs",
        "## PRELOADED\nUse clean layout.",
        rag_context="## KONTEKS DATABASE & RAG\n- Info tes",
        platform="whatsapp",
    )
    assert "docx" in combined
    assert "PRELOADED" in combined
    assert "KONTEKS DATABASE & RAG" in combined
    assert "WHATSAPP" in combined
    assert "WAKTU & TANGGAL SAAT INI" in combined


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


def test_agent_and_whatsapp_tools_schema_integrity() -> None:
    assert len(AGENT_TOOLS) == 27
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
        "search_chat_memory",
        "search_documents",
        "list_documents",
        "list_saved_links",
        "list_artifacts",
        "send_artifact",
        "bundle_artifacts",
        "search_images",
        "display_web_images",
        "edit_channel",
        "render_learning_card",
    }.issubset(names)

    wa_names = {t["function"]["name"] for t in WHATSAPP_TOOLS}
    assert {
        "search_chat_memory",
        "search_documents",
        "list_saved_links",
        "list_artifacts",
        "send_artifact",
        "bundle_artifacts",
        "generate_file",
        "render_learning_card",
    }.issubset(wa_names)
    assert "create_channel" not in wa_names
    assert "play_music" not in wa_names


def test_build_multimodal_user_message() -> None:
    plain = build_multimodal_user_message("Halo")
    assert plain == {"role": "user", "content": "Halo"}

    mm = build_multimodal_user_message("Analisis ini", ["data:image/png;base64,AAAA"])
    assert isinstance(mm["content"], list)
    assert mm["content"][0]["type"] == "text"
    assert mm["content"][1]["type"] == "image_url"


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
    assert settings.llm_model == "gemini-helium"
    assert settings.llm_fallback_models == ("gemini-3.5-flash-lite",)
    assert settings.llm_timeout_seconds == 25.0
    assert settings.artifact_bucket_max_mb == 250
    assert settings.wa_enabled is True
    with pytest.raises(RuntimeError):
        settings.validate_runtime()


def test_llm_client_accepts_both_timeout_keyword_names() -> None:
    c1 = LLMAgentClient(api_key="k", base_url="https://example.com", model="m", timeout_seconds=18.0)
    c2 = LLMAgentClient(api_key="k", base_url="https://example.com", model="m", request_timeout_seconds=22.0)
    assert c1.timeout_seconds == 18.0
    assert c2.timeout_seconds == 22.0


@pytest.mark.asyncio
async def test_llm_client_fast_failover_on_503_and_timeout() -> None:
    client = LLMAgentClient(
        api_key="test-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        model="gemini-helium",
        fallback_models=("gemini-3.5-flash-lite",),
        timeout_seconds=25.0,
        max_retries_per_model=2,
        retry_base_delay=0.0,
    )

    called_503: list[str] = []

    async def _fake_503(**kwargs):
        called_503.append(kwargs["model"])
        if kwargs["model"] == "gemini-helium":
            req = httpx.Request("POST", "https://example.com/chat/completions")
            resp = httpx.Response(503, request=req)
            raise InternalServerError("503 high demand", response=resp, body={"error": {"code": 503}})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Halo dari fallback 503!", tool_calls=None))]
        )

    client.client.chat.completions.create = _fake_503  # type: ignore[method-assign]
    msg = await client.complete([{"role": "user", "content": "halo"}], use_tools=False)
    assert msg.content == "Halo dari fallback 503!"
    assert called_503 == ["gemini-helium", "gemini-3.5-flash-lite"]

    called_timeout: list[tuple[str, float]] = []

    async def _fake_timeout(**kwargs):
        called_timeout.append((kwargs["model"], kwargs["timeout"]))
        if kwargs["model"] == "gemini-helium":
            req = httpx.Request("POST", "https://example.com/chat/completions")
            raise APITimeoutError(request=req)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Halo dari fallback timeout!", tool_calls=None))]
        )

    client.client.chat.completions.create = _fake_timeout  # type: ignore[method-assign]
    msg2 = await client.complete([{"role": "user", "content": "halo"}], use_tools=False)
    assert msg2.content == "Halo dari fallback timeout!"
    assert called_timeout[0] == ("gemini-helium", 25.0)
    assert called_timeout[1][0] == "gemini-3.5-flash-lite"
    assert called_timeout[1][1] >= 50.0


def test_format_user_friendly_llm_error() -> None:
    msg_503 = format_user_friendly_llm_error(RuntimeError("Error code: 503 UNAVAILABLE"))
    assert "503" in msg_503
    msg_429 = format_user_friendly_llm_error(RuntimeError("Error code: 429 RESOURCE_EXHAUSTED"))
    assert "429" in msg_429
    req = httpx.Request("POST", "https://example.com")
    msg_to = format_user_friendly_llm_error(APITimeoutError(request=req))
    assert "timeout" in msg_to.lower()
