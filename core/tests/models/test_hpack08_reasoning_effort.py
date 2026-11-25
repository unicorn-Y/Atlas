"""HPACK-08 reasoning vocabulary sync (Gemini 4, DashScope/GLM, promotion) tests."""

from __future__ import annotations

import pytest

from atlas.models import reasoning_effort as vocab

pytestmark = pytest.mark.unit


def test_gemini4_vocabulary_constants():
    assert vocab.GEMINI4_THINKING_LEVELS == ("low", "medium", "high")
    assert "minimal" not in vocab.GEMINI4_THINKING_LEVELS
    assert vocab.GEMINI4_XHIGH_MODELS == ("gemini-4-hydrogen", "gemini-4-neon")


def test_bare_gemini_model_id_strips_aggregator_prefixes():
    assert vocab.bare_gemini_model_id("google/gemini-4-argon") == "gemini-4-argon"
    assert vocab.bare_gemini_model_id("gemini/gemini-4-argon") == "gemini-4-argon"
    assert vocab.bare_gemini_model_id(" gemini-4-argon ") == "gemini-4-argon"
    assert vocab.bare_gemini_model_id(None) == ""


def test_gemini_thinking_config_gemini4_cannot_disable_or_use_budget():
    disabled = vocab.gemini_thinking_config("gemini-4-argon", {"enabled": False})
    assert disabled == {"thinkingLevel": "low", "includeThoughts": True}
    assert "thinkingBudget" not in disabled
    assert "minimal" not in disabled.values()
    # ``minimal`` is an HTTP 400 on Gemini 4 → clamp to its lightest level.
    minimal = vocab.gemini_thinking_config("gemini-4-argon", {"enabled": True, "effort": "minimal"})
    assert minimal["thinkingLevel"] == "low"
    # xhigh exists only on the two models that publish it; Argon clamps to high.
    assert vocab.gemini_thinking_config("gemini-4-argon", {"effort": "xhigh"})["thinkingLevel"] == "high"
    hydrogen = vocab.gemini_thinking_config("google/gemini-4-hydrogen", {"effort": "xhigh"})
    assert hydrogen == {"thinkingLevel": "xhigh", "includeThoughts": True}
    assert vocab.gemini_thinking_config("gemini-4-carbon", {"effort": "high"})["thinkingLevel"] == "high"


def test_gemini_thinking_config_legacy_models_use_budget():
    assert vocab.gemini_thinking_config("gemini-3.6-flash", {"effort": "high"}) == {"thinkingBudget": 8192}
    assert vocab.gemini_thinking_config("gemini-3.6-flash", {"enabled": False}) == {"thinkingBudget": 0}
    assert vocab.gemini_thinking_config("gemini-3.6-flash", {"enabled": True}) is None
    assert vocab.gemini_thinking_config("gpt-6", {"effort": "high"}) is None
    assert vocab.gemini_thinking_config("gemini-3.6-flash", None) is None


def test_gemini_top_thinking_level_lifts_only_published_models():
    assert vocab.gemini_top_thinking_level(
        "gemini-4-hydrogen", {"effort": "xhigh"}, {"thinkingLevel": "high"},
    ) == {"thinkingLevel": "xhigh"}
    assert vocab.gemini_top_thinking_level(
        "gemini-4-carbon", {"effort": "xhigh"}, {"thinkingLevel": "high"},
    ) == {"thinkingLevel": "high"}
    assert vocab.gemini_top_thinking_level(
        "gemini-4-hydrogen", {"effort": "high"}, {"thinkingLevel": "high"},
    ) == {"thinkingLevel": "high"}


def test_snake_case_gemini_thinking_config():
    assert vocab.snake_case_gemini_thinking_config(
        {"thinkingLevel": "xhigh", "includeThoughts": True, "thinkingBudget": None},
    ) == {"thinking_level": "xhigh", "include_thoughts": True}
    assert vocab.snake_case_gemini_thinking_config(None) == {}


def test_dashscope_preserve_thinking_and_glm_clear_thinking():
    assert vocab.dashscope_preserve_thinking_extras("qwen3.7-max") == {"preserve_thinking": True}
    assert vocab.dashscope_preserve_thinking_extras("Qwen/Qwen3.6-Plus") == {"preserve_thinking": True}
    assert vocab.dashscope_preserve_thinking_extras("kimi-k2.6") == {"preserve_thinking": True}
    assert vocab.dashscope_preserve_thinking_extras("glm-5.2") == {"clear_thinking": False}
    assert vocab.dashscope_preserve_thinking_extras("glm-4.6") == {}
    assert vocab.dashscope_preserve_thinking_extras(None) == {}


def test_generic_nested_reasoning_fallback():
    assert vocab.generic_nested_reasoning(None) == {}
    assert vocab.generic_nested_reasoning({"enabled": False}) == {"reasoning": {"enabled": False}}
    assert vocab.generic_nested_reasoning({"enabled": True, "effort": "high"}) == {
        "reasoning": {"enabled": True, "effort": "high"},
    }
    assert vocab.generic_nested_reasoning({"enabled": True}) == {
        "reasoning": {"enabled": True, "effort": "medium"},
    }


def test_tokenhub_effort_defaults_high_and_clamps():
    assert vocab.tokenhub_effort(None) == "high"
    assert vocab.tokenhub_effort("xhigh") == "high"
    assert vocab.tokenhub_effort("low") == "low"
    assert vocab.chat_endpoint_efforts("anything", "https://api.example.com/v1") == vocab.OPENAI_COMPAT_WIRE_EFFORTS


def test_thinking_toggle_extras_back_compat_and_provider_wrappers():
    # Moonshot mutual exclusion: effort replaces the toggle.
    assert vocab.thinking_toggle_extras({"effort": "high"}, ("low", "high", "max")) == (
        {}, {"reasoning_effort": "high"},
    )
    # DeepSeek always-emit: toggle + effort together on every request.
    assert vocab.thinking_toggle_extras({"effort": "high"}, ("low", "high"), always_emit_toggle=True) == (
        {"thinking": {"type": "enabled"}}, {"reasoning_effort": "high"},
    )
    assert vocab.thinking_toggle_extras({"enabled": False}, ("low", "high")) == (
        {"thinking": {"type": "disabled"}}, {},
    )
    assert vocab.thinking_toggle_extras(None, ("low", "high")) == (
        {"thinking": {"type": "enabled"}}, {},
    )
    assert vocab.moonshot_thinking_extras(None, "kimi-k2.6") == (
        {"thinking": {"type": "enabled", "keep": "all"}}, {},
    )
    assert vocab.deepseek_thinking_extras({"effort": "high"}, "deepseek-v4") == (
        {"thinking": {"type": "enabled"}}, {"reasoning_effort": "high"},
    )
    assert vocab.deepseek_thinking_extras({"enabled": False}, "deepseek-v4") == (
        {"thinking": {"type": "disabled"}}, {},
    )
    assert vocab.deepseek_thinking_extras({"effort": "high"}, "deepseek-v3") == ({}, {})


def test_should_promote_reasoning_answer_only_on_trusted_live_routes():
    stop = "stop"
    trusted = {
        "provider": "custom", "api_mode": "openai", "base_url": "http://127.0.0.1:8080/v1",
        "answer_in_reasoning": True,
    }
    assert vocab.should_promote_reasoning_answer(trusted, stop, False) is True
    assert vocab.should_promote_reasoning_answer(trusted, stop, True) is False  # visible answer wins
    assert vocab.should_promote_reasoning_answer(trusted, "length", False) is False
    assert vocab.should_promote_reasoning_answer(trusted, "tool_calls", False) is False
    assert vocab.should_promote_reasoning_answer({**trusted, "provider": "openrouter"}, stop, False) is False
    assert vocab.should_promote_reasoning_answer({**trusted, "api_mode": "anthropic_messages"}, stop, False) is False
    assert vocab.should_promote_reasoning_answer(
        {"provider": "custom", "api_mode": "openai", "capabilities": {"answer_in_reasoning": True}}, stop, False,
    ) is True
    assert vocab.should_promote_reasoning_answer(
        {"provider": "custom", "api_mode": "openai", "capabilities": {"answer_in_reasoning": False}}, stop, False,
    ) is False
    assert vocab.should_promote_reasoning_answer("openrouter", stop, False) is False
    # Local Nemotron parser route (only local: an upstream model with the same name is untrusted).
    local = {"provider": "custom", "api_mode": "openai", "base_url": "http://127.0.0.1:8080/v1",
             "model": "nemotron-3.5-lightning-49b"}
    assert vocab.should_promote_reasoning_answer(local, stop, False) is True
    assert vocab.should_promote_reasoning_answer({**local, "base_url": "https://api.example.com/v1"}, stop, False) is False
    assert vocab.should_promote_reasoning_answer(local, None, False) is True  # absent reason = clean stop


def test_existing_clamp_behaviour_is_unchanged():
    assert vocab.clamp_effort("xhigh", vocab.KIMI_K3_EFFORTS, vocab.KIMI_K3_OVERRIDES) == "max"
    assert vocab.clamp_effort("medium", vocab.KIMI_K3_EFFORTS, vocab.KIMI_K3_OVERRIDES) == "high"
    assert vocab.clamp_effort("ultra", vocab.OPENAI_COMPAT_WIRE_EFFORTS) == "max"
    assert vocab.clamp_effort("minimal", ("low", "high")) == "low"
    assert vocab.clamp_effort("high", None) == "high"
    assert vocab.kimi_supported_efforts("kimi-k3") == vocab.KIMI_K3_EFFORTS
    assert vocab.kimi_supported_efforts("kimi-k2.6") == vocab.KIMI_K2_EFFORTS
    assert vocab.codex_supported_efforts("gpt-6.2-astra") == vocab.CODEX_ASTRA_EFFORTS
    assert vocab.requested_effort({"enabled": False, "effort": "high"}) is None
    assert vocab.requested_effort({"effort": " HIGH "}) == "high"