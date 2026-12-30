import pytest

from bot.config import Settings
from bot.services.llm import AGENT_TOOLS, SYSTEM_PROMPT, ChannelMemory, LLMAgentClient, split_discord_message


def test_yume_persona_in_system_prompt() -> None:
    assert "Yume" in SYSTEM_PROMPT
    assert "cewek" in SYSTEM_PROMPT.lower()
    assert "'aku'" in SYSTEM_PROMPT


def test_agent_tools_schema_integrity() -> None:
    assert len(AGENT_TOOLS) == 12
    names = set()
    for tool in AGENT_TOOLS:
        assert tool["type"] == "function"
        fn = tool["function"]
        assert fn["name"] not in names
        names.add(fn["name"])
        assert fn["description"]
        assert fn["parameters"]["type"] == "object"
        assert "properties" in fn["parameters"]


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


def test_settings_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)

    settings = Settings.from_env(load_file=False)
    assert settings.llm_base_url == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert settings.llm_model == "gemini-helium"
    with pytest.raises(RuntimeError):
        settings.validate_runtime()


def test_llm_client_reasoning_effort_kwargs() -> None:
    client_with_effort = LLMAgentClient(
        api_key="test-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        model="gemini-helium",
        reasoning_effort="low",
    )
    kwargs = client_with_effort.build_request_kwargs([{"role": "user", "content": "hi"}])
    assert kwargs["model"] == "gemini-helium"
    assert kwargs["reasoning_effort"] == "low"

    client_without_effort = LLMAgentClient(
        api_key="test-key",
        base_url="https://api.groq.com/openai/v1",
        model="llama-3.3-70b-versatile",
        reasoning_effort="",
    )
    kwargs_no_effort = client_without_effort.build_request_kwargs([{"role": "user", "content": "hi"}], use_tools=False)
    assert "reasoning_effort" not in kwargs_no_effort
    assert "tools" not in kwargs_no_effort
