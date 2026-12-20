# Demo data

Everything in this folder is synthetic test data. The freight forwarder (Corvane Freight), its customers, people, addresses, phone numbers, rates and carriers are invented. Any resemblance to a real company or person is a coincidence.

The app loads this folder only in demo mode, and the tests use it. A real installation uses its own data folder (`QUOTE_DESK_DATA_DIR`) with the user's own rate sheets and incoming requests.

| Path | What it is |
| --- | --- |
| `inbox/emails.jsonl` | 300 synthetic incoming emails (quote requests, chasers, duplicates and messages that are not requests, such as invoice queries, carrier offers and newsletters) in English, German and Italian. |
| `inbox/attachments/` | The emails' attachments: Excel packing lists and PDFs, including scans and three deliberately corrupt workbooks that exercise the "unreadable" path. |
| `rate_sheets/` | Synthetic rate sheets (road groupage, road full truck load, sea FCL and LCL, surcharges, distances), including one expired sheet. |
| `pricing_rules.md` | The house pricing rules that the rate sheets and the pricing code follow for this data. |
| `runs/20260928-175421_all-v3.json` | A recorded extraction run over all 300 emails. Demo mode replays it, so no model is called. |
| `runs/20260928-175421_all-v3.metrics.json` | Accuracy of that run on the demo set, written by `python -m quote_desk.evaluate metrics`. |
| `ground_truth.jsonl` | Expected labels for the synthetic demo set (queue, shipment details, missing fields). Only `quote_desk/evaluate.py` reads it. |

In the metrics file, `tuning` is E0001 to E0150, the emails the extraction instructions were adjusted on, and `held_out` is E0151 to E0300, which were not used for adjustment.

## How to read these numbers

The 300 emails are synthetic and templated, and were written by the same author as the extraction prompts. The `tuning` and `held_out` halves share templates, so "held out" here means "not used to adjust the instructions", not "unseen kinds of mail". The figures are a regression check on this set. They are not an estimate of accuracy on a real inbox, whose wording, attachments and mistakes are different. Dangerous goods rest on very few examples (10 labelled dangerous-goods requests in the held-out half, 8 in the tuning half), so even a perfect score there says little; the confidence intervals in the metrics file show how wide the uncertainty is.

What the metrics file reports (read it for the current numbers; do not copy them elsewhere): the headline is the system view, which counts only values the citation check confirms, with the raw view (every value the model returned) alongside as `*_raw`. The checks are recomputed with the current `quote_desk.citations` when the metrics are made, so a change to the checker changes the numbers without a new model run. Dangerous-goods recall and precision are reported separately, with the counts they rest on. Emails priced near the EUR 10,000 senior-review threshold are listed (`near_threshold`), not left out. The metrics are refused unless the run, the inbox and the labels match one to one by email id (duplicates, missing and extra ids are reported).

Read from `runs/20260928-175421_all-v3.metrics.json` (the current file): in the held-out half all 123 requests are fully correct on the system view, and the queue agrees with the label on 150 of 150 emails. In the tuning half 131 of 132 requests are fully correct on the system view (132 on the raw view) and the queue agrees on 149 of 150 emails. The only disagreement is E0040: the queue says missing information (volume), the label says ready.

### Run provenance

What the run file `runs/20260928-175421_all-v3.json` records in its header, and nothing more: run name `all-v3`, started `2026-09-28T17:51:51`, prompt version `v3`, model `gpt-6-luna`, fallback model `gpt-6-sol`, reasoning effort `low`, 300 emails, 0 escalated, 0 failed, 120 new calls (the other 180 results were taken from the response cache of earlier runs; `usage_this_run` covers the 120 new calls only). The file records no provider name and no software version. The current prompt version in the code is `v5`, so the recorded run was not made with the current prompt. The recorded run is not logged in `docs/live-checks.md`, which lists only the live checks that were written down there; how the run was produced is therefore not documented beyond the file itself.

