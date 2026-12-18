"""Honesty guardrails that must hold for every slice."""
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
FORBIDDEN = ("ground_truth", "_hidden_truth")
ALLOWED = {"evaluate.py"}  # the only module allowed to read ground truth


def _source_files():
    for path in APP_DIR.rglob("*.py"):
        rel = path.relative_to(APP_DIR)
        if rel.parts[0] in {".venv", "cache", "out", "demo"} or path == Path(__file__).resolve():
            continue
        yield rel, path


def test_only_evaluate_touches_ground_truth():
    offenders = [
        str(rel)
        for rel, path in _source_files()
        if rel.name not in ALLOWED and any(word in path.read_text() for word in FORBIDDEN)
    ]
    assert offenders == [], f"only evaluate.py may reference ground truth: {offenders}"


def test_api_key_file_is_git_ignored():
    gitignore = (APP_DIR / ".gitignore").read_text().splitlines()
    assert ".env" in gitignore and "!.env.example" in gitignore
