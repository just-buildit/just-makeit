#!/usr/bin/env python3
"""Fail on live docs that send a Windows user to Git Bash, MSYS2 or UCRT.

The just-buildit org serves native Windows from PowerShell: just-bashit's
``get-jb.ps1``, a native ``jbx``, ``install-deps.ps1`` and
``setup-system.ps1``. Git Bash and an MSYS2/UCRT shell are not a supported
way to run the tools there -- the maintainer's decision on
just-buildit/just-bashit#269 and #270. jm's own Windows build is clang-cl
from a (Developer) PowerShell (gh-1368).

The docs had kept the older advice after that decision: ``docs/windows.md``
told the reader to run ``make install-deps`` "from Git Bash", which is the
one route the org no longer supports. A sentence like that is cheap to
write and expensive to read -- someone follows it, lands in an unsupported
shell, and files the result as a jm bug -- so this refuses it in lint
rather than trusting a review to remember.

What is matched, case-insensitively:

- ``git bash`` (also ``git-bash`` and ``gitbash``, and the two words split
  across a line break, which is how mdformat leaves a phrase it wrapped);
- ``msys`` (MSYS2, ``msys64``, an MSYS2 package name);
- ``ucrt`` (the MSYS2 UCRT64 environment and its ``ucrt64`` prefix).

What is deliberately NOT matched: ``mingw``. The docs name MinGW only to say
it is retired (0.77.0) -- the porting guide, the FAQ, troubleshooting, the
``platforms`` key's row in the configuration reference, and the Windows
page's list of what is gone. That is history the reader needs, so it must
stay, and every one of those lines is a statement about MinGW, not advice
to use it. An allow-list of those lines would be the alternative, and a
worse one: it is a second list of line numbers that ``make format``
reflows out from under it. Leaving MinGW out costs little, because the
shell a reader is sent to is what this gate is about, and the shells that
carry MinGW to a Windows user are MSYS2 and Git Bash, both matched.

Scope: tracked ``docs/**/*.md``, ``docs/**/*.txt`` (the site also
publishes ``llms.txt``), ``README.md``, ``mkdocs.yml`` and
``bootstrap.toml`` (whose comments windows.md sends a reader to) -- the
pages a user reads. ``CHANGELOG.md`` and ``changelog.d/`` are history (a
released note that once mentioned Git Bash is still true of its release),
so they are outside the scope by construction and refused as arguments too,
which keeps an explicit file list from reaching them by accident.

Usage::

    check_windows_shells.py [FILE ...]   # no arguments: the tracked docs

Exit 1 naming each hit as ``file:line: text``, 0 otherwise.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List

#: The forbidden guidance. ``\s*`` between "git" and "bash" lets the match
#: cross a line break, so a wrapped "Git\nBash" is still caught; ``\b`` keeps
#: it to whole words ("digit bash" is not "git bash").
FORBIDDEN = re.compile(r"\bgit[\s-]*bash\b|msys|ucrt", re.IGNORECASE)

#: The pages a user reads (git pathspecs; ``*`` crosses ``/`` in git's
#: default pathspec, so ``docs/*.md`` is every Markdown file under docs/).
SCOPE = (
    "docs/*.md",
    "docs/*.txt",
    "README.md",
    "mkdocs.yml",
    "bootstrap.toml",
)

#: History, never live guidance (see the docstring): the changelog file
#: itself, and every fragment under the ``changelog.d`` directory.
HISTORY_FILE = "CHANGELOG.md"
HISTORY_DIR = "changelog.d"


def is_history(path: Path) -> bool:
    """True when *path* is the changelog or a fragment beneath changelog.d/.

    The one test both the default file list and an explicit argument list
    go through. *path* is normalized against the working directory (the
    repo root, where lint runs) first, so the same file is classified the
    same way however it is spelled -- relative, absolute, or through
    ``..`` -- and the comparison is on whole path components, so a
    neighbor whose name merely starts with the changelog's is not history.

    Examples
    --------
    >>> is_history(Path("CHANGELOG.md"))
    True
    >>> is_history(Path.cwd() / "CHANGELOG.md")
    True
    >>> is_history(Path("docs/../changelog.d/docs/x.md"))
    True
    >>> is_history(Path("CHANGELOG.md.notes.md"))
    False
    >>> is_history(Path("changelog.d.md"))
    False
    >>> is_history(Path("docs/CHANGELOG.md"))
    False
    """
    parts = Path(os.path.relpath(os.path.abspath(path), os.getcwd())).parts
    return parts == (HISTORY_FILE,) or (
        len(parts) > 1 and parts[0] == HISTORY_DIR
    )


def tracked_docs() -> List[Path]:
    """Every tracked file in :data:`SCOPE` that is not :func:`is_history`."""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", *SCOPE],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    paths = [Path(name) for name in out.split("\0") if name]
    return [p for p in paths if not is_history(p)]


def findings(paths: List[Path]) -> List[str]:
    r"""One ``file:line: text`` entry per forbidden word in *paths*.

    The whole file is searched at once, so a match that spans a line break
    is found; it is reported at the line where it starts, with any newline
    inside it shown as ``\n``.

    Examples
    --------
    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> _ = (d / "a.md").write_text(
    ...     "Run it from Git\nBash, or MSYS2.\n", encoding="utf-8"
    ... )
    >>> [f.split(": ", 1)[1] for f in findings([d / "a.md"])]
    ['Git\\nBash', 'MSYS']
    >>> _ = (d / "b.md").write_text(
    ...     "MinGW is retired; use PowerShell.\n", encoding="utf-8"
    ... )
    >>> findings([d / "b.md"])
    []
    """
    out: List[str] = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for m in FORBIDDEN.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            shown = m.group(0).replace("\n", "\\n")
            out.append(f"{path}:{line}: {shown}")
    return out


def main(argv: List[str]) -> int:
    """Check *argv* (or the tracked docs); print and return the verdict."""
    paths = [Path(a) for a in argv] if argv else tracked_docs()
    history = [p for p in paths if is_history(p)]
    if history:
        print("ERROR: the changelog is history, not live docs; this gate")
        print("does not read it:")
        for p in history:
            print(f"  {p}")
        return 2
    found = findings(paths)
    if found:
        print("ERROR: live docs point a Windows user at Git Bash, MSYS2 or")
        print("UCRT, which just-buildit does not support (just-bashit#269,")
        print("#270):")
        for f in found:
            print(f"  {f}")
        print("")
        print("  Native Windows is PowerShell: get-jb.ps1, jbx, and clang-cl")
        print("  from a Developer PowerShell (docs/windows.md). Rewrite the")
        print("  line for PowerShell, or drop it.")
        return 1
    print(
        f"windows-shell-check: no Git Bash/MSYS2/UCRT guidance in "
        f"{len(paths)} files"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
