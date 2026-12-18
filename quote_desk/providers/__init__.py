"""Model providers for the AI extraction step.

A provider makes one structured-output call: given the system prompt, the user content (text parts
and page images), a Pydantic schema, a model name and an optional effort, it returns a
`ProviderResult`: the parsed object, or a refusal, or a schema failure, plus token usage.
Network and API errors are raised; the caller logs them per attempt.

The provider is chosen by configuration (`QUOTE_DESK_LLM_PROVIDER`), never in code:
- anthropic: Claude Messages API with JSON outputs (optional dependency, extra `anthropic`)
- openai: OpenAI Responses API with structured output (optional dependency, extra `openai`)
- fake: deterministic canned extractions, no network; for tests and offline use

The SDKs are imported only when a provider is built, so the rest of the package (pricing, rules,
the offline page) never needs them.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol, TypedDict, runtime_checkable

from pydantic import BaseModel

from quote_desk import config


class TextPart(TypedDict):
    type: Literal["text"]
    text: str


class ImagePart(TypedDict):
    type: Literal["image"]
    media_type: str  # e.g. "image/png"
    data: str  # base64, no newlines


ContentPart = TextPart | ImagePart


def empty_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0}


@dataclass
class ProviderResult:
    """Outcome of one call. Exactly one of parsed / refusal / schema_error is set.

    usage: input_tokens (all prompt tokens, cached included), output_tokens, cached_tokens (prompt
    tokens served from the provider's cache), reasoning_tokens (when the provider reports them).
    """
    parsed: BaseModel | None = None
    refusal: str | None = None
    schema_error: str | None = None
    usage: dict = field(default_factory=empty_usage)

    @property
    def ok(self) -> bool:
        return self.parsed is not None


@runtime_checkable
class Provider(Protocol):
    name: str

    def parse(self, *, system: str, content: list[ContentPart], schema: type[BaseModel],
              model: str, effort: str | None) -> ProviderResult:
        """One structured-output call. Raises on network or API errors."""
        ...


class ProviderConfigError(RuntimeError):
    """The provider cannot be built: not configured, unknown, missing SDK or missing key."""


def require_key(provider: str, environ: Mapping[str, str] | None = None) -> str:
    var = config.LLM_DEFAULTS[provider]["key_env"]
    env = os.environ if environ is None else environ
    key = env.get(var)
    if not key:
        raise ProviderConfigError(f"{var} is not set: set it in the server's environment (with Docker "
                                  f"Compose, in .env) to use QUOTE_DESK_LLM_PROVIDER={provider}")
    return key


def missing_sdk(provider: str, error: ImportError) -> ProviderConfigError:
    return ProviderConfigError(
        f"the {provider} Python package is not installed ({error}): "
        f"pip install 'freight-quote-desk[{provider}]' to use QUOTE_DESK_LLM_PROVIDER={provider}")


def get_provider(settings: config.LLMSettings | None = None,
                 environ: Mapping[str, str] | None = None) -> Provider:
    """Build the configured provider. Raises ProviderConfigError with the variable to set."""
    settings = settings or config.llm_settings(environ)
    name = settings.provider
    if not name:
        raise ProviderConfigError(
            "QUOTE_DESK_LLM_PROVIDER is not set: set it to " + ", ".join(config.LLM_PROVIDERS)
            + " to run live extraction (the offline page needs no provider)")
    if name not in config.LLM_PROVIDERS:
        raise ProviderConfigError(f"QUOTE_DESK_LLM_PROVIDER={name!r} is not one of: " + ", ".join(config.LLM_PROVIDERS))
    if not settings.model:
        raise ProviderConfigError(f"QUOTE_DESK_LLM_MODEL is not set and provider {name} has no default model")
    if name == "fake":
        from quote_desk.providers.fake import FakeProvider
        return FakeProvider()
    key = require_key(name, environ)
    if name == "anthropic":
        from quote_desk.providers.anthropic_provider import AnthropicProvider
        return AnthropicProvider(api_key=key)
    from quote_desk.providers.openai_provider import OpenAIProvider
    return OpenAIProvider(api_key=key)
