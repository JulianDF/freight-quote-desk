"""Anthropic provider: Claude Messages API with JSON outputs.

Request shape (written against the `anthropic` Python SDK, checked in versions 1.13 and 2.17):
- `client.messages.create(model, max_tokens, system=[text block with cache_control], messages=[one
  user message], output_config={"format": {"type": "json_schema", "schema": ...}, "effort": ...})`.
- The schema is `anthropic.transform_schema(<model>.model_json_schema())`, the SDK's own conversion
  to the subset the API accepts (it is what `messages.parse` uses internally).
- `messages.create` is used rather than `messages.parse` because `parse` validates every text block
  and raises on a refusal's plain text; here the stop reason is read first, then the JSON is
  validated against the Pydantic schema, so a refusal and a schema failure stay distinguishable.
- Page images are base64 image blocks (`{"type": "image", "source": {"type": "base64", ...}}`).
- The system prompt is the same on every call, so it carries a cache breakpoint; usage reports
  `cache_read_input_tokens` and `cache_creation_input_tokens` beside the uncached `input_tokens`.
"""
from __future__ import annotations

import json

from pydantic import BaseModel, ValidationError

from quote_desk.providers import (REQUEST_TIMEOUT_SECONDS, SDK_MAX_RETRIES, ContentPart, ProviderResult,
                                  missing_sdk)
from quote_desk import config

MAX_TOKENS = config.MAX_OUTPUT_TOKENS  # non-streaming ceiling; includes thinking on models that think by default


def to_anthropic_content(content: list[ContentPart]) -> list[dict]:
    blocks = []
    for part in content:
        if part["type"] == "text":
            blocks.append({"type": "text", "text": part["text"]})
        else:
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": part["media_type"],
                                                       "data": part["data"]}})
    return blocks


def require_all_properties(node):
    """Mark every property of every object in a JSON schema as required (in place; returns the node).

    Pydantic fields with defaults are optional in its JSON schema. Live check 2026-12-18: the API
    compiles the schema to a grammar and rejects the optional-heavy extraction schema ("The compiled
    grammar is too large", 400). With every property required the grammar is small enough. Nullable
    fields are already `anyOf [..., null]`, so the model can still say "not stated"; parsing is
    unchanged because `model_validate_json` accepts the explicit nulls.
    """
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            node["required"] = list(props)
        for v in node.values():
            require_all_properties(v)
    elif isinstance(node, list):
        for v in node:
            require_all_properties(v)
    return node


def plain_cited_strings(node):
    """In every object that has `source` and `quote` properties, make both plain strings (in place).

    Live check 2026-12-18: even with all properties required, 20 cited fields whose `source` and `quote`
    are nullable (`anyOf string / null`) still gave "The compiled grammar is too large" (400); with plain
    strings the full schema is accepted. The model is told that an empty string means "not stated", and
    `restore_nulls` turns "" back into null before validation, so the result is identical to the
    nullable form. `value` stays nullable.
    """
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict) and "source" in props and "quote" in props:
            for k in ("source", "quote"):
                desc = (props[k].get("description") or "").split("\n\n{default")[0]
                props[k] = {"type": "string", "description": (desc + ". Empty string when the field is not stated.").lstrip(". ")}
        for v in node.values():
            plain_cited_strings(v)
    elif isinstance(node, list):
        for v in node:
            plain_cited_strings(v)
    return node


def restore_nulls(node):
    """Inverse of `plain_cited_strings`: "" in `source` / `quote` of a cited object becomes null."""
    if isinstance(node, dict):
        if "source" in node and "quote" in node:
            for k in ("source", "quote"):
                if node[k] == "":
                    node[k] = None
        for v in node.values():
            restore_nulls(v)
    elif isinstance(node, list):
        for v in node:
            restore_nulls(v)
    return node


def _usage(u) -> dict:
    uncached = getattr(u, "input_tokens", 0) or 0
    read = getattr(u, "cache_read_input_tokens", None) or 0
    written = getattr(u, "cache_creation_input_tokens", None) or 0
    details = getattr(u, "output_tokens_details", None)  # live responses: {"thinking_tokens": n}, part of output_tokens
    thinking = (details.get("thinking_tokens") if isinstance(details, dict) else getattr(details, "thinking_tokens", 0)) or 0
    return {"input_tokens": uncached + read + written, "output_tokens": getattr(u, "output_tokens", 0) or 0,
            "cached_tokens": read, "reasoning_tokens": thinking}


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, client=None, api_key: str | None = None):
        try:
            import anthropic
        except ImportError as e:
            if client is None:
                raise missing_sdk("anthropic", e) from e
            anthropic = None
        self._transform = getattr(anthropic, "transform_schema", None) if anthropic else None
        if client is None:
            kw = {"timeout": REQUEST_TIMEOUT_SECONDS, "max_retries": SDK_MAX_RETRIES}
            client = anthropic.Anthropic(api_key=api_key, **kw) if api_key else anthropic.Anthropic(**kw)
        self.client = client
        self._schemas: dict[type, dict] = {}

    def _schema(self, schema: type[BaseModel]) -> dict:
        if schema not in self._schemas:
            raw = schema.model_json_schema()
            self._schemas[schema] = plain_cited_strings(require_all_properties(self._transform(raw) if self._transform else raw))
        return self._schemas[schema]

    def parse(self, *, system: str, content: list[ContentPart], schema: type[BaseModel],
              model: str, effort: str | None) -> ProviderResult:
        output_config = {"format": {"type": "json_schema", "schema": self._schema(schema)}}
        if effort:
            output_config["effort"] = effort
        resp = self.client.messages.create(
            model=model, max_tokens=MAX_TOKENS,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": to_anthropic_content(content)}],
            output_config=output_config)
        result = ProviderResult()
        if getattr(resp, "usage", None):
            result.usage = _usage(resp.usage)
        stop = getattr(resp, "stop_reason", None)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        if stop == "refusal":
            details = getattr(resp, "stop_details", None)
            reason = (getattr(details, "explanation", None) or getattr(details, "category", None)
                      or text.strip() or "declined")
            result.refusal = str(reason)
        elif stop == "max_tokens":
            result.schema_error = f"output cut off at max_tokens ({MAX_TOKENS})"
            result.truncated = True
        elif not text.strip():
            result.schema_error = "no parsed output"
        else:
            try:
                result.parsed = schema.model_validate(restore_nulls(json.loads(text)))
            except (ValidationError, json.JSONDecodeError) as e:
                result.schema_error = f"schema: {str(e)[:300]}"
        return result
