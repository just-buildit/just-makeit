"""The one reader of ``#include`` directives and what each one names
(gh-2962).

``jm remove`` asks it which files that stay still include a file the remove
deletes, and ``jm status`` / ``jm remove method`` ask it which includes in a
component's ``_core.h`` nothing needs. Both go through :func:`scan`, which
reads directives as code through ``_docsync._code_mask`` (a directive inside
a comment or a string is not one) and resolves each as the compiler would:
from the including file's own directory for the quoted form, then the
``-I`` directories (``native/inc`` and every ``extra_include_dirs``).

Limits, stated in ``docs/commands/extend.md``: a conditional directive is
read as if its condition held (an include under ``#if 0`` is still named,
since the author can delete that line); ``#include MACRO`` names nothing
jm can read, so :func:`scan` reports it as unresolved and the caller warns.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import NamedTuple

from . import _config as C
from . import _incpath as INC

#: The C and C++ suffixes that can hold a directive (`_upgrade._C_SUFFIXES`).
C_SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"}

# A directive that is spelled `#include <something not a quote or bracket>`:
# a macro expands to its operand, which no text reader can follow.
_MACRO_INCLUDE_RE = re.compile(
    r"^[ \t]*(?P<hash>#)[ \t]*include[ \t]*(?![\"<\s])(?P<what>[^\n]+)",
    re.MULTILINE,
)


class Include(NamedTuple):
    """One ``#include`` that names a file the project holds."""

    file: Path  #: the file the directive is in
    line: int  #: its 1-based line
    spelled: str  #: the path between the delimiters, as written
    target: Path  #: the file it finds, NOT with symlinks followed
    tail: str  #: what follows the closing delimiter on the line


def norm(path: Path) -> str:
    """*path* made absolute and lexically normalised (``..`` folded), with
    symlinks NOT followed: the name the compiler opened it by."""
    return os.path.abspath(path)


def search_dirs(root: Path, cfg: dict) -> "list[Path]":
    """The ``-I`` directories of the project at *root*: ``native/inc`` first,
    then every plain ``extra_include_dirs`` entry of a component or a module
    (one holding a ``${VAR}`` names a place outside the tree and is left)."""
    out = [INC.inc_dir(root)]
    raw: "list[str]" = []
    for comp in C.components(cfg):
        raw += list(C.component_extra_include_dirs(cfg, comp))
    for mod in C.modules(cfg):
        raw += list(C.extra_include_dirs(cfg, mod))
    for d in raw:
        if "$" not in d and (root / d) not in out:
            out.append(root / d)
    return out


def find(
    root: Path, cfg: dict, spelled: str, here: "Path | None" = None
) -> "Path | None":
    """The file ``#include "<spelled>"`` finds, or ``None``.

    *here* is the including file's directory, tried first as the quoted form
    does; ``None`` skips it (a manifest key has no includer).
    """
    cands = [] if here is None else [here / spelled]
    cands += [d / spelled for d in search_dirs(root, cfg)]
    return next((c for c in cands if c.is_file()), None)


def project_c_files(root: Path) -> "list[Path]":
    """Every C or C++ file of the project (`_upgrade._project_files`)."""
    from . import _upgrade

    return _upgrade._project_files(root, lambda p: p.suffix in C_SUFFIXES)


def scan(
    root: Path, cfg: dict, files: "list[Path]"
) -> "tuple[list[Include], list[tuple[Path, int, str]]]":
    """Every directive of *files* that names a file, and every one that
    cannot be read.

    Returns ``(includes, unresolved)``. An include is listed only when it
    finds a file; a system header (``<stdio.h>``) or a generated one that is
    not there names nothing here. *unresolved* is ``(file, line, text)`` for
    each ``#include MACRO``.
    """
    from ._docsync import _code_mask
    from ._init import _include_lines

    found: "list[Include]" = []
    unresolved: "list[tuple[Path, int, str]]" = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        for m, spelled, tail in _include_lines(text):
            here = f.parent if m.group("open") == '"' else None
            hit = find(root, cfg, spelled, here)
            if hit is not None:
                line = text.count("\n", 0, m.start("hash")) + 1
                found.append(Include(f, line, spelled, hit, tail))
        mask = _code_mask(text)
        for m in _MACRO_INCLUDE_RE.finditer(text):
            if mask[m.start("hash")] == "#":
                line = text.count("\n", 0, m.start("hash")) + 1
                unresolved.append((f, line, m.group("what").strip()))
    return found, unresolved
