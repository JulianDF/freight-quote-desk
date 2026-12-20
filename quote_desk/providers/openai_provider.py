"""OpenAI provider: Responses API with structured output (`responses.parse`, `text_format=<schema>`).

This is the call the recorded demo run was made with: instructions as the system prompt, one user
message, `reasoning.effort` when an effort is set, `store=False`; since then also an explicit
`max_output_tokens`, and a response whose status is "incomplete" (cut off at the token limit or by
the content filter) is reported as such rather than as a generic schema failure.
"""
from __future__ import annotations

from pydantic import BaseModel, ValidationError

from quote_desk.providers import (REQUEST_TIMEOUT_SECONDS, SDK_MAX_RETRIES, ContentPart, ProviderResult,
                                  missing_sdk)
from quote_desk import config

MAX_OUTPUT_TOKENS = config.MAX_OUTPUT_TOKENS  # reasoning tokens count against it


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
            kw = {"timeout": REQUEST_TIMEOUT_SECONDS, "max_retries": SDK_MAX_RETRIES}
            client = OpenAI(api_key=api_key, **kw) if api_key else OpenAI(**kw)
        self.client = client

    def parse(self, *, system: str, content: list[ContentPart], schema: type[BaseModel],
              model: str, effort: str | None) -> ProviderResult:
        kwargs = {"reasoning": {"effort": effort}} if effort else {}
        try:
            resp = self.client.responses.parse(
                model=model, instructions=system, input=to_openai_input(content),
                text_format=schema, store=False, max_output_tokens=MAX_OUTPUT_TOKENS, **kwargs)
        except ValidationError as e:
            # The SDK validates the output text itself and raises on JSON it cannot read: output that
            # ends mid-JSON was cut off (token limit), anything else does not fit the schema.
            cut = any(err.get("type") == "json_invalid" and "EOF" in str(err.get("msg", "")) for err in e.errors())
            return ProviderResult(schema_error=("output cut off before the JSON ended (max_output_tokens "
                                                f"{MAX_OUTPUT_TOKENS})" if cut else f"schema: {str(e)[:300]}"),
                                  truncated=cut)
        result = ProviderResult()
        if getattr(resp, "usage", None):
            result.usage = _usage(resp.usage)
        refusal = next((c.refusal for o in resp.output if getattr(o, "content", None)
                        for c in o.content if getattr(c, "type", "") == "refusal"), None)
        if refusal:
            result.refusal = refusal
        elif getattr(resp, "status", None) == "incomplete":
            reason = getattr(getattr(resp, "incomplete_details", None), "reason", None) or "unknown"
            result.schema_error = f"output incomplete ({reason}, max_output_tokens {MAX_OUTPUT_TOKENS})"
            result.truncated = True
        elif resp.output_parsed is None:
            result.schema_error = "no parsed output"
        else:
            result.parsed = resp.output_parsed
        return result
