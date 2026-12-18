"""The customer quote email and quote page text, in the customer's language.

The wording is the same as the desk page's preview (QUOTE_TEXT in templates/desk.html), so what the
rep sees before sending is what the customer gets. Sign-offs come from the brand kit.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from quote_desk import brand

QUOTE_TEXT = {
    "en": {"subj": "Your quote {ref}: {route}", "hi": "Dear {name},",
           "intro": "Thank you for your request. Our all-in price for the shipment below is:",
           "valid": "Valid until {date}.", "link": "View and accept your quote", "bye": "Kind regards,",
           "svc": "Service", "rt": "Route", "date": "Pick-up / cargo ready", "cargo": "Cargo", "incl": "Included",
           "accept": "Accept quote", "accepted": "Accepted: thank you", "quote": "Quote",
           "expired": "This quote has expired. Please ask us for a new one."},
    "de": {"subj": "Ihr Angebot {ref}: {route}", "hi": "Guten Tag {name},",
           "intro": "vielen Dank für Ihre Anfrage. Unser Gesamtpreis für die folgende Sendung:",
           "valid": "Gültig bis {date}.", "link": "Angebot ansehen und annehmen", "bye": "Mit freundlichen Grüßen",
           "svc": "Leistung", "rt": "Strecke", "date": "Ladedatum / Ware bereit", "cargo": "Ware", "incl": "Enthalten",
           "accept": "Angebot annehmen", "accepted": "Angenommen: vielen Dank", "quote": "Angebot",
           "expired": "Dieses Angebot ist abgelaufen. Bitte fragen Sie ein neues an."},
    "it": {"subj": "La vostra offerta {ref}: {route}", "hi": "Gentile {name},",
           "intro": "grazie per la vostra richiesta. Il nostro prezzo complessivo per la spedizione seguente è:",
           "valid": "Valida fino al {date}.", "link": "Vedi e accetta l'offerta", "bye": "Cordiali saluti",
           "svc": "Servizio", "rt": "Tratta", "date": "Data di ritiro / merce pronta", "cargo": "Merce",
           "incl": "Incluso", "accept": "Accetta l'offerta", "accepted": "Accettata: grazie", "quote": "Offerta",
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


def _value(ex: dict, name: str):
    return (ex.get(name) or {}).get("value")


def route(ex: dict) -> str:
    o = _value(ex, "origin_city") or _value(ex, "port_of_loading")
    d = _value(ex, "destination_city")
    return f"{o or '?'} → {d or '?'}" if (o or d) else "–"


def quote_ref(request_id: str) -> str:
    return f"Q-{request_id}"


def facts(record: dict, T: dict) -> list[list[str]]:
    ex, a = record["extraction"], record["assessment"]
    draft = a["draft"]
    containers = _value(ex, "containers")
    cargo = [f"{_value(ex, 'pieces')} pcs" if _value(ex, "pieces") else None,
             f"{fmt_number(_value(ex, 'gross_weight_kg'))} kg" if _value(ex, "gross_weight_kg") else None,
             ", ".join(f"{c['count']} × {c['type']}" for c in containers) if containers else None,
             _value(ex, "commodity")]
    included = "; ".join(line["label"].split(" (")[0] if line["label"].endswith(")") else line["label"]
                         for line in draft["cost_lines"])
    return [[T["svc"], SERVICE_LABEL.get(a.get("service") or ex.get("service") or "", "–")],
            [T["rt"], route(ex)], [T["date"], fmt_date(_value(ex, "pickup_date"))],
            [T["cargo"], " · ".join(str(c) for c in cargo if c)], [T["incl"], included]]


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
    subject = T["subj"].format(ref=quote_ref(email["email_id"]), route=route(ex))
    return {"to": email.get("from_email") or "", "subject": subject, "body": "\n".join(lines),
            "language": language, "facts": rows}
