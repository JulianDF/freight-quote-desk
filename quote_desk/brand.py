"""Brand kit loader: company name, sign-offs and colour palette come from brand.json, never from code.

The kit directory is the kit saved on the Branding screen (config.BRAND_SAVED_DIR, set by the server
to <data folder>/brand) when it holds a brand.json, otherwise QUOTE_DESK_BRAND_DIR (default:
brand/default/ in the repository). Missing keys fall back to neutral built-in values, so a partial
kit still renders. The kit is re-read when its brand.json changes, so a save shows without a restart.
"""
from __future__ import annotations

import html
import json
import re

from quote_desk import config

_NEUTRAL = {
    "company_name": "Your company",
    "short_name": "Your company",
    "product_name": "Quote Desk",
    "business_description": "a freight forwarder",
    "about_note": "",
    "signoff": {"en": "Your company · Sales desk", "de": "Your company · Vertrieb",
                "it": "Your company · Ufficio commerciale"},
    "logo": None,
    "colors": {"light": {}, "dark": {}},
}


_CACHE: dict[str, tuple[tuple, dict]] = {}


def _signature(path) -> tuple:
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), None, None)


def kit_dir():
    """The folder of the kit in use: the saved kit if there is one, else the configured kit."""
    saved = config.BRAND_SAVED_DIR
    if saved is not None and (saved / "brand.json").is_file():
        return saved
    return config.BRAND_DIR


def get() -> dict:
    """The current kit. Re-read when brand.json changes (a save in this or another process)."""
    path = kit_dir() / "brand.json"
    sig = _signature(path)
    hit = _CACHE.get("kit")
    if hit and hit[0] == sig:
        return hit[1]
    kit = dict(_NEUTRAL)
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        for key, value in loaded.items():
            if isinstance(value, dict) and isinstance(kit.get(key), dict):
                kit[key] = {**kit[key], **value}
            else:
                kit[key] = value
    _CACHE["kit"] = (sig, kit)
    return kit


get.cache_clear = _CACHE.clear  # type: ignore[attr-defined]


def reload() -> dict:
    _CACHE.clear()
    return get()


LOGO_SLOTS = ("light", "dark")
_LOGO_NAME = re.compile(r"logo-[0-9a-f]{16}\.(png|jpg|webp|svg)")
LOGO_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "svg": "image/svg+xml"}


def logo_file(slot: str, kit: dict | None = None):
    """(path, content type) of the kit's logo for a slot, or None. Only generated names are accepted."""
    if slot not in LOGO_SLOTS:
        return None
    logo = (kit or get()).get("logo")
    name = logo.get(slot) if isinstance(logo, dict) else None
    if not isinstance(name, str) or not _LOGO_NAME.fullmatch(name):
        return None
    path = kit_dir() / name
    if not path.is_file() or path.is_symlink():
        return None
    return path, LOGO_TYPES[name.rsplit(".", 1)[1]]


def logo_html(url_prefix: str | None, kit: dict | None = None) -> str:
    """<img> tags for the header (light logo, dark logo; one logo serves both themes). Empty without a
    logo or without a server to serve it (the offline page)."""
    kit = kit or get()
    if not url_prefix:
        return ""
    light, dark = logo_file("light", kit), logo_file("dark", kit)
    if not light and not dark:
        return ""
    version = lambda slot: (kit.get("logo") or {}).get(slot, "")[5:13]  # noqa: E731  cache buster
    alt = html.escape(kit.get("short_name") or kit.get("company_name") or "")
    tags = []
    if light:
        cls = "brand-logo logo-light" if dark else "brand-logo"
        tags.append(f'<img class="{cls}" src="{url_prefix}/light?v={version("light")}" alt="{alt}">')
    if dark:
        cls = "brand-logo logo-dark" if light else "brand-logo"
        tags.append(f'<img class="{cls}" src="{url_prefix}/dark?v={version("dark")}" alt="{alt}">')
    return "".join(tags)


# CSS for the logo tags: the dark logo shows in the dark theme (automatic or forced), the light one otherwise.
LOGO_CSS = (".brand-logo { height: 28px; max-width: 180px; object-fit: contain; vertical-align: middle; margin-right: 8px; }\n"
            ".logo-dark { display: none; }\n"
            "@media (prefers-color-scheme: dark) { :root:not([data-theme=\"light\"]) .logo-dark { display: inline; }"
            " :root:not([data-theme=\"light\"]) .logo-light { display: none; } }\n"
            ":root[data-theme=\"dark\"] .logo-dark { display: inline; } :root[data-theme=\"dark\"] .logo-light { display: none; }")


def css_variables(kit: dict | None = None) -> str:
    """The :root colour blocks (light, automatic dark, forced dark) built from the kit's palette."""
    colors = (kit or get())["colors"]
    block = lambda palette: " ".join(f"--{k}: {v};" for k, v in palette.items())
    light, dark = block(colors.get("light", {})), block(colors.get("dark", {}))
    return (f":root {{ {light} --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}\n"
            f"@media (prefers-color-scheme: dark) {{ :root:not([data-theme=\"light\"]) {{ {dark} }} }}\n"
            f":root[data-theme=\"dark\"] {{ {dark} }}")
