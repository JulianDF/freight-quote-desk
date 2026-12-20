"""Brand kit upload: fields, palette, logos, SVG sanitising, atomic save. Offline."""
import json
import struct
import zlib

import pytest

from quote_desk import brand_upload as bu
from quote_desk.brand_upload import BrandKitError

SVG_OK = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
          b'<defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient></defs>'
          b'<rect width="10" height="10" fill="url(#g)"/><path d="M0 0L5 5" stroke="#000"/></svg>')


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(w=4, h=4):
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b""))


def jpeg(w=8, h=6):
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + b"\xff\xe0\x00\x04\x00\x00" + sof + b"\xff\xd9"


def webp_lossless(w=5, h=7):
    bits = (w - 1) | ((h - 1) << 14)
    payload = b"\x2f" + bits.to_bytes(4, "little") + b"\x00" * 8
    body = b"WEBP" + b"VP8L" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(body)) + body


def svg(body: str, extra_root="") -> bytes:
    return f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"{extra_root}>{body}</svg>'.encode()


# --- fields ---------------------------------------------------------------------------
def test_defaults_when_empty():
    f = bu.validate_brand_fields({})
    default = json.loads(bu.DEFAULT_KIT_FILE.read_text())
    assert f.colors == default["colors"] and f.signoff == default["signoff"]


def test_text_cleaning_and_palette_override():
    f = bu.validate_brand_fields({
        "company_name": "  Acme\x00 Freight‮  ", "short_name": "Acme", "product_name": "Quotes",
        "business_description": "a forwarder", "about_note": "line one\nline two",
        "signoff": {"en": "Acme · Sales"}, "colors": {"light": {"accent": "#abc", "bg": "rgb(1, 2, 3)"}}})
    assert f.company_name == "Acme Freight"
    assert f.about_note == "line one\nline two"
    assert f.colors["light"]["accent"] == "#abc" and f.colors["light"]["ink"] == "#1c2330"
    assert f.signoff["de"] and f.signoff["en"] == "Acme · Sales"


@pytest.mark.parametrize("bad", ["<b>x</b>", "a > b", "x &amp; y", "<script>alert(1)</script>"])
def test_html_rejected(bad):
    with pytest.raises(BrandKitError) as e:
        bu.validate_brand_fields({"company_name": bad})
    assert e.value.code == "html_not_allowed"


def test_length_and_type_and_unknown():
    with pytest.raises(BrandKitError) as e:
        bu.validate_brand_fields({"company_name": "x" * 81})
    assert e.value.code == "text_too_long"
    with pytest.raises(BrandKitError):
        bu.validate_brand_fields({"company_name": 5})
    with pytest.raises(BrandKitError):
        bu.validate_brand_fields({"company_name": "   "})
    with pytest.raises(BrandKitError) as e:
        bu.validate_brand_fields({"evil": "x"})
    assert e.value.code == "unknown_field"
    with pytest.raises(BrandKitError):
        bu.validate_brand_fields({"signoff": {"fr": "x"}})


@pytest.mark.parametrize("good", ["#fff", "#ffff", "#ffffff", "#FFFFFF80", "rgb(1,2,3)", "rgba(1, 2, 3, 0.5)",
                                  "hsl(120, 50%, 50%)", "hsla(120deg 50% 50% / .5)", "rgb(10 20 30 / 50%)"])
def test_good_colours(good):
    assert bu.validate_brand_fields({"colors": {"dark": {"bg": good}}}).colors["dark"]["bg"] == good


@pytest.mark.parametrize("bad", [
    "red", "#ff", "#fffff", "#ggg", "red; } body { display:none", "#fff;", "#fff}", "url(http://x/y)",
    "rgb(1,2,3);color:red", "expression(alert(1))", "#fff /* c */", "rgb(1,2,url(x))", "rgb(1,2)",
    "var(--x)", "rgb(1,2,3,4,5)", "#fff\n}", "calc(1+1)", "", "javascript:alert(1)", "rgb(a,b,c)"])
def test_css_injection_rejected(bad):
    with pytest.raises(BrandKitError) as e:
        bu.validate_brand_fields({"colors": {"light": {"accent": bad}}})
    assert e.value.code == "invalid_colour"


def test_unknown_variable_and_mode_and_non_string():
    for colors in ({"light": {"accent; }": "#fff"}}, {"light": {"nope": "#fff"}}, {"sepia": {"bg": "#fff"}}):
        with pytest.raises(BrandKitError):
            bu.validate_brand_fields({"colors": colors})
    with pytest.raises(BrandKitError):
        bu.validate_brand_fields({"colors": {"light": {"bg": ["#fff"]}}})


# --- logos --------------------------------------------------------------------------------
def test_valid_raster_logos():
    for content, ctype, size in ((png(), "image/png", (4, 4)), (jpeg(), "image/jpeg", (8, 6)),
                                 (webp_lossless(), "image/webp", (5, 7))):
        logo = bu.validate_logo("../../etc/passwd", content, ctype)
        assert logo.content_type == ctype and (logo.width, logo.height) == size
        assert "/" not in logo.filename and ".." not in logo.filename and logo.filename.startswith("logo-")


def test_filename_never_from_upload():
    logo = bu.validate_logo("..\\..\\evil.php", png(), None)
    assert logo.filename.endswith(".png") and "evil" not in logo.filename


def test_type_by_magic_not_label():
    assert bu.validate_logo("a.svg", png(), "application/octet-stream").content_type == "image/png"
    with pytest.raises(BrandKitError) as e:
        bu.validate_logo("a.png", png(), "image/svg+xml")
    assert e.value.code == "type_mismatch"
    with pytest.raises(BrandKitError) as e:
        bu.validate_logo("a.png", b"GIF89a\x01\x00\x01\x00", "image/png")
    assert e.value.code == "unsupported_type"
    for blob in (b"<html><script>alert(1)</script></html>", b"MZ\x90\x00", b"%PDF-1.4", b"#!/bin/sh\n"):
        with pytest.raises(BrandKitError) as e:
            bu.validate_logo("logo.png", blob, "image/png")
        assert e.value.code == "unsupported_type"


def test_polyglots_rejected():
    with pytest.raises(BrandKitError):
        bu.validate_logo("a.png", png() + b"<script>alert(1)</script>")
    with pytest.raises(BrandKitError):
        bu.validate_logo("a.png", png() + b"trailing")
    with pytest.raises(BrandKitError):
        bu.validate_logo("a.jpg", jpeg() + b"<svg onload=alert(1)>")
    with pytest.raises(BrandKitError):
        bu.validate_logo("a.png", b"\xff\xd8\xff\xe0" + b"<?php system($_GET[0]); ?>")


def test_size_and_dimension_limits():
    with pytest.raises(BrandKitError) as e:
        bu.validate_logo("a.png", png() + b"\0" * (bu.MAX_LOGO_BYTES + 1))
    assert e.value.code == "file_too_large"
    with pytest.raises(BrandKitError) as e:
        bu.validate_logo("a.png", png(), max_bytes=10)
    assert e.value.code == "file_too_large"
    with pytest.raises(BrandKitError) as e:
        bu.validate_logo("a.png", png(5000, 2))
    assert e.value.code == "dimensions_too_large"
    with pytest.raises(BrandKitError):
        bu.validate_logo("a.jpg", jpeg(9000, 10))
    with pytest.raises(BrandKitError):
        bu.validate_logo("a.webp", webp_lossless(10, 9000))
    assert bu.validate_logo("a.png", png(5000, 2), max_dimension=6000).width == 5000
    with pytest.raises(BrandKitError) as e:
        bu.validate_logo("a.png", b"")
    assert e.value.code == "empty_file"


def test_damaged_images():
    for blob in (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff\xd9", b"RIFF\x04\x00\x00\x00WEBPVP8L"):
        with pytest.raises(BrandKitError):
            bu.validate_logo("a", blob)


# --- svg ----------------------------------------------------------------------------------
def test_clean_svg_survives():
    out = bu.sanitise_svg(SVG_OK)
    assert b"<rect" in out and b"url(#g)" in out and out.startswith(b"<?xml")
    assert bu.validate_logo("l.svg", SVG_OK, "image/svg+xml").content_type == "image/svg+xml"


HOSTILE = {
    "script": svg('<script>alert(1)</script><rect width="1" height="1"/>'),
    "onload": svg('<rect width="1" height="1" onclick="alert(1)"/>', ' onload="alert(1)"'),
    "js_href": svg('<a href="javascript:alert(1)"><rect width="1" height="1"/></a><rect width="1" height="1"/>'),
    "ext_use": svg('<use href="http://evil.example/x.svg#a"/><use xlink:href="//evil/x.svg#a"/><rect width="1" height="1"/>'),
    "foreign": svg('<foreignObject><body xmlns="http://www.w3.org/1999/xhtml"><script>1</script></body></foreignObject><rect width="1" height="1"/>'),
    "style_url": svg('<rect width="1" height="1" style="fill:url(http://evil/x)"/>'),
    "style_el": svg('<style>@import url(http://evil/a.css); rect{fill:red}</style><rect width="1" height="1"/>'),
    "fill_ext": svg('<rect width="1" height="1" fill="url(http://evil/x#a)"/>'),
    "image_data": svg('<image href="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="/><rect width="1" height="1"/>'),
    "animate": svg('<a><animate attributeName="href" values="javascript:alert(1)"/></a><set attributeName="href" to="javascript:alert(1)"/><rect width="1" height="1"/>'),
    "text_js": svg('<text x="0" y="0" fill="javascript:alert(1)" onmouseover="x()">Hi</text>'),
}
FORBIDDEN = [b"script", b"onload", b"onclick", b"onmouseover", b"javascript", b"evil", b"foreignObject",
             b"<style", b"@import", b"<image", b"<animate", b"<set", b"data:", b"<a "]


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_hostile_svg_cleaned(name):
    out = bu.sanitise_svg(HOSTILE[name])
    low = out.lower()
    for token in FORBIDDEN:
        assert token.lower() not in low, (name, token)


def test_external_use_removed_local_use_kept():
    out = bu.sanitise_svg(svg('<defs><path id="p" d="M0 0L1 1"/></defs><use href="#p"/><use href="#missing"/>'))
    assert out.count(b"<ns0:use") + out.count(b"<use") == 1


def test_xxe_and_dtd_rejected():
    xxe = b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg xmlns="http://www.w3.org/2000/svg"><text>&x;</text></svg>'
    with pytest.raises(BrandKitError) as e:
        bu.sanitise_svg(xxe)
    assert e.value.code == "svg_forbidden_xml"
    dtd_only = b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://evil/x.dtd"><svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>'
    with pytest.raises(BrandKitError):
        bu.sanitise_svg(dtd_only)


def test_billion_laughs_rejected_fast():
    bomb = (b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
            b'<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;"><!ENTITY d "&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;">]>'
            b'<svg xmlns="http://www.w3.org/2000/svg"><text>&d;</text></svg>')
    with pytest.raises(BrandKitError) as e:
        bu.validate_logo("a.svg", bomb)
    assert e.value.code == "svg_forbidden_xml"


def test_svg_rejects_non_svg_and_empty_and_complex():
    for blob, code in ((b"<html><svg></svg></html>", "invalid_svg"), (b"<svg xmlns=", "invalid_svg"),
                       (svg(""), "svg_empty"), (svg('<script>1</script>'), "svg_empty"),
                       (svg('<defs><rect width="1" height="1"/></defs>'), "svg_empty"),
                       (b'<svg><rect width="1" height="1"/></svg>', "invalid_svg")):
        with pytest.raises(BrandKitError) as e:
            bu.sanitise_svg(blob)
        assert e.value.code == code, blob
    with pytest.raises(BrandKitError) as e:
        bu.sanitise_svg(svg("<g>" * 60 + '<rect width="1" height="1"/>' + "</g>" * 60))
    assert e.value.code == "svg_too_complex"
    with pytest.raises(BrandKitError) as e:
        bu.sanitise_svg(svg('<rect width="1" height="1"/>' * (bu.MAX_SVG_ELEMENTS + 1)))
    assert e.value.code == "svg_too_complex"


def test_svg_with_html_bytes_but_not_svg_is_rejected_by_type():
    with pytest.raises(BrandKitError):
        bu.validate_logo("a.svg", b"<html><body>hi</body></html>", "image/svg+xml")


# --- save / reset / loader round trip -------------------------------------------------------
@pytest.fixture
def loader(monkeypatch, tmp_path):
    from quote_desk import brand, config

    def use(kit_dir):
        monkeypatch.setattr(config, "BRAND_DIR", kit_dir)
        return brand.reload()
    yield use
    monkeypatch.undo()
    brand.reload()


def test_save_round_trip_through_loader(tmp_path, loader):
    kit = tmp_path / "kit"
    fields = bu.validate_brand_fields({"company_name": "Acme Freight", "colors": {"light": {"accent": "#123456"}}})
    light = bu.validate_logo("x.svg", SVG_OK)
    dark = bu.validate_logo("y.png", png())
    path = bu.save_brand_kit(kit, fields, {"light": light, "dark": dark})
    assert path == kit.resolve() / "brand.json"
    loaded = loader(kit)
    assert loaded["company_name"] == "Acme Freight"
    assert loaded["colors"]["light"]["accent"] == "#123456" and loaded["colors"]["dark"]["bg"] == "#11151b"
    assert loaded["logo"] == {"light": light.filename, "dark": dark.filename}
    assert (kit / light.filename).read_bytes() == light.content
    assert sorted(p.name for p in kit.iterdir()) == sorted(["brand.json", light.filename, dark.filename])
    from quote_desk import brand
    assert "--accent: #123456;" in brand.css_variables(loaded)


def test_resave_keeps_and_replaces_logos(tmp_path):
    kit = tmp_path / "kit"
    fields = bu.validate_brand_fields({})
    a = bu.validate_logo("a", png(4, 4))
    b = bu.validate_logo("b", png(6, 6))
    bu.save_brand_kit(kit, fields, {"light": a})
    bu.save_brand_kit(kit, fields)                                   # colours only: logo kept
    assert json.loads((kit / "brand.json").read_text())["logo"] == {"light": a.filename}
    bu.save_brand_kit(kit, fields, {"light": b, "dark": a})
    names = {p.name for p in kit.iterdir()}
    assert names == {"brand.json", a.filename, b.filename}
    bu.save_brand_kit(kit, fields, {"light": None, "dark": None})
    assert json.loads((kit / "brand.json").read_text())["logo"] is None
    assert [p.name for p in kit.iterdir()] == ["brand.json"]
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".brand-")]


def test_save_never_writes_outside_and_rejects_forged_logo(tmp_path):
    kit = tmp_path / "kit"
    fields = bu.validate_brand_fields({})
    forged = bu.SanitisedLogo("../escape.svg", "image/svg+xml", b"<svg/>", None, None, "0")
    with pytest.raises(BrandKitError):
        bu.save_brand_kit(kit, fields, {"light": forged})
    with pytest.raises(BrandKitError):
        bu.save_brand_kit(kit, fields, {"../x": bu.validate_logo("a", png())})
    assert not (tmp_path / "escape.svg").exists() and not kit.exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".brand-")]


def test_failed_save_keeps_old_kit(tmp_path, monkeypatch):
    kit = tmp_path / "kit"
    bu.save_brand_kit(kit, bu.validate_brand_fields({"company_name": "Old Co"}), {"light": bu.validate_logo("a", png())})
    real = bu.os.replace

    def flaky(src, dst):
        if str(dst).endswith("brand.json"):
            raise OSError("disk")
        return real(src, dst)
    monkeypatch.setattr(bu.os, "replace", flaky)
    with pytest.raises(BrandKitError) as e:           # a clean error, not a raw OSError
        bu.save_brand_kit(kit, bu.validate_brand_fields({"company_name": "New Co"}), {"light": bu.validate_logo("b", png(6, 6))})
    assert e.value.code == "save_failed"
    monkeypatch.undo()
    assert json.loads((kit / "brand.json").read_text())["company_name"] == "Old Co"
    assert bu.save_brand_kit(kit, bu.validate_brand_fields({"company_name": "Newer"}))  # recovers; stray logo cleaned
    assert sorted(p.name for p in kit.iterdir()) == sorted(["brand.json", json.loads((kit / "brand.json").read_text())["logo"]["light"]])
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".brand-")]


def test_reset_returns_default_and_default_dir_protected(tmp_path, loader):
    kit = tmp_path / "kit"
    bu.save_brand_kit(kit, bu.validate_brand_fields({"company_name": "Acme"}), {"light": bu.validate_logo("a", png())})
    bu.reset_brand_kit(kit)
    default = json.loads(bu.DEFAULT_KIT_FILE.read_text())
    assert json.loads((kit / "brand.json").read_text()) == default
    assert [p.name for p in kit.iterdir()] == ["brand.json"]
    assert loader(kit)["company_name"] == default["company_name"]
    bu.reset_brand_kit(tmp_path / "fresh")                          # works on a missing folder
    with pytest.raises(BrandKitError) as e:
        bu.save_brand_kit(bu.DEFAULT_KIT_FILE.parent, bu.validate_brand_fields({}))
    assert e.value.code == "default_kit_protected"


def test_symlink_target_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(BrandKitError):
        bu.save_brand_kit(link, bu.validate_brand_fields({}))
