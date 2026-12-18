"""Citation check: every extracted value must quote text that really is in the email or attachment.

A field whose quote cannot be found becomes "unconfirmed": it is shown to the rep but never used
to price or to decide the queue.
"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation

from quote_desk.schema import FIELDS, SNIPPET_SEPARATOR, Extraction

CONFIRMED, UNCONFIRMED, ABSENT = "confirmed", "unconfirmed", "absent"


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = text.replace("–", "-").replace("—", "-")
    return " ".join(text.split())


def snippets(quote: str | None) -> list[str]:
    if not quote:
        return []
    return [s.strip() for s in re.split(r"\s*…\s*|\s*\.\.\.\s*", quote) if s.strip()]


CELL_PAIR = re.compile(r"\b([A-Z]{1,3}\d+)=(.*?)(?=\s*(?:[,;|…]\s*)?\b[A-Z]{1,3}\d+=|\s*[,;|…]?\s*$)")


def cell_pairs(quote: str) -> list[str]:
    """'E5=120, F5=80 … H12=2112' → ['E5=120', 'F5=80', 'H12=2112'] (Excel quotes only)."""
    return [f"{ref}={val.strip(' ,;|…')}" for ref, val in CELL_PAIR.findall(quote)]


def quote_in(quote: str | None, text: str) -> bool:
    """Every snippet of the quote is in the text. Excel quotes (`H12=2112`) are checked cell by cell,
    so the separator the model puts between cells does not matter; each cell value must be exact."""
    parts = snippets(quote)
    haystack = normalise(text)
    if not parts:
        return False
    if all(normalise(p) in haystack for p in parts):
        return True
    pairs = cell_pairs(quote)
    if not pairs:
        return False
    cells = {normalise(c) for line in text.splitlines() for c in line.split(" | ")}
    covered = re.sub(r"[\s,;|…]", "", CELL_PAIR.sub("", quote))
    return not covered and all(normalise(p) in cells for p in pairs)


def source_texts(email: dict, attachments: list) -> dict[str, str]:
    """Searchable texts by source name: 'body' (with subject) and each attachment."""
    texts = {"body": f"{email.get('subject', '')}\n{email.get('body', '')}"}
    for att in attachments:
        texts[att.name] = att.text
    return texts


def _source_name(source: str | None, texts: dict[str, str]) -> str | None:
    if not source:
        return None
    if source.strip().casefold() == "body":
        return "body"
    for name in texts:
        if name != "body" and source.startswith(name):
            return name
    return None


def check_field(field: dict, texts: dict[str, str]) -> tuple[str, str | None]:
    """Returns (status, source actually matched)."""
    if field.get("value") in (None, [], ""):
        return ABSENT, None
    quote = field.get("quote")
    named = _source_name(field.get("source"), texts)
    if named and quote_in(quote, texts[named]):
        return CONFIRMED, named
    for name, text in texts.items():  # right text, wrong source label
        if quote_in(quote, text):
            return CONFIRMED, name
    return UNCONFIRMED, None


# --- value against quote, for numeric fields ------------------------------------------------------
# The quote check above proves the quoted text exists; it does not prove the value was read from it.
# For numeric fields the value must also be derivable from a number in the quote under the unit
# conversions the extraction instructions use (t -> kg, m -> cm, and the inverse), reading "." and ","
# as either thousands or decimal separator. A count of 1 needs no digit ("a container", one line per
# piece). Otherwise the field is unconfirmed, so the rules never use it.
NUMERIC_FIELDS = ("gross_weight_kg", "volume_cbm", "loading_metres", "pieces")
COUNT_FIELDS = ("pieces",)
STRUCTURED_FIELDS = {"dimensions": ("count", "length_cm", "width_cm", "height_cm"), "containers": ("count",)}
_FACTORS = (Decimal(1), Decimal(1000), Decimal("0.001"), Decimal(100), Decimal("0.01"))
_CELL_REF = re.compile(r"\b[A-Z]{1,3}\d+=")
_NUMBER_RUN = re.compile(r"\d[\d.,' ]*")
VALUE_NOT_IN_QUOTE = "value not found in the quote"


def _readings(run: str) -> set[str]:
    """Plain decimal strings a number run can stand for: "8.6" and "8,6" are 8.6; "20.138" is 20.138
    or 20138 (a group of three digits after the separator can be thousands); "1.234,5" is 1234.5."""
    out = set()
    if run.isdigit():
        out.add(run)
    for d in ".,":
        if run.count(d) == 1 and re.fullmatch(rf"\d+{re.escape(d)}\d+", run):
            out.add(run.replace(d, "."))
    for t in ".,' ":
        for d in (".", ",", None):
            if d == t:
                continue
            tail = rf"(?:{re.escape(d)}\d+)?" if d else ""
            if re.fullmatch(rf"\d{{1,3}}(?:{re.escape(t)}\d{{3}})+{tail}", run):
                whole = run.replace(t, "")
                out.add(whole.replace(d, ".") if d else whole)
    return out


def quote_numbers(quote: str | None) -> set[Decimal]:
    """Every number the quote can be read as (both separator conventions, and each separated part)."""
    out: set[Decimal] = set()
    text = _CELL_REF.sub(" ", quote or "")
    for run in _NUMBER_RUN.findall(text):
        run = run.strip(" .,'")
        candidates = _readings(run)
        for part in re.split(r"[^\d.,]+", run):
            candidates |= _readings(part.strip(".,"))
        for c in candidates:
            try:
                out.add(Decimal(c))
            except InvalidOperation:
                pass
    return out


def value_in_quote(value, quote: str | None, *, count: bool = False) -> bool:
    try:
        v = Decimal(str(value))
    except InvalidOperation:
        return False
    if count and v == 1:
        return True
    tolerance = Decimal("0.0005") * max(Decimal(1), abs(v))
    return any(abs(n * f - v) <= tolerance for n in quote_numbers(quote) for f in _FACTORS)


def value_consistent(name: str, field: dict) -> bool:
    value, quote = field.get("value"), field.get("quote")
    if value in (None, [], ""):
        return True
    if name in NUMERIC_FIELDS:
        return value_in_quote(value, quote, count=name in COUNT_FIELDS)
    if name in STRUCTURED_FIELDS:
        return all(isinstance(item, dict) and value_in_quote(item.get(k), quote, count=k == "count")
                   for item in value for k in STRUCTURED_FIELDS[name])
    return True


def check(extraction: Extraction | dict, email: dict, attachments: list) -> dict[str, dict]:
    """Status of every field: {field: {status, matched_source}}, plus `reason` when a numeric value
    is not derivable from its (existing) quote."""
    data = extraction.model_dump() if isinstance(extraction, Extraction) else extraction
    texts = source_texts(email, attachments)
    out = {}
    for name, _ in FIELDS:
        field = data.get(name) or {}
        status, matched = check_field(field, texts)
        out[name] = {"status": status, "matched_source": matched}
        if status == CONFIRMED and not value_consistent(name, field):
            out[name] = {"status": UNCONFIRMED, "matched_source": matched, "reason": VALUE_NOT_IN_QUOTE}
    return out
