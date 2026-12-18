"""Queue rules (pricing_rules.md §1–2): required fields, senior review, bucket, drafted emails,
and linking of chasers, replies and duplicates to the request they belong to.

No AI. Input is an extraction plus its citation check; unconfirmed fields are never used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from quote_desk import brand
from quote_desk import config
from quote_desk.citations import CONFIRMED
from quote_desk.pricing import Container, PricedDraft, PricingInput, default_book, price

READY, MISSING, SENIOR, UNREADABLE, NOT_REQUEST = (
    "ready", "missing_info", "senior_review", "unreadable", "not_request")
BUCKETS = [READY, MISSING, SENIOR, UNREADABLE, NOT_REQUEST]

# Required items per service (pricing_rules.md §1). Each item is satisfied by any of its fields.
REQUIRED = {
    "groupage": [("origin", ["origin_city"]), ("destination", ["destination_city"]),
                 ("pickup_date", ["pickup_date"]), ("pieces", ["pieces"]),
                 ("dims_or_volume", ["dimensions", "volume_cbm"]), ("gross_weight", ["gross_weight_kg"])],
    "ftl": [("origin", ["origin_city"]), ("destination", ["destination_city"]),
            ("pickup_date", ["pickup_date"])],
    # Gross weight is also required for FCL (not listed in pricing_rules.md): needed for the verified
    # gross mass (SOLAS) and for road weight limits on the port-to-door haul.
    "fcl": [("port_or_origin", ["port_of_loading", "origin_city"]), ("destination", ["destination_city"]),
            ("containers", ["containers"]), ("incoterm", ["incoterm"]), ("ready_date", ["pickup_date"]),
            ("gross_weight", ["gross_weight_kg"])],
    "lcl": [("port_or_origin", ["port_of_loading", "origin_city"]), ("destination", ["destination_city"]),
            ("volume", ["volume_cbm", "dimensions"]), ("gross_weight", ["gross_weight_kg"]),
            ("incoterm", ["incoterm"]), ("ready_date", ["pickup_date"])],
}

# Missing-item wording for the clarification email, in the customer's language.
ITEM_LABELS = {
    "service": {"en": "the type of transport (groupage, full truck, FCL or LCL)",
                "de": "die gewünschte Transportart (Stückgut, Komplettladung, FCL oder LCL)",
                "it": "il tipo di trasporto (groupage, carico completo, FCL o LCL)"},
    "origin": {"en": "the pick-up address (town or postcode)",
               "de": "die Abholadresse (Ort oder Postleitzahl)",
               "it": "l'indirizzo di ritiro (città o CAP)"},
    "destination": {"en": "the delivery address (town or postcode)",
                    "de": "die Zustelladresse (Ort oder Postleitzahl)",
                    "it": "l'indirizzo di consegna (città o CAP)"},
    "pickup_date": {"en": "the pick-up date", "de": "das Ladedatum", "it": "la data di ritiro"},
    "pieces": {"en": "the number of pallets or pieces", "de": "die Anzahl der Paletten oder Packstücke",
               "it": "il numero di bancali o colli"},
    "dims_or_volume": {"en": "the dimensions of each piece (or the total volume)",
                       "de": "die Maße je Packstück (oder das Gesamtvolumen)",
                       "it": "le misure di ogni collo (o il volume totale)"},
    "gross_weight": {"en": "the gross weight", "de": "das Bruttogewicht", "it": "il peso lordo"},
    "port_or_origin": {"en": "the port of loading or the pick-up town",
                       "de": "den Verladehafen oder den Abholort",
                       "it": "il porto di imbarco o la località di ritiro"},
    "containers": {"en": "the container type and number of containers",
                   "de": "Containertyp und Anzahl der Container",
                   "it": "il tipo e il numero di container"},
    "incoterm": {"en": "the Incoterm (for example FOB or EXW)",
                 "de": "die Lieferbedingung (Incoterm, z. B. FOB oder EXW)",
                 "it": "la resa (Incoterm, ad es. FOB o EXW)"},
    "ready_date": {"en": "the date the cargo is ready", "de": "das Datum, ab dem die Ware bereit ist",
                   "it": "la data di merce pronta"},
    "volume": {"en": "the volume in cbm (or the dimensions of each piece)",
               "de": "das Volumen in cbm (oder die Maße je Packstück)",
               "it": "il volume in m³ (o le misure di ogni collo)"},
    "dg_details": {"en": "the UN number and hazard class of the dangerous goods",
                   "de": "UN-Nummer und Gefahrgutklasse",
                   "it": "numero ONU e classe della merce pericolosa"},
}

# The sign-off is not part of these texts: it is read from the brand kit in use each time an email is
# drafted (signoff()), and refreshed when a stored draft is shown or sent (current_clarification).
CLARIFICATION = {
    "en": ("Re: {subject}", "Dear {name},\n\nThank you for your request. To prepare your quote we still need:\n\n"
           "{items}\n\nAs soon as we have these details we will send you our price.\n\n"
           "Kind regards,\n"),
    "de": ("AW: {subject}", "Guten Tag {name},\n\nvielen Dank für Ihre Anfrage. Für unser Angebot benötigen wir "
           "noch:\n\n{items}\n\nSobald uns diese Angaben vorliegen, senden wir Ihnen umgehend unseren Preis.\n\n"
           "Mit freundlichen Grüßen\n"),
    "it": ("R: {subject}", "Gentile {name},\n\ngrazie per la vostra richiesta. Per preparare l'offerta ci servono "
           "ancora:\n\n{items}\n\nAppena riceviamo questi dati vi invieremo il nostro prezzo.\n\n"
           "Cordiali saluti\n"),
}


def signoff(language: str) -> str:
    """The sign-off of the brand kit in use now, in the customer's language (English as fallback)."""
    kit = brand.get()["signoff"]
    return kit.get(language) or kit.get("en", "")


def current_clarification(c: dict) -> dict:
    """A stored clarification draft with the current brand kit's sign-off. A draft made before the kit
    was changed ends with the old sign-off (kept in c["signoff"]); that line is replaced."""
    now = signoff(c.get("language") or "en")
    old = c.get("signoff")
    body = c.get("body") or ""
    if old is not None and old != now and body.endswith(old):
        body = body[:len(body) - len(old)] + now
    return {**c, "body": body, "signoff": now}

RESEND = {
    "en": "a readable copy of your attachment ({files}): we could not read it",
    "de": "eine lesbare Kopie Ihres Anhangs ({files}): wir konnten ihn nicht lesen",
    "it": "una copia leggibile dell'allegato ({files}): non siamo riusciti a leggerlo",
}


LINKED_KINDS = {"chaser", "duplicate", "reply"}
QUOTE_REF = re.compile(r"\bQ\d{4}-\d{4,6}\b")
SUBJECT_PREFIX = re.compile(r"^\s*(?:(?:re|aw|r|fw|fwd|wg|tr|resending)\s*:\s*)+", re.I)


def thread_subject(subject: str | None) -> str:
    """'RE: AW: Quote request Leipzig - Milan' → 'quote request leipzig - milan'."""
    return " ".join(SUBJECT_PREFIX.sub("", subject or "").casefold().split())


def _route(ex: dict) -> tuple:
    book = default_book()
    get = lambda n: (ex.get(n) or {}).get("value")  # noqa: E731
    o, d = get("port_of_loading") or get("origin_city"), get("destination_city")
    return (book.city(o).casefold() if o else None, book.city(d).casefold() if d else None)


GENERIC_SUBJECT_WORDS = set("""quote quotes request requests quotation rfq rate rates price prices please pricing
for our your the a an of new transport shipment enquiry inquiry offer status update resending
preisanfrage anfrage angebot transportanfrage bitte um ihr unser sendung
richiesta richieste offerta quotazione trasporto sollecito per la il di""".split())


def is_specific(subject: str) -> bool:
    """A thread subject that names something (a route, goods), not just 'Quote request'."""
    words = re.findall(r"[^\W\d_]+", thread_subject(subject))
    return any(w not in GENERIC_SUBJECT_WORDS for w in words)


def link_emails(emails: dict[str, dict], extractions: dict[str, dict]) -> dict[str, dict]:
    """Chasers, replies and duplicates → the open request they belong to.

    - A specific thread subject ("RE: Quote request Leipzig - Milan") links to the earlier request with
      that subject, from any sender.
    - A generic subject ("RE: Quote request") links only to an earlier request from the same address.
    - A chaser citing a quote number (Q2608-18938), or whose specific subject matches no request, refers
      to something before this sample and stays unlinked.
    Among several candidates: same subject, then same address, then same route, then the most recent.
    Returns child id → {type, parent, reason, quote_ref}."""
    requests = sorted((i for i, x in extractions.items() if x.get("kind") == "quote_request"),
                      key=lambda i: emails[i]["received_at"])
    links = {}
    for cid, x in extractions.items():
        if x.get("kind") not in LINKED_KINDS:
            continue
        e = emails[cid]
        ref = QUOTE_REF.search(f"{e.get('subject', '')} {e.get('body', '')}")
        specific = is_specific(e.get("subject", ""))
        best = None
        for pid in requests:
            p = emails[pid]
            if p["received_at"] >= e["received_at"]:
                continue
            same_subject = thread_subject(p["subject"]) == thread_subject(e["subject"])
            same_address = (p.get("from_email") or "").casefold() == (e.get("from_email") or "").casefold()
            if (ref or specific) and not same_subject:
                continue
            if not same_subject and not same_address:
                continue
            if same_subject and not specific and not same_address:
                continue
            why = [w for w, ok in (("same subject", same_subject), ("same sender", same_address)) if ok]
            same_route = x["kind"] == "duplicate" and all(_route(x)) and _route(x) == _route(extractions[pid])
            if same_route:
                why.append("same route")
            key = (same_subject, same_address, same_route, p["received_at"])
            if best is None or key > best[0]:
                best = (key, pid, why)
        if best:
            reason = ", ".join(best[2])
        elif ref:
            reason = f"refers to quote {ref.group(0)}, which is not in this inbox sample"
        else:
            reason = "no matching earlier request in the inbox"
        links[cid] = {"type": x["kind"], "parent": best[1] if best else None, "reason": reason,
                      "quote_ref": ref.group(0) if ref else None}
    return links


@dataclass
class Assessment:
    email_id: str
    bucket: str
    rule: str  # why the email is in its bucket
    missing: list[str] = field(default_factory=list)
    senior_reasons: list[str] = field(default_factory=list)
    derived: list[str] = field(default_factory=list)  # values the rules computed, e.g. volume from dimensions
    warnings: list[str] = field(default_factory=list)
    draft: PricedDraft | None = None
    clarification: dict | None = None
    service: str | None = None  # stated, or inferred by the house rule
    link: dict | None = None  # for chasers, replies and duplicates: the request they belong to

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "draft"}
        d["draft"] = self.draft.to_dict() if self.draft else None
        d["missing_labels"] = [ITEM_LABELS[m]["en"] if m in ITEM_LABELS else m for m in self.missing]
        return d


def _usable(ex: dict, checks: dict, name: str):
    f = ex.get(name) or {}
    if f.get("value") in (None, [], "") or checks.get(name, {}).get("status") != CONFIRMED:
        return None
    return f["value"]


# House rule for requests that do not name the service (set from the labelled demo emails: groupage went up to
# 5.4 t and 12 pieces, full trucks started at 7.1 t and 18 pieces).
FTL_ABOVE_KG = 6000
FTL_ABOVE_PIECES = 14


INCOTERMS = {"EXW", "FCA", "FAS", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP"}
SEA_ONLY_INCOTERMS = {"FAS", "FOB", "CFR", "CIF"}


def incoterm_code(value: str | None) -> str | None:
    """'FOB Ningbo' → 'FOB'; anything that is not an Incoterm → None."""
    if not value:
        return None
    code = value.strip().upper()[:3]
    return code if code in INCOTERMS else None


def infer_service(ex: dict, checks: dict | None = None) -> tuple[str | None, str | None]:
    """(service, reason). The stated service wins; otherwise a fixed rule decides from the cargo."""
    if ex.get("service"):
        return ex["service"], None
    get = (lambda n: _usable(ex, checks, n)) if checks is not None else (lambda n: (ex.get(n) or {}).get("value"))
    book = default_book()
    origin = get("port_of_loading") or get("origin_city")
    sea_ports = {r["port_of_loading"] for r in book.fcl}
    if (get("port_of_loading") or get("containers") or incoterm_code(get("incoterm")) in SEA_ONLY_INCOTERMS
            or (origin and book.port_code(origin) in sea_ports)):
        if get("containers"):
            return "fcl", "sea shipment naming containers → FCL"
        return "lcl", "sea shipment without containers → LCL"
    weight, pieces, ldm = get("gross_weight_kg"), get("pieces"), get("loading_metres")
    if weight is None and pieces is None and ldm is None:
        return None, None
    if (weight or 0) > FTL_ABOVE_KG or (pieces or 0) > FTL_ABOVE_PIECES or (ldm or 0) >= 13.6:
        return "ftl", f"road shipment above {FTL_ABOVE_KG:,} kg or {FTL_ABOVE_PIECES} pieces → full truck"
    return "groupage", f"road shipment up to {FTL_ABOVE_KG:,} kg and {FTL_ABOVE_PIECES} pieces → groupage"


def missing_items(ex: dict, checks: dict) -> list[str]:
    service = ex.get("service")
    if not service:
        return ["service"]
    missing = [item for item, names in REQUIRED[service]
               if all(_usable(ex, checks, n) is None for n in names)]
    if _usable(ex, checks, "dangerous_goods") and (
            _usable(ex, checks, "un_number") is None or _usable(ex, checks, "adr_class") is None):
        missing.append("dg_details")
    return missing


def volume_from_dimensions(dims: list[dict]) -> Decimal:
    total = sum(Decimal(str(d["count"])) * Decimal(str(d["length_cm"])) * Decimal(str(d["width_cm"]))
                * Decimal(str(d["height_cm"])) for d in dims)
    return (total / Decimal(1_000_000)).quantize(Decimal("0.001"))


def out_of_gauge(dims: list[dict]) -> list[str]:
    """Pieces beyond 2.4 m wide, 2.6 m high or 13.6 m long."""
    reasons = []
    for d in dims:
        for key, limit, word in (("width_cm", config.MAX_PIECE_WIDTH_M, "wide"),
                                 ("height_cm", config.MAX_PIECE_HEIGHT_M, "high"),
                                 ("length_cm", config.MAX_PIECE_LENGTH_M, "long")):
            metres = Decimal(str(d[key])) / 100
            if metres > limit:
                reasons.append(f"out of gauge: piece {metres} m {word} (limit {limit} m)")
    return reasons


def _dec(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def pricing_input(ex: dict, checks: dict, received: date) -> tuple[PricingInput, list[str]]:
    u = lambda n: _usable(ex, checks, n)  # noqa: E731
    derived = []
    volume = _dec(u("volume_cbm"))
    dims = u("dimensions")
    if volume is None and dims:
        volume = volume_from_dimensions(dims)
        derived.append(f"volume {volume.normalize():f} cbm computed from the piece dimensions")
    pickup = u("pickup_date")
    containers = [Container(c["type"], c["count"]) for c in (u("containers") or [])]
    req = PricingInput(
        service=ex["service"], quote_date=received,
        pickup_date=date.fromisoformat(pickup) if pickup else None,
        origin_city=u("origin_city"), origin_country=u("origin_country"),
        destination_city=u("destination_city"), destination_country=u("destination_country"),
        weight_kg=_dec(u("gross_weight_kg")), volume_cbm=volume, loading_metres=_dec(u("loading_metres")),
        containers=containers, incoterm=incoterm_code(u("incoterm")),
        port_of_loading=u("port_of_loading"), port_of_discharge=u("port_of_discharge"),
        dangerous_goods=bool(u("dangerous_goods")), tail_lift=bool(u("tail_lift")),
        private_address=bool(u("private_address")),
    )
    return req, derived


def _clarification(email: dict, language: str, items: list[str]) -> dict:
    subject_t, body_t = CLARIFICATION[language]
    lines = "\n".join(f"- {i}" for i in items)
    sign = signoff(language)
    return {
        "language": language, "to": email.get("from_email"),
        "subject": subject_t.format(subject=email.get("subject", "")),
        "body": body_t.format(name=email.get("from_name") or "", items=lines) + sign,
        "signoff": sign,
    }


LINK_WORDS = {"chaser": "chaser", "duplicate": "duplicate", "reply": "reply with details"}


def assess(ex: dict, checks: dict, email: dict, attachments: list, link: dict | None = None,
           as_of: date | None = None) -> Assessment:
    """The queue and the priced draft. `as_of` prices on that date instead of the received date
    (re-pricing a request whose draft has expired)."""
    a = _assess(ex, checks, email, attachments, link, as_of)
    if a.service is None and a.bucket not in (NOT_REQUEST, UNREADABLE):
        a.service = ex.get("service") or infer_service(ex, checks)[0]
    return a


def _assess(ex: dict, checks: dict, email: dict, attachments: list, link: dict | None,
            as_of: date | None = None) -> Assessment:
    eid = email["email_id"]
    language = ex.get("language") or "en"
    received = as_of or datetime.fromisoformat(email["received_at"]).date()
    warnings = []
    if "@" not in (email.get("from_email") or ""):
        warnings.append(f"sender address '{email.get('from_email')}' is not a valid email address: "
                        "check before sending anything")

    if link is not None:
        word = LINK_WORDS.get(link["type"], link["type"])
        if link["parent"]:
            rule = f"{word} of {link['parent']} ({link['reason']}): handled on that request"
        else:
            rule = f"{word} not linked ({link['reason']}): look it up in the company system"
        return Assessment(eid, NOT_REQUEST, rule, warnings=warnings, link=link)
    if ex.get("kind") != "quote_request":
        return Assessment(eid, NOT_REQUEST, f"not a quote request: classified as {ex.get('kind')}",
                          warnings=warnings)

    bad = [a for a in attachments if a.status in ("scan", "unreadable")]
    has_origin = any(_usable(ex, checks, n) for n in ("origin_city", "port_of_loading"))
    has_dest = _usable(ex, checks, "destination_city") is not None
    has_quantity = any(_usable(ex, checks, n) for n in
                       ("pieces", "gross_weight_kg", "volume_cbm", "loading_metres", "containers"))
    if ex.get("unreadable_reason") or not (has_origin or has_dest or has_quantity):
        reason = ex.get("unreadable_reason") or "no origin, destination or cargo quantity could be read"
        a = Assessment(eid, UNREADABLE, f"unreadable: {reason}", warnings=warnings)
        if bad:
            item = RESEND[language].format(files=", ".join(x.name for x in bad))
            a.clarification = _clarification(email, language, [item])
        return a

    derived = []
    if not ex.get("service"):
        service, reason = infer_service(ex, checks)
        if service:
            ex = {**ex, "service": service}
            derived.append(f"service not stated: {reason} (house rule)")

    missing = missing_items(ex, checks)
    if missing:
        items = [ITEM_LABELS[m][language] for m in missing]
        for x in bad:
            items.append(RESEND[language].format(files=x.name))
        return Assessment(eid, MISSING, "missing information: " + ", ".join(ITEM_LABELS[m]["en"] for m in missing),
                          missing=missing, derived=derived, warnings=warnings,
                          clarification=_clarification(email, language, items))

    req, priced_from = pricing_input(ex, checks, received)
    derived += priced_from
    draft = price(req, default_book())
    if draft.status == "missing_input":
        detail = draft.flags[0].detail
        return Assessment(eid, MISSING, f"missing information: {detail}", missing=["other"], derived=derived,
                          warnings=warnings, draft=draft)

    senior = []
    if req.dangerous_goods:
        senior.append(f"dangerous goods: {_usable(ex, checks, 'un_number')}, class {_usable(ex, checks, 'adr_class')}")
    senior += out_of_gauge(_usable(ex, checks, "dimensions") or [])
    senior += [f.detail for f in draft.flags]
    if bad:
        warnings.append("attachment not readable: " + ", ".join(x.name for x in bad))
    if senior:
        return Assessment(eid, SENIOR, "senior review: " + "; ".join(senior), senior_reasons=senior,
                          derived=derived, warnings=warnings, draft=draft)
    return Assessment(eid, READY, "ready to approve: all required fields confirmed and priced from current rates",
                      derived=derived, warnings=warnings, draft=draft)
