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
