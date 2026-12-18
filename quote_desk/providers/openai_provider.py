"""OpenAI provider: Responses API with structured output (`responses.parse`, `text_format=<schema>`).

This is the call the recorded demo run was made with, kept as it was: instructions as the system
prompt, one user message, `reasoning.effort` when an effort is set, `store=False`.
"""
from __future__ import annotations

from pydantic import BaseModel

from quote_desk.providers import ContentPart, ProviderResult, missing_sdk


def to_openai_input(content: list[ContentPart]) -> list[dict]:
    """Neutral content parts → one Responses API user message."""
    items = []
    for part in content:
        if part["type"] == "text":
            items.append({"type": "input_text", "text": part["text"]})
        else:
            items.append({"type": "input_image", "detail": "high",
                          "image_url": f"data:{part['media_type']};base64,{part['data']}"})
    return [{"role": "user", "content": items}]


def _usage(u) -> dict:
    details_in = getattr(u, "input_tokens_details", None)
    details_out = getattr(u, "output_tokens_details", None)
    return {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
            "cached_tokens": getattr(details_in, "cached_tokens", None) or 0,
            "reasoning_tokens": getattr(details_out, "reasoning_tokens", None) or 0}


class OpenAIProvider:
    name = "openai"

    def __init__(self, client=None, api_key: str | None = None):
        if client is None:
            try:
                from openai import OpenAI
            except ImportError as e:
                raise missing_sdk("openai", e) from e
            client = OpenAI(api_key=api_key) if api_key else OpenAI()
        self.client = client

    def parse(self, *, system: str, content: list[ContentPart], schema: type[BaseModel],
              model: str, effort: str | None) -> ProviderResult:
        kwargs = {"reasoning": {"effort": effort}} if effort else {}
        resp = self.client.responses.parse(
            model=model, instructions=system, input=to_openai_input(content),
            text_format=schema, store=False, **kwargs)
        result = ProviderResult()
        if resp.usage:
            result.usage = _usage(resp.usage)
        refusal = next((c.refusal for o in resp.output if getattr(o, "content", None)
                        for c in o.content if getattr(c, "type", "") == "refusal"), None)
        if refusal:
            result.refusal = refusal
        elif resp.output_parsed is None:
            result.schema_error = "no parsed output"
        else:
            result.parsed = resp.output_parsed
        return result
