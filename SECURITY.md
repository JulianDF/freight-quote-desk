# Security

## Reporting a vulnerability

Report a vulnerability privately through this repository's GitHub security advisories: open the Security tab and choose "Report a vulnerability". Please do not open a public issue for it.

## Security review

On 2026-12-20 the repository's author ran an internal adversarial review: AI reviewer agents worked in parallel, each attacking a different area (extraction, pricing, workflow, connectors, web and start-up, imports), and the findings were then fixed. It was not an external audit or a penetration test. The table lists each threat, the control now in the code, and the tests that exercise it. It describes controls, not a guarantee.

| Threat | Control | Tests |
| --- | --- | --- |
| Prompt injection in emails and attachments | The email and each attachment reach the model inside tags with a random per-request id, and the instructions say nothing inside them is an instruction. A keyword scan (English, German, Italian) and the model's own `injection_note` send the request to senior review. | [test_injection.py](tests/test_injection.py) |
| Invented or unsupported extracted values | Every value must carry a quote that is found, on token boundaries, in the source it names, and that the value can be read from. Unconfirmed values are left out of the customer email and the TMS record. | [test_citations.py](tests/test_citations.py), [test_app_workflow_guards.py](tests/test_app_workflow_guards.py) |
| The model setting a price | The extraction schema has no price field. Prices come from fixed rules and the rate sheets, and each cost line names its sheet and row. | |
| Price or margin tampering from the browser | The server recomputes the price from the stored cost and the requested margin. A margin below the floor, or a quote above the threshold, needs senior approval, with a note, and is never priced below cost. | [test_app_workflow.py](tests/test_app_workflow.py), [test_pricing.py](tests/test_pricing.py), [test_pricing_guards.py](tests/test_pricing_guards.py) |
| Forged or replayed webhooks | The web form webhook checks an HMAC signature over timestamp and body, and a replay window, before reading the body. The Microsoft Graph webhook checks `clientState` in constant time. Both are refused while their secret is unset. | [test_connectors_web_form.py](tests/test_connectors_web_form.py), [test_app_integrations.py](tests/test_app_integrations.py), [test_connectors_graph.py](tests/test_connectors_graph.py), [test_connectors_redteam.py](tests/test_connectors_redteam.py) |
| Double sends and duplicate TMS records | Decisions on a request are serialised, and each email is claimed in the database before it is sent, so a second send is refused. | [test_app_workflow_guards.py](tests/test_app_workflow_guards.py), [test_hardening.py](tests/test_hardening.py) |
| Abuse of the accept link | The token is 32 random bytes, stored only as a hash, and accepts one quote once. The accept page sends `Referrer-Policy: no-referrer`. Outside demo mode an expired quote cannot be accepted. | [test_app_workflow.py](tests/test_app_workflow.py), [test_app_workflow_guards.py](tests/test_app_workflow_guards.py) |
| Login brute force, CSRF, sessions, accounts and roles, headers | Failed logins are limited atomically, per client address and per address and name pair, with no key for a name alone: nobody can lock an account out for other addresses, and existing, unknown and deactivated names get the same response, keys and cost. Only desk work is readable in the audit log by reps and seniors; account and login entries are admin-only (default deny for any new action). Passwords of added users are stored as salted scrypt hashes. A deactivation, a password reset or a deletion ends that user's sessions. Administration (users, branding, rate sheets) is refused for every role but the admin, and a senior approval is refused for a rep, and for the person who escalated the request while another senior-capable account exists, all on the server. Every state-changing request needs the session's CSRF token. The session cookie is HttpOnly and SameSite=Lax, and Secure outside demo mode. Responses carry a CSP with a per-response script nonce, and HSTS when the cookie is HTTPS-only. | [test_app.py](tests/test_app.py), [test_accounts.py](tests/test_accounts.py), [test_web_hardening.py](tests/test_web_hardening.py), [test_hardening.py](tests/test_hardening.py) |
| Oversized bodies, malicious attachments and rate sheet workbooks | A body limit applies to every route, announced or chunked. Workbook and PDF parsing is capped (sheets, rows, cells, unpacked size, pages). The rate sheet import has size, zip and XML limits, rejects formulas, zero and implausible rates, and rolls back a failed import. | [test_web_hardening.py](tests/test_web_hardening.py), [test_parse.py](tests/test_parse.py), [test_rate_sheet_hardening.py](tests/test_rate_sheet_hardening.py), [test_pipeline_resilience.py](tests/test_pipeline_resilience.py) |
| Malicious brand-kit uploads | Logos are checked by file content, not by label, and limited in type, size and dimensions. SVG is sanitised, and XML entities, DTDs and external references are refused. | [test_brand_upload.py](tests/test_brand_upload.py), [test_brand_hardening.py](tests/test_brand_hardening.py) |
| Secrets and half-configured start-up; demo and live data mixed | Demo mode is refused when any app setting is present. Demo and live data cannot share a database. A short admin password, a short secret key, a default database password, a non-HTTPS public URL, and partly set or misspelled connector variables stop the start. | [test_web_hardening.py](tests/test_web_hardening.py), [test_connectors_redteam.py](tests/test_connectors_redteam.py), [test_hardening.py](tests/test_hardening.py), [test_guardrails.py](tests/test_guardrails.py) |

### Second review, 2026-12-20

After user accounts and roles were added, the author ran a second internal review with AI reviewer agents. One attacked accounts, roles, sessions and login, as a rep, as a senior and as an outsider. One tested several users acting on the same request at the same moment, 50 rounds per scenario, on SQLite and on Postgres. It was not an external audit either.

What held:

- No route let a rep give a senior approval, reach user management, branding or rate sheets, or change their own role. Path variants (trailing slash, encoded characters, other letter case) were refused or matched no route.
- The separation of duties: a senior could not approve their own escalation, and a second senior could.
- Sessions are checked against the account on every request, so a password reset, a deactivation or a deletion ends them at once.
- Concurrent approvals, rejections and sends on one request never produced two emails or an inconsistent record, and the price sent always matched the last approval.

What was found and fixed, each with a test in [test_accounts.py](tests/test_accounts.py) or [test_app_workflow_guards.py](tests/test_app_workflow_guards.py):

- The login limiter told existing user names from made-up ones, and let anyone lock a named account out from other addresses. Limits are now per client address and per address and name pair, with no limit on a name alone.
- Reps and seniors could read account and login entries in the audit log. They now see desk work only; anything else is for the admin.
- Two simultaneous creations of the same user name returned a server error. The second now gets "already taken".
- Re-running a request at the same moment as a decision let both succeed. Exactly one now wins and the other is refused with 409.
- A cookie of a deleted account could match a new account of the same name where the database reuses row ids. New accounts start with a random token version.

## Known gaps

- The citation check shows the quoted text is in the named source, not that it is the right text. A scanned page cannot yield a confirmed field. Dangerous goods detection is a keyword scan plus the model's answer and will miss unusual wording.
- Prompt injection is reduced, not excluded. Injected text can still steer an extraction within the citation limits.
- With the admin as the only senior-capable account, the same person can escalate a quote and give the senior approval (the separation of duties applies once a second senior or an active senior user exists). Each senior approval is written to the audit log with who escalated and who approved. There is no self-registration, email flow, password recovery or second factor: the admin resets passwords.
- A request the rules send to senior review, without anyone escalating it, can be approved by one senior alone. The separation of duties binds the person who escalated.
- Rate limits for login and webhook routes are in the memory of one process. A password guesser using many addresses is slowed per address, not locked out globally; the protection is the 12-character minimum and the audit log of failed logins.
- A re-run that loses to a decision wastes its model call (it is refused with 409 when it stores its result).
- The accept link is sent to the TMS webhook and written to the file export. Anyone who can read those can accept the quote.
- Accept tokens appear in web server access logs because they are in the URL path.
- Logout clears the cookie only. A copied session cookie stays valid for up to 12 hours unless the secret key or the password changes.

Further limits are listed under Limitations in the [README](README.md) and in `docs/architecture.md`.
