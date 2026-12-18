"""Brand kit upload logic: validation of text and palette, logo checks, SVG sanitising, atomic save.

Framework free. The web layer calls validate_brand_fields(), validate_logo() and save_brand_kit()
and turns BrandKitError into an HTTP 400 using ``error.code`` and ``error.message`` (both safe to show).

A saved kit is a directory holding brand.json (the format quote_desk.brand reads) and logo files whose
names are generated here. See docs/brand-kit.md.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

DEFAULT_KIT_FILE = Path(__file__).resolve().parent.parent / "brand" / "default" / "brand.json"

# --- Limits ------------------------------------------------------------------------
MAX_LOGO_BYTES = 512 * 1024
MAX_LOGO_DIMENSION = 4096          # pixels per side, raster logos
MAX_SVG_ELEMENTS = 5000
MAX_SVG_DEPTH = 40
MAX_ATTR_LENGTH = 20000            # path data can be long
LOGO_SLOTS = ("light", "dark")
TEXT_LIMITS = {
    "company_name": 80, "short_name": 40, "product_name": 60,
    "business_description": 160, "about_note": 500,
}
SIGNOFF_LIMIT = 120
SIGNOFF_LANGS = ("en", "de", "it")
MAX_COLOR_LENGTH = 64


class BrandKitError(Exception):
    """A rejected upload. ``message`` is safe to show to the admin; ``code`` is stable for the UI."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --- Default kit ---------------------------------------------------------------------
def _default_kit() -> dict:
    return json.loads(DEFAULT_KIT_FILE.read_text(encoding="utf-8"))


def palette_variables() -> dict[str, tuple[str, ...]]:
    """Known CSS variable names per mode, taken from the default kit."""
    colors = _default_kit()["colors"]
    return {mode: tuple(colors[mode]) for mode in ("light", "dark")}


# --- Text and palette ------------------------------------------------------------------
@dataclass(frozen=True)
class BrandFields:
    company_name: str
    short_name: str
    product_name: str
    business_description: str
    about_note: str
    signoff: dict[str, str]
    colors: dict[str, dict[str, str]]

    def to_dict(self) -> dict:
        return {
            "company_name": self.company_name, "short_name": self.short_name,
            "product_name": self.product_name, "business_description": self.business_description,
            "about_note": self.about_note, "signoff": dict(self.signoff),
            "colors": {m: dict(v) for m, v in self.colors.items()},
        }


_NUM = r"(?:\d{1,4}(?:\.\d{1,6})?|\.\d{1,6})"
_ARG = rf"[-+]?{_NUM}(?:%|deg)?"
_HEX_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_FUNC_RE = re.compile(rf"(?:rgb|rgba|hsl|hsla)\(\s*{_ARG}(?:\s*[,\s]\s*{_ARG}){{2}}(?:\s*[,/]\s*{_ARG})?\s*\)",
                      re.IGNORECASE)
_ENTITY_RE = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")


def _is_colour(value: str) -> bool:
    return bool(_HEX_RE.fullmatch(value) or _FUNC_RE.fullmatch(value))


def _clean_text(name: str, value, limit: int, *, required: bool, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise BrandKitError("invalid_text", f"{name} must be text.")
    value = unicodedata.normalize("NFC", value)
    out = []
    for ch in value:
        cat = unicodedata.category(ch)
        if ch == "\n" and multiline:
            out.append(ch)
        elif ch in "\t\r\n" or cat in ("Zl", "Zp"):
            out.append(" ")
        elif cat in ("Cc", "Cf", "Cs", "Co", "Cn"):
            continue          # control, format (zero width, bidi overrides), surrogate, private, unassigned
        else:
            out.append(ch)
    value = "".join(out).strip()
    if "<" in value or ">" in value or _ENTITY_RE.search(value):
        raise BrandKitError("html_not_allowed", f"{name} must be plain text without HTML.")
    if required and not value:
        raise BrandKitError("missing_text", f"{name} cannot be empty.")
    if len(value) > limit:
        raise BrandKitError("text_too_long", f"{name} is longer than {limit} characters.")
    return value


def validate_brand_fields(data: Mapping) -> BrandFields:
    """Validate text fields and palette. Missing items fall back to the default kit."""
    if not isinstance(data, Mapping):
        raise BrandKitError("invalid_fields", "Brand fields must be an object.")
    default = _default_kit()
    allowed = set(TEXT_LIMITS) | {"signoff", "colors"}
    unknown = sorted(str(k) for k in data if k not in allowed)
    if unknown:
        raise BrandKitError("unknown_field", f"Unknown field: {unknown[0][:40]}.")

    text = {}
    for name, limit in TEXT_LIMITS.items():
        if name in data and data[name] is not None:
            text[name] = _clean_text(name, data[name], limit, required=name != "about_note",
                                     multiline=name == "about_note")
        else:
            text[name] = "" if name == "about_note" else default[name]

    signoff = dict(default["signoff"])
    given = data.get("signoff")
    if given is not None:
        if not isinstance(given, Mapping):
            raise BrandKitError("invalid_text", "signoff must be an object with language keys.")
        for lang, value in given.items():
            if lang not in SIGNOFF_LANGS:
                raise BrandKitError("unknown_field", f"Unknown sign-off language: {str(lang)[:10]}.")
            signoff[lang] = _clean_text(f"signoff.{lang}", value, SIGNOFF_LIMIT, required=True)

    variables = palette_variables()
    colors = {m: dict(default["colors"][m]) for m in variables}
    given_colors = data.get("colors")
    if given_colors is not None:
        if not isinstance(given_colors, Mapping):
            raise BrandKitError("invalid_colour", "colors must be an object with light and dark.")
        for mode, palette in given_colors.items():
            if mode not in variables:
                raise BrandKitError("unknown_field", f"Unknown palette mode: {str(mode)[:10]}.")
            if not isinstance(palette, Mapping):
                raise BrandKitError("invalid_colour", f"colors.{mode} must be an object.")
            for var, value in palette.items():
                if var not in variables[mode]:
                    raise BrandKitError("unknown_color_variable",
                                        f"Unknown colour variable: {str(var)[:40]}.")
                if not isinstance(value, str) or len(value) > MAX_COLOR_LENGTH:
                    raise BrandKitError("invalid_colour", f"Invalid colour for {var}.")
                value = value.strip()
                if not _is_colour(value):
                    raise BrandKitError(
                        "invalid_colour",
                        f"Invalid colour for {var}. Use #rgb, #rrggbb, #rrggbbaa, rgb(), rgba(), hsl() or hsla().")
                colors[mode][var] = value
    return BrandFields(signoff=signoff, colors=colors, **text)


# --- SVG ---------------------------------------------------------------------------------
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"

_SHAPES = {"path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "tspan", "use"}
_ELEMENTS = _SHAPES | {"svg", "g", "defs", "title", "desc", "linearGradient", "radialGradient", "stop",
                       "clipPath", "mask", "symbol"}
_TEXT_ELEMENTS = {"text", "tspan", "title", "desc"}
_PRESENTATION = {
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin",
    "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset", "stroke-opacity", "opacity",
    "clip-path", "clip-rule", "mask", "color", "display", "visibility", "stop-color", "stop-opacity",
    "font-family", "font-size", "font-weight", "font-style", "text-anchor", "dominant-baseline",
    "letter-spacing", "text-decoration",
}
_GEOMETRY = {
    "x", "y", "width", "height", "cx", "cy", "r", "rx", "ry", "x1", "y1", "x2", "y2", "d", "points",
    "viewBox", "preserveAspectRatio", "transform", "offset", "dx", "dy", "fx", "fy", "gradientUnits",
    "gradientTransform", "spreadMethod", "clipPathUnits", "maskUnits", "maskContentUnits", "pathLength",
    "refX", "refY", "id", "version", "style", "xml:space",
}
_ALLOWED_ATTRS = _PRESENTATION | _GEOMETRY | {"href", "xlink:href"}
_URL_ATTRS = {"fill", "stroke", "clip-path", "mask"}
_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]{0,63}")
_LOCAL_URL_RE = re.compile(r"url\(\s*['\"]?#([A-Za-z_][A-Za-z0-9_.:-]{0,63})['\"]?\s*\)")
_BAD_VALUE_RE = re.compile(r"javascript:|vbscript:|data:|expression\s*\(|@import|<|>|\\|/\*|&", re.IGNORECASE)
_BAD_STYLE_RE = re.compile(r"url\s*\(|@import|expression|javascript:|vbscript:|data:|<|>|\\|/\*|behavior|-moz-binding",
                           re.IGNORECASE)


def _local_name(tag: str) -> tuple[str, str]:
    if tag.startswith("{"):
        ns, _, name = tag[1:].partition("}")
        return ns, name
    return "", tag


def _clean_attrs(el_name: str, attrs: Mapping[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in attrs.items():
        ns, name = _local_name(key)
        if ns == XLINK_NS:
            name = f"xlink:{name}"
        elif ns == XML_NS:
            name = f"xml:{name}"
        elif ns:
            continue
        if name.lower().startswith("on") or name not in _ALLOWED_ATTRS:
            continue
        if len(value) > MAX_ATTR_LENGTH:
            continue
        value = value.strip()
        if name in ("href", "xlink:href"):
            # Only in-document fragments, and only where a reference means something.
            if el_name not in ("use", "linearGradient", "radialGradient") or not value.startswith("#") \
                    or not _ID_RE.fullmatch(value[1:]):
                continue
        elif name == "id":
            if not _ID_RE.fullmatch(value):
                continue
        elif name == "style":
            if _BAD_STYLE_RE.search(value):
                continue
        elif name in _URL_ATTRS and "url(" in value.lower():
            if not _LOCAL_URL_RE.fullmatch(value):
                continue
        elif _BAD_VALUE_RE.search(value):
            continue
        out[key] = value
    return out


def sanitise_svg(content: bytes) -> bytes:
    """Parse safely, rebuild from an allow-list and return re-serialised XML. Raises BrandKitError."""
    if not isinstance(content, (bytes, bytearray)):
        raise BrandKitError("invalid_svg", "The SVG could not be read.")
    try:
        root = DET.fromstring(bytes(content), forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException:
        raise BrandKitError("svg_forbidden_xml", "The SVG uses a DTD or entities, which are not allowed.") from None
    except (ET.ParseError, ValueError, UnicodeError):
        raise BrandKitError("invalid_svg", "The SVG could not be read as valid XML.") from None
    except RecursionError:
        raise BrandKitError("svg_too_complex", "The SVG is nested too deeply.") from None

    if root.tag != f"{{{SVG_NS}}}svg":
        raise BrandKitError("invalid_svg", "The file is not an SVG image.")

    count = 0
    for node in root.iter():
        count += 1
        if count > MAX_SVG_ELEMENTS:
            raise BrandKitError("svg_too_complex", "The SVG has too many elements.")

    kept_ids: set[str] = set()

    def rebuild(node: ET.Element, depth: int) -> ET.Element | None:
        if depth > MAX_SVG_DEPTH:
            raise BrandKitError("svg_too_complex", "The SVG is nested too deeply.")
        ns, name = _local_name(node.tag)
        if ns != SVG_NS or name not in _ELEMENTS:
            return None                       # element and everything inside it is dropped
        attrs = _clean_attrs(name, node.attrib)
        new = ET.Element(f"{{{SVG_NS}}}{name}", attrs)
        if "id" in attrs:
            kept_ids.add(attrs["id"])
        if name in _TEXT_ELEMENTS and node.text and node.text.strip():
            if not _BAD_VALUE_RE.search(node.text):
                new.text = node.text
        for child in node:
            built = rebuild(child, depth + 1)
            if built is not None:
                new.append(built)
                if name in _TEXT_ELEMENTS and child.tail and child.tail.strip() \
                        and not _BAD_VALUE_RE.search(child.tail):
                    built.tail = child.tail
        return new

    new_root = rebuild(root, 0)
    assert new_root is not None

    # Second pass: drop references to ids that do not exist; count what is actually drawn.
    def prune(node: ET.Element, in_defs: bool) -> None:
        for child in list(node):
            name = _local_name(child.tag)[1]
            if name == "use":
                ref = child.attrib.get("href") or child.attrib.get(f"{{{XLINK_NS}}}href")
                if not ref or ref[1:] not in kept_ids:
                    node.remove(child)
                    continue
            prune(child, in_defs or name in ("defs", "symbol", "clipPath", "mask"))
        for key in [k for k in node.attrib if k in _URL_ATTRS]:
            match = _LOCAL_URL_RE.fullmatch(node.attrib[key])
            if match and match.group(1) not in kept_ids:
                del node.attrib[key]

    prune(new_root, False)

    def visible_shapes(node: ET.Element, hidden: bool) -> int:
        total = 0
        for child in node:
            name = _local_name(child.tag)[1]
            child_hidden = hidden or name in ("defs", "symbol", "clipPath", "mask", "linearGradient", "radialGradient")
            if not child_hidden and name in _SHAPES:
                if name in ("text", "tspan"):
                    total += 1 if (child.text or "").strip() or len(child) else 0
                else:
                    total += 1
            total += visible_shapes(child, child_hidden)
        return total

    if visible_shapes(new_root, False) == 0:
        raise BrandKitError("svg_empty", "Nothing drawable remained after the SVG was cleaned.")

    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    ET.register_namespace("xml", XML_NS)
    return ET.tostring(new_root, encoding="utf-8", xml_declaration=True)


# --- Logos ----------------------------------------------------------------------------------
@dataclass(frozen=True)
class SanitisedLogo:
    filename: str            # generated, safe to join under the kit directory
    content_type: str
    content: bytes           # for SVG, the sanitised bytes
    width: int | None        # None for SVG
    height: int | None
    sha256: str


_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/svg+xml": ".svg"}
_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/svg": "image/svg+xml"}
_NEUTRAL_DECLARED = {"", "application/octet-stream", "binary/octet-stream"}
_POLYGLOT_RE = re.compile(rb"<\s*(?:script|svg|html|iframe|\?php)", re.IGNORECASE)


def _sniff(content: bytes) -> str | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    head = content[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"<") and b"<svg" in content[:65536].lower():
        return "image/svg+xml"
    return None


def _png_size(c: bytes) -> tuple[int, int]:
    if len(c) < 33 or c[12:16] != b"IHDR":
        raise BrandKitError("invalid_image", "The PNG file is damaged.")
    end = c.rfind(b"IEND")
    if end == -1 or len(c) != end + 8:
        raise BrandKitError("invalid_image", "The PNG file is damaged or has extra data.")
    return struct.unpack(">II", c[16:24])


def _jpeg_size(c: bytes) -> tuple[int, int]:
    i, n = 2, len(c)
    while i + 4 <= n:
        if c[i] != 0xFF:
            i += 1
            continue
        marker = c[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xD9:
            break
        seglen = struct.unpack(">H", c[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 9 > n:
                break
            h, w = struct.unpack(">HH", c[i + 5:i + 9])
            return w, h
        i += 2 + seglen
    raise BrandKitError("invalid_image", "The JPEG file is damaged.")


def _webp_size(c: bytes) -> tuple[int, int]:
    chunk = c[12:16]
    try:
        if chunk == b"VP8X":
            w = int.from_bytes(c[24:27], "little") + 1
            h = int.from_bytes(c[27:30], "little") + 1
            return w, h
        if chunk == b"VP8 ":
            if c[23:26] != b"\x9d\x01\x2a":
                raise ValueError
            w, h = struct.unpack("<HH", c[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L":
            if c[20] != 0x2F:
                raise ValueError
            bits = int.from_bytes(c[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    except (ValueError, IndexError, struct.error):
        pass
    raise BrandKitError("invalid_image", "The WebP file is damaged.")


def validate_logo(filename: str | None, content: bytes, declared_type: str | None = None, *,
                  max_bytes: int = MAX_LOGO_BYTES, max_dimension: int = MAX_LOGO_DIMENSION) -> SanitisedLogo:
    """Check one uploaded logo. The type comes from the bytes. The uploaded name is never used."""
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise BrandKitError("empty_file", "The file is empty.")
    content = bytes(content)
    if len(content) > max_bytes:
        raise BrandKitError("file_too_large", f"The file is larger than {max_bytes // 1024} KB.")
    if filename is not None and ("\x00" in filename or len(filename) > 255):
        raise BrandKitError("invalid_filename", "The file name is not valid.")

    kind = _sniff(content)
    if kind is None:
        raise BrandKitError("unsupported_type", "Only PNG, JPEG, WebP and SVG logos are accepted.")
    declared = (declared_type or "").split(";")[0].strip().lower()
    declared = _ALIASES.get(declared, declared)
    if declared not in _NEUTRAL_DECLARED and declared != kind:
        raise BrandKitError("type_mismatch", "The file content does not match its declared type.")

    width = height = None
    if kind == "image/svg+xml":
        content = sanitise_svg(content)
    else:
        if _POLYGLOT_RE.search(content):
            raise BrandKitError("invalid_image", "The image contains embedded markup and was rejected.")
        width, height = {"image/png": _png_size, "image/jpeg": _jpeg_size, "image/webp": _webp_size}[kind](content)
        if not (1 <= width <= max_dimension and 1 <= height <= max_dimension):
            raise BrandKitError("dimensions_too_large",
                                f"Images must be between 1 and {max_dimension} pixels on each side.")
    digest = hashlib.sha256(content).hexdigest()
    return SanitisedLogo(filename=f"logo-{digest[:16]}{_EXT[kind]}", content_type=kind, content=content,
                         width=width, height=height, sha256=digest)


# --- Saving ------------------------------------------------------------------------------------
def _safe_target(target_dir) -> Path:
    target = Path(target_dir)
    if target.is_symlink():
        raise BrandKitError("invalid_target", "The brand kit folder is not valid.")
    target = target.resolve()
    if target == DEFAULT_KIT_FILE.parent.resolve():
        raise BrandKitError("default_kit_protected", "The built-in default kit cannot be overwritten.")
    return target


def _read_existing(target: Path) -> dict:
    try:
        return json.loads((target / "brand.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _install(target: Path, populate) -> None:
    """Build the kit in a sibling temp directory, then swap it in. The old kit survives any failure."""
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".brand-new-", dir=parent))
    backup = parent / f".brand-old-{os.getpid()}-{tmp.name[-8:]}"
    try:
        populate(tmp)
        os.chmod(tmp, 0o755)
        had_old = target.exists()
        if had_old:
            os.replace(target, backup)
        try:
            os.replace(tmp, target)
        except OSError:
            if had_old:
                os.replace(backup, target)
            raise
        if had_old:
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def save_brand_kit(target_dir, fields: BrandFields, logos: Mapping[str, SanitisedLogo | None] | None = None) -> Path:
    """Write brand.json and logo files into ``target_dir`` atomically and return the brand.json path.

    ``logos`` maps a slot ("light", "dark") to a SanitisedLogo, or to None to remove that logo.
    Slots not mentioned keep the logo of the kit already in ``target_dir``.
    """
    target = _safe_target(target_dir)
    logos = dict(logos or {})
    for slot in logos:
        if slot not in LOGO_SLOTS:
            raise BrandKitError("unknown_logo_slot", "Logo slot must be 'light' or 'dark'.")
    existing = _read_existing(target)
    old_logo = existing.get("logo") if isinstance(existing.get("logo"), dict) else {}

    chosen: dict[str, tuple[str, bytes | None]] = {}      # slot -> (filename, content or None to copy)
    for slot in LOGO_SLOTS:
        if slot in logos:
            logo = logos[slot]
            if logo is not None:
                if not isinstance(logo, SanitisedLogo) or not re.fullmatch(r"logo-[0-9a-f]{16}\.(png|jpg|webp|svg)",
                                                                             logo.filename):
                    raise BrandKitError("invalid_logo", "Logo was not validated.")
                chosen[slot] = (logo.filename, logo.content)
        else:
            name = old_logo.get(slot)
            old_file = target / name if isinstance(name, str) and re.fullmatch(
                r"logo-[0-9a-f]{16}\.(png|jpg|webp|svg)", name) else None
            if old_file is not None and old_file.is_file() and not old_file.is_symlink():
                chosen[slot] = (name, old_file.read_bytes())

    document = fields.to_dict()
    document["logo"] = {slot: chosen[slot][0] for slot in LOGO_SLOTS if slot in chosen} or None

    def populate(tmp: Path) -> None:
        for name, content in chosen.values():
            dest = (tmp / name).resolve()
            if dest.parent != tmp.resolve():
                raise BrandKitError("invalid_logo", "Logo file name is not valid.")
            dest.write_bytes(content)
        (tmp / "brand.json").write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _install(target, populate)
    return target / "brand.json"


def reset_brand_kit(target_dir) -> Path:
    """Replace the kit in ``target_dir`` by a copy of the default kit (no uploaded logos)."""
    target = _safe_target(target_dir)
    default = _default_kit()

    def populate(tmp: Path) -> None:
        (tmp / "brand.json").write_text(json.dumps(default, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _install(target, populate)
    return target / "brand.json"
