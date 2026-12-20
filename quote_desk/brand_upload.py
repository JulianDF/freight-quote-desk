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
import time
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

try:  # lock between concurrent saves (POSIX); without it saves are not serialised
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

DEFAULT_KIT_FILE = Path(__file__).resolve().parent.parent / "brand" / "default" / "brand.json"

# --- Limits ------------------------------------------------------------------------
MAX_LOGO_BYTES = 512 * 1024
MAX_LOGO_DIMENSION = 4096          # pixels per side, raster logos
MAX_SVG_ELEMENTS = 5000
MAX_SVG_DEPTH = 40
MAX_SVG_USE = 50                   # <use> elements
MAX_SVG_RENDERED = 20000           # shapes drawn once every <use> is expanded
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
_PLACEHOLDER_RE = re.compile(r"__\w+__")  # the __TOKEN__ form the prompt and page templates substitute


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
    if _PLACEHOLDER_RE.search(value):
        raise BrandKitError("placeholder_not_allowed", f"{name} cannot contain a __TOKEN__ style placeholder.")
    if required and not value:
        raise BrandKitError("missing_text", f"{name} cannot be empty.")
    if len(value) > limit:
        raise BrandKitError("text_too_long", f"{name} is longer than {limit} characters.")
    return value


def _base_kit(base: Mapping | None) -> dict:
    """The kit that missing items fall back to: the default kit, overlaid with `base` (the kit in use)."""
    kit = _default_kit()
    kit["about_note"] = ""   # the demo company's note is not wanted unless it is the kit in use
    if not isinstance(base, Mapping):
        return kit
    for name in TEXT_LIMITS:
        if isinstance(base.get(name), str):
            kit[name] = base[name]
    if isinstance(base.get("signoff"), Mapping):
        kit["signoff"] = {**kit["signoff"], **{k: v for k, v in base["signoff"].items() if isinstance(v, str)}}
    if isinstance(base.get("colors"), Mapping):
        for mode in ("light", "dark"):
            if isinstance(base["colors"].get(mode), Mapping):
                kit["colors"][mode] = {**kit["colors"][mode],
                                       **{k: v for k, v in base["colors"][mode].items() if isinstance(v, str)}}
    return kit


def validate_brand_fields(data: Mapping, base: Mapping | None = None) -> BrandFields:
    """Validate text fields and palette. Items missing from `data` fall back to `base` (the kit in use,
    so a partial update changes only what it names), or to the default kit when no base is given."""
    if not isinstance(data, Mapping):
        raise BrandKitError("invalid_fields", "Brand fields must be an object.")
    default = _base_kit(base)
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
            text[name] = default[name]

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
_BAD_STYLE_RE = re.compile(
    r"url\s*\(|@|expression|javascript:|vbscript:|data:|<|>|\\|/\*|behavior|-moz-binding|image\s*\(|image-set|"
    r"cross-fade|element\s*\(|paint\s*\(|src\s*\(|\bimport\b", re.IGNORECASE)
_FUNC_CALL_RE = re.compile(r"([A-Za-z][A-Za-z0-9-]*)\s*\(")
_VALUE_FUNCTIONS = {"rgb", "rgba", "hsl", "hsla", "matrix", "translate", "scale", "rotate", "skewx", "skewy"}
_STYLE_VALUE_RE = re.compile(r"[A-Za-z0-9#%.,\s()+/'\"-]*")


def _functions_ok(value: str) -> bool:
    return all(name.casefold() in _VALUE_FUNCTIONS for name in _FUNC_CALL_RE.findall(value))


def _style_ok(value: str) -> bool:
    """A style attribute is kept only when every declaration is an allow-listed presentation property with
    a plain value (keywords, numbers, colours): no url(), image-set(), @rules, expression() or the like."""
    if _BAD_STYLE_RE.search(value):
        return False
    for declaration in value.split(";"):
        if not declaration.strip():
            continue
        prop, sep, val = declaration.partition(":")
        if not sep or prop.strip() not in _PRESENTATION:
            return False
        if not _STYLE_VALUE_RE.fullmatch(val) or not _functions_ok(val):
            return False
    return True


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
            if not _style_ok(value):
                continue
        elif name in _URL_ATTRS and "url(" in value.lower():
            if not _LOCAL_URL_RE.fullmatch(value):
                continue
        elif _BAD_VALUE_RE.search(value) or not _functions_ok(value):
            continue
        out[key] = value
    return out


def _parse_svg(content) -> ET.Element:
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
    return root


def _check_element_count(root: ET.Element) -> None:
    count = uses = 0
    for node in root.iter():
        count += 1
        if count > MAX_SVG_ELEMENTS:
            raise BrandKitError("svg_too_complex", "The SVG has too many elements.")
        if _local_name(node.tag)[1] == "use":
            uses += 1
            if uses > MAX_SVG_USE:
                raise BrandKitError("svg_too_complex", "The SVG has too many <use> references.")


def _rebuild(node: ET.Element, depth: int, kept_ids: set[str]) -> ET.Element | None:
    """Copy `node` and its children, keeping only allow-listed elements, attributes and text."""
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
        built = _rebuild(child, depth + 1, kept_ids)
        if built is not None:
            new.append(built)
            if name in _TEXT_ELEMENTS and child.tail and child.tail.strip() \
                    and not _BAD_VALUE_RE.search(child.tail):
                built.tail = child.tail
    return new


def _href(node: ET.Element) -> str | None:
    return node.attrib.get("href") or node.attrib.get(f"{{{XLINK_NS}}}href")


def _prune_references(node: ET.Element, kept_ids: set[str]) -> None:
    """Drop `<use>` and `url(#id)` references to ids that do not exist in the cleaned file."""
    for child in list(node):
        if _local_name(child.tag)[1] == "use":
            ref = _href(child)
            if not ref or ref[1:] not in kept_ids:
                node.remove(child)
                continue
        _prune_references(child, kept_ids)
    for key in [k for k in node.attrib if k in _URL_ATTRS]:
        match = _LOCAL_URL_RE.fullmatch(node.attrib[key])
        if match and match.group(1) not in kept_ids:
            del node.attrib[key]


def _check_expansion(root: ET.Element) -> None:
    """A `<use>` draws its target again, so nested uses multiply (101 nested pairs draw 2^101 shapes).
    Count what would be drawn, with a cap, and refuse reference loops."""
    by_id: dict[str, ET.Element] = {}
    for node in root.iter():
        node_id = node.attrib.get("id")
        if node_id and node_id not in by_id:
            by_id[node_id] = node
    weights: dict[int, int] = {}
    active: set[int] = set()

    def weight(node: ET.Element) -> int:
        key = id(node)
        if key in weights:
            return weights[key]
        if key in active:
            raise BrandKitError("svg_too_complex", "The SVG has a <use> that refers to itself.")
        active.add(key)
        total = 1 + sum(weight(child) for child in node)
        if _local_name(node.tag)[1] == "use":
            target = by_id.get((_href(node) or "#")[1:])
            if target is not None:
                total += weight(target)
        active.discard(key)
        if total > MAX_SVG_RENDERED:
            raise BrandKitError("svg_too_complex", "The SVG would draw too many shapes (nested <use>).")
        weights[key] = total
        return total

    weight(root)


_HIDDEN_CONTAINERS = ("defs", "symbol", "clipPath", "mask", "linearGradient", "radialGradient")


def _drawable_shapes(node: ET.Element, hidden: bool = False) -> int:
    total = 0
    for child in node:
        name = _local_name(child.tag)[1]
        child_hidden = hidden or name in _HIDDEN_CONTAINERS
        if not child_hidden and name in _SHAPES:
            if name in ("text", "tspan"):
                total += 1 if (child.text or "").strip() or len(child) else 0
            else:
                total += 1
        total += _drawable_shapes(child, child_hidden)
    return total


def sanitise_svg(content: bytes) -> bytes:
    """Parse safely, rebuild from an allow-list and return re-serialised XML. Raises BrandKitError."""
    root = _parse_svg(content)
    _check_element_count(root)
    kept_ids: set[str] = set()
    new_root = _rebuild(root, 0, kept_ids)
    assert new_root is not None
    _prune_references(new_root, kept_ids)
    _check_expansion(new_root)
    if _drawable_shapes(new_root) == 0:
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
_POLYGLOT_RE = re.compile(
    rb"<\s*(?:script|svg|html|iframe|object|embed|style|body|link|meta|form|math|base\b)|<!--|<!doctype|<\?(?:xml|php)",
    re.IGNORECASE)
_PNG_DEPTHS = {0: {1, 2, 4, 8, 16}, 2: {8, 16}, 3: {1, 2, 4, 8}, 4: {8, 16}, 6: {8, 16}}  # colour type -> bit depths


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
    if len(c) < 33 or c[12:16] != b"IHDR" or struct.unpack(">I", c[8:12])[0] != 13:
        raise BrandKitError("invalid_image", "The PNG file is damaged.")
    if zlib.crc32(c[12:29]) != struct.unpack(">I", c[29:33])[0]:
        raise BrandKitError("invalid_image", "The PNG header is damaged.")
    width, height, depth, colour, compression, filtering, interlace = struct.unpack(">IIBBBBB", c[16:29])
    if depth not in _PNG_DEPTHS.get(colour, set()) or compression != 0 or filtering != 0 or interlace not in (0, 1):
        raise BrandKitError("invalid_image", "The PNG header is not valid.")
    end = c.rfind(b"IEND")
    if end == -1 or len(c) != end + 8:
        raise BrandKitError("invalid_image", "The PNG file is damaged or has extra data.")
    return width, height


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
    try:
        riff = struct.unpack("<I", c[4:8])[0]
        chunk_size = struct.unpack("<I", c[16:20])[0]
        if riff + 8 != len(c) or chunk_size + 20 > len(c):
            raise BrandKitError("invalid_image", "The WebP file is truncated or damaged.")
        chunk = c[12:16]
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
_LOGO_NAME_RE = re.compile(r"logo-[0-9a-f]{16}\.(png|jpg|webp|svg)")
LOCK_WAIT_SECONDS = 10.0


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
        loaded = json.loads((target / "brand.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


@contextmanager
def _save_lock(target: Path):
    """One save or reset at a time per kit folder (the lock file sits beside the folder, not in it)."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle = open(target.parent / f".{target.name}.lock", "a+")
    except OSError:
        raise BrandKitError("save_failed", "The brand kit could not be saved (folder not writable).") from None
    try:
        if fcntl is not None:
            deadline = time.monotonic() + LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise BrandKitError("save_busy", "Another save is in progress. Try again in a moment.") from None
                    time.sleep(0.05)
        yield
    finally:
        handle.close()  # closing releases the lock


def _remove_orphans(parent: Path) -> None:
    """Directories left behind by an interrupted save of an older version (`.brand-new-*`, `.brand-old-*`)."""
    for prefix in (".brand-new-", ".brand-old-"):
        for leftover in parent.glob(prefix + "*"):
            if leftover.is_dir() and not leftover.is_symlink():
                shutil.rmtree(leftover, ignore_errors=True)


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _publish(target: Path, document: dict, logo_files: Mapping[str, bytes]) -> None:
    """Make `document` the kit in `target`. The folder is never swapped out: new logo files (their names
    are content hashes, so adding one changes nothing that is shown) are written first, then brand.json is
    replaced in one atomic step, then logos no longer referenced are deleted. A reader therefore always
    sees a complete kit, and a failure before the last step leaves the previous kit as it was."""
    try:
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(target, 0o755)
        for name, content in logo_files.items():
            dest = target / name
            if not dest.is_file() or dest.read_bytes() != content:
                _write_atomic(dest, content)
        _write_atomic(target / "brand.json", (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        referenced = set(logo_files)
        for path in target.iterdir():
            if _LOGO_NAME_RE.fullmatch(path.name) and path.name not in referenced and path.is_file():
                path.unlink(missing_ok=True)
    except OSError:
        raise BrandKitError("save_failed", "The brand kit could not be saved completely. Reload the page to see the kit in use.") from None


def _chosen_logos(target: Path, logos: dict, existing: dict) -> dict[str, tuple[str, bytes]]:
    """slot -> (file name, content): the new logos, plus the existing logo of every slot not mentioned."""
    old_logo = existing.get("logo") if isinstance(existing.get("logo"), dict) else {}
    chosen: dict[str, tuple[str, bytes]] = {}
    for slot in LOGO_SLOTS:
        if slot in logos:
            logo = logos[slot]
            if logo is not None:
                chosen[slot] = (logo.filename, logo.content)
            continue
        name = old_logo.get(slot)
        old_file = target / name if isinstance(name, str) and _LOGO_NAME_RE.fullmatch(name) else None
        if old_file is not None and old_file.is_file() and not old_file.is_symlink():
            chosen[slot] = (name, old_file.read_bytes())
    return chosen


def save_brand_kit(target_dir, fields: BrandFields, logos: Mapping[str, SanitisedLogo | None] | None = None) -> Path:
    """Write brand.json and logo files into ``target_dir`` and return the brand.json path.

    ``logos`` maps a slot ("light", "dark") to a SanitisedLogo, or to None to remove that logo.
    Slots not mentioned keep the logo of the kit already in ``target_dir``. Saves are serialised with a
    lock and brand.json is replaced atomically, so the kit is never missing or half written. Any failure
    is a BrandKitError and leaves the previous kit in place.
    """
    target = _safe_target(target_dir)
    logos = dict(logos or {})
    for slot, logo in logos.items():
        if slot not in LOGO_SLOTS:
            raise BrandKitError("unknown_logo_slot", "Logo slot must be 'light' or 'dark'.")
        if logo is not None and (not isinstance(logo, SanitisedLogo) or not _LOGO_NAME_RE.fullmatch(logo.filename)):
            raise BrandKitError("invalid_logo", "Logo was not validated.")
    with _save_lock(target):
        _remove_orphans(target.parent)
        chosen = _chosen_logos(target, logos, _read_existing(target))
        document = fields.to_dict()
        document["logo"] = {slot: chosen[slot][0] for slot in LOGO_SLOTS if slot in chosen} or None
        _publish(target, document, dict(chosen.values()))
    return target / "brand.json"


def reset_brand_kit(target_dir) -> Path:
    """Replace the kit in ``target_dir`` by a copy of the default kit (no uploaded logos)."""
    target = _safe_target(target_dir)
    default = _default_kit()
    with _save_lock(target):
        _remove_orphans(target.parent)
        _publish(target, default, {})
    return target / "brand.json"
