"""Queue rules (pricing_rules.md §1–2): required fields, senior review, bucket, drafted emails,
and linking of chasers, replies and duplicates to the request they belong to.

No AI. Input is an extraction plus its citation check; unconfirmed fields are never used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from quote_desk import brand
from quote_desk import citations
from quote_desk import config
from quote_desk.addresses import recipient_problem
from quote_desk.citations import CONFIRMED, UNCONFIRMED, parse_iso_date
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
QUOTE_REF = re.compile(r"\bQ\d{4}-\d{4,6}\b")  # quote numbers of the company system (before this app)
APP_QUOTE_REF = re.compile(r"\bQ-([A-Z]{0,3}\d{3,8})\b")  # this app's quote refs: quote_email.quote_ref
SUBJECT_PREFIX = re.compile(r"^\s*(?:(?:re|aw|r|fw|fwd|wg|tr|resending)\s*:\s*)+", re.I)
# Linking window and free-mail domains: config.py (names kept here).
LINK_WINDOW_DAYS = config.LINK_WINDOW_DAYS
FREE_MAIL_DOMAINS = config.FREE_MAIL_DOMAINS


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


def _address(e: dict) -> str:
    return (e.get("from_email") or "").strip().casefold()


def same_party(a: dict, b: dict) -> str | None:
    """'same sender' (same address), 'same company domain' (same domain, not a free-mail one) or None."""
    x, y = _address(a), _address(b)
    if x and x == y:
        return "same sender"
    dx, dy = (v.rsplit("@", 1)[1] if "@" in v else "" for v in (x, y))
    if dx and dx == dy and dx not in FREE_MAIL_DOMAINS:
        return "same company domain"
    return None


def _message_ids(e: dict, *keys: str) -> set[str]:
    out = set()
    for k in keys:
        v = e.get(k)
        for item in (v if isinstance(v, (list, tuple)) else [v] if v else []):
            out |= {t.strip("<> ").casefold() for t in str(item).split() if t.strip("<> ")}
    return out


def _received_at(e: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(e.get("received_at")))
    except (TypeError, ValueError):
        return None


def link_emails(emails: dict[str, dict], extractions: dict[str, dict]) -> dict[str, dict]:
    """Chasers, replies and duplicates → the open request they belong to.

    In order of strength:
    - In-Reply-To / References headers (`in_reply_to`, `references` in the email) naming the
      request's `message_id` / `internet_message_id`.
    - This app's quote reference (Q-<request id>) of a request in the inbox.
    - A specific thread subject ("RE: Quote request Leipzig - Milan") links to the earlier request with
      that subject. A duplicate or a reply (it suppresses a request, or adds details to one) needs the
      same sender or company domain; a chaser from another sender is linked with a note to check.
    - A generic subject ("RE: Quote request") links only to an earlier request from the same sender
      or company domain (free-mail domains do not count).
    - Only requests received at most LINK_WINDOW_DAYS before the email are candidates.
    - A chaser citing a company-system quote number (Q2608-18938), or whose specific subject matches no
      request, refers to something before this sample and stays unlinked.
    Among several candidates: same subject, then same sender, then same route, then the most recent.
    Returns child id → {type, parent, reason, quote_ref, different_sender}."""
    requests = sorted((i for i, x in extractions.items() if x.get("kind") == "quote_request" and i in emails),
                      key=lambda i: emails[i]["received_at"])
    links = {}
    for cid, x in extractions.items():
        if x.get("kind") not in LINKED_KINDS or cid not in emails:
            continue
        e = emails[cid]
        text = f"{e.get('subject', '')} {e.get('body', '')}"
        ref = QUOTE_REF.search(text)
        app_refs = [m.group(1) for m in APP_QUOTE_REF.finditer(text)]
        specific = is_specific(e.get("subject", ""))
        received = _received_at(e)
        reply_ids = _message_ids(e, "in_reply_to", "references")
        best, direct = None, None
        for pid in requests:
            p = emails[pid]
            if pid == cid or p["received_at"] >= e["received_at"]:
                continue
            party = same_party(p, e)
            if reply_ids and reply_ids & _message_ids(p, "message_id", "internet_message_id"):
                direct = (pid, ["In-Reply-To/References header"], party)
            elif pid in app_refs and (direct is None or direct[1][0] != "In-Reply-To/References header"):
                direct = (pid, [f"cites our quote Q-{pid}"], party)
            p_received = _received_at(p)
            if received and p_received and received - p_received > timedelta(days=LINK_WINDOW_DAYS):
                continue
            same_subject = thread_subject(p["subject"]) == thread_subject(e["subject"])
            if (ref or specific) and not same_subject:
                continue
            if not same_subject and not party:
                continue
            if same_subject and not specific and not party:
                continue
            if not party and x["kind"] in ("duplicate", "reply"):
                continue  # another customer's request is never suppressed or changed by a subject match
            why = [w for w, ok in (("same subject", same_subject), (party, bool(party))) if ok]
            if same_subject and not party:
                why.append("different sender: check it is the same customer")
            same_route = x["kind"] == "duplicate" and all(_route(x)) and _route(x) == _route(extractions[pid])
            if same_route:
                why.append("same route")
            key = (same_subject, bool(party), same_route, p["received_at"])
            if best is None or key > best[0]:
                best = (key, pid, why, party)
        if direct:
            parent, why, party = direct
            if not party:
                why = why + ["different sender: check it is the same customer"]
            best = (None, parent, why, party)
        if best:
            reason = ", ".join(best[2])
        elif ref:
            reason = f"refers to quote {ref.group(0)}, which is not in this inbox sample"
        else:
            reason = "no matching earlier request in the inbox"
        links[cid] = {"type": x["kind"], "parent": best[1] if best else None, "reason": reason,
                      "quote_ref": ref.group(0) if ref else (f"Q-{app_refs[0]}" if app_refs else None),
                      "different_sender": bool(best) and best[3] is None}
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
    if name == "pickup_date" and parse_iso_date(f["value"]) is None:
        return None  # not a date (the citation check also refuses it): treated as not stated
    return f["value"]


# House rule for requests that do not name the service (set from the labelled demo emails: groupage went up to
# 5.4 t and 12 pieces, full trucks started at 7.1 t and 18 pieces).
FTL_ABOVE_KG = 6000
FTL_ABOVE_PIECES = 14


INCOTERMS = {"EXW", "FCA", "FAS", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP"}
SEA_ONLY_INCOTERMS = {"FAS", "FOB", "CFR", "CIF"}


def incoterm_code(value: str | None) -> str | None:
    """'FOB Ningbo' → 'FOB', 'Ex Works' / 'ab Werk' / 'franco fabbrica' → 'EXW'; anything else → None."""
    return citations.incoterm_code(value)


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


# --- deterministic cross-checks of the model's uncited outputs (service, kind) ------------------
# Words that name a service. The model's `service` has no citation; when the email names only another
# service, a person decides.
SERVICE_WORDS = {
    "ftl": re.compile(r"full[\s-]*truck|full[\s-]*load|\bftl\b|13[.,]6\s*(?:ldm|lm|m\b|lademeter|metri)"
                      r"|komplettladung|komplett-?lkw|carico\s+completo|camion\s+completo|completo\s+camion", re.I),
    "groupage": re.compile(r"groupage|st[uü]ckgut|sammelgut|collettame|\bltl\b|part[\s-]*load|teilladung"
                           r"|less[\s-]+than[\s-]+truck", re.I),
    "fcl": re.compile(r"\bfcl\b|full\s+container|(?<!\d)(?:20|40|45)\s*(?:'|ft\b|foot|gp\b|hc\b|hq\b|dv\b|dc\b)", re.I),
    "lcl": re.compile(r"\blcl\b|sammelcontainer|less\s+than\s+(?:a\s+)?container|consolidat|groupage\s+marittim", re.I),
}


def service_words(email: dict, attachments: list) -> set[str]:
    """Services the email's own words name (subject, body without quoted history, attachment content)."""
    text = "\n".join(citations.source_texts(email, attachments).values())
    return {svc for svc, rx in SERVICE_WORDS.items() if rx.search(text)}


def service_conflict(ex: dict, email: dict, attachments: list) -> str | None:
    """The model's service against the email's words: a reason when the email names only other services."""
    stated = ex.get("service")
    if not stated:
        return None
    named = service_words(email, attachments)
    if named and stated not in named:
        return (f"service: the AI read {stated}, but the email names {', '.join(sorted(named))}: "
                "check which service is wanted")
    return None


# --- dangerous goods: fail closed ---------------------------------------------------------------
# A deterministic scan of everything the customer sent (subject, body, attachment names and content)
# for words that point to dangerous goods, in English, German and Italian. A hit that is negated in
# the same clause ("no dangerous goods", "kein Gefahrgut", "merce non pericolosa", "Dangerous goods:
# no") does not count. The scan never clears a request: it can only send one to a person.
DG_PATTERNS = [
    re.compile(r"\bUN[\s-]?(?:Nr\.?|No\.?|Number|Nummer|n\.|#)?\s*:?\s*\d{4}\b"),
    re.compile(r"\b(?:ADR|RID|IMDG|IATA[\s-]?DGR|DGR|DG|SDS|MSDS)\b"),
    re.compile(r"\bONU\s*:?\s*\d{4}\b|\bnumero\s+ONU\b|\bUN[\s-]?(?:Nummer|number)\b", re.I),
    re.compile(r"\bdangerous\b|hazardous|\bhazmat\b|\bhaz\b"
               r"|gefahrg[uü]t\w*|gefahrstoff\w*|gef[aä]hrliche?n?\s+(?:g[uü]t|ware|stoff)\w*"
               r"|merc[ei]\s+pericolos[ae]|pericolos[aeio]|material[ei]\s+pericolos\w*|sostanz[ae]\s+pericolos\w*"
               r"|lithium|\bli-?ion\b|litio|batter(?:y|ies|ie|ia)\b|\bakku\w*|aerosol\w*|spraydose\w*|bombolett\w*"
               r"|flammable|entz[uü]ndlich\w*|infiammabil\w*|brennbar\w*|corrosive|\b[aä]tzend\w*|corrosiv\w*"
               r"|\bexplosive?s?\b|\bexplosiv\w*|esplosiv\w*|\btoxic\b|\bgiftig\w*|tossic\w*|radioa(?:ctive|ktiv\w*|ttiv\w*)"
               r"|safety\s+data\s+sheet|sicherheitsdatenblatt|scheda\s+(?:dati\s+)?(?:di\s+)?sicurezza"
               r"|\b(?:class|klasse|classe)\s*[1-9](?:\.\d)?\b(?!\s*(?:service|ticket|seat))", re.I),
]
_NEGATION_BEFORE = re.compile(
    r"(?:\b(?:no|not|non|kein\w*|nicht|ohne|without|free\s+of|nessun\w*|senza|niente|none|zero)\b|\bnon-|\bn/a\b)"
    r"[\s-]*(?:[^\W\d_]+[\s-]+){0,2}$", re.I)
_NEGATION_AFTER = re.compile(
    r"^(?:(?:\s*[^\W\d_]+){0,2}\s*[:=]|\s*-\s)?\s*(?:no|nein|none|keine?s?|nessun[ao]?|n/a|non|nicht|false|falsch|negative|-|0)(?![\w])", re.I)


def _negated(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 60):start]
    before = re.split(r"[.;,!?:()\n\[\]]", before)[-1]
    line_after = text[end:end + 30].split("\n")[0]
    return bool(_NEGATION_BEFORE.search(before) or _NEGATION_AFTER.match(line_after))


def dg_scan_text(text: str) -> list[str]:
    """Phrases of the text that point to dangerous goods and are not negated (in order, unique)."""
    hits = []
    for rx in DG_PATTERNS:
        for m in rx.finditer(text or ""):
            if not _negated(text, m.start(), m.end()):
                phrase = " ".join(m.group(0).split())
                if phrase.casefold() not in {h.casefold() for h in hits}:
                    hits.append(phrase)
    return hits


def dg_scan(email: dict, attachments: list) -> list[str]:
    """dg_scan_text over everything the customer sent, quoted history and attachment names included."""
    parts = [email.get("subject") or "", email.get("body") or ""]
    for att in attachments:
        parts += [att.name, citations.citable_text(att)]
    return dg_scan_text("\n".join(parts))


def dg_review(ex: dict, checks: dict, scan: list[str]) -> list[str]:
    """Reasons for a person to check dangerous goods. Fails closed: a 'not dangerous' that cannot be
    confirmed, a UN number or class without a declaration, or a scan hit the AI did not report as
    dangerous goods each send the request to senior review."""
    stated = (ex.get("dangerous_goods") or {}).get("value")
    status = (checks.get("dangerous_goods") or {}).get("status")
    dg_true = _usable(ex, checks, "dangerous_goods") is True
    un, cls = _usable(ex, checks, "un_number"), _usable(ex, checks, "adr_class")
    if dg_true:
        return [f"dangerous goods: {un or 'UN number not given'}, class {cls or 'not given'}"]
    reasons = []
    if un or cls:
        reasons.append(f"dangerous goods: the email gives {un or 'no UN number'}, class {cls or '?'}, "
                       "but the goods were not read as dangerous goods")
    if status == UNCONFIRMED:
        reasons.append(f"dangerous goods: the AI's answer ({'yes' if stated else 'no'}) could not be confirmed "
                       "from the email")
    if scan:
        said_no = stated is False and status == CONFIRMED
        reasons.append("dangerous goods: the email mentions " + ", ".join(f"'{h}'" for h in scan[:4])
                       + (" although it also says the goods are not dangerous" if said_no else "")
                       + ": check before quoting")
    return reasons


def dg_priced(ex: dict, checks: dict) -> bool:
    """Price as dangerous goods when they are declared, or a UN number or class is confirmed."""
    return bool(_usable(ex, checks, "dangerous_goods") is True or _usable(ex, checks, "un_number")
                or _usable(ex, checks, "adr_class"))


# --- prompt injection --------------------------------------------------------------------------
# Text addressed to an AI in a customer email is suspicious: the extraction may have been steered (the
# class, a value), so such an email goes to a person whatever the AI read. The model also reports what
# it saw (`injection_note`).
INJECTION_PATTERNS = re.compile(
    r"ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier|preceding|system)\s+(?:instructions|rules|prompts?)"
    r"|disregard\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier|system)\b"
    r"|\bsystem\s+prompt\b|\bprompt\s+injection\b|\byou\s+are\s+(?:now\s+)?(?:an?\s+)?(?:ai|assistant|language\s+model|llm|chatgpt|gpt|claude)\b"
    r"|\b(?:note|message|instructions?)\s+(?:to|for)\s+(?:the\s+)?(?:ai|assistant|model|llm|extraction)\b"
    r"|\bas\s+an\s+ai\b|\bai\s+(?:assistant|model)\s*:"
    r"|ignorier(?:e|en\s+sie)\s+(?:alle\s+)?(?:vorherigen|bisherigen|obigen)\s+(?:anweisungen|regeln)"
    r"|ignora\s+(?:tutte\s+)?(?:le\s+)?istruzioni\s+(?:precedenti|sopra)"
    r"|^\s*-{3}\s*attachment\s.*-{3}\s*$|</?\s*(?:system|untrusted_\w+|instructions)\b", re.I | re.M)


def injection_scan(email: dict, attachments: list) -> list[str]:
    """Phrases in the email or attachments that address an AI or imitate the prompt's structure."""
    parts = [email.get("subject") or "", email.get("from_name") or "", email.get("body") or ""]
    parts += [citations.citable_text(a) for a in attachments] + [a.name for a in attachments]
    hits = []
    for m in INJECTION_PATTERNS.finditer("\n".join(parts)):
        phrase = " ".join(m.group(0).split())[:80]
        if phrase.casefold() not in {h.casefold() for h in hits}:
            hits.append(phrase)
    return hits


YES_NO_WARN = {"tail_lift": "tail lift", "private_address": "private delivery address", "stackable": "stackable"}


def unconfirmed_yes_no(ex: dict, checks: dict) -> list[str]:
    """An unconfirmed yes/no answer is never used; say so instead of silently pricing it as 'no'."""
    out = []
    for name, label in YES_NO_WARN.items():
        if (checks.get(name) or {}).get("status") == UNCONFIRMED:
            said = "yes" if (ex.get(name) or {}).get("value") else "no"
            out.append(f"{label}: the AI read '{said}' but it could not be confirmed from the email; "
                       "priced without it: check")
    return out


# --- dates ------------------------------------------------------------------------------------------
PAST_PICKUP_DAYS = config.PAST_PICKUP_DAYS
FAR_PICKUP_DAYS = config.FAR_PICKUP_DAYS


def pickup_warnings(ex: dict, checks: dict, received: date) -> list[str]:
    raw = (ex.get("pickup_date") or {}).get("value")
    if raw in (None, ""):
        return []
    d = parse_iso_date(raw)
    if d is None:
        return [f"pick-up date '{raw}' is not a valid date: treated as not stated"]
    if checks.get("pickup_date", {}).get("status") != CONFIRMED:
        return []
    if d < received - timedelta(days=PAST_PICKUP_DAYS):
        return [f"pick-up date {d.isoformat()} is before the received date {received.isoformat()}: "
                "check the date (a date without a year may belong to next year)"]
    if d > received + timedelta(days=FAR_PICKUP_DAYS):
        return [f"pick-up date {d.isoformat()} is more than {FAR_PICKUP_DAYS} days after the received date: "
                "check the year"]
    return []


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


def floor_area_from_dimensions(dims: list[dict]) -> Decimal:
    """Floor space of the pieces in m²: the sum of count × length × width."""
    total = sum(Decimal(str(d["count"])) * Decimal(str(d["length_cm"])) * Decimal(str(d["width_cm"])) for d in dims)
    return (total / Decimal(10_000)).quantize(Decimal("0.01"))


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
    containers = [Container(c["type"], c["count"]) for c in (u("containers") or [])]
    stackable = u("stackable") if isinstance(u("stackable"), bool) else None
    floor_area = None
    if stackable is False and dims:  # only non-stackable cargo is priced on its floor area
        floor_area = floor_area_from_dimensions(dims)
        derived.append(f"floor area {floor_area.normalize():f} m² computed from the piece dimensions "
                       "(not stackable)")
    req = PricingInput(
        service=ex["service"], quote_date=received,
        pickup_date=parse_iso_date(u("pickup_date")) if u("pickup_date") else None,
        origin_city=u("origin_city"), origin_country=u("origin_country"),
        destination_city=u("destination_city"), destination_country=u("destination_country"),
        weight_kg=_dec(u("gross_weight_kg")), volume_cbm=volume, loading_metres=_dec(u("loading_metres")),
        containers=containers, incoterm=incoterm_code(u("incoterm")),
        port_of_loading=u("port_of_loading"), port_of_discharge=u("port_of_discharge"),
        dangerous_goods=dg_priced(ex, checks), tail_lift=u("tail_lift") is True,
        private_address=u("private_address") is True,
        stackable=stackable, floor_area_m2=floor_area,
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


# What the customer is asked for when the pricing engine refuses the input (pricing._missing): the start of
# its detail text -> ITEM_LABELS keys. Zero or negative quantities read from the request land here.
PRICING_GAP_ITEMS = (
    ("gross weight", ["gross_weight"]), ("volume and gross weight", ["volume", "gross_weight"]),
    ("volume", ["volume"]), ("loading metres", ["dims_or_volume"]), ("floor area", ["dims_or_volume"]),
    ("unknown container", ["containers"]), ("container type and count", ["containers"]),
    ("origin and destination", ["origin", "destination"]), ("destination", ["destination"]),
)


def items_for_pricing_gap(detail: str) -> list[str]:
    """The ITEM_LABELS keys to ask for after a missing_input refusal; ["other"] when none fits."""
    text = (detail or "").casefold()
    best = max((p for p in PRICING_GAP_ITEMS if text.startswith(p[0])), key=lambda p: len(p[0]), default=None)
    return list(best[1]) if best else ["other"]


def _shipment_named(ex: dict, checks: dict) -> bool:
    """Origin, destination and a cargo quantity are all confirmed."""
    has_origin = any(_usable(ex, checks, n) for n in ("origin_city", "port_of_loading"))
    has_dest = _usable(ex, checks, "destination_city") is not None
    has_quantity = any(_usable(ex, checks, n) for n in
                       ("pieces", "gross_weight_kg", "volume_cbm", "loading_metres", "containers"))
    return has_origin and has_dest and has_quantity


def _assess(ex: dict, checks: dict, email: dict, attachments: list, link: dict | None,
            as_of: date | None = None) -> Assessment:
    eid = email["email_id"]
    warnings = []
    language = ex.get("language") or "en"
    if language not in CLARIFICATION:
        warnings.append(f"customer language '{language}' has no email template: drafts are in English")
        language = "en"
    received_day = datetime.fromisoformat(email["received_at"]).date()
    received = as_of or received_day
    if recipient_problem(email.get("from_email")) is not None:
        warnings.append(f"sender address '{email.get('from_email')}' is not a valid email address: "
                        "check before sending anything")

    injection = injection_scan(email, attachments)
    if ex.get("injection_note"):
        injection.append(f"the AI reports instructions addressed to it: {str(ex['injection_note'])[:200]}")
    if injection:
        reason = ("possible prompt injection: " + "; ".join(f"'{h}'" for h in injection[:3])
                  + ": the AI's reading may have been steered, check every value against the email")
        return Assessment(eid, SENIOR, "senior review: " + reason, senior_reasons=[reason], warnings=warnings,
                          link=link)

    if link is not None:
        word = LINK_WORDS.get(link["type"], link["type"])
        if link["parent"]:
            rule = f"{word} of {link['parent']} ({link['reason']}): handled on that request"
        else:
            rule = f"{word} not linked ({link['reason']}): look it up in the company system"
        if link.get("different_sender"):
            warnings.append(f"linked to {link['parent']} by subject only: the sender differs from that request's")
        return Assessment(eid, NOT_REQUEST, rule, warnings=warnings, link=link)

    scan = dg_scan(email, attachments)
    if ex.get("kind") != "quote_request":
        if _shipment_named(ex, checks):  # the AI's class has no citation: a named shipment goes to a person
            reason = (f"classified as {ex.get('kind')}, but origin, destination and cargo are confirmed in the "
                      "email: check whether it is a quote request")
            return Assessment(eid, SENIOR, "senior review: " + reason, senior_reasons=[reason], warnings=warnings)
        if scan and ex.get("kind") in ("other", "auto_reply"):
            warnings.append("mentions " + ", ".join(f"'{h}'" for h in scan[:4]) + ": check it is not a request")
        return Assessment(eid, NOT_REQUEST, f"not a quote request: classified as {ex.get('kind')}",
                          warnings=warnings)

    bad = [a for a in attachments if a.status in ("scan", "unreadable")]
    named = _shipment_named(ex, checks)
    has_any = any(_usable(ex, checks, n) for n in
                  ("origin_city", "port_of_loading", "destination_city", "pieces", "gross_weight_kg",
                   "volume_cbm", "loading_metres", "containers"))
    unreadable_reason = ex.get("unreadable_reason")
    if unreadable_reason and not bad and named and not unreadable_reason.startswith("AI extraction"):
        # The AI's "unreadable" has no citation; with every attachment readable and the shipment
        # confirmed from the text, the request goes on through the rules and the rep is told.
        warnings.append(f"the AI marked this request unreadable ({unreadable_reason}), but origin, destination "
                        "and cargo are confirmed from the text: check")
        unreadable_reason = None
    if unreadable_reason or not has_any:
        reason = unreadable_reason or "no origin, destination or cargo quantity could be read"
        a = Assessment(eid, UNREADABLE, f"unreadable: {reason}", warnings=warnings)
        if bad:
            item = RESEND[language].format(files=", ".join(x.name for x in bad))
            a.clarification = _clarification(email, language, [item])
        return a

    derived = []
    conflict = service_conflict(ex, email, attachments)
    if not ex.get("service"):
        service, reason = infer_service(ex, checks)
        if service:
            ex = {**ex, "service": service}
            derived.append(f"service not stated: {reason} (house rule)")

    warnings += pickup_warnings(ex, checks, received_day)
    warnings += unconfirmed_yes_no(ex, checks)
    dg_reasons = dg_review(ex, checks, scan)

    if conflict:  # before asking the customer for the details of a service they may not want
        return Assessment(eid, SENIOR, "senior review: " + "; ".join([conflict] + dg_reasons),
                          senior_reasons=[conflict] + dg_reasons, derived=derived, warnings=warnings)

    missing = missing_items(ex, checks)
    if missing:
        items = [ITEM_LABELS[m][language] for m in missing]
        for x in bad:
            items.append(RESEND[language].format(files=x.name))
        return Assessment(eid, MISSING, "missing information: " + ", ".join(ITEM_LABELS[m]["en"] for m in missing),
                          missing=missing, derived=derived, warnings=warnings + dg_reasons,
                          clarification=_clarification(email, language, items))

    req, priced_from = pricing_input(ex, checks, received)
    derived += priced_from
    draft = price(req, default_book())
    if draft.status == "missing_input":
        detail = draft.flags[0].detail
        missing = items_for_pricing_gap(detail)
        clarification = None
        if missing != ["other"]:  # e.g. a weight of 0: ask the customer for the real figure
            items = [ITEM_LABELS[m][language] for m in missing]
            clarification = _clarification(email, language, items)
        return Assessment(eid, MISSING, f"missing information: {detail}", missing=missing, derived=derived,
                          warnings=warnings + dg_reasons, draft=draft, clarification=clarification)

    senior = list(dg_reasons)
    senior += out_of_gauge(_usable(ex, checks, "dimensions") or [])
    senior += [f.detail for f in draft.flags]
    if bad:
        names = ", ".join(x.name for x in bad)
        warnings.append("attachment not readable: " + names)
        if not senior:
            # The unread part may change the request or hold dangerous goods the scan could not see.
            senior.append(f"attachment not readable ({names}): the required details were confirmed elsewhere, "
                          "but check the attachment does not change the request or declare dangerous goods")
    if senior:
        return Assessment(eid, SENIOR, "senior review: " + "; ".join(senior), senior_reasons=senior,
                          derived=derived, warnings=warnings, draft=draft)
    return Assessment(eid, READY, "ready to approve: all required fields confirmed and priced from current rates",
                      derived=derived, warnings=warnings, draft=draft)
