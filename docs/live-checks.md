# Live checks

What has been run against a real service, and what has not. Tests and the offline page use stubs and need no key.

Note, 2026-12-18: the recorded checks below predate the current prompt version (`PROMPT_VERSION` in `quote_desk/extract.py`, now `v5`) and the changes to provider error handling (classified errors, bounded retries, no escalation on a rejected key), request timeouts and output caps. The prompt and those changes have been exercised only against fakes and stubs. Nothing was run live after them, and no connector was ever run live.

## Anthropic extraction provider, 2026-12-18

- SDK: `anthropic` 2.22.0 (Python 3.12). Provider: `QUOTE_DESK_LLM_PROVIDER=anthropic`.
- Models: `claude-haiku-5-5` (default) for 12 emails; `claude-sonnet-5-5` (default fallback) for 1 call, reached by forcing an escalation.
- Data: the synthetic demo emails (`demo/inbox`). Responses were not cached in the repository and no run file was written.
- Method: each email went through `extract.extract_request` with the response cache off, then citation check and queue rules, and was compared with the recorded run in `demo/runs/20260928-175421_all-v3.json`, which was made by a different vendor's model.

### Results (12 emails, claude-haiku-5-5)

| Email type | Count | Same kind | Same queue bucket | Field differences | Citations (confirmed / unconfirmed) |
| --- | --- | --- | --- | --- | --- |
| Body only, English, ready | 1 | yes | ready | none | 7 / 0, same as recorded |
| Body only, English, missing information | 1 | yes | missing information | none | 5 / 0, same |
| Body only, English, senior review | 1 | yes | senior review | none | 11 / 0, same |
| Body only, German | 1 | yes | missing information | none | 4 / 0, same |
| Body only, Italian | 1 | yes | senior review | none | 9 / 0, same |
| Excel attachment, English | 1 | yes | ready | `service` empty (recorded: groupage) | 8 / 0, same |
| Excel attachment, German | 1 | yes | missing information | none | 7 / 0, same |
| Text PDF, English | 1 | yes | senior review | none | 11 / 0, same |
| Text PDF, German | 1 | yes | ready | `service` empty (recorded: groupage) | 9 / 0, same |
| Scanned PDF (image input) | 1 | yes | unreadable | reason text worded differently | 0 / 0, same |
| Not a request: carrier offer | 1 | yes | not a request | none | none |
| Not a request: auto reply | 1 | yes | not a request | none | none |

No citation was unconfirmed. No email needed escalation or a retry. The `service` difference did not change the bucket in the two cases where it occurred.

### Forced escalation (1 email, 2 calls)

The primary model was set to a name that does not exist. The API answered 404 (`NotFoundError`), the pipeline escalated to `claude-sonnet-5-5`, and that call succeeded. The failed primary calls cost nothing.

### Defects found and fixed (`quote_desk/providers/anthropic_provider.py`)

1. The API rejected the extraction schema: `400 The compiled grammar is too large, which would cause performance issues.` This happened with the schema as produced by `anthropic.transform_schema`, on both models, so every email would have ended as "unreadable". Probing with tiny calls showed the cost came from optional properties and from the 40 nullable `source` and `quote` strings. Fix: every property is marked required (nullable values stay nullable), and `source` and `quote` are sent as plain strings where an empty string means "not stated". `restore_nulls` turns the empty strings back into null before validation, so the parsed result is the same as before.
2. Thinking tokens were reported as 0. Real usage carries `output_tokens_details.thinking_tokens` (part of `output_tokens`). The provider now reads it into `reasoning_tokens`.

Regression tests for both are in `tests/test_providers.py` (stub responses shaped like the real ones; no network or key).

### Usage and cost

- 12 Haiku extraction calls: 70,539 input tokens (of which 5,319 per call were served from the prompt cache on 11 calls), 13,741 output tokens (thinking included). Cost as the code reports it: about USD 0.0087.
- 1 Sonnet call: 5,434 input, 472 output, USD 0.0156 as reported (no thinking, no cache read).
- Prompt caching works: the first call wrote 5,319 tokens (`cache_creation_input_tokens`), the later 11 read them (`cache_read_input_tokens`). The provider adds creation and read tokens to `input_tokens` and reports reads as `cached_tokens`.
- Failed calls: 8 requests rejected with the grammar error and 1 with 404 (no usage), plus 6 tiny probe calls (`max_tokens` 16) to find the schema limit.
- Total reported cost of the check: about USD 0.025, plus a negligible amount for the probes.
- Cost accuracy: the cost report prices cache writes as plain input (config note), so a call that writes the cache is reported slightly below the real charge (1.25x on the written tokens). Model prices in `config.py` for `claude-haiku-5-5` (0.10 / 0.01 / 0.50) and `claude-sonnet-5-5` (2.00 / 0.10 / 10.00) agree with the Anthropic model list as of 2026-11-03; they were not re-checked against a billing statement.

### Not checked

- The OpenAI provider as it is now. The recorded run of 2026-09-28 (below) is its only live use; the current prompt, `max_output_tokens`, the handling of incomplete responses, timeouts and retries have run only against stubs.
- Any connector (Microsoft Graph, web form webhook, SMTP, TMS webhook).
- The server's intake path under real mail, and the approval and send steps with a live provider.
- Batch runs of the full 300 emails, rate limits and concurrency (`config.MAX_WORKERS`).
- Refusals and `max_tokens` cut-offs against the real API (covered by stubs only), and the current timeouts, retries and output caps.
- Sonnet on scanned or attachment-heavy emails; the fallback was exercised with one body-only email.

## OpenAI extraction provider, recorded run of 2026-09-28

The run file `demo/runs/20260928-175421_all-v3.json` is a live run of the OpenAI provider over the 300 synthetic demo emails. It was written up here afterwards, on 2026-12-20, from the run file and the owner's confirmation that the run was live; no notes were taken at the time.

- What the run file records: run `all-v3`, started 2026-09-28T17:51:51, prompt version `v3`, model `gpt-6-luna`, fallback `gpt-6-sol`, reasoning effort `low`, 300 emails, none escalated, none failed.
- 120 of the 300 results came from new calls in this run (583,203 input tokens, 85,975 output tokens, USD 0.1013 as the code reports it, 150.1 seconds). The other 180 were taken from the response cache of earlier runs with the same model, so the file is a mix of several runs.
- Not recorded: the SDK version, the Python version, and the dates of the earlier runs behind the cached results.
- The fallback model was never called in this run. The default fallback in `config.py` has since changed to `gpt-6.1-sol`, which has not been run live.
- The run used prompt `v3`. The prompt is now `v5` and the provider code has changed since (see the note at the top), so this run says nothing about the current prompt or the current error handling.
- `demo/README.md` gives the accuracy figures of this run and how to read them.
