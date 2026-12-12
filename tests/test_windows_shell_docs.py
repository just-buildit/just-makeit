"""Live docs never send a Windows user to Git Bash, MSYS2 or UCRT.

just-buildit serves native Windows from PowerShell -- just-bashit's
``get-jb.ps1``, a native ``jbx``, ``install-deps.ps1`` -- and Git Bash and
MSYS2/UCRT are not a supported way to run the tools there (the maintainer's
decision on just-buildit/just-bashit#269 and #270). ``docs/windows.md``
kept telling the reader to run ``make install-deps`` from Git Bash after
that decision.

``scripts/check_windows_shells.py`` refuses the words in the pages a user
reads -- tracked ``docs/**/*.md`` and ``*.txt``, ``README.md``,
``mkdocs.yml`` and ``bootstrap.toml`` -- and leaves the changelog alone,
because it is history. MinGW is not matched: the docs name it only to
say it is retired. These tests seed each shape, then run the script over
the real tree.

GATE: no live doc (docs/, README.md, mkdocs.yml, bootstrap.toml) names
      Git Bash, MSYS2 or UCRT -- native Windows is PowerShell
      (just-bashit#269/#270).
"""

from __future__ import annotations

import doctest
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
SCRIPT = REPO / "scripts" / "check_windows_shells.py"


def _run(*paths: Path, cwd: Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *[str(p) for p in paths]],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def test_the_scripts_own_doctests_run():
    """``testpaths = ["tests"]``, so nothing else would run them."""
    spec = importlib.util.spec_from_file_location("cws", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    result = doctest.testmod(mod, verbose=False)
    assert result.attempted and not result.failed, result


@pytest.mark.parametrize(
    "text, shown",
    [
        ("Run `make install-deps` from Git Bash.\n", "Git Bash"),
        ("Open a git-bash window.\n", "git-bash"),
        ("Install it in MSYS2 first.\n", "MSYS"),
        ("Use the UCRT64 shell.\n", "UCRT"),
        ("`C:\\msys64\\usr\\bin` on PATH\n", "msys"),
    ],
    ids=["git-bash", "hyphenated", "msys2", "ucrt64", "msys64-path"],
)
def test_each_forbidden_word_is_caught(tmp_path: Path, text, shown):
    """Every spelling the gate is meant to refuse, case-insensitively."""
    f = tmp_path / "page.md"
    f.write_text(text, encoding="utf-8")
    r = _run(f)
    assert r.returncode == 1, r.stdout
    assert f"{f}:1: {shown}" in r.stdout, r.stdout


def test_a_phrase_wrapped_across_a_line_is_caught(tmp_path: Path):
    """mdformat wraps a paragraph wherever it likes, so "Git" and "Bash"
    can land on two lines; the match is reported at the line it starts."""
    f = tmp_path / "page.md"
    f.write_text("one\nRun it from Git\nBash instead.\n", encoding="utf-8")
    r = _run(f)
    assert r.returncode == 1, r.stdout
    assert f"{f}:2: Git\\nBash" in r.stdout, r.stdout


@pytest.mark.parametrize(
    "text",
    [
        "MinGW is retired in 0.77.0; build with clang-cl.\n",
        "Run `jbx install-deps` from PowerShell.\n",
        "A digit bashed into place is not a shell.\n",
    ],
    ids=["mingw-history", "powershell", "word-boundary"],
)
def test_what_is_allowed(tmp_path: Path, text):
    """MinGW's retirement is history the docs keep, and PowerShell is the
    supported route; neither is a hit."""
    f = tmp_path / "page.md"
    f.write_text(text, encoding="utf-8")
    r = _run(f)
    assert r.returncode == 0, r.stdout


def test_the_scope_is_the_live_docs_only(tmp_path: Path):
    """With no arguments the script reads git's tracked docs/, README.md and
    mkdocs.yml, and nothing else: not the changelog, not an untracked page,
    not a file outside the scope."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    bad = "Use Git Bash.\n"
    for rel in (
        "docs/sub/page.md",
        "README.md",
        "mkdocs.yml",
        "docs/llms.txt",
        "bootstrap.toml",
        "CHANGELOG.md",
        "changelog.d/docs/x.md",
        "CONTRIBUTING.md",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(bad, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    (tmp_path / "docs" / "untracked.md").write_text(bad, encoding="utf-8")
    r = _run(cwd=tmp_path)
    assert r.returncode == 1, r.stdout
    for hit in (
        "docs/sub/page.md:1:",
        "README.md:1:",
        "mkdocs.yml:1:",
        "docs/llms.txt:1:",
        "bootstrap.toml:1:",
    ):
        assert hit in r.stdout.replace("\\", "/"), r.stdout
    for miss in ("CHANGELOG", "changelog.d", "CONTRIBUTING", "untracked"):
        assert miss not in r.stdout, r.stdout


@pytest.mark.parametrize(
    "spell",
    [
        lambda d: Path("CHANGELOG.md"),
        lambda d: d / "CHANGELOG.md",
        lambda d: Path("docs/../CHANGELOG.md"),
        lambda d: Path("changelog.d/docs/x.md"),
        lambda d: d / "docs" / ".." / "changelog.d" / "docs" / "x.md",
    ],
    ids=["relative", "absolute", "dotdot", "fragment", "abs-dotdot-fragment"],
)
def test_the_changelog_is_refused_as_an_argument(tmp_path: Path, spell):
    """An explicit file list cannot drag history into the gate either,
    however the path is spelled (Copilot's review of #3053)."""
    for rel in ("CHANGELOG.md", "changelog.d/docs/x.md", "docs/.keep"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("- MSYS2 support.\n", encoding="utf-8")
    r = _run(spell(tmp_path), cwd=tmp_path)
    assert r.returncode == 2, r.stdout
    assert "history" in r.stdout, r.stdout


@pytest.mark.parametrize(
    "name", ["CHANGELOG.md.notes.md", "changelog.d.md", "docs/CHANGELOG.md"]
)
def test_a_name_that_only_starts_like_history_is_read(tmp_path: Path, name):
    """Whole path components decide it: a neighbor whose name merely
    begins with the changelog's is a live page, and it is checked."""
    f = tmp_path / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("Use Git Bash.\n", encoding="utf-8")
    r = _run(Path(name), cwd=tmp_path)
    assert r.returncode == 1, r.stdout
    assert "Git Bash" in r.stdout, r.stdout


def test_the_repo_is_clean():
    """The gate over its real subject. Before the docs/windows.md edit this
    failed naming its two Git Bash lines."""
    r = _run()
    assert r.returncode == 0, r.stdout


def test_lint_runs_it():
    """Wired into the target CI runs, asked of make rather than grepped."""
    r = subprocess.run(
        ["make", "-nrR", "lint"],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    assert "check_windows_shells.py" in r.stdout, r.stdout[-2000:]
