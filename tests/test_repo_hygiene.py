"""Repository hygiene: the files that would be committed carry no local home-directory paths, and
the fictional demo company's name appears only in the demo data and the default brand kit."""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
THIS = Path(__file__).resolve()

# Always skipped, in addition to the .gitignore patterns: tool and build folders.
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
             "cache", "out", "var", "data", "build", "dist", ".claude"}
# The fictional company of the demo data, read from the default brand kit (first word of its name).
_KIT = json.loads((REPO / "brand" / "default" / "brand.json").read_text(encoding="utf-8"))
DEMO_COMPANY = re.compile(re.escape(_KIT["company_name"].split()[0]), re.I)
DEMO_COMPANY_ALLOWED = ("demo/", "brand/default/")
# Absolute home-directory paths from a developer's machine.
LOCAL_PATH = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/")


def _ignore_patterns() -> tuple[list[str], list[str]]:
    ignore, keep = [], []
    for line in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        (keep if line.startswith("!") else ignore).append(line.lstrip("!").strip("/"))
    return ignore, keep


def _ignored(rel: Path, ignore: list[str], keep: list[str]) -> bool:
    if any(fnmatch.fnmatch(rel.name, k) or fnmatch.fnmatch(rel.as_posix(), k) for k in keep):
        return False
    for part in rel.parts:
        if part in SKIP_DIRS:
            return True
    for pattern in ignore:
        if any(fnmatch.fnmatch(part, pattern) for part in rel.parts) or fnmatch.fnmatch(rel.as_posix(), pattern):
            return True
    return False


def committed_text_files():
    ignore, keep = _ignore_patterns()
    for path in sorted(REPO.rglob("*")):
        if not path.is_file() or path == THIS:
            continue
        rel = path.relative_to(REPO)
        if _ignored(rel, ignore, keep):
            continue
        data = path.read_bytes()
        if b"\0" in data[:4096]:
            continue  # binary
        try:
            yield rel, data.decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary (compressed PDF streams, images)


def test_walk_finds_the_sources_and_skips_ignored_folders():
    files = {rel.as_posix() for rel, _ in committed_text_files()}
    assert "README.md" in files and "quote_desk/config.py" in files
    assert not any(f.startswith((".venv/", "cache/", "out/")) for f in files)
    assert ".env.example" in files and ".env" not in files


def test_demo_company_name_only_in_demo_data_and_default_brand_kit():
    offenders = [rel.as_posix() for rel, text in committed_text_files()
                 if DEMO_COMPANY.search(text) and not rel.as_posix().startswith(DEMO_COMPANY_ALLOWED)]
    assert offenders == []


def test_no_local_home_directory_paths():
    offenders = []
    for rel, text in committed_text_files():
        m = LOCAL_PATH.search(text)
        if m:
            offenders.append(f"{rel.as_posix()}:{text.count(chr(10), 0, m.start()) + 1}: {m.group(0)}")
    assert offenders == []
