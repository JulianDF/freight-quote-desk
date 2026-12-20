"""Repository hygiene: the files that would be committed carry no local paths and no secrets, and the
fictional demo company's name appears only in the demo data and the default brand kit.

In a git checkout the files checked are exactly `git ls-files`; otherwise (an exported tarball) the
folder is walked and the .gitignore patterns are applied approximately.
"""
from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
THIS = Path(__file__).resolve()

# Fallback walk only: tool and build folders that are never committed.
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
             "build", "dist", ".claude", "node_modules"}
# The fictional company of the demo data. Written as two literals so this file does not contain the name
# (it is checked against the brand kit below, so a rename of the kit fails that test, not silently).
DEMO_COMPANY_NAME = "Corv" + "ane"
DEMO_COMPANY = re.compile(re.escape(DEMO_COMPANY_NAME), re.I)
DEMO_COMPANY_ALLOWED = ("demo/", "brand/default/")
# Absolute paths from a developer's or an agent's machine.
LOCAL_PATH = re.compile(
    r"/(?:Users|home)/[A-Za-z0-9._-]+/"          # macOS, Linux home folders
    r"|[A-Za-z]:\\+(?:Users|Documents and Settings)\\+[A-Za-z0-9._ -]+"  # Windows home folders
    r"|/private/(?:var|tmp)/"                     # macOS temp and scratch folders
    r"|/var/folders/[a-z0-9_]{2}/"                # macOS per-user temp
    r"|/tmp/claude"                               # agent scratch folders
    r"|/mnt/[a-z]/Users/"                          # WSL view of a Windows home folder
)
# Secret shapes. A match is a failure unless the line or the file is on the allow-list below.
SECRET_PATTERNS = {
    "api key (sk- style)": re.compile(r"\bsk-(?:ant-|proj-|live-)?[A-Za-z0-9_-]{20,}"),
    "private key block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "AWS access key id": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}"),
    "Slack token": re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"),
    "api key / secret literal": re.compile(
        r"""(?ix)\b(?:api[_-]?key|secret[_-]?key|client[_-]?secret|access[_-]?token|password)\b\s*[:=]\s*
            ["']([A-Za-z0-9+/_\-=.]{20,})["']"""),
}
# Obvious dummies: a literal that spells out that it is fake, or an environment lookup.
DUMMY_HINT = re.compile(r"(?i)(example|dummy|fake|test|placeholder|changeme|not[-_ ]a[-_ ]real|x{6,}|0{6,}|1234|"
                        r"your[-_ ]|<|\$\{|secret-for|abc|sample|demo)")


def _git_files() -> list[Path] | None:
    if not (REPO / ".git").exists() or not shutil.which("git"):
        return None
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                         capture_output=True, check=False)
    if out.returncode != 0:
        return None
    return [REPO / n for n in out.stdout.decode().split("\0") if n and (REPO / n).is_file()]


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
    if any(part in SKIP_DIRS for part in rel.parts):
        return True
    for pattern in ignore:
        if any(fnmatch.fnmatch(part, pattern) for part in rel.parts) or fnmatch.fnmatch(rel.as_posix(), pattern):
            return True
    return False


def committed_files() -> list[Path]:
    """Files that are or would be committed: tracked files plus untracked files that are not ignored."""
    files = _git_files()
    if files is not None:
        return sorted(files)
    ignore, keep = _ignore_patterns()
    return sorted(p for p in REPO.rglob("*")
                  if p.is_file() and not _ignored(p.relative_to(REPO), ignore, keep))


def committed_text_files():
    for path in committed_files():
        if path == THIS:
            continue
        data = path.read_bytes()
        if b"\0" in data[:4096]:
            continue  # binary
        try:
            yield path.relative_to(REPO), data.decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary (compressed PDF streams, images)


def test_file_list_finds_the_sources_and_skips_ignored_folders():
    files = {rel.as_posix() for rel, _ in committed_text_files()}
    assert "README.md" in files and "quote_desk/config.py" in files
    assert not any(f.startswith((".venv/", "cache/", "out/", "var/", "data/")) for f in files)
    assert ".env.example" in files and ".env" not in files


def test_demo_company_name_is_the_one_in_the_default_brand_kit():
    kit = json.loads((REPO / "brand" / "default" / "brand.json").read_text(encoding="utf-8"))
    assert DEMO_COMPANY_NAME.lower() in kit["company_name"].lower(), (
        "brand/default/brand.json no longer carries the demo company name this test guards: "
        "update DEMO_COMPANY_NAME deliberately")


def test_demo_company_name_only_in_demo_data_and_default_brand_kit():
    offenders = [rel.as_posix() for rel, text in committed_text_files()
                 if DEMO_COMPANY.search(text) and not rel.as_posix().startswith(DEMO_COMPANY_ALLOWED)]
    # Folder and file names too (a renamed package folder, a stale egg-info).
    offenders += [p.relative_to(REPO).as_posix() for p in committed_files()
                  if DEMO_COMPANY.search(p.relative_to(REPO).as_posix())
                  and not p.relative_to(REPO).as_posix().startswith(DEMO_COMPANY_ALLOWED)]
    assert offenders == []


def test_no_local_paths():
    offenders = []
    for rel, text in committed_text_files():
        m = LOCAL_PATH.search(text)
        if m:
            offenders.append(f"{rel.as_posix()}:{text.count(chr(10), 0, m.start()) + 1}: {m.group(0)}")
    assert offenders == []


def _is_dummy(line: str, match: re.Match, rel: Path) -> bool:
    parts = rel.parts
    if parts[0] == "tests" or parts[0] == "demo":  # test dummies are expected to look like keys
        return bool(DUMMY_HINT.search(line)) or parts[0] == "demo"
    return bool(DUMMY_HINT.search(match.group(0)))


def test_no_secrets_in_committed_files():
    offenders = []
    for rel, text in committed_text_files():
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pattern in SECRET_PATTERNS.items():
                m = pattern.search(line)
                if m and not _is_dummy(line, m, rel):
                    offenders.append(f"{rel.as_posix()}:{lineno}: {label}")
    assert offenders == [], "possible secrets (rotate them if real; if a dummy, make it say so): " + "; ".join(offenders)


def test_secret_scan_catches_what_it_should():
    """The scanner itself: real-looking values match, obvious dummies and plain code do not."""
    fake_openai = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    fake_aws = "AKIA" + "ABCDEFGHIJKLMNOP"
    assert SECRET_PATTERNS["api key (sk- style)"].search(f'key = "{fake_openai}"')
    assert SECRET_PATTERNS["AWS access key id"].search(fake_aws)
    assert SECRET_PATTERNS["private key block"].search("-----BEGIN RSA PRIVATE KEY-----")
    assert SECRET_PATTERNS["api key / secret literal"].search('api_key = "Zq8x7Lm2Vb4Nc6Rt9Yp3Ws5Hd1"')
    assert not SECRET_PATTERNS["api key / secret literal"].search("api_key = os.environ['X']")
    assert not SECRET_PATTERNS["api key (sk- style)"].search("task-queue-with-a-long-name-here")
