"""Citation check: every extracted value must quote text that really is in the email or attachment,
and the value must be readable from that quote.

A field whose quote cannot be found, or whose value does not follow from its quote, becomes
"unconfirmed": it is shown to the rep but never used to price or to decide the queue.

What can be cited (`source_texts`):
- "body": the subject and the body, without quoted reply history (lines starting with ">", and
  everything after an "On ... wrote:", "-----Original Message-----" or Outlook-style "From: / Sent:"
  header block). History is earlier mail, often our own, not what the customer states now.
- each attachment by its name: only its content (cell values, page text). The file name, the
  "--- Attachment ... ---" header and the parser's markers ("[p.1]", "[scanned page: ...]",
  "[unreadable: ...]") are not citable: file names are chosen by the sender and markers are ours.
A quote must be found in the source the field names; a quote that exists only in another source is
unconfirmed (with the reason), so a value cannot borrow evidence from elsewhere.

Quote matching (`quote_in`): case, whitespace and typographic quotes are normalised; each snippet
(joined by "…" or "...") must have at least MIN_SNIPPET_CHARS letters or digits and must match on
token boundaries, so "120" is not found inside "1200" and "DE" not inside "Delivery".

Value against quote (`value_consistent`): one check per field type, table-driven (VALUE_CHECKS):
places and ports through the alias tables, countries as ISO code, vehicle code or name, dates by
their components, Incoterms by code or synonym, UN numbers by their digits, container types by their
usual spellings, yes/no fields by a keyword, free text by shared words, and numbers under the unit
written next to them (t -> kg for weights only; m / mm -> cm for dimensions only; litres -> cbm).
"""
from __future__ import annotations

import functools
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from quote_desk import config
from quote_desk.schema import FIELDS, Extraction

CONFIRMED, UNCONFIRMED, ABSENT = "confirmed", "unconfirmed", "absent"

MIN_SNIPPET_CHARS = 2  # letters or digits per snippet: "a … e" proves nothing
# Fields whose whole value is one character may quote just that character (a hazard class "9"),
# as a single snippet; the value check still has to pass.
ONE_CHARACTER_FIELDS = {"adr_class"}

VALUE_NOT_IN_QUOTE = "value not found in the quote"
WRONG_SOURCE = "quote found only in another source ({source}), not in the one named"
NO_SOURCE = "the named source is not in this email"


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = text.replace("–", "-").replace("—", "-")
    return " ".join(text.split())


def fold(text: str) -> str:
    """normalise() and strip accents: 'Zürich' and 'Zurich', 'Poznań' and 'Poznan' compare equal."""
    text = unicodedata.normalize("NFKD", normalise(text))
    return "".join(c for c in text if not unicodedata.combining(c)).replace("ß", "ss")


def snippets(quote: str | None) -> list[str]:
    if not quote:
        return []
    return [s.strip() for s in re.split(r"\s*…\s*|\s*\.\.\.\s*", quote) if s.strip()]


def _alnum(text: str) -> int:
    return sum(c.isalnum() for c in text)


def find_token(needle: str, haystack: str) -> bool:
    """`needle` occurs in `haystack` (both normalised) on token boundaries: a needle that starts or ends
    with a letter or digit must not continue a word or number there ("120" is not in "1200" or "8.120")."""
    if not needle:
        return False
    start = 0
    while True:
        i = haystack.find(needle, start)
        if i < 0:
            return False
        j = i + len(needle)
        before, after = haystack[i - 1] if i else "", haystack[j] if j < len(haystack) else ""
        ok = True
        if needle[0].isalnum() and before:
            ok = not before.isalnum()
            if ok and needle[0].isdigit() and before in ".,'" and i >= 2 and haystack[i - 2].isdigit():
                ok = False  # inside a number such as 8.120
        if ok and needle[-1].isalnum() and after:
            ok = not after.isalnum()
            if ok and needle[-1].isdigit() and after in ".,'" and j + 1 < len(haystack) and haystack[j + 1].isdigit():
                ok = False
        if ok:
            return True
        start = i + 1


CELL_PAIR = re.compile(r"\b([A-Z]{1,3}\d+)=(.*?)(?=\s*(?:[,;|…]\s*)?\b[A-Z]{1,3}\d+=|\s*[,;|…]?\s*$)")


def cell_pairs(quote: str) -> list[str]:
    """'E5=120, F5=80 … H12=2112' → ['E5=120', 'F5=80', 'H12=2112'] (Excel quotes only)."""
    return [f"{ref}={val.strip(' ,;|…')}" for ref, val in CELL_PAIR.findall(quote)]


def quote_in(quote: str | None, text: str, min_chars: int = MIN_SNIPPET_CHARS) -> bool:
    """Every snippet of the quote is in the text, on token boundaries, and long enough to mean
    something. Excel quotes (`H12=2112`) are checked cell by cell, so the separator the model puts
    between cells does not matter; each cell value must be exact."""
    parts = snippets(quote)
    if not parts or any(_alnum(p) < min_chars for p in parts):
        return False
    haystack = normalise(text)
    if all(find_token(normalise(p), haystack) for p in parts):
        return True
    pairs = cell_pairs(quote)
    if not pairs:
        return False
    cells = {normalise(c) for line in text.splitlines() for c in line.split(" | ")}
    covered = re.sub(r"[\s,;|…]", "", CELL_PAIR.sub("", quote))
    return not covered and all(normalise(p) in cells for p in pairs)


# --- what can be cited --------------------------------------------------------------------------
_QUOTED_LINE = re.compile(r"^\s*>")
_HISTORY_START = re.compile(
    r"^\s*(?:-{2,}\s*(?:original message|ursprüngliche nachricht|messaggio originale|original nachricht)\s*-{2,}"
    r"|on\s.{3,200}\swrote:"
    r"|am\s.{3,200}\sschrieb.{0,200}:"
    r"|il\s.{3,200}\sha scritto:)\s*$", re.I)
_HEADER_FROM = re.compile(r"^\s*(?:from|von|da|de)\s*:", re.I)
_HEADER_SENT = re.compile(r"^\s*(?:sent|gesendet|inviato|date|datum|data|envoyé)\s*:", re.I)
_HEADER_SUBJECT = re.compile(r"^\s*(?:subject|betreff|oggetto|objet)\s*:", re.I)


def strip_quoted_history(body: str) -> str:
    """The body without quoted reply history: lines starting with ">", and everything from an
    "On ... wrote:" line, an "-----Original Message-----" line, or an Outlook-style header block
    ("From:" with an address, or followed by both a "Sent:"/"Date:" and a "Subject:" line).
    A plain "Von: Hamburg" or "Da: Milano" route line is kept: it is not followed by such a block."""
    lines = (body or "").splitlines()
    out = []
    for i, line in enumerate(lines):
        if _HISTORY_START.match(line):
            break
        if _HEADER_FROM.match(line):
            nxt = lines[i + 1:i + 5]
            has_sent = any(_HEADER_SENT.match(n) for n in nxt)
            has_subject = any(_HEADER_SUBJECT.match(n) for n in nxt)
            if has_sent and ("@" in line or has_subject):
                break
        if _QUOTED_LINE.match(line):
            continue
        out.append(line)
    return "\n".join(out)


_MARKER_LINE = re.compile(r"^(?:--- Attachment .* ---|\[(?:sheet |p\.\d|unreadable: |truncated: |image of ).*\])$")


def citable_text(att) -> str:
    """The attachment's content only: cell lines and page text, without its name or parser markers."""
    sheets, pages = getattr(att, "sheets", None), getattr(att, "pages", None)
    if sheets is None and pages is None:
        return "\n".join(line for line in (att.text or "").splitlines() if not _MARKER_LINE.match(line.strip()))
    out = []
    for rows in (sheets or {}).values():
        for row in rows:
            out.append(" | ".join(f"{c.ref}={c.value}" for c in row))
    for page in pages or []:
        if page.text and not page.scanned:
            out.append(page.text)
    return "\n".join(out)


# Start of a customer reply appended to a reopened request's body (app/pipeline.py, email_dict).
REPLY_MARK = "----- Later reply from the customer"
_REPLY_SPLIT = re.compile(r"(?m)^(?=" + re.escape(REPLY_MARK) + ")")


def _body_text(email: dict) -> str:
    """The body without quoted history. A reopened request's body holds the original message and the
    customer's later replies: each part loses its own quoted history, so history quoted in the original
    does not hide the reply."""
    body = email.get("body", "") or ""
    if not email.get("later_replies"):
        return strip_quoted_history(body)
    return "\n".join(strip_quoted_history(part) for part in _REPLY_SPLIT.split(body))


def source_texts(email: dict, attachments: list) -> dict[str, str]:
    """Searchable texts by source name: 'body' (subject and body without quoted history) and the
    content of each attachment."""
    texts = {"body": f"{email.get('subject', '')}\n{_body_text(email)}"}
    for att in attachments:
        texts[att.name] = citable_text(att)
    return texts


def _source_name(source: str | None, texts: dict[str, str]) -> str | None:
    """'body', or the attachment the source names ('x.xlsx', 'x.xlsx!H12', 'x.pdf p.2'); the longest
    matching name wins, and the rest of the label must be a cell or page reference."""
    if not source:
        return None
    if source.strip().casefold() == "body":
        return "body"
    best = None
    for name in texts:
        if name == "body" or not source.startswith(name):
            continue
        rest = source[len(name):]
        if rest and not re.match(r"^(?:!|\s+p\.?\s*\d|\s*$|\s*,)", rest):
            continue
        if best is None or len(name) > len(best):
            best = name
    return best


def check_field(field: dict, texts: dict[str, str], name: str = "") -> tuple[str, str | None]:
    """Returns (status, source actually matched). See `check_field_reason` for the reason."""
    status, matched, _ = check_field_reason(field, texts, name)
    return status, matched


def check_field_reason(field: dict, texts: dict[str, str], name: str = "") -> tuple[str, str | None, str | None]:
    """(status, matched source, reason when unconfirmed). The quote must be in the named source."""
    if field.get("value") in (None, [], ""):
        return ABSENT, None, None
    quote = field.get("quote")
    min_chars = 1 if name in ONE_CHARACTER_FIELDS and len(snippets(quote)) == 1 else MIN_SNIPPET_CHARS
    named = _source_name(field.get("source"), texts)
    if named and quote_in(quote, texts[named], min_chars):
        return CONFIRMED, named, None
    other = next((n for n, t in texts.items() if n != named and quote_in(quote, t, min_chars)), None)
    if other:
        return UNCONFIRMED, None, WRONG_SOURCE.format(source=other)
    return UNCONFIRMED, None, None if named else (NO_SOURCE if field.get("source") else None)


# --- value against quote -------------------------------------------------------------------------
# The quote check above proves the quoted text exists; it does not prove the value was read from it.
NUMERIC_FIELDS = ("gross_weight_kg", "volume_cbm", "loading_metres", "pieces")
COUNT_FIELDS = ("pieces",)
STRUCTURED_FIELDS = {"dimensions": ("count", "length_cm", "width_cm", "height_cm"), "containers": ("count",)}
_CELL_REF = re.compile(r"\b[A-Z]{1,3}\d+=")
_NUMBER_RUN = re.compile(r"\d[\d.,' ]*")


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


def _decimals(strings) -> set[Decimal]:
    out = set()
    for c in strings:
        try:
            out.add(Decimal(c))
        except InvalidOperation:
            pass
    return out


_UNIT_AFTER = re.compile(r"\s*([^\W\d_]+|m³|m3|dm3|dm³)", re.U)


def quote_numbers_with_units(quote: str | None) -> list[tuple[set[Decimal], str | None, int]]:
    """Each number run of the quote: (its readings, the word written right after it, its position).
    The word is None when the number is followed by nothing or by punctuation."""
    text = _CELL_REF.sub(" ", quote or "")
    out = []
    for m in _NUMBER_RUN.finditer(text):
        run = m.group(0).strip(" .,'")
        candidates = _readings(run)
        for part in re.split(r"[^\d.,]+", run):
            candidates |= _readings(part.strip(".,"))
        after = text[m.start() + len(m.group(0).rstrip()):]
        u = _UNIT_AFTER.match(after)
        unit = u.group(1).casefold() if u else None
        if unit == "to" and re.match(r"\s*to\s+\d", after, re.I):
            unit = "range"  # "8 to 10 pallets": not tonnes
        out.append((_decimals(candidates), unit, m.start()))
    return out


def quote_numbers(quote: str | None) -> set[Decimal]:
    """Every number the quote can be read as (both separator conventions, and each separated part)."""
    return set().union(*(r for r, _, _ in quote_numbers_with_units(quote))) if quote else set()


TONNE_UNITS = {"t", "to", "tons", "ton", "tonnes", "tonne", "tonnen", "tonnellate", "tonnellata", "mt"}
KG_UNITS = {"kg", "kgs", "kilo", "kilos", "kilogram", "kilograms", "kilogramm", "chili"}
LITRE_UNITS = {"l", "ltr", "liter", "litre", "litres", "liters", "litri", "litro", "dm3", "dm³"}
ONE_WORDS = {"one", "a", "an", "single", "ein", "eine", "einen", "einer", "eins", "un", "uno", "una", "un'",
             "einzelne", "singolo", "singola"}

ONE = Decimal(1)


def _factors_for(name: str, unit: str | None, quote: str, position: int) -> tuple[Decimal, ...]:
    """Unit conversions allowed for one number of the quote, from the unit written next to it."""
    if name == "gross_weight_kg":
        if unit in TONNE_UNITS:
            return (Decimal(1000),)
        if unit is None:  # "Weight (t): 8.6": a tonne unit before the number
            before = normalise(quote[:position])
            if re.search(r"(?<![a-z])(?:t|to|tons?|tonnes?|tonnen|tonnellate)(?![a-z])", before):
                return (ONE, Decimal(1000))
        return (ONE,)
    if name == "volume_cbm":
        return (Decimal("0.001"),) if unit in LITRE_UNITS else (ONE,)
    return (ONE,)


def _close(n: Decimal, v: Decimal) -> bool:
    return abs(n - v) <= Decimal("0.0005") * max(ONE, abs(v))


def _has_one_word(quote: str | None) -> bool:
    words = set(re.findall(r"[^\W\d_]+'?", fold(quote or "")))
    return bool(words & ONE_WORDS) or find_token("1", normalise(quote or ""))


def value_in_quote(value, quote: str | None, *, count: bool = False, name: str = "",
                   count_one_free: bool = False) -> bool:
    """The value follows from a number of the quote under the unit written next to that number."""
    try:
        v = Decimal(str(value))
    except InvalidOperation:
        return False
    if count and v == 1 and (count_one_free or _has_one_word(quote)):
        return True
    for readings, unit, pos in quote_numbers_with_units(quote):
        for f in _factors_for(name, unit, quote or "", pos):
            if any(_close(n * f, v) for n in readings):
                return True
    return False


_DIM_UNIT = re.compile(r"\d\s*(mm|cm|m)(?![a-z³])", re.I)


def _dimension_factors(quote: str | None) -> tuple[Decimal, ...]:
    units = {u.casefold() for u in _DIM_UNIT.findall(quote or "")}
    if not units:
        return (ONE, Decimal(100))  # no unit written (e.g. packing-list cells): cm or m
    out = []
    if "cm" in units:
        out.append(ONE)
    if "m" in units:
        out.append(Decimal(100))
    if "mm" in units:
        out.append(Decimal("0.1"))
    return tuple(out)


def _dimensions_ok(value, quote: str | None) -> bool:
    factors = _dimension_factors(quote)
    numbers = quote_numbers(quote)
    for item in value:
        if not isinstance(item, dict):
            return False
        if not value_in_quote(item.get("count"), quote, count=True, count_one_free=True):
            return False
        for k in ("length_cm", "width_cm", "height_cm"):
            try:
                v = Decimal(str(item.get(k)))
            except InvalidOperation:
                return False
            if not any(_close(n * f, v) for n in numbers for f in factors):
                return False
    return True


# Container type spellings (folded text). "40'" alone is a 40GP unless HC/HQ/high cube follows.
_CONTAINER_PATTERNS = {
    "20GP": re.compile(r"(?<!\d)20\s*(?:'|ft|foot|feet|fuss|piedi|er\b|gp|dv|dc|st|box|\s*standard|\s*container|\s*cont)", re.I),
    "40GP": re.compile(r"(?<!\d)40\s*(?:'|ft|foot|feet|fuss|piedi|er\b|gp|dv|dc|st|box|\s*standard|\s*container|\s*cont)"
                       r"(?!\s*'?\s*(?:hc|hq|high|hi\b|h\.c))", re.I),
    "40HC": re.compile(r"(?<!\d)40\s*(?:'|ft|foot|feet|fuss|piedi|er)?\s*(?:hc|hq|high\s*-?\s*cube|hi\s*cube|h\.c\.?)", re.I),
}


def _containers_ok(value, quote: str | None) -> bool:
    q = normalise(quote or "")
    for item in value:
        if not isinstance(item, dict):
            return False
        pattern = _CONTAINER_PATTERNS.get(str(item.get("type")))
        if pattern is None or not pattern.search(q):
            return False
        if not value_in_quote(item.get("count"), quote, count=True, count_one_free=True):
            return False
    return True


# Places: the value, or a spelling that maps to the same place in the alias tables, must be in the quote.
EXTRA_PLACE_ALIASES = {
    "venezia": "Venice", "venedig": "Venice", "napoli": "Naples", "neapel": "Naples", "roma": "Rome", "rom": "Rome",
    "warszawa": "Warsaw", "warschau": "Warsaw", "varsavia": "Warsaw", "krakow": "Krakow", "krakau": "Krakow",
    "cracovia": "Krakow", "gdansk": "Gdansk", "danzig": "Gdansk", "bruxelles": "Brussels", "brussel": "Brussels",
    "brüssel": "Brussels", "bruessel": "Brussels", "bozen": "Bolzano", "meran": "Merano",
    "trient": "Trento", "mantova": "Mantua", "sevilla": "Seville", "lisboa": "Lisbon", "lissabon": "Lisbon",
    "goteborg": "Gothenburg", "den haag": "The Hague", "s-gravenhage": "The Hague", "marsiglia": "Marseille",
    "marseilles": "Marseille", "ginevra": "Geneva", "genf": "Geneva", "geneve": "Geneva", "basilea": "Basel",
    "bale": "Basel", "lussemburgo": "Luxembourg", "luxemburg": "Luxembourg",
    "hcmc": "Ho Chi Minh City", "tp hcm": "Ho Chi Minh City", "tp. hcm": "Ho Chi Minh City",
    "saigon": "Ho Chi Minh City", "francoforte sul meno": "Frankfurt", "frankfurt/main": "Frankfurt",
    "triest": "Trieste", "leghorn": "Livorno",
    "stoccarda": "Stuttgart", "lipsia": "Leipzig", "dresda": "Dresden", "berlino": "Berlin", "brema": "Bremen",
    "annover": "Hanover", "hannover": "Hanover", "magonza": "Mainz", "augusta": "Augsburg", "ratisbona": "Regensburg",
    "friburgo": "Freiburg", "salisburgo": "Salzburg", "zagabria": "Zagreb", "belgrado": "Belgrade",
    "breslavia": "Wroclaw", "danzica": "Gdansk", "l'aia": "The Hague", "nizza": "Nice", "siviglia": "Seville",
    "lisbona": "Lisbon", "berna": "Bern", "lucerna": "Lucerne", "luzern": "Lucerne", "dusseldorf": "Dusseldorf",
    "duesseldorf": "Dusseldorf", "munchen": "Munich", "koln": "Cologne", "nurnberg": "Nuremberg",
}


@functools.lru_cache(maxsize=1)
def _place_groups() -> dict[str, set[str]]:
    """Folded canonical name -> every folded spelling of that place (cities and sea ports)."""
    groups: dict[str, set[str]] = {}
    for alias, canon in {**config.CITY_ALIASES, **EXTRA_PLACE_ALIASES}.items():
        groups.setdefault(fold(canon), {fold(canon)}).add(fold(alias))
    by_code: dict[str, set[str]] = {}
    for alias, code in config.SEA_PORT_ALIASES.items():
        by_code.setdefault(code, {code.casefold()}).add(fold(alias))
    for spellings in by_code.values():
        for s in list(spellings):
            groups.setdefault(s, {s}).update(spellings)
    # merge groups that share a spelling (e.g. 'genoa' as a city and as a port)
    for key, spellings in list(groups.items()):
        for s in list(spellings):
            if s in groups and s != key:
                spellings |= groups[s]
    return groups


def _place_forms(value: str) -> set[str]:
    v = fold(value)
    forms = {v}
    groups = _place_groups()
    for key, spellings in groups.items():
        if v == key or v in spellings:
            forms |= spellings
    return {f for f in forms if f}


def _place_ok(value, quote: str | None) -> bool:
    q = fold(quote or "")
    if any(find_token(f, q) for f in _place_forms(str(value))):
        return True
    # several-word names written slightly differently ("Reggio Emilia" / "Reggio nell'Emilia"):
    # every word of three letters or more must be there
    words = [w for w in re.findall(r"[^\W\d_]+", fold(str(value))) if len(w) >= 3 and w != "city"]
    return len(words) >= 2 and all(find_token(w, q) for w in words)


COUNTRY_NAMES = {  # folded names and adjectives, comma-separated
    "DE": "germany, deutschland, germania, allemagne, german, deutsch", "IT": "italy, italia, italien, italie, italian",
    "NL": "netherlands, holland, niederlande, paesi bassi, olanda, nederland, pays-bas, dutch",
    "CN": "china, cina, chine, chinese", "ES": "spain, spanien, spagna, espana, espagne",
    "FR": "france, frankreich, francia", "AT": "austria, osterreich, oesterreich, autriche",
    "CH": "switzerland, schweiz, svizzera, suisse", "CZ": "czech republic, czechia, tschechien, repubblica ceca",
    "PL": "poland, polen, polonia, pologne", "SI": "slovenia, slowenien, slovenie", "BE": "belgium, belgien, belgio, belgique",
    "VN": "vietnam, viet nam", "HU": "hungary, ungarn, ungheria", "SK": "slovakia, slowakei, slovacchia",
    "HR": "croatia, kroatien, croazia", "DK": "denmark, danemark, danimarca", "SE": "sweden, schweden, svezia",
    "GB": "united kingdom, great britain, england, grossbritannien, regno unito", "LU": "luxembourg, luxemburg, lussemburgo",
    "PT": "portugal, portogallo", "RO": "romania, rumanien", "US": "united states, usa, stati uniti",
    "TR": "turkey, turkei, turchia, turkiye", "IN": "india, indien", "JP": "japan, giappone", "KR": "korea, south korea",
}
VEHICLE_CODES = {"D": "DE", "I": "IT", "A": "AT", "F": "FR", "E": "ES", "B": "BE", "CH": "CH", "NL": "NL",
                 "PL": "PL", "CZ": "CZ", "SLO": "SI", "H": "HU", "SK": "SK", "HR": "HR", "DK": "DK", "S": "SE",
                 "GB": "GB", "L": "LU", "P": "PT", "RO": "RO"}


def _country_ok(value, quote: str | None) -> bool:
    code = str(value).strip().upper()
    q = quote or ""
    if len(code) == 2 and re.search(rf"(?<![A-Za-z]){code}(?![A-Za-z])", q):  # uppercase: "de" is a word
        return True
    if code == "GB" and re.search(r"(?<![A-Za-z])UK(?![A-Za-z])", q):
        return True
    for m in re.finditer(r"(?<![A-Za-z])([A-Z]{1,3})\s?-\s?\d", q):  # D-80331, I-20100
        if VEHICLE_CODES.get(m.group(1)) == code:
            return True
    fq = fold(q)
    names = [n.strip() for n in COUNTRY_NAMES.get(code, "").split(",") if n.strip()]
    return any(find_token(n, fq) for n in names)


INCOTERM_SYNONYMS = {
    "EXW": ["ex works", "ex-works", "exworks", "ab werk", "franco fabbrica", "ex fabbrica", "ex stabilimento"],
    "FCA": ["free carrier", "frei frachtfuhrer", "franco vettore"],
    "FAS": ["free alongside ship", "frei langsseite schiff", "franco lungo bordo"],
    "FOB": ["free on board", "frei an bord", "franco a bordo"],
    "CFR": ["cost and freight", "c&f", "cnf", "c+f", "kosten und fracht", "costo e nolo"],
    "CIF": ["cost insurance and freight", "cost, insurance and freight", "costo, assicurazione e nolo"],
    "CPT": ["carriage paid to", "frachtfrei", "trasporto pagato fino a"],
    "CIP": ["carriage and insurance paid", "frachtfrei versichert", "trasporto e assicurazione pagati"],
    "DAP": ["delivered at place", "geliefert benannter ort", "reso al luogo"],
    "DPU": ["delivered at place unloaded", "geliefert benannter ort entladen", "reso al luogo scaricato"],
    "DDP": ["delivered duty paid", "geliefert verzollt", "reso sdoganato"],
}
INCOTERMS = set(INCOTERM_SYNONYMS)


def incoterm_code(value: str | None) -> str | None:
    """'FOB Ningbo' → 'FOB', 'Ex Works' → 'EXW', 'ab Werk' → 'EXW'; anything else → None."""
    if not value:
        return None
    v = fold(str(value))
    m = re.match(r"([a-z]{3})\b", v)
    if m and m.group(1).upper() in INCOTERMS:
        return m.group(1).upper()
    best = None
    for code, names in INCOTERM_SYNONYMS.items():
        for n in names:
            if v.startswith(fold(n)) and (best is None or len(n) > best[1]):
                best = (code, len(n))
    return best[0] if best else None


def _incoterm_ok(value, quote: str | None) -> bool:
    code = incoterm_code(value)
    if code is None:
        return False
    q = fold(quote or "")
    return find_token(code.casefold(), q) or any(find_token(fold(n), q) for n in INCOTERM_SYNONYMS[code])


_MONTHS = {
    1: "january jan januar janner gennaio genn gen", 2: "february feb februar febbraio febbr",
    3: "march mar marz maerz marzo", 4: "april apr aprile", 5: "may mai maggio magg mag",
    6: "june jun juni giugno giu", 7: "july jul juli luglio lug", 8: "august aug agosto ago",
    9: "september sep sept settembre sett set", 10: "october oct oktober okt ottobre ott",
    11: "november nov novembre", 12: "december dec dezember dez dicembre dic",
}
_MONTH_OF = {w: m for m, names in _MONTHS.items() for w in names.split()}
_WEEKDAYS = {
    0: "monday montag lunedi", 1: "tuesday dienstag martedi", 2: "wednesday mittwoch mercoledi",
    3: "thursday donnerstag giovedi", 4: "friday freitag venerdi", 5: "saturday samstag sonnabend sabato",
    6: "sunday sonntag domenica",
}
_WEEKDAY_OF = {w: d for d, names in _WEEKDAYS.items() for w in names.split()}
_TOMORROW = {"tomorrow", "morgen", "domani"}
_TODAY = {"today", "heute", "oggi"}
_DAY_AFTER = {"ubermorgen", "dopodomani"}


def parse_iso_date(value) -> date | None:
    """A model-provided date string as a date, or None when it is not a valid ISO date."""
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except (TypeError, ValueError):
        return None


def _year_ok(y: str | None, d: date) -> bool:
    if not y:
        return True
    year = int(y)
    return (year + 2000 if year < 100 else year) == d.year


def _date_ok(value, quote: str | None, received: date | None = None) -> bool:
    d = parse_iso_date(value)
    if d is None:
        return False
    q = fold(quote or "")
    if d.isoformat() in q:
        return True
    for m in re.finditer(r"(?<![\d.])(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?(?![\d])", q):
        a, b, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if ((a, b) == (d.day, d.month) or (b, a) == (d.day, d.month)) and _year_ok(y, d):
            return True
    years = {int(y) for y in re.findall(r"(?<!\d)(20\d\d)(?!\d)", q)}
    if years and d.year not in years:
        return False
    for m in re.finditer(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th|\.|°)?\s*(?:of\s+)?([a-z]{3,9})\.?", q):
        if _MONTH_OF.get(m.group(2)) == d.month and int(m.group(1)) == d.day:
            return True
    for m in re.finditer(r"([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?!\d)", q):
        if _MONTH_OF.get(m.group(1)) == d.month and int(m.group(2)) == d.day:
            return True
    if received is not None:  # relative dates, worked out from the received date
        words = set(re.findall(r"[a-z]+", q))
        delta = (d - received).days
        if words & _TODAY and delta == 0 or words & _TOMORROW and delta == 1 or words & _DAY_AFTER and delta == 2:
            return True
        named = {_WEEKDAY_OF[w] for w in words if w in _WEEKDAY_OF}
        if d.weekday() in named and 0 <= delta <= 14:
            return True
    return False


def _un_ok(value, quote: str | None) -> bool:
    m = re.search(r"\d{4}", str(value))
    return bool(m) and bool(re.search(rf"(?<!\d){m.group(0)}(?!\d)", quote or ""))


def _adr_class_ok(value, quote: str | None) -> bool:
    m = re.search(r"\d(?:[.,]\d[a-z]?)?", str(value))
    if not m:
        return False
    major, _, minor = m.group(0).replace(",", ".").partition(".")
    pattern = rf"(?<![\d.,]){major}" + (rf"[.,]{re.escape(minor)}" if minor else r"(?![.,]?\d)")
    return bool(re.search(pattern, quote or ""))


def _keyword_check(pattern: str):
    rx = re.compile(pattern)

    def ok(value, quote: str | None) -> bool:
        return bool(rx.search(fold(quote or "")))
    return ok


DG_KEYWORDS = (r"danger|hazard|hazmat|(?<![a-z])(?:adr|imdg|iata|dgr|dg|un|onu|msds|sds)(?![a-z])|gefahr|pericolos"
               r"|lithium|litio|batter|class|klasse|classe|flammab|entzund|infiammab|corros|aerosol|toxic|giftig"
               r"|tossic|explosiv|esplosiv|sicherheitsdatenblatt|scheda di sicurezza")
TAIL_LIFT_KEYWORDS = r"lift|hebebuhne|hebebuehne|ladebord|ladebuhne|sponda|elevator|hubladebuhne"
PRIVATE_KEYWORDS = r"privat|residen|domicil|home|wohn|casa|abitazione|consumer|endkunde|b2c"
STACK_KEYWORDS = re.compile(r"stack|stapel|sovrappon|impilab|gerbab|empilab|apilab")
# A negation next to the stacking word: "non-stackable", "not stackable", "do not stack", "nicht stapelbar",
# "kein Stapeln", "non sovrapponibile", "non impilabile", "non gerbable".
STACK_NEGATION = re.compile(r"(?<![a-z])(?:non|not|nicht|kein\w*|no|do not|don't|never|nie)[\s-]*(?:\w+[\s-]+)?"
                            r"(?:stack|stapel|sovrappon|impilab|gerbab|empilab|apilab)|unstack")


def _stackable_ok(value, quote: str | None) -> bool:
    """The quote names stacking, and says "not" exactly when the value is False."""
    q = fold(quote or "")
    if not isinstance(value, bool) or not STACK_KEYWORDS.search(q):
        return False
    return bool(STACK_NEGATION.search(q)) is (value is False)


def _free_text_ok(value, quote: str | None) -> bool:
    q = fold(quote or "")
    if _alnum(q) < 3:
        return False
    words = [w for w in re.findall(r"[^\W_]+", fold(str(value))) if len(w) >= 3]
    if not words:
        return find_token(fold(str(value)), q)
    return any(find_token(w, q) for w in words)


def _scalar(check):
    return lambda value, quote, ctx: check(value, quote)


VALUE_CHECKS = {
    "origin_city": _scalar(_place_ok), "destination_city": _scalar(_place_ok),
    "port_of_loading": _scalar(_place_ok), "port_of_discharge": _scalar(_place_ok),
    "origin_country": _scalar(_country_ok), "destination_country": _scalar(_country_ok),
    "pickup_date": lambda value, quote, ctx: _date_ok(value, quote, ctx.get("received")),
    "incoterm": _scalar(_incoterm_ok),
    "un_number": _scalar(_un_ok), "adr_class": _scalar(_adr_class_ok),
    "commodity": _scalar(_free_text_ok),
    "dangerous_goods": _scalar(_keyword_check(DG_KEYWORDS)),
    "tail_lift": _scalar(_keyword_check(TAIL_LIFT_KEYWORDS)),
    "private_address": _scalar(_keyword_check(PRIVATE_KEYWORDS)),
    "stackable": _scalar(_stackable_ok),
    "pieces": lambda value, quote, ctx: value_in_quote(value, quote, count=True, name="pieces"),
    "gross_weight_kg": lambda value, quote, ctx: value_in_quote(value, quote, name="gross_weight_kg"),
    "volume_cbm": lambda value, quote, ctx: value_in_quote(value, quote, name="volume_cbm"),
    "loading_metres": lambda value, quote, ctx: value_in_quote(value, quote, name="loading_metres"),
    "dimensions": lambda value, quote, ctx: isinstance(value, list) and _dimensions_ok(value, quote),
    "containers": lambda value, quote, ctx: isinstance(value, list) and _containers_ok(value, quote),
}


def value_consistent(name: str, field: dict, context: dict | None = None) -> bool:
    """The value follows from its quote under the check for its field type (VALUE_CHECKS)."""
    value, quote = field.get("value"), field.get("quote")
    if value in (None, [], ""):
        return True
    check_value = VALUE_CHECKS.get(name)
    if check_value is None:
        return True
    try:
        return bool(check_value(value, quote, context or {}))
    except (TypeError, ValueError, InvalidOperation):
        return False


def _received(email: dict) -> date | None:
    try:
        return datetime.fromisoformat(str(email.get("received_at"))).date()
    except (TypeError, ValueError):
        return None


# Fields added to the schema after records were stored or recorded (demo/runs): a record without the key
# gets no status for it, so its checks stay exactly as they were (rules read a missing status as not
# confirmed).
LATER_FIELDS = frozenset({"stackable"})


def check(extraction: Extraction | dict, email: dict, attachments: list) -> dict[str, dict]:
    """Status of every field: {field: {status, matched_source}}, plus `reason` when the quote is only
    in another source or the value does not follow from its (existing) quote."""
    data = extraction.model_dump() if isinstance(extraction, Extraction) else extraction
    texts = source_texts(email, attachments)
    context = {"received": _received(email)}
    out = {}
    for name, _ in FIELDS:
        if name in LATER_FIELDS and name not in data:
            continue  # a record made before the field existed: checked as it was then
        field = data.get(name) or {}
        status, matched, reason = check_field_reason(field, texts, name)
        out[name] = {"status": status, "matched_source": matched}
        if reason:
            out[name]["reason"] = reason
        if status == CONFIRMED and not value_consistent(name, field, context):
            out[name] = {"status": UNCONFIRMED, "matched_source": matched, "reason": VALUE_NOT_IN_QUOTE}
    return out

