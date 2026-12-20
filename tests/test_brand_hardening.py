"""Brand kit hardening: save races and gaps, SVG fan-out and style tricks, raster header checks, placeholders."""
import fcntl
import json
import struct
import threading

import pytest

from quote_desk import brand_upload as bu
from quote_desk.brand_upload import BrandKitError

from .test_brand_upload import jpeg, png, svg, webp_lossless


def code_of(call, *args, **kw):
    with pytest.raises(BrandKitError) as e:
        call(*args, **kw)
    return e.value.code


# --- saving: no gap, no orphans, concurrency -------------------------------------------------------

def test_the_kit_is_never_missing_while_a_save_runs(tmp_path, monkeypatch):
    kit = tmp_path / "kit"
    bu.save_brand_kit(kit, bu.validate_brand_fields({"company_name": "Old Co"}), {"light": bu.validate_logo("a", png())})
    real = bu.os.replace
    seen = []

    def watching(src, dst):
        seen.append((kit / "brand.json").is_file())  # a reader at this instant still finds a kit
        return real(src, dst)
    monkeypatch.setattr(bu.os, "replace", watching)
    bu.save_brand_kit(kit, bu.validate_brand_fields({"company_name": "New Co"}), {"light": bu.validate_logo("b", png(6, 6))})
    bu.reset_brand_kit(kit)
    assert seen and all(seen)


def test_leftover_directories_of_an_interrupted_older_save_are_cleaned(tmp_path):
    kit = tmp_path / "kit"
    (tmp_path / ".brand-old-1-abc").mkdir()
    (tmp_path / ".brand-new-xyz").mkdir()
    bu.save_brand_kit(kit, bu.validate_brand_fields({}))
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".brand-")]
    assert [p.name for p in kit.iterdir()] == ["brand.json"]


def test_concurrent_saves_all_succeed_and_leave_one_whole_kit(tmp_path):
    kit = tmp_path / "kit"
    errors = []
    logos = [bu.validate_logo("x", png(4 + i, 4)) for i in range(8)]

    def work(i):
        try:
            bu.save_brand_kit(kit, bu.validate_brand_fields({"company_name": f"Co {i}"}), {"light": logos[i]})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    doc = json.loads((kit / "brand.json").read_text())
    assert sorted(p.name for p in kit.iterdir()) == sorted(["brand.json", doc["logo"]["light"]])
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".brand-")]


def test_save_while_another_holds_the_lock_is_a_clean_error(tmp_path, monkeypatch):
    kit = tmp_path / "kit"
    monkeypatch.setattr(bu, "LOCK_WAIT_SECONDS", 0.2)
    with open(tmp_path / ".kit.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert code_of(bu.save_brand_kit, kit, bu.validate_brand_fields({})) == "save_busy"
        assert code_of(bu.reset_brand_kit, kit) == "save_busy"
    bu.save_brand_kit(kit, bu.validate_brand_fields({}))


def test_unwritable_folder_is_a_brand_error_not_an_oserror(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert code_of(bu.save_brand_kit, blocker / "kit", bu.validate_brand_fields({})) == "save_failed"


# --- fields: base kit and placeholders -------------------------------------------------------------

def test_missing_items_fall_back_to_the_base_kit_not_the_default():
    base = {"company_name": "Acme", "short_name": "Acme", "about_note": "note",
            "signoff": {"en": "Acme sales"}, "colors": {"light": {"accent": "#123456"}}}
    f = bu.validate_brand_fields({"product_name": "Quotes"}, base)
    assert f.company_name == "Acme" and f.about_note == "note" and f.product_name == "Quotes"
    assert f.signoff["en"] == "Acme sales" and f.signoff["de"]
    assert f.colors["light"]["accent"] == "#123456" and f.colors["light"]["bg"]
    assert bu.validate_brand_fields({"colors": {"light": {"accent": "#abcdef"}}}, base).company_name == "Acme"
    assert bu.validate_brand_fields({}).about_note == ""   # without a base: as before


@pytest.mark.parametrize("value", ["__BUSINESS__", "Acme __COMPANY__ Ltd", "x__a_b__y"])
def test_template_placeholders_are_rejected_in_text_and_signoffs(value):
    assert code_of(bu.validate_brand_fields, {"company_name": value}) == "placeholder_not_allowed"
    assert code_of(bu.validate_brand_fields, {"business_description": value}) == "placeholder_not_allowed"
    assert code_of(bu.validate_brand_fields, {"signoff": {"en": value}}) == "placeholder_not_allowed"
    assert bu.validate_brand_fields({"company_name": "Acme__Co and a_b"}).company_name == "Acme__Co and a_b"


# --- SVG ---------------------------------------------------------------------------------------------

def use_chain(n, per_level=2):
    body = '<rect id="g0" width="1" height="1"/>'
    for i in range(1, n + 1):
        body += f'<g id="g{i}">' + f'<use href="#g{i - 1}"/>' * per_level + "</g>"
    return svg(body + f'<use href="#g{n}"/>')


def test_use_fan_out_is_rejected():
    assert code_of(bu.sanitise_svg, use_chain(101)) == "svg_too_complex"     # too many <use>
    assert code_of(bu.sanitise_svg, use_chain(20)) == "svg_too_complex"      # 2^20 shapes with few elements
    assert bu.sanitise_svg(use_chain(3))                                      # a small reuse is fine


def test_self_referencing_use_is_rejected():
    assert code_of(bu.sanitise_svg, svg('<g id="a"><use href="#a"/></g><rect width="1" height="1"/>')) == "svg_too_complex"


@pytest.mark.parametrize("style", [
    "fill:image-set('http://evil/x' 1x)", "fill:image('http://evil/x')", "@import 'http://evil/x'",
    "width:expression(alert(1))", "-moz-binding:url(http://evil/x)", "fill:red;background:url(x)",
    "fill:cross-fade(url(x),red,50%)", "behavior:url(x.htc)", "unknown-prop:red", "fill:red !important"])
def test_hostile_style_attributes_are_dropped(style):
    out = bu.sanitise_svg(svg(f'<rect width="1" height="1" style="{style}"/>'))
    assert b"style=" not in out


def test_plain_style_attribute_is_kept():
    out = bu.sanitise_svg(svg('<rect width="1" height="1" style="fill:#fff;stroke-width:2;opacity:.5"/>'))
    assert b"style=" in out


@pytest.mark.parametrize("attr", ['fill="image-set(x 1x)"', 'stroke="element(#a)"', 'x="expression(1)"',
                                  'fill="paint(x)"'])
def test_unknown_functions_in_attributes_are_dropped(attr):
    out = bu.sanitise_svg(svg(f'<rect width="1" height="1" {attr}/>'))
    assert b"image-set" not in out and b"element(" not in out and b"expression" not in out and b"paint(" not in out


def test_transform_and_rgb_functions_survive():
    out = bu.sanitise_svg(svg('<rect width="1" height="1" transform="rotate(45) scale(2)" fill="rgb(1,2,3)"/>'))
    assert b"rotate(45)" in out and b"rgb(1,2,3)" in out


# --- rasters ------------------------------------------------------------------------------------------

def test_truncated_webp_is_rejected():
    good = webp_lossless()
    assert bu.validate_logo("a.webp", good).width == 5
    assert code_of(bu.validate_logo, "a.webp", good[:-3]) == "invalid_image"
    lying = good[:4] + struct.pack("<I", 4000) + good[8:]
    assert code_of(bu.validate_logo, "a.webp", lying) == "invalid_image"


def test_png_header_must_be_sane():
    good = png()
    assert bu.validate_logo("a.png", good).width == 4
    bad_depth = bytearray(good)
    bad_depth[24] = 7                                     # bit depth 7 does not exist (CRC now wrong as well)
    assert code_of(bu.validate_logo, "a.png", bytes(bad_depth)) == "invalid_image"
    bad_len = bytearray(good)
    bad_len[8:12] = struct.pack(">I", 14)
    assert code_of(bu.validate_logo, "a.png", bytes(bad_len)) == "invalid_image"


def test_markup_anywhere_in_a_raster_is_rejected():
    for blob in (b"<!-- x -->", b"<?xml version='1.0'?>", b"<body onload=1>", b"<!DOCTYPE html>", b"<iframe src=x>"):
        assert code_of(bu.validate_logo, "a.jpg", jpeg()[:-2] + blob + b"\xff\xd9") == "invalid_image"
    assert bu.validate_logo("a.jpg", jpeg()).width == 8
