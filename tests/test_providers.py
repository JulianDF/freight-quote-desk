"""Provider interface and live extraction (extract_request) with the fake provider: offline, no key."""
import json
import shutil
import sys
from types import SimpleNamespace

import pytest

from quote_desk import config
from quote_desk import extract
from quote_desk import providers
from quote_desk.parse import attachment_path, parse_attachment
from quote_desk.providers.anthropic_provider import AnthropicProvider
from quote_desk.providers.fake import FakeProvider
from quote_desk.providers.openai_provider import OpenAIProvider
from quote_desk.schema import Extraction

FIRST, FALLBACK = "fake-first", "fake-fallback"
SETTINGS = config.LLMSettings(provider="fake", model=FIRST, fallback_model=FALLBACK, effort=None)
NO_FALLBACK = config.LLMSettings(provider="fake", model=FIRST, fallback_model=None, effort=None)

GOOD = {"email_id": "x", "kind": "quote_request", "language": "en", "service": "ftl",
        "origin_city": {"value": "Frankfurt", "source": "body", "quote": "60311 Frankfurt"},
        "destination_city": {"value": "Rotterdam", "source": "body", "quote": "Rotterdam (NL)"},
        "pickup_date": {"value": "2026-09-15", "source": "body", "quote": "Ready for pick-up: September 15"}}
INVENTED = {**GOOD, "incoterm": {"value": "EXW", "source": "body", "quote": "Incoterm: EXW Frankfurt"}}


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "SEGMENT_MODEL", {})
    monkeypatch.setattr(config, "ESCALATE_ON_FAILURE", True)


def _email(eid="E0001"):
    return extract.load_emails()[eid]


def _run(provider, settings=SETTINGS, eid="E0001", **kw):
    email = _email(eid)
    atts = [parse_attachment(attachment_path(a)) for a in email["attachments"]]
    return extract.extract_request(email, atts, provider=provider, settings=settings, **kw)


# --- extraction flow -----------------------------------------------------------------------------

def test_successful_extraction():
    fake = FakeProvider({FIRST: [GOOD]})
    r = _run(fake)
    assert fake.calls == [FIRST]
    assert r["final_model"] == FIRST and not r["escalated"] and r["provider"] == "fake"
    assert r["extraction"]["email_id"] == "E0001"  # overwritten with the real id
    assert r["checks"]["origin_city"]["status"] == "confirmed"
    assert r["attempts"][0]["usage"]["input_tokens"] == 1000
    assert fake.requests[0]["system"] == extract.INSTRUCTIONS and fake.requests[0]["schema"] is Extraction


def test_retry_then_success():
    fake = FakeProvider({FIRST: ["schema_failure", GOOD]})
    r = _run(fake)
    assert fake.calls == [FIRST, FIRST]
    a = r["attempts"][0]
    assert a["ok"] and a["retried_after"] == "no parsed output" and not r["escalated"]
    assert a["usage"]["input_tokens"] == 2000  # both calls counted


@pytest.mark.parametrize("failure", ["refusal", "schema_failure"])
def test_escalates_to_fallback_after_retry(failure):
    fake = FakeProvider({FIRST: [failure, failure], FALLBACK: [GOOD]})
    r = _run(fake)
    assert fake.calls == [FIRST, FIRST, FALLBACK]
    assert r["escalated"] and r["final_model"] == FALLBACK
    assert not r["attempts"][0]["ok"]  # the first model's result is kept


def test_escalates_on_unconfirmed_citation():
    fake = FakeProvider({FIRST: [INVENTED], FALLBACK: [GOOD]})
    r = _run(fake)
    assert fake.calls == [FIRST, FALLBACK]
    assert r["attempts"][0]["unconfirmed"] == ["incoterm"] and r["final_model"] == FALLBACK


def test_no_escalation_without_fallback():
    fake = FakeProvider({FIRST: [INVENTED]})
    r = _run(fake, NO_FALLBACK)
    assert fake.calls == [FIRST] and not r["escalated"]
    assert r["final_model"] == FIRST and r["attempts"][0]["unconfirmed"] == ["incoterm"]
    fake = FakeProvider({FIRST: ["refusal", "refusal"]})
    r = _run(fake, NO_FALLBACK, eid="E0003")
    assert fake.calls == [FIRST, FIRST] and r["final_model"] is None


def test_unusable_result_becomes_unreadable():
    fake = FakeProvider({FIRST: ["refusal", "refusal"], FALLBACK: [RuntimeError("connection reset"),
                                                                   RuntimeError("connection reset")]})
    r = _run(fake)
    assert r["final_model"] is None
    assert r["extraction"]["kind"] == "quote_request"
    assert r["extraction"]["unreadable_reason"] == "AI extraction failed: RuntimeError: connection reset"
    # refusals are cached, transient errors are not
    cached = sorted(p.name.split(".")[2] for p in config.CACHE_DIR.glob("*.json"))
    assert cached == [FIRST]


def test_cache_hit_avoids_second_call_and_provider_separates_entries():
    r = _run(FakeProvider({FIRST: [GOOD]}))
    again_fake = FakeProvider({})  # any call would fail: nothing is scripted
    again = _run(again_fake)
    assert again_fake.calls == [] and again["attempts"][0]["cached"]
    assert again["extraction"] == r["extraction"]
    other = FakeProvider({FIRST: [GOOD]}, name="other-provider")  # same model name, other provider
    _run(other)
    assert other.calls == [FIRST]
    names = sorted(p.name for p in config.CACHE_DIR.glob("*.json"))
    assert len(names) == 2 and {n.split(".")[1] for n in names} == {"fake", "other-provider"}


def test_unknown_model_cost_is_unknown_not_zero():
    r = _run(FakeProvider({FIRST: [GOOD]}))
    assert r["attempts"][0]["cost_usd"] is None
    assert extract._cost("no-such-model", {"input_tokens": 10, "output_tokens": 1}) is None
    assert extract._cost("claude-haiku-5-5", {"input_tokens": 1_000_000, "output_tokens": 0}) == pytest.approx(0.10)


def test_live_request_needs_no_inbox_files(tmp_path, monkeypatch):
    """A request from outside the demo inbox: attachment files passed in, scanned page sent as an image."""
    email = dict(_email("E0032"))
    src = attachment_path(email.pop("attachments")[0])
    local = tmp_path / src.name
    shutil.copy(src, local)
    monkeypatch.setattr(config, "INBOX_DIR", tmp_path / "no-inbox")
    att = parse_attachment(local)
    fake = FakeProvider({FIRST: [{"email_id": "x", "kind": "quote_request", "language": "en",
                                  "unreadable_reason": "blurred scan"}]})
    r = extract.extract_request(email, [att], provider=fake, settings=SETTINGS, files=[local])
    assert r["segment"] == "pdf" and r["final_model"] == FIRST
    kinds = [p["type"] for p in fake.requests[0]["content"]]
    assert kinds == ["text", "text", "text", "image"]
    assert fake.requests[0]["content"][3]["media_type"] == "image/png"


def test_batch_path_uses_the_same_function(monkeypatch):
    seen = []
    real = extract.extract_request
    monkeypatch.setattr(extract, "extract_request", lambda *a, **k: seen.append(a[0]["email_id"]) or real(*a, **k))
    extract.extract_email(FakeProvider({FIRST: [GOOD]}), _email("E0001"), settings=SETTINGS)
    assert seen == ["E0001"]


# --- configuration -------------------------------------------------------------------------------

def test_provider_chosen_from_environment():
    s = config.llm_settings({"QUOTE_DESK_LLM_PROVIDER": "anthropic"})
    assert (s.provider, s.model, s.fallback_model, s.effort) == ("anthropic", "claude-haiku-5-5",
                                                                 "claude-sonnet-5-5", None)
    s = config.llm_settings({"QUOTE_DESK_LLM_PROVIDER": "OpenAI"})
    assert (s.provider, s.model, s.fallback_model, s.effort) == ("openai", "gpt-6-luna", "gpt-6.1-sol", "low")
    s = config.llm_settings({"QUOTE_DESK_LLM_PROVIDER": "anthropic", "QUOTE_DESK_LLM_MODEL": "m",
                             "QUOTE_DESK_LLM_EFFORT": "high"})
    assert (s.model, s.fallback_model, s.effort) == ("m", None, "high")  # own model, no fallback named
    s = config.llm_settings({"QUOTE_DESK_LLM_PROVIDER": "openai", "QUOTE_DESK_LLM_FALLBACK_MODEL": "none"})
    assert s.fallback_model is None
    s = config.llm_settings({"QUOTE_DESK_LLM_PROVIDER": "", "QUOTE_DESK_LLM_MODEL": ""})
    assert s == config.LLMSettings(None, None, None, None)
    assert isinstance(providers.get_provider(environ={"QUOTE_DESK_LLM_PROVIDER": "fake"}), FakeProvider)


def test_missing_provider_gives_clear_error():
    with pytest.raises(providers.ProviderConfigError, match="QUOTE_DESK_LLM_PROVIDER is not set"):
        providers.get_provider(environ={})
    with pytest.raises(providers.ProviderConfigError, match="not one of"):
        providers.get_provider(environ={"QUOTE_DESK_LLM_PROVIDER": "gemini"})
    with pytest.raises(providers.ProviderConfigError, match="QUOTE_DESK_LLM_PROVIDER"):
        email = _email()
        extract.extract_request(email, [], settings=config.LLMSettings(None, None, None, None))


@pytest.mark.parametrize("name,var", [("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY")])
def test_missing_key_names_the_variable(name, var):
    with pytest.raises(providers.ProviderConfigError, match=var):
        providers.get_provider(environ={"QUOTE_DESK_LLM_PROVIDER": name})


@pytest.mark.parametrize("name", ["anthropic", "openai"])
def test_missing_sdk_gives_clear_error(name, monkeypatch):
    monkeypatch.setitem(sys.modules, name, None)  # makes `import <name>` fail
    env = {"QUOTE_DESK_LLM_PROVIDER": name, config.LLM_DEFAULTS[name]["key_env"]: "test-key-not-real"}
    with pytest.raises(providers.ProviderConfigError, match=rf"pip install 'freight-quote-desk\[{name}\]'"):
        providers.get_provider(environ=env)


# --- provider request shapes (stub clients, no SDK call) ------------------------------------------

def _stub_anthropic(response):
    sent = {}
    def create(**kw):
        sent.update(kw)
        return response
    return SimpleNamespace(messages=SimpleNamespace(create=create)), sent


def _anthropic_response(text, stop="end_turn", details=None):
    usage = SimpleNamespace(input_tokens=300, cache_read_input_tokens=2000, cache_creation_input_tokens=0,
                            output_tokens=150)
    return SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
                           stop_reason=stop, stop_details=details, usage=usage)


def test_anthropic_request_shape_and_parsing():
    client, sent = _stub_anthropic(_anthropic_response(json.dumps(GOOD)))
    p = AnthropicProvider(client=client)
    content = [{"type": "text", "text": "hello"}, {"type": "image", "media_type": "image/png", "data": "AAAA"}]
    res = p.parse(system="SYS", content=content, schema=Extraction, model="claude-haiku-5-5", effort="low")
    assert res.ok and res.parsed.origin_city.value == "Frankfurt"
    assert res.usage == {"input_tokens": 2300, "output_tokens": 150, "cached_tokens": 2000, "reasoning_tokens": 0}
    assert sent["model"] == "claude-haiku-5-5" and sent["max_tokens"] > 0
    assert sent["system"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
    assert sent["output_config"]["effort"] == "low"
    assert sent["output_config"]["format"]["type"] == "json_schema"
    blocks = sent["messages"][0]["content"]
    assert blocks[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    client, sent = _stub_anthropic(_anthropic_response(json.dumps(GOOD)))
    AnthropicProvider(client=client).parse(system="S", content=content, schema=Extraction, model="m", effort=None)
    assert "effort" not in sent["output_config"]


def test_anthropic_refusal_and_schema_failures_are_typed():
    cases = [(_anthropic_response("", "refusal", SimpleNamespace(category="cyber", explanation=None)), "refusal"),
             (_anthropic_response('{"kind": "quote', "max_tokens"), "schema"),
             (_anthropic_response('{"kind": "not-a-kind"}'), "schema"),
             (_anthropic_response("not json"), "schema")]
    for response, expected in cases:
        client, _ = _stub_anthropic(response)
        res = AnthropicProvider(client=client).parse(system="S", content=[], schema=Extraction, model="m", effort=None)
        assert not res.ok
        assert (res.refusal is not None) == (expected == "refusal") and (res.schema_error is not None) == (expected == "schema")


def test_openai_effort_is_optional():
    sent = {}
    def parse(**kw):
        sent.clear()
        sent.update(kw)
        return SimpleNamespace(output=[], output_parsed=Extraction.model_validate(GOOD), usage=None)
    p = OpenAIProvider(client=SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    p.parse(system="S", content=[{"type": "text", "text": "t"}], schema=Extraction, model="gpt-6-luna", effort="low")
    assert sent["reasoning"] == {"effort": "low"} and sent["store"] is False and sent["text_format"] is Extraction
    p.parse(system="S", content=[], schema=Extraction, model="gpt-6-luna", effort=None)
    assert "reasoning" not in sent


# --- Regression tests from the first live Anthropic check (2026-12-18, docs/live-checks.md) ---------

def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_anthropic_schema_is_small_enough_for_the_api_grammar():
    """Live defect: with optional properties and nullable source/quote the API answered 400 'The compiled
    grammar is too large'. Every property must be required and source/quote plain strings."""
    client, sent = _stub_anthropic(_anthropic_response(json.dumps(GOOD)))
    AnthropicProvider(client=client).parse(system="S", content=[], schema=Extraction, model="m", effort=None)
    schema = sent["output_config"]["format"]["schema"]
    objects = [n for n in _walk(schema) if isinstance(n.get("properties"), dict)]
    assert objects
    for n in objects:
        assert set(n["required"]) == set(n["properties"]), "optional property left in the schema"
        if "source" in n["properties"]:
            assert n["properties"]["source"]["type"] == "string" and n["properties"]["quote"]["type"] == "string"
            assert "anyOf" not in n["properties"]["source"] and "anyOf" not in n["properties"]["quote"]
    text_def = schema["$defs"]["Text"]["properties"]["value"]
    assert any(opt.get("type") == "null" for opt in text_def["anyOf"])


def test_anthropic_empty_source_and_quote_become_null():
    """The model answers "" for a field the email does not state; the parsed result has None, as before."""
    answer = json.loads(json.dumps(GOOD))
    answer["origin_country"] = {"source": "", "quote": "", "value": None}
    client, _ = _stub_anthropic(_anthropic_response(json.dumps(answer)))
    res = AnthropicProvider(client=client).parse(system="S", content=[], schema=Extraction, model="m", effort=None)
    assert res.ok
    assert res.parsed.origin_country.source is None and res.parsed.origin_country.quote is None
    assert res.parsed.origin_city.quote  # stated fields keep their quote


def test_anthropic_usage_reads_thinking_tokens_and_cache_fields_from_real_shape():
    """Shape seen live: usage carries cache_creation_input_tokens, cache_read_input_tokens and
    output_tokens_details.thinking_tokens (part of output_tokens)."""
    for details in ({"thinking_tokens": 517}, SimpleNamespace(thinking_tokens=517)):
        usage = SimpleNamespace(input_tokens=226, cache_creation_input_tokens=5319, cache_read_input_tokens=0,
                                output_tokens=1117, output_tokens_details=details)
        resp = _anthropic_response(json.dumps(GOOD))
        resp.usage = usage
        client, _ = _stub_anthropic(resp)
        res = AnthropicProvider(client=client).parse(system="S", content=[], schema=Extraction, model="m", effort=None)
        assert res.usage == {"input_tokens": 5545, "output_tokens": 1117, "cached_tokens": 0, "reasoning_tokens": 517}


# --- cache, error classes, retries and attempt choice ---------------------------------------------

class APIError(Exception):
    def __init__(self, status, headers=None):
        super().__init__(f"status {status}")
        self.status_code = status
        self.response = SimpleNamespace(status_code=status, headers=headers or {})


@pytest.fixture
def no_sleep(monkeypatch):
    pauses = []
    monkeypatch.setattr(extract, "_sleep", pauses.append)
    return pauses


def test_use_cache_false_neither_reads_nor_writes():
    _run(FakeProvider({FIRST: [GOOD]}))  # fills the cache
    before = sorted(config.CACHE_DIR.glob("*.json"))
    fake = FakeProvider({FIRST: [GOOD]})
    r = _run(fake, use_cache=False)
    assert fake.calls == [FIRST] and not r["attempts"][0]["cached"]  # not read
    config.CACHE_DIR.joinpath(before[0].name).unlink()
    _run(FakeProvider({FIRST: [GOOD]}), use_cache=False)
    assert list(config.CACHE_DIR.glob("*.json")) == []  # not written


def test_failed_cache_write_does_not_fail_a_good_call(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(config, "CACHE_DIR", blocker / "cache")  # mkdir fails: parent is a file
    r = _run(FakeProvider({FIRST: [GOOD]}))
    assert r["final_model"] == FIRST and "cache_error" in r["attempts"][0]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_configuration_errors_stop_without_retry_or_escalation(status):
    fake = FakeProvider({FIRST: [APIError(status)], FALLBACK: [GOOD]})
    with pytest.raises(providers.ProviderFatalError, match="QUOTE_DESK_LLM_MODEL"):
        _run(fake)
    assert fake.calls == [FIRST]


def test_bad_request_is_not_repeated_or_escalated():
    fake = FakeProvider({FIRST: [APIError(400)], FALLBACK: [GOOD]})
    r = _run(fake)
    assert fake.calls == [FIRST] and r["final_model"] is None
    assert r["attempts"][0]["error_class"] == "bad_request"


def test_rate_limit_backs_off_and_does_not_escalate(no_sleep):
    fake = FakeProvider({FIRST: [APIError(429, {"retry-after": "3"}), APIError(503), APIError(429)],
                         FALLBACK: [GOOD]})
    r = _run(fake)
    assert fake.calls == [FIRST, FIRST, FIRST]  # bounded: two pauses, then give up
    assert no_sleep == [3.0, extract.TRANSIENT_RETRY_PAUSES[1]]
    assert r["final_model"] is None and not r["escalated"]


def test_rate_limit_then_success(no_sleep):
    fake = FakeProvider({FIRST: [APIError(429), GOOD]})
    r = _run(fake)
    assert r["final_model"] == FIRST and no_sleep == [extract.TRANSIENT_RETRY_PAUSES[0]]


def test_truncated_output_is_not_retried_identically_but_escalates():
    class Truncating(FakeProvider):
        def parse(self, **kw):
            if kw["model"] == FIRST:
                self.calls.append(FIRST)
                return providers.ProviderResult(schema_error="cut off", truncated=True)
            return super().parse(**kw)
    fake = Truncating({FALLBACK: [GOOD]})
    r = _run(fake)
    assert fake.calls == [FIRST, FALLBACK] and r["attempts"][0]["error_class"] == "truncated"
    assert r["final_model"] == FALLBACK


def test_the_attempt_with_fewer_unconfirmed_values_is_used():
    worse = {**INVENTED, "destination_city": {"value": "Paris", "source": "body", "quote": "Rotterdam (NL)"}}
    fake = FakeProvider({FIRST: [INVENTED], FALLBACK: [worse]})
    r = _run(fake)
    assert r["escalated"] and r["final_model"] == FIRST
    assert r["extraction"]["destination_city"]["value"] == "Rotterdam"


def test_error_classes():
    assert providers.classify_error(APIError(401)) == "fatal"
    assert providers.classify_error(APIError(404)) == "fatal"
    assert providers.classify_error(APIError(400)) == "bad_request"
    assert providers.classify_error(APIError(429)) == "transient"
    assert providers.classify_error(APIError(529)) == "transient"
    assert providers.classify_error(ConnectionError("reset")) == "transient"
    assert providers.classify_error(RuntimeError("x")) == "other"


# --- provider limits and timeouts -----------------------------------------------------------------

def test_openai_sets_output_limit_and_reports_incomplete_output():
    sent = {}

    def parse(**kw):
        sent.update(kw)
        return SimpleNamespace(output=[], output_parsed=None, usage=None, status="incomplete",
                               incomplete_details=SimpleNamespace(reason="max_output_tokens"))
    p = OpenAIProvider(client=SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    res = p.parse(system="S", content=[], schema=Extraction, model="gpt-6-luna", effort=None)
    assert sent["max_output_tokens"] > 0
    assert res.truncated and "max_output_tokens" in res.schema_error


def test_openai_cut_off_json_is_reported_as_truncated():
    def parse(**kw):
        Extraction.model_validate_json('{"kind": "quo')  # what the SDK does with the output text
    p = OpenAIProvider(client=SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    res = p.parse(system="S", content=[], schema=Extraction, model="m", effort=None)
    assert res.truncated and not res.ok


def test_anthropic_max_tokens_is_reported_as_truncated():
    client, _ = _stub_anthropic(_anthropic_response('{"kind": "quote', "max_tokens"))
    res = AnthropicProvider(client=client).parse(system="S", content=[], schema=Extraction, model="m", effort=None)
    assert res.truncated


@pytest.mark.parametrize("cls", [OpenAIProvider, AnthropicProvider])
def test_sdk_clients_have_explicit_timeouts(cls):
    pytest.importorskip(cls.name)
    p = cls(api_key="test-key-not-real")  # builds the client only; no request is made
    assert p.client.timeout == providers.REQUEST_TIMEOUT_SECONDS
    assert p.client.max_retries == providers.SDK_MAX_RETRIES
