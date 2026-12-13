"""Provider-agnostic chat model construction (LangChain init_chat_model)."""

from __future__ import annotations

from typing import Any, Callable, TypeVar

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from pydantic import BaseModel

from app.config import Settings
from app.observability.instrumentation import observe_llm_call, record_llm_fallback

T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")

# Providers with native JSON-schema structured output. Claude Opus 5.5 / Sonnet 5.5 reject
# forced tool choice, so the tool-calling fallback is only used for other providers.
_JSON_SCHEMA_PROVIDERS = {"anthropic", "openai", "google_genai", "groq"}
# Providers where strict mode (constrained decoding) must be requested explicitly.
_STRICT_SCHEMA_PROVIDERS = {"groq"}


class FallbackLLM:
    """A primary chat model plus a backup from another provider. A call that fails on the primary
    (rate limit, timeout, outage, rejected key) is retried once on the backup."""

    def __init__(
        self, primary: BaseChatModel, fallback: BaseChatModel, fallback_provider: str, primary_provider: str = "primary"
    ):
        self.primary = primary
        self.fallback = fallback
        self.fallback_provider = fallback_provider
        self.primary_provider = primary_provider

    def invoke(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> BaseMessage:
        return _try_with_fallback(
            lambda: self.primary.invoke(messages, *args, **kwargs),
            lambda: self.fallback.invoke(messages, *args, **kwargs),
            primary_provider=self.primary_provider, fallback_provider=self.fallback_provider,
        )


def _try_with_fallback(
    primary: Callable[[], R], fallback: Callable[[], R], *, primary_provider: str, fallback_provider: str
) -> R:
    try:
        return primary()
    except Exception as exc:
        # Only the exception class is logged: provider error messages can echo request content.
        record_llm_fallback(primary_provider, fallback_provider, exc)
        return fallback()


def create_models(settings: Settings) -> tuple[BaseChatModel | FallbackLLM, BaseChatModel | FallbackLLM]:
    """Main and fast models, each backed by the fallback provider when one is configured."""
    main, fast = create_chat_model(settings), create_chat_model(settings, fast=True)
    if settings.fallback_configured:
        provider, primary = settings.llm_fallback_provider, settings.llm_provider
        main = FallbackLLM(main, create_chat_model(settings, fallback=True), provider, primary)
        fast = FallbackLLM(fast, create_chat_model(settings, fast=True, fallback=True), provider, primary)
    return main, fast


def create_chat_model(settings: Settings, *, fast: bool = False, fallback: bool = False) -> BaseChatModel:
    if fallback:
        provider, model = settings.llm_fallback_provider, settings.fallback_model(fast=fast)
    else:
        provider = settings.llm_provider
        model = settings.resolved_fast_model if fast else settings.resolved_model
    kwargs: dict = {"timeout": settings.llm_timeout_s, "max_retries": 2}
    if provider == "anthropic":
        # Current Claude models use adaptive thinking; effort is the depth control and
        # sampling parameters such as temperature are not accepted.
        kwargs["max_tokens"] = 16_000
        effort = settings.llm_fast_effort if fast else settings.llm_effort
        if effort:
            kwargs["effort"] = effort
        if settings.anthropic_api_key:
            kwargs["api_key"] = settings.anthropic_api_key
    elif provider == "openai":
        kwargs["temperature"] = 0
        if settings.openai_api_key:
            kwargs["api_key"] = settings.openai_api_key
    elif provider == "google_genai":
        # Gemini 3+ models control thinking depth with thinking_level (minimal/low/medium/high);
        # Gemini 2.5 models do not accept it. Google advises keeping the default temperature.
        effort = settings.llm_fast_effort if fast else settings.llm_effort
        if effort and not model.startswith("gemini-2"):
            kwargs["thinking_level"] = effort
        if settings.google_api_key:
            kwargs["api_key"] = settings.google_api_key
    elif provider == "groq":
        # gpt-oss models take reasoning_effort (low/medium/high); other Groq models may reject it.
        kwargs["temperature"] = 0
        effort = settings.llm_fast_effort if fast else settings.llm_effort
        if effort and model.startswith("openai/gpt-oss"):
            kwargs["reasoning_effort"] = effort
        if settings.groq_api_key:
            kwargs["api_key"] = settings.groq_api_key
    return init_chat_model(model, model_provider=provider, **kwargs)


def structured_call(
    model: BaseChatModel | FallbackLLM, schema: type[T], messages: list[BaseMessage], provider: str,
    *, role: str = "main",
) -> T:
    """Structured-output call; `role` ("main" or "fast") labels its span and metrics."""
    return _observed_call(
        model, provider, role, "structured_output",
        lambda m, p: _structured_call(m, schema, messages, p),
    )


def chat_call(
    model: BaseChatModel | FallbackLLM, messages: list[BaseMessage], provider: str, *, role: str = "main"
) -> BaseMessage:
    """Plain chat completion (streamed to the UI by LangGraph when the graph is streamed)."""
    return _observed_call(model, provider, role, "chat", lambda m, _p: m.invoke(messages))


def _observed_call(
    model: BaseChatModel | FallbackLLM, provider: str, role: str, operation: str,
    call: Callable[[BaseChatModel, str], R],
) -> R:
    if isinstance(model, FallbackLLM):
        backup = model.fallback_provider
        return _try_with_fallback(
            lambda: observe_llm_call(lambda: call(model.primary, provider), provider=provider, role=role,
                                     operation=operation),
            lambda: observe_llm_call(lambda: call(model.fallback, backup), provider=backup, role=role,
                                     operation=operation, fallback=True),
            primary_provider=provider, fallback_provider=backup,
        )
    return observe_llm_call(lambda: call(model, provider), provider=provider, role=role, operation=operation)


def _structured_call(model: BaseChatModel, schema: type[T], messages: list[BaseMessage], provider: str) -> T:
    method = "json_schema" if provider in _JSON_SCHEMA_PROVIDERS else "function_calling"
    options = {"strict": True} if provider in _STRICT_SCHEMA_PROVIDERS else {}
    result = model.with_structured_output(schema, method=method, **options).invoke(messages)
    if isinstance(result, dict):  # some providers return a dict for pydantic schemas
        result = schema.model_validate(result)
    return result


def message_text(message: BaseMessage) -> str:
    """Plain text of a model reply, ignoring thinking or tool blocks."""
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(
        block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
    )
