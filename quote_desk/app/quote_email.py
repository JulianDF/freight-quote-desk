"""The customer quote email and quote page text, in the customer's language.

The wording is the same as the desk page's preview (QUOTE_TEXT in templates/desk.html), so what the
rep sees before sending is what the customer gets. Sign-offs come from the brand kit.

Only values the citation check confirmed reach the customer (`usable`): an unconfirmed or absent value
is left out (shown as "–" or "?"), as it is for pricing. The email does not call the price "all-in": it
lists the cost lines included and says what is not included (duties, taxes, insurance, anything not
listed).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from quote_desk import brand
from quote_desk.citations import CONFIRMED

QUOTE_TEXT = {
    "en": {"subj": "Your quote {ref}: {route}", "hi": "Dear {name},",
           "intro": "Thank you for your request. Our price for the shipment below is:",
           "valid": "Valid until {date}.", "link": "View and accept your quote", "bye": "Kind regards,",
           "svc": "Service", "rt": "Route", "date": "Pick-up / cargo ready", "cargo": "Cargo", "incl": "Included",
           "excl": "Not included", "excl_text": "import duties and taxes, insurance, and anything not listed as included",
           "accept": "Accept quote", "accepted": "Accepted: thank you", "quote": "Quote",
           "expired": "This quote has expired. Please ask us for a new one."},
    "de": {"subj": "Ihr Angebot {ref}: {route}", "hi": "Guten Tag {name},",
           "intro": "vielen Dank für Ihre Anfrage. Unser Preis für die folgende Sendung:",
           "valid": "Gültig bis {date}.", "link": "Angebot ansehen und annehmen", "bye": "Mit freundlichen Grüßen",
           "svc": "Leistung", "rt": "Strecke", "date": "Ladedatum / Ware bereit", "cargo": "Ware", "incl": "Enthalten",
           "excl": "Nicht enthalten",
           "excl_text": "Einfuhrabgaben und Steuern, Versicherung sowie alles, was nicht als enthalten aufgeführt ist",
           "accept": "Angebot annehmen", "accepted": "Angenommen: vielen Dank", "quote": "Angebot",
           "expired": "Dieses Angebot ist abgelaufen. Bitte fragen Sie ein neues an."},
    "it": {"subj": "La vostra offerta {ref}: {route}", "hi": "Gentile {name},",
           "intro": "grazie per la vostra richiesta. Il nostro prezzo per la spedizione seguente è:",
           "valid": "Valida fino al {date}.", "link": "Vedi e accetta l'offerta", "bye": "Cordiali saluti",
           "svc": "Servizio", "rt": "Tratta", "date": "Data di ritiro / merce pronta", "cargo": "Merce",
           "incl": "Incluso", "excl": "Non incluso",
           "excl_text": "dazi e imposte all'importazione, assicurazione e tutto ciò che non è indicato come incluso",
           "accept": "Accetta l'offerta", "accepted": "Accettata: grazie", "quote": "Offerta",
           "expired": "Questa offerta è scaduta. Chiedeteci una nuova offerta."},
}
SERVICE_LABEL = {"groupage": "Road groupage", "ftl": "Road FTL", "fcl": "Sea FCL", "lcl": "Sea LCL"}
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def text_for(language: str | None) -> dict:
    return QUOTE_TEXT.get(language or "en", QUOTE_TEXT["en"])


def fmt_date(iso: str | None) -> str:
    if not iso:
        return "–"
    d = date.fromisoformat(iso)
    return f"{d.day} {_MONTHS[d.month - 1]} {d.year}"


def eur0(value) -> str:
    return f"€{Decimal(str(value)).quantize(Decimal(1)):,}"


def fmt_number(value) -> str:
    text = f"{Decimal(str(value)):,.3f}"
    return text.rstrip("0").rstrip(".")


def usable(ex: dict, checks: dict, name: str):
    """The extracted value when the citation check confirmed it; None otherwise (unconfirmed values are
    never shown to the customer or sent to the TMS, as they are never priced). Same rule as rules._usable."""
    f = ex.get(name) or {}
    if f.get("value") in (None, [], "") or (checks.get(name) or {}).get("status") != CONFIRMED:
        return None
    return f["value"]


def route(ex: dict, checks: dict) -> str:
    o = usable(ex, checks, "origin_city") or usable(ex, checks, "port_of_loading")
    d = usable(ex, checks, "destination_city")
    return f"{o or '?'} → {d or '?'}" if (o or d) else "–"


def quote_ref(request_id: str) -> str:
    return f"Q-{request_id}"


def facts(record: dict, T: dict) -> list[list[str]]:
    ex, a, checks = record["extraction"], record["assessment"], record.get("checks") or {}
    draft = a["draft"]
    val = lambda n: usable(ex, checks, n)  # noqa: E731
    containers = [c for c in (val("containers") or []) if isinstance(c, dict)]
    cargo = [f"{val('pieces')} pcs" if val("pieces") else None,
             f"{fmt_number(val('gross_weight_kg'))} kg" if val("gross_weight_kg") else None,
             ", ".join(f"{c.get('count')} × {c.get('type')}" for c in containers) if containers else None,
             val("commodity")]
    included = "; ".join(line["label"].split(" (")[0] if line["label"].endswith(")") else line["label"]
                         for line in draft["cost_lines"])
    return [[T["svc"], SERVICE_LABEL.get(a.get("service") or ex.get("service") or "", "–")],
            [T["rt"], route(ex, checks)], [T["date"], fmt_date(val("pickup_date"))],
            [T["cargo"], " · ".join(str(c) for c in cargo if c)], [T["incl"], included],
            [T["excl"], T["excl_text"]]]


def build_quote_email(record: dict, price_eur: str, accept_url: str) -> dict:
    """{to, subject, body, language, facts} for one approved quote."""
    email, ex, draft = record["email"], record["extraction"], record["assessment"]["draft"]
    language = ex.get("language") or "en"
    T = text_for(language)
    signoff = brand.get()["signoff"].get(language) or brand.get()["signoff"].get("en", "")
    rows = facts(record, T)
    lines = [T["hi"].format(name=email.get("from_name") or ""), "", T["intro"], "", eur0(price_eur), ""]
    lines += [f"{k}: {v}" for k, v in rows]
    lines += ["", T["valid"].format(date=fmt_date(draft.get("valid_until"))), "",
              f"{T['link']}: {accept_url}", "", T["bye"], signoff]
    subject = T["subj"].format(ref=quote_ref(email["email_id"]), route=route(ex, record.get("checks") or {}))
    return {"to": email.get("from_email") or "", "subject": subject, "body": "\n".join(lines),
            "language": language, "facts": rows}
