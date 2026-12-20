# Brand kit

The front end is white-label. An admin can replace the display names, sign-offs, colour palette and logos. The logic lives in `quote_desk/brand_upload.py` and has no web framework dependency. The web layer (`quote_desk/app/admin.py`) calls it and shows `BrandKitError.message` to the admin (`BrandKitError.code` is stable for the UI).

## Branding screen

`GET /admin/branding`, linked from the desk header. Same login as the desk; every POST needs the session's CSRF token in the `X-CSRF-Token` header.

- `GET /api/brand`: the kit in use (text fields, sign-offs, palette, the known colour variables, which logos exist, the limits).
- `POST /api/brand` (multipart): `fields` is required and is a JSON object with any of the text fields, `signoff` and `colors`; optional files `logo_light` and `logo_dark`; optional `remove_light` / `remove_dark` = `1` (`true` and `on` also work). A missing `fields` part, one that is a file, is not JSON or is not an object answers 400 with code `invalid_fields`; it never resets the kit. The update is partial: any text field, sign-off language or colour variable the request leaves out keeps its value from the kit in use, so only what the request names changes (a logo slot not mentioned keeps its logo too). An unknown field, language, palette mode or colour variable is rejected. Validation and saving are `validate_brand_fields`, `validate_logo` and `save_brand_kit`. A rejected upload answers 400 with `detail` and `code`, and the kit stays as it was. Two codes come from the save itself: `save_failed` (400, the folder could not be written) and `save_busy` (409, another save held the lock for 10 seconds). The request body is limited to 1,114,112 bytes (two logos at the limit plus 64 KiB for the fields and form overhead) before the form is parsed; a larger body answers 413. The form accepts at most two files and eight fields.
- `POST /api/brand/reset`: `reset_brand_kit`, back to the default kit with no logos. It can answer 409 `save_busy` and 400 `save_failed` like a save.

Where the kit is written: `<writable folder>/brand` (`<QUOTE_DESK_DATA_DIR>/brand` outside demo mode; in demo mode `QUOTE_DESK_DATA_DIR` or `var/`; in Docker `/app/data/brand` in the `app-data` volume). Never `brand/default/`. Once that folder holds a `brand.json` it is used instead of `QUOTE_DESK_BRAND_DIR`. The brand loader re-reads `brand.json` when it changes, so the desk, login and accept pages show the new kit at the next page load, in every worker, without a restart. Saves and resets are in the audit log.

Logos: `GET /brand/logo/light` and `GET /brand/logo/dark` (a slot name, never a file name; anything else is 404). Public, because the login and accept pages show them. Served with the stored type (from the generated file name), `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`, `Cross-Origin-Resource-Policy: same-origin` and `Cache-Control: public, max-age=300`. The loader serves a file only when its name is a generated logo name and it is a regular file, not a symbolic link. They appear only as `<img>` tags in the desk header, the admin screens, the login page and the accept page. The dark logo shows in the dark theme (the system setting, or `data-theme="dark"` on the page root), the light one otherwise; with only one logo it is used in both themes. The default kit has no logo, so the pages look as before until one is uploaded.

## Kit format

A kit is a directory (the one `QUOTE_DESK_BRAND_DIR` points to) holding:

- `brand.json`, read by `quote_desk.brand`.
- Logo files with generated names such as `logo-<16 hex digits>.svg`.

`brand.json` keys (the loader fills any key the file lacks from neutral built-in values): `company_name`, `short_name`, `product_name`, `business_description`, `about_note`, `signoff` (`en`, `de`, `it`), `logo`, `colors`.

`logo` is `null` or an object `{"light": "<file name>", "dark": "<file name>"}` (either key may be missing). The file names are relative to the kit directory.

`colors` has `light` and `dark` objects. The allowed variable names are exactly those in `brand/default/brand.json` (`bg`, `panel`, `ink`, `muted`, `line`, `soft`, `accent`, `accent-ink`, `mark`, `mark-active`, `ready`, `ready-bg`, `missing`, `missing-bg`, `senior`, `senior-bg`, `unread`, `unread-bg`, `notreq`, `notreq-bg`, `warn-bg`, `warn-ink`). Variables left out fall back to the default kit.

## Functions

- `validate_brand_fields(data, base=None) -> BrandFields`. Items missing from `data` fall back to `base` (the kit in use, as the web layer passes it), or to the default kit when no `base` is given, with an empty `about_note`. A `null` text field counts as missing.
- `validate_logo(filename, content, declared_type=None, *, max_bytes=524288, max_dimension=4096) -> SanitisedLogo`
- `sanitise_svg(content) -> bytes`
- `save_brand_kit(target_dir, fields, logos=None) -> Path` (path of `brand.json`). `logos` maps `"light"` or `"dark"` to a `SanitisedLogo`, or to `None` to remove it. A slot not mentioned keeps the existing logo. An unknown slot or a logo that did not come from `validate_logo` is refused.
- `reset_brand_kit(target_dir) -> Path` replaces the kit by a copy of the default `brand.json`, with no uploaded logos.

`save_brand_kit` and `reset_brand_kit` refuse the repository's own `brand/default/` folder and symbolic links. The kit folder is written in place and never swapped out, in this order:

1. A lock is taken (a lock file named `.<folder name>.lock` beside the kit folder). A save or reset waits up to 10 seconds for it, then fails with `save_busy`. The lock uses `fcntl`, which exists on Linux and macOS only; where it is missing (Windows) saves are not serialised.
2. New logo files are written, each to a temporary file that is flushed and renamed into place. Their names come from a hash of the content, so adding one changes nothing that is shown.
3. `brand.json` is replaced in one atomic rename. Until this step the previous kit is what readers see; after it they see the new kit, never a missing or half-written one.
4. Logo files that the new `brand.json` no longer references are deleted.

A failure to write (folder missing or not writable, disk full) before step 3 raises `save_failed` and leaves the previous kit in place; unreferenced logo files from the failed attempt are removed by the next successful save. The lock step itself fails with `save_failed` when its folder cannot be created. Leftover `.brand-new-*` and `.brand-old-*` folders from an interrupted save of an older version are removed at the start of a save. Call `quote_desk.brand.reload()` afterwards.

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
| SVG | 5000 elements, nesting depth 40, 50 `<use>` elements, 20,000 shapes drawn once every `<use>` is expanded, 20,000 characters per attribute value (a longer attribute is dropped) |
| Colour value | 64 characters |

Text fields: text is normalised to Unicode NFC, control, invisible format, private-use and unassigned characters (including bidirectional overrides) are removed, line breaks become spaces except in `about_note`, and `<`, `>` and HTML entities are rejected. Text containing a `__TOKEN__` style placeholder (two underscores, word characters, two underscores) is rejected with code `placeholder_not_allowed`, because the page and prompt templates substitute such tokens. This applies to the sign-offs too.

Colours must be `#rgb`, `#rgba`, `#rrggbb`, `#rrggbbaa`, or `rgb()`, `rgba()`, `hsl()`, `hsla()` with numeric arguments (comma or space separated, optional `%`, `deg` and `/` alpha). Numbers have at most four digits before and six after the decimal point. Named colours, `var()`, `calc()`, `url()`, comments, semicolons and braces are rejected.

## Logo types

PNG, JPEG, WebP and SVG. The type is decided from the first bytes. The upload's file name is never used, and the declared type is only compared: a declared type that differs from the detected one is rejected (`application/octet-stream` and empty are accepted). Raster files containing markup (`<script`, `<svg`, `<html`, `<iframe`, `<style`, `<!--`, `<?xml`, `<?php` and similar) anywhere in the bytes are rejected. The raster checks go beyond the magic bytes:

- PNG: the header chunk must be 13 bytes long with a correct checksum, the colour type and bit depth must be a valid pair, compression and filter method must be 0, interlace 0 or 1, and the file must end exactly at the `IEND` chunk (data after it is rejected).
- WebP: the RIFF size must equal the file size, the first chunk must fit in the file and be `VP8`, `VP8L` or `VP8X`, and the lossy and lossless signatures must be present.
- JPEG: a frame header with the size must be found before the end marker.

A damaged file is rejected with `invalid_image`. The stored name is generated from the SHA-256 of the stored bytes.

## What the SVG sanitiser does

The file is parsed with `defusedxml` (DTDs, entity declarations and external references are refused, which also stops entity expansion bombs and XXE). A new tree is then built from an allow-list, so anything not listed is dropped with its children.

Allowed elements: `svg`, `g`, `defs`, `symbol`, `title`, `desc`, `path`, `rect`, `circle`, `ellipse`, `line`, `polyline`, `polygon`, `text`, `tspan`, `use`, `linearGradient`, `radialGradient`, `stop`, `clipPath`, `mask`.

Removed: `script`, `foreignObject`, `style` elements, `image`, `a`, `filter` and its primitives, all animation elements (`animate`, `set`, ...), and every other element not in the list. Attributes: everything outside an allow-list of presentation and geometry attributes, all `on*` handlers, any value containing `javascript:`, `vbscript:`, `data:`, `@import`, `expression(`, comments or backslashes. `href` and `xlink:href` are kept only on `use` and gradients and only as `#id` references to an id that exists in the cleaned file; a `use` whose target is gone is removed. `fill`, `stroke`, `clip-path` and `mask` may use `url(#id)` to a local id only. A `style` attribute is kept only if every declaration names an allow-listed presentation property (the same list as the presentation attributes) with a plain value (keywords, numbers, colours, and the functions `rgb`, `hsl`, `matrix`, `translate`, `scale`, `rotate`, `skewX`, `skewY`); otherwise it is removed whole, so `url(`, `@import`, `expression`, `image-set` and unknown properties all remove it. No data URIs are kept: a logo does not need an embedded image, and decoding one safely would need a second validator.

Complexity limits (code `svg_too_complex`): more than 5000 elements, more than 50 `<use>` elements, nesting deeper than 40, a `<use>` that refers to itself, or nested `<use>` that would draw more than 20,000 shapes (otherwise a few dozen nested references could multiply into billions). The result is re-serialised XML. The upload is rejected if the XML is invalid, the root is not an SVG, or nothing drawable remains (shapes only inside `defs`, `symbol`, clip paths, masks or gradients do not count).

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
