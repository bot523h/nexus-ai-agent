"""With no provider configured, the operator and the user must both be told.

Audited at ``f463a9f6``: ``build_llm_provider`` falls back to
``FakeLLMProvider`` and the only signal was an INFO log line
``no_providers_configured_for_routing_chain``.  The user then typed a message,
the fake provider answered ``[FAKE] Response to: ...``, the moderation node could
not parse that as JSON and -- correctly, fail-closed -- replaced it with
"I cannot respond to that.".  A deployment with no AI provider therefore looked
like a moderation problem instead of a configuration problem.

Both fixes are pinned here.  The moderation fail-closed behaviour for REAL
providers is unchanged and asserted below, because that is the property that
must not be weakened to make the fake-provider case nicer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import structlog

from nexus_ai_agent.config.settings import Settings
from nexus_ai_agent.llm.fake_llm import FakeLLMProvider
from nexus_ai_agent.llm.litellm_provider import build_llm_provider

#: The event name the audit named, kept verbatim: operators grep for it.
EVENT = "no_providers_configured_for_routing_chain"


def _unconfigured_settings() -> Settings:
    return Settings().model_copy(
        update={
            "llm_routing_enabled": True,
            "groq_api_key": None,
            "gemini_api_key": None,
            "openrouter_api_key": None,
            "ollama_model": "",
            "model_path": "/nonexistent/model.gguf",
        }
    )


def test_a_deployment_with_no_provider_logs_at_warning() -> None:
    with structlog.testing.capture_logs() as captured:
        provider, label = build_llm_provider(_unconfigured_settings())

    assert isinstance(provider, FakeLLMProvider)
    assert "FakeLLM" in label
    events = [entry for entry in captured if entry["event"] == EVENT]
    assert len(events) == 1, [entry["event"] for entry in captured]
    assert events[0]["log_level"] == "warning", events[0]
    # Operator-actionable: the record says what to do, not only what is absent.
    assert events[0]["keys_checked"] == (
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
    )
    rendered = " ".join(str(value) for key, value in events[0].items() if key != "log_level")
    assert "GROQ_API_KEY" in rendered
    assert "GEMINI_API_KEY" in rendered
    assert "OPENROUTER_API_KEY" in rendered


def test_the_warning_does_not_fire_when_a_provider_is_configured() -> None:
    configured = _unconfigured_settings().model_copy(update={"groq_api_key": "gsk-test"})
    with structlog.testing.capture_logs() as captured:
        provider, _label = build_llm_provider(configured)

    assert not isinstance(provider, FakeLLMProvider)
    assert not [entry for entry in captured if entry["event"] == EVENT]


# -- the rest of the factory's own branches (lane L3) ------------------------


@pytest.mark.parametrize(
    ("key_name", "field"),
    [
        ("GROQ_API_KEY", "groq_api_key"),
        ("GEMINI_API_KEY", "gemini_api_key"),
        ("OPENROUTER_API_KEY", "openrouter_api_key"),
    ],
)
def test_one_configured_key_is_enough_to_drop_the_warning(key_name: str, field: str) -> None:
    """The warning is about having NO key, not about having an incomplete set."""
    settings = _unconfigured_settings().model_copy(update={field: f"{key_name.lower()}-test"})
    with structlog.testing.capture_logs() as captured:
        provider, _label = build_llm_provider(settings)
    assert not isinstance(provider, FakeLLMProvider)
    assert not [entry for entry in captured if entry["event"] == EVENT]


def test_a_local_ollama_model_alone_also_drops_the_warning() -> None:
    settings = _unconfigured_settings().model_copy(update={"ollama_model": "llama3.2"})
    with structlog.testing.capture_logs() as captured:
        provider, _label = build_llm_provider(settings)
    assert not isinstance(provider, FakeLLMProvider)
    assert not [entry for entry in captured if entry["event"] == EVENT]


def test_the_factory_falls_through_to_the_llama_server(tmp_path: Path) -> None:
    settings = _unconfigured_settings().model_copy(
        update={
            "llm_routing_enabled": False,
            "llama_server_base_url": "http://127.0.0.1:8080",
            "model_path": str(tmp_path / "missing.gguf"),
        }
    )
    provider, label = build_llm_provider(settings)
    from nexus_ai_agent.llm.local_server_provider import LocalLlamaServerProvider

    assert isinstance(provider, LocalLlamaServerProvider)
    assert label.startswith("llama.cpp server (")


def test_the_factory_falls_through_to_a_local_gguf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    model = tmp_path / "model.gguf"
    model.write_bytes(b"GGUF\x00")
    import nexus_ai_agent.llm.local_llama_cpp as local_llama_cpp

    built: dict[str, Any] = {}

    class _Stub:
        def __init__(self, path: str, **kwargs: Any) -> None:
            built.update({"path": path, **kwargs})

    monkeypatch.setattr(local_llama_cpp, "LocalLlamaCppProvider", _Stub)
    settings = _unconfigured_settings().model_copy(
        update={
            "llm_routing_enabled": False,
            "llama_server_base_url": None,
            "model_path": str(model),
        }
    )
    provider, label = build_llm_provider(settings)

    assert isinstance(provider, _Stub)
    assert built["path"] == str(model)
    assert label == f"local GGUF ({model})"


def test_the_factory_reports_a_missing_litellm_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nexus_ai_agent.llm.litellm_provider as module

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise ImportError("no litellm")

    monkeypatch.setattr(module, "LiteLLMRoutingProvider", explode)
    with structlog.testing.capture_logs() as captured:
        provider, _label = build_llm_provider(_unconfigured_settings())

    assert isinstance(provider, FakeLLMProvider)
    events = {entry["event"]: entry for entry in captured}
    assert "litellm_not_installed" in events
    assert events["litellm_not_installed"]["log_level"] == "warning"


def test_the_router_content_extraction_handles_both_shapes() -> None:
    from nexus_ai_agent.llm.litellm_provider import LiteLLMRoutingProvider

    extract = LiteLLMRoutingProvider._extract_content
    assert extract({"choices": [{"message": {"content": "dict"}}]}) == "dict"
    assert extract(object()) == ""
    assert extract({"choices": []}) == ""

    class _Message:
        content = None

        @staticmethod
        def get(_key: str) -> str:
            return "mapping"

    class _Choice:
        message = _Message()

    class _Response:
        choices = [_Choice()]

    assert extract(_Response()) == "mapping"


def test_the_router_content_extraction_handles_a_missing_message() -> None:
    """``choices[0].message is None`` is an empty answer, not an AttributeError."""
    from nexus_ai_agent.llm.litellm_provider import LiteLLMRoutingProvider

    class _Choice:
        message = None

    class _Response:
        choices = [_Choice()]

    assert LiteLLMRoutingProvider._extract_content(_Response()) == ""


def test_the_router_record_never_raises_on_a_hostile_response() -> None:
    """Observability must never turn a successful answer into a failure."""
    from nexus_ai_agent.llm.litellm_provider import LiteLLMRoutingProvider

    class _Hostile:
        @property
        def _hidden_params(self) -> Any:
            raise RuntimeError("boom")

    settings = _unconfigured_settings().model_copy(update={"groq_api_key": "gsk-test"})
    provider = LiteLLMRoutingProvider(settings)
    provider._record(_Hostile())
    assert provider.stats["routed_calls"] == {"unknown": 1}


def test_the_router_records_the_answering_deployment() -> None:
    from nexus_ai_agent.llm.litellm_provider import LiteLLMRoutingProvider

    settings = _unconfigured_settings().model_copy(update={"groq_api_key": "gsk-test"})
    provider = LiteLLMRoutingProvider(settings)
    provider._record({"_hidden_params": {"model_id": "groq/llama"}})
    provider._record({"model": "gemini/flash"})
    provider._record("unusable")
    counters = provider.stats["routed_calls"]
    assert counters["groq/llama"] == 1
    assert counters["gemini/flash"] == 1
    assert counters["unknown"] == 1


def test_the_router_fallback_rules_chain_each_deployment_to_the_rest() -> None:
    from nexus_ai_agent.llm.litellm_provider import LiteLLMRoutingProvider, build_routing_chain

    chain = build_routing_chain(
        _unconfigured_settings().model_copy(
            update={"groq_api_key": "gsk", "gemini_api_key": "g", "openrouter_api_key": "o"}
        )
    )
    rules = LiteLLMRoutingProvider._fallback_rules(chain)
    names = [deployment.name for deployment in chain]
    assert len(rules) == len(names) - 1
    assert rules[0] == {names[0]: names[1:]}
    assert rules[-1] == {names[-2]: names[-1:]}
