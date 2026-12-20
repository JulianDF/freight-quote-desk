"""Honesty guardrails that must hold for every slice.

Only quote_desk/evaluate.py may read the expected labels. Three layers check it: a text scan (the label
file name must not appear in any other source file), an AST scan (no globbing or listing of the demo data
folder outside evaluate.py, which would find the file without naming it) and a runtime guard (the offline
pipeline and the page build run with every file open audited, and the labels file is never opened).
"""
from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO  # kept for the tests that import it by this name
FORBIDDEN = ("ground_truth", "_hidden_truth")
ALLOWED = {"quote_desk/evaluate.py"}  # the only module allowed to read ground truth (full repo-relative path)
SKIP_TOP = {".venv", "venv", "cache", "out", "demo", "build", "dist", ".git", ".pytest_cache", "var", "data"}
THIS = Path(__file__).resolve()
# Text a source file may contain that mentions the labels without reading them (documentation).
DOC_SUFFIXES = {".md"}
LISTING_CALLS = {"glob", "rglob", "iterdir", "scandir", "listdir", "walk"}
DEMO_NAMES = {"DEMO_DIR", "DATA_DIR"}  # the folder that holds the labels; sub-folders (inbox, runs, rate sheets) do not


def _tracked_or_walk() -> list[Path]:
    """Files of the repository: `git ls-files` in a checkout, otherwise a walk that skips tool folders."""
    if (REPO / ".git").exists() and shutil.which("git"):
        out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=False)
        if out.returncode == 0 and out.stdout:
            return [REPO / n for n in out.stdout.decode().split("\0") if n and (REPO / n).is_file()]
    files = []
    for path in REPO.rglob("*"):
        rel = path.relative_to(REPO)
        if path.is_file() and rel.parts[0] not in SKIP_TOP:
            files.append(path)
    return files


def _text_files():
    for path in _tracked_or_walk():
        rel = path.relative_to(REPO).as_posix()
        top = rel.split("/")[0]
        if top in {"demo", "docs"} or path.resolve() == THIS or rel in ALLOWED:
            continue
        if path.suffix in DOC_SUFFIXES or path.name in {"LICENSE", ".dockerignore"}:  # .dockerignore keeps the labels OUT
            continue
        try:
            yield rel, path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue


def _python_sources():
    for rel, text in _text_files():
        if rel.endswith(".py") and rel not in ALLOWED:
            yield rel, text


def test_only_evaluate_touches_ground_truth():
    """Every non-binary file except quote_desk/evaluate.py (allow-listed by full path) and documentation."""
    pattern = re.compile("|".join(FORBIDDEN), re.I)
    offenders = [rel for rel, text in _text_files() if pattern.search(text)]
    assert offenders == [], f"only quote_desk/evaluate.py may reference ground truth: {offenders}"


def test_allow_list_is_one_existing_full_path():
    assert ALLOWED == {"quote_desk/evaluate.py"} and (REPO / "quote_desk/evaluate.py").is_file()
    stray = [p.relative_to(REPO).as_posix() for p in _tracked_or_walk()
             if p.name == "evaluate.py" and p.relative_to(REPO).as_posix() not in ALLOWED]
    assert stray == [], f"a second evaluate.py must not inherit the exemption: {stray}"


class _ListingFinder(ast.NodeVisitor):
    """Calls that enumerate a folder (glob, rglob, iterdir, os.scandir/listdir/walk) whose receiver or
    arguments mention the demo or data folder, or a glob pattern that can match a label file."""

    def __init__(self):
        self.hits: list[int] = []

    def _mentions_data_folder(self, node: ast.AST) -> bool:
        """The bare data folder (DATA_DIR, config.DEMO_DIR), not a sub-path built from it, or a glob
        pattern that can match a label file."""
        if isinstance(node, ast.Name):
            return node.id in DEMO_NAMES
        if isinstance(node, ast.Attribute):
            return node.attr in DEMO_NAMES
        return isinstance(node, ast.Constant) and node.value in {"*.jsonl", "*truth*", "*_truth*", "ground*"}

    def visit_Call(self, node: ast.Call):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if name in LISTING_CALLS:
            receiver = func.value if isinstance(func, ast.Attribute) else None
            if (receiver is not None and self._mentions_data_folder(receiver)) or any(
                    self._mentions_data_folder(a) for a in node.args):
                self.hits.append(node.lineno)
        self.generic_visit(node)


def test_no_listing_of_the_demo_data_folder_outside_evaluate():
    """Globbing the data folder would find the labels without naming them. Listing the inbox, the rate
    sheets or the runs folder by a specific sub-path or pattern is fine: those are not matched here
    because only the data folder root, a bare '*' or a *.jsonl pattern is flagged."""
    offenders = []
    for rel, text in _python_sources():
        finder = _ListingFinder()
        finder.visit(ast.parse(text))
        for line in finder.hits:
            offenders.append(f"{rel}:{line}")
    # Allow-list of reviewed, label-free listings: sub-folder globs are not flagged by construction, but a
    # root-level hit needs a person to look at it, so it fails here until added with a reason.
    assert offenders == [], f"folder listing over the data folder outside evaluate.py: {offenders}"


def test_no_string_assembled_label_file_name():
    """`"ground" + "_truth"` style construction: join the string constants of every non-evaluate module
    and look for the label name in the concatenation of adjacent literals."""
    offenders = []
    for rel, text in _python_sources():
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                parts = [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
                if "ground_truth" in "".join(parts).lower() or "hidden_truth" in "".join(parts).lower():
                    offenders.append(f"{rel}:{node.lineno}")
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "join":
                parts = [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
                if "ground_truth" in "".join(parts).lower():
                    offenders.append(f"{rel}:{node.lineno}")
    assert offenders == []


# --- runtime guard ---------------------------------------------------------------------------------------

_WATCH = {"active": False, "opened": []}


def _audit(event, args):
    if event == "open" and _WATCH["active"]:
        path = args[0]
        if isinstance(path, (str, bytes, Path)) and "ground_truth" in str(path):
            frame = sys._getframe(1)
            modules = []
            while frame is not None:
                modules.append(frame.f_globals.get("__name__", "?"))
                frame = frame.f_back
            _WATCH["opened"].append((str(path), modules))


sys.addaudithook(_audit)  # cannot be removed; it does nothing unless a test sets _WATCH["active"]


@pytest.fixture
def watch_label_file():
    _WATCH["opened"].clear()
    _WATCH["active"] = True
    try:
        yield _WATCH["opened"]
    finally:
        _WATCH["active"] = False


def test_runtime_guard_sees_evaluate_open_the_labels(watch_label_file):
    """Positive control: the audit hook is live, and attributes the open to quote_desk.evaluate."""
    from quote_desk import evaluate
    evaluate.load_truth()
    assert watch_label_file, "audit hook did not see the labels being opened: the runtime guard is blind"
    assert all("quote_desk.evaluate" in modules for _, modules in watch_label_file)


def test_runtime_pipeline_and_page_build_never_open_the_labels(watch_label_file, tmp_path):
    """Run the offline paths that touch the demo folder (page build from the recorded run and from the
    fixtures, rules, citations, and the server's demo-mode start-up with the recorded run and inbox) with
    every file open audited."""
    from quote_desk import config, render
    from quote_desk.app.main import create_app

    run = render.latest_run()
    assert run is not None, "no recorded run in the data folder"
    render.render_html(render.build_from_run(run))
    fixture = __import__("json").loads(render.FIXTURES.read_text(encoding="utf-8"))
    render.render_html(render.build_data(fixture["extractions"], "fixtures", fixture["_note"]))

    original = config.DATA_DIR
    try:
        app = create_app(environ={"QUOTE_DESK_DATABASE_URL": f"sqlite:///{tmp_path / 'g.sqlite3'}",
                                  "QUOTE_DESK_DEMO": "1"})
        app.state.engine.dispose()
    finally:
        config.use_data_dir(original)

    outside = [(p, m) for p, m in watch_label_file if "quote_desk.evaluate" not in m]
    assert outside == [], f"labels opened outside quote_desk.evaluate: {outside}"
    assert watch_label_file == [], "the labels were opened while building the page or the demo database"


# --- secrets and ignore rules ----------------------------------------------------------------------------

def _git(*args: str) -> subprocess.CompletedProcess | None:
    if not (REPO / ".git").exists() or not shutil.which("git"):
        return None
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False)


def test_env_file_is_untracked_and_git_ignored():
    lines = {line.strip() for line in (REPO / ".gitignore").read_text().splitlines()}
    assert ".env" in lines and ".env.*" in lines and "!.env.example" in lines
    tracked = _git("ls-files", "--", ".env", ".env.*")
    if tracked is None or tracked.returncode != 0:
        pytest.skip("not a git checkout")
    assert set(tracked.stdout.split()) <= {".env.example"}, f"tracked env files: {tracked.stdout!r}"
    for name in (".env", ".env.local", ".env.production"):
        check = _git("check-ignore", "-q", name)
        assert check is not None and check.returncode == 0, f"{name} is not ignored"
    assert _git("check-ignore", "-q", ".env.example").returncode == 1, ".env.example must stay committed"


def test_labels_file_not_shipped_in_the_container_image():
    """.dockerignore keeps the labels out of the image the server runs from."""
    dockerignore = (REPO / ".dockerignore").read_text().splitlines()
    assert any("ground_truth" in line for line in dockerignore)


# --- test isolation --------------------------------------------------------------------------------------

def test_session_never_writes_to_the_repo_cache(repo_cache_at_start):
    """conftest redirects config.CACHE_DIR to a temporary folder; the repo's cache/ must not grow."""
    from quote_desk import config
    from tests.conftest import REPO_CACHE, snapshot_repo_cache
    assert config.CACHE_DIR.resolve() != REPO_CACHE.resolve()
    assert snapshot_repo_cache() - repo_cache_at_start == frozenset()


def test_no_provider_keys_in_the_test_environment():
    import os
    assert "OPENAI_API_KEY" not in os.environ and "ANTHROPIC_API_KEY" not in os.environ
