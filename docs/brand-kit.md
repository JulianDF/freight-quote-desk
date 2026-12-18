# Brand kit

The front end is white-label. An admin can replace the display names, sign-offs, colour palette and logos. The logic lives in `quote_desk/brand_upload.py` and has no web framework dependency. The web layer (`quote_desk/app/admin.py`) calls it and shows `BrandKitError.message` to the admin (`BrandKitError.code` is stable for the UI).

## Branding screen

`GET /admin/branding`, linked from the desk header. Same login as the desk; every POST needs the session's CSRF token in the `X-CSRF-Token` header.

- `GET /api/brand`: the kit in use (text fields, sign-offs, palette, the known colour variables, which logos exist, the limits).
- `POST /api/brand` (multipart): `fields` is a JSON object with the text fields, `signoff` and `colors`; optional files `logo_light` and `logo_dark`; optional `remove_light` / `remove_dark` = `1`. Validation and saving are `validate_brand_fields`, `validate_logo` and `save_brand_kit`. A rejected upload answers 400 with `detail` and `code`, and the kit stays as it was. The request body is limited to 1.1 MB (two logos at the limit plus the fields) before the form is parsed; a larger body answers 413.
- `POST /api/brand/reset`: `reset_brand_kit`, back to the default kit with no logos.

Where the kit is written: `<writable folder>/brand` (`<QUOTE_DESK_DATA_DIR>/brand` outside demo mode; in demo mode `QUOTE_DESK_DATA_DIR` or `var/`; in Docker `/app/data/brand` in the `app-data` volume). Never `brand/default/`. Once that folder holds a `brand.json` it is used instead of `QUOTE_DESK_BRAND_DIR`. The brand loader re-reads `brand.json` when it changes, so the desk, login and accept pages show the new kit at the next page load, in every worker, without a restart. Saves and resets are in the audit log.

Logos: `GET /brand/logo/light` and `GET /brand/logo/dark` (a slot name, never a file name; anything else is 404). Public, because the login and accept pages show them. Served with the stored type (from the generated file name), `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`. They appear only as `<img>` tags in the desk header, the admin screens, the login page and the accept page. The dark logo shows in the dark theme (the system setting, or `data-theme="dark"` on the page root), the light one otherwise; with only one logo it is used in both themes. The default kit has no logo, so the pages look as before until one is uploaded.

## Kit format

A kit is a directory (the one `QUOTE_DESK_BRAND_DIR` points to) holding:

- `brand.json`, read by `quote_desk.brand`.
- Logo files with generated names such as `logo-<16 hex digits>.svg`.

`brand.json` keys: `company_name`, `short_name`, `product_name`, `business_description`, `about_note`, `signoff` (`en`, `de`, `it`), `logo`, `colors`.

`logo` is `null` or an object `{"light": "<file name>", "dark": "<file name>"}` (either key may be missing). The file names are relative to the kit directory.

`colors` has `light` and `dark` objects. The allowed variable names are exactly those in `brand/default/brand.json` (`bg`, `panel`, `ink`, `muted`, `line`, `soft`, `accent`, `accent-ink`, `mark`, `mark-active`, `ready`, `ready-bg`, `missing`, `missing-bg`, `senior`, `senior-bg`, `unread`, `unread-bg`, `notreq`, `notreq-bg`, `warn-bg`, `warn-ink`). Variables left out fall back to the default kit.

## Functions

- `validate_brand_fields(data) -> BrandFields`
- `validate_logo(filename, content, declared_type=None, *, max_bytes=524288, max_dimension=4096) -> SanitisedLogo`
- `sanitise_svg(content) -> bytes`
- `save_brand_kit(target_dir, fields, logos=None) -> Path` (path of `brand.json`). `logos` maps `"light"` or `"dark"` to a `SanitisedLogo`, or to `None` to remove it. A slot not mentioned keeps the existing logo.
- `reset_brand_kit(target_dir) -> Path` replaces the kit by a copy of the default `brand.json`, with no uploaded logos.

`save_brand_kit` and `reset_brand_kit` refuse the repository's own `brand/default/` folder and symbolic links. They build the kit in a temporary sibling folder and swap it in, so a failure leaves the previous kit in place. Call `quote_desk.brand.reload()` afterwards.

## Limits

| Item | Limit |
| --- | --- |
| `company_name` | 80 characters, required |
| `short_name` | 40 characters, required |
| `product_name` | 60 characters, required |
| `business_description` | 160 characters, required |
| `about_note` | 500 characters, may be empty, may contain line breaks |
| each `signoff` entry | 120 characters |
| Logo file size | 512 KB (argument `max_bytes`) |
| Raster logo dimensions | 1 to 4096 pixels per side (argument `max_dimension`), read from the file header |
| SVG | 5000 elements, nesting depth 40 |
| Colour value | 64 characters |

Text fields: control and invisible format characters (including bidirectional overrides) are removed, line breaks become spaces except in `about_note`, and `<`, `>` and HTML entities are rejected.

Colours must be `#rgb`, `#rgba`, `#rrggbb`, `#rrggbbaa`, or `rgb()`, `rgba()`, `hsl()`, `hsla()` with numeric arguments (comma or space separated, optional `%`, `deg` and `/` alpha). Named colours, `var()`, `calc()`, `url()`, comments, semicolons and braces are rejected.

## Logo types

PNG, JPEG, WebP and SVG. The type is decided from the first bytes. The upload's file name is never used, and the declared type is only compared: a declared type that differs from the detected one is rejected (`application/octet-stream` and empty are accepted). Raster files containing markup such as `<script` or `<svg`, and PNG files with data after the end marker, are rejected. The stored name is generated from the SHA-256 of the stored bytes.

## What the SVG sanitiser does

The file is parsed with `defusedxml` (DTDs, entity declarations and external references are refused, which also stops entity expansion bombs and XXE). A new tree is then built from an allow-list, so anything not listed is dropped with its children.

Allowed elements: `svg`, `g`, `defs`, `symbol`, `title`, `desc`, `path`, `rect`, `circle`, `ellipse`, `line`, `polyline`, `polygon`, `text`, `tspan`, `use`, `linearGradient`, `radialGradient`, `stop`, `clipPath`, `mask`.

Removed: `script`, `foreignObject`, `style` elements, `image`, `a`, `filter` and its primitives, all animation elements (`animate`, `set`, ...), and every other element not in the list. Attributes: everything outside an allow-list of presentation and geometry attributes, all `on*` handlers, any value containing `javascript:`, `vbscript:`, `data:`, `@import`, `expression(`, comments or backslashes. `href` and `xlink:href` are kept only on `use` and gradients and only as `#id` references to an id that exists in the cleaned file. `fill`, `stroke`, `clip-path` and `mask` may use `url(#id)` to a local id only. A `style` attribute is removed whole if it contains `url(`, `@import`, `expression` and similar. No data URIs are kept: a logo does not need an embedded image, and decoding one safely would need a second validator.

The result is re-serialised XML. The upload is rejected if the XML is invalid, the root is not an SVG, or nothing drawable remains.

## Serving uploaded logos

Sanitising is one layer. When serving the files:

- Use them as `<img src>` only. Do not inline the SVG into the page and do not open it as a document, which keeps any remaining script out of the page's origin.
- Send `Content-Type` from the stored type, `X-Content-Type-Options: nosniff`, and a restrictive policy on the logo route, for example `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`.
- Serve them from a route that does not need the admin session cookie to be sent along, or from a separate origin if you have one.

The app's logo route does all three (see "Branding screen").

## Known gaps

- Text in SVG relies on fonts installed on the viewer's machine. Convert text to outlines for a stable logo.
- Not every SVG feature is kept (filters, patterns, images, animation). A logo that uses them will render without those parts or be rejected as empty.
- Raster files are checked by their headers, not decoded, so a valid header over damaged image data passes. This is harmless as an `<img>` source.
- JPEG data after the end marker is not rejected.
