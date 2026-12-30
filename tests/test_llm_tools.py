import pytest

from bot.config import Settings
from bot.services.llm import AGENT_TOOLS, SYSTEM_PROMPT, ChannelMemory, build_system_prompt, split_discord_message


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


def test_yume_persona_prompt_and_default_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOT_NAME", raising=False)
    settings = Settings.from_env(load_file=False)
    assert settings.bot_name == "Yume"
    assert "Yume" in SYSTEM_PROMPT
    assert "cewek" in SYSTEM_PROMPT.lower()
    custom_prompt = build_system_prompt("Yume-chan")
    assert "Yume-chan" in custom_prompt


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
