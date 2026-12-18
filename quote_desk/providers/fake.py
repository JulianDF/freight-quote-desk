"""Fake provider: deterministic, no network, no key. Used by the tests and usable offline.

Without a script it answers every call with the same canned extraction (a quote request with no
stated fields, so it lands in "missing information"). With a script it plays back queued
answers per model name, in order, and fails loudly when a model has no answer left:
- a dict: an extraction (validated against the schema; email_id is overwritten by the caller)
- "refusal": the model declines
- "schema_failure": the model returns output that does not fit the schema
- an Exception instance: raised, as a network or API error would be
Every call is recorded in `calls` (model names) and `requests` (full arguments).
"""
from __future__ import annotations

from pydantic import BaseModel

from quote_desk.providers import ContentPart, ProviderResult

CANNED_EXTRACTION = {"email_id": "fake", "kind": "quote_request", "language": "en"}
FAKE_USAGE = {"input_tokens": 1000, "output_tokens": 100, "cached_tokens": 0, "reasoning_tokens": 0}


class FakeProvider:
    name = "fake"

    def __init__(self, script: dict[str, list] | None = None, canned: dict | None = None,
                 name: str | None = None):
        self.script = script
        self.canned = canned or CANNED_EXTRACTION
        if name:
            self.name = name  # lets a test stand in for another provider's cache namespace
        self.calls: list[str] = []
        self.requests: list[dict] = []

    def parse(self, *, system: str, content: list[ContentPart], schema: type[BaseModel],
              model: str, effort: str | None) -> ProviderResult:
        self.calls.append(model)
        self.requests.append({"system": system, "content": content, "schema": schema,
                              "model": model, "effort": effort})
        if self.script is None:
            item = self.canned
        else:
            queue = self.script.get(model) or []
            if not queue:
                raise RuntimeError(f"fake provider: no scripted answer left for model {model}")
            item = queue.pop(0)
        usage = dict(FAKE_USAGE)
        if isinstance(item, BaseException):
            raise item
        if item == "refusal":
            return ProviderResult(refusal="I can't help with that", usage=usage)
        if item == "schema_failure":
            return ProviderResult(schema_error="no parsed output", usage=usage)
        return ProviderResult(parsed=schema.model_validate(item), usage=usage)
