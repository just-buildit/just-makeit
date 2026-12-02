"""Which create-only files can be *behind*, and which merely differ (gh-949).

A **create-only** file is one `apply` writes when it is absent and never
rewrites. `status` copies the tree, replays the manifest over the copy and
diffs, so a create-only file is byte-identical on both sides *because neither
run touched it* — the diff is empty by construction rather than by the file
being current. Every such file is invisible to drift detection.

The set is far larger than the guarded ``if not path.exists()`` write sites
suggest. Measured on a plain cmake project with one object, `status` is blind
to 28 of its 32 manifest-owned files and sees drift in **four**: the umbrella
header, the component `CMakeLists.txt`, `<comp>_ext.c` and `<comp>.pyi`.
Create-only is a property of *`apply`'s reconciliation*, not of the syntax of
the write site — the eight guarded write sites account for well under half of
it, and the rest are files `jm new` writes once and nothing revisits. That is
why nothing here is derived from the write sites, and why
:mod:`tests.test_gh949_outdated` derives the set by corrupting each file and
asking `status` whether it noticed.

Reporting *every* create-only file whose bytes differ from jm's current render
would be worse than reporting none: `<comp>_core.c` holds the author's
algorithm and differs from its scaffold the moment the project is real, so a
whole-set diff marks every project outdated forever. The classification below
splits them on the one question that has a stable answer:

    Is jm's current render this file's **content**, or its **starting**
    content?

A file whose render is its content can be behind — jm would be right to offer
today's render as a wholesale replacement, and a difference means the project
is on an older one. That is :data:`JM`. A file whose render is starting content
cannot be behind: the difference *is* the author's work, and there is no
version for it to be behind. That is :data:`AUTHOR`.

Note this is deliberately not "who edits it". Authors edit their Makefile, and
`jm_test.h` is create-only precisely so a project may extend it; asked that way
the question has no stable answer and the boundary moves per reader.

The classification is a declared judgement — it is about intent, so it must be
— but it is not a list anyone maintains. Three derived checks hold it, all in
:mod:`tests.test_gh949_outdated`:

- the measured create-only set must be *exactly* the paths classified anything
  other than :data:`REWRITTEN` (:data:`RECONCILED` or :data:`DERIVED`). Equality both ways, so it fails on a new
  unclassified file **and** on a file quietly ceasing to be reconciled — which
  is how coverage disappears without anyone noticing;
- a pristine project must report nothing outdated, so a wrong :data:`JM` turns
  a brand-new project red in `make test` rather than turning every user's
  `status` into noise;
- no rule may match nothing, so the registry cannot keep entries for paths jm
  stopped emitting and read as broader coverage than it has.
"""

from __future__ import annotations

import functools
import os
import re
from pathlib import Path
from typing import NamedTuple

from . import _incpath as INC
from . import _textio
from . import _links as LK


# The four states a manifest-owned file can be in. Four rather than a bool
# because the measurement distinguishes four, and collapsing any pair hides a
# real difference: `partial` and `reconciled` are both "apply writes here" but
# only one is covered by the copy/diff, and `jm` and `author` are both
# create-only but only one can be behind.
JM = "jm"
"""Create-only, and jm's content. A difference means the project is behind."""

AUTHOR = "author"
"""Create-only, and the author's content. jm renders its *starting* content,
so a difference is the author's work and there is no version to be behind."""

PARTIAL = "partial"
"""Create-only as a whole file, but `apply` splices managed blocks into it.
A whole-file diff would report the author's own additions as jm being behind,
on every run. Per-block coverage is the right shape and is filed as gh-959."""

RECONCILED = "reconciled"
"""Not create-only: `apply` rewrites it, so `status`'s copy/diff already sees
drift in it. Present so the derivation gate can assert this file is *absent*
from the create-only set, which is what proves the set was measured."""

DERIVED = "derived"
"""Not create-only either: `apply` rewrites it, and `status`'s copy/diff sees
drift in it exactly as for :data:`RECONCILED`. The difference is its INPUTS:
it is computed from files in the tree that are the author's -- a sacred
header, a partially-owned binding fragment -- which legitimately differ from a
from-scratch build. So it must follow the tree, not a fresh render, and an
oracle comparing it against a rebuild from the manifest alone (gh-1181) would
be asserting the sacred/glue contract away. Its own oracle is whatever it
exists to feed: for gh-1361's link table, the linker."""

KINDS = (JM, AUTHOR, PARTIAL, RECONCILED, DERIVED)

#: The kinds `apply` rewrites wholesale -- everything that is NOT create-only.
REWRITTEN = (RECONCILED, DERIVED)


class Rule(NamedTuple):
    """One classification, matched against a project-relative POSIX path.

    ``pattern`` is a glob in which ``*`` stays inside one path segment and
    ``**`` crosses ``/`` (:func:`_compile`). The crossing is spelled where it
    is meant: ``src/**/tests/*.py`` covers a dotted module's nested
    ``src/pkg/dsp/filters/tests/`` as well as the flat case. It used to be
    :mod:`fnmatch`, whose every ``*`` crosses ``/``, and the umbrella's
    ``native/inc/*.h`` then claimed every header under ``native/inc/`` --
    the author's too (gh-1659).

    A header's pattern starts ``inc:`` and is matched against
    :func:`_incpath.layout_free`'s name for the path, which is the same in
    both header layouts (gh-1583) -- so no rule spells the layout, and
    ``{pkg}`` is the project's name. That is why :func:`classify` takes the
    project.

    ``why`` is printed nowhere; it is the record of the judgement, which is the
    part that goes stale silently when it lives only in a reviewer's head.
    """

    pattern: str
    kind: str
    why: str

    @property
    def versioned(self) -> bool:
        """True when a difference from jm's render means *outdated*."""
        return self.kind == JM


def _native_glob(kind: str) -> str:
    """The rule pattern for every generated native file of *kind*, in both
    layouts (gh-2423): directly in its tree, or below it at any depth.

    >>> _native_glob("bench")
    'native/benchmarks/**bench_*_core.c'
    """
    tree, name = INC.NATIVE_FILES[kind]
    return f"{tree}/**{name.format('*')}"


# First match wins, so the specific entries precede the general ones.
RULES: tuple[Rule, ...] = (
    # ── jm's content: a difference means the project is on an older jm ──
    Rule(
        "Makefile",
        JM,
        "jm defines the target set; v0.58 added compile-commands and tidy to"
        " it, which is the migration that motivated gh-949.",
    ),
    Rule(
        ".clang-tidy",
        JM,
        "jm's check selection. gh-941 was this file shipped dead; a project"
        " carrying the dead one wants to hear about it.",
    ),
    Rule(
        ".clang-format",
        JM,
        "jm's house style for generated C. A project that has taken it over"
        " says so with status_allow, as for any other JM file.",
    ),
    Rule(".gitignore", JM, "jm's ignore set, tracking what jm builds."),
    Rule(
        ".gitattributes",
        JM,
        "keeps a Windows checkout LF, which is what jm renders and `status`"
        " compares against (gh-1641). Create-only so a project may add its"
        " own attributes (LFS patterns, say) -- reported, as .gitignore is.",
    ),
    Rule(
        "CMakePresets.json",
        JM,
        "jm's IDE configure line (gh-1376). A project's own presets belong in"
        " CMakeUserPresets.json, which CMake reads beside it and jm ignores.",
    ),
    Rule("Doxyfile", JM, "jm's doxygen configuration."),
    Rule("zensical.toml", JM, "jm's docs-site configuration."),
    Rule("bootstrap.toml", JM, "jm's CI bootstrap declaration."),
    # gh-1589: the packaging templates, owned exactly as the scaffolded test
    # is (gh-1489): born with the token, rendered whole by `apply` while it is
    # there. A project scaffolded before the token has none, so these are
    # never reported OUTDATED -- `status`'s PACKAGING section reports such a
    # file instead, and `jm adopt --packaging` hands it to jm.
    Rule(
        "cmake/*.pc.in",
        RECONCILED,
        "the pkg-config template, jm's while it carries `# jm:generated`;"
        " every value in it arrives through a CMake variable (gh-1589).",
    ),
    Rule(
        "cmake/*-config.cmake.in",
        RECONCILED,
        "the find_package config template, jm's while it carries"
        " `# jm:generated` (gh-1589).",
    ),
    Rule("inc:jm_perf.h", JM, "the JM_DEFINE_STEPS macro is jm's."),
    Rule("inc:jm_simd.h", JM, "jm's SIMD helpers."),
    Rule("inc:clib_common.h", JM, "jm's shared C preamble."),
    Rule("inc:pyex_common.h", JM, "jm's CPython glue preamble."),
    Rule(
        INC.harness_rel(INC.TESTS_DIR),
        JM,
        "jm's assertion harness (gh-934). Create-only so a project may extend"
        " it — which is the reason to *report* rather than rewrite, not a"
        " reason to treat the harness as the author's.",
    ),
    Rule(INC.harness_rel(INC.BENCH_DIR), JM, "jm's timing harness."),
    # ── `apply` writes here, but only into managed blocks ────────────────
    Rule(
        "CMakeLists.txt",
        PARTIAL,
        "`apply` splices the external-deps and components blocks into the real"
        " tree and rewrites nothing else, so a whole-file diff would report"
        " the author's own targets as jm being behind, forever. gh-959.",
    ),
    # ── the author's content: there is no version to be behind ───────────
    Rule(
        "pyproject.toml",
        AUTHOR,
        "the author's dependencies, metadata and tool configuration.",
    ),
    Rule("README.md", AUTHOR, "the author's prose."),
    Rule("docs/**", AUTHOR, "the author's prose."),
    Rule(
        "inc:**/*_core.h",
        AUTHOR,
        "sacred: the author's struct and inline step() body.",
    ),
    Rule(
        f"{INC.SRC_DIR}/*/*_core.c", AUTHOR, "sacred: the author's algorithm."
    ),
    Rule(f"{INC.SRC_DIR}/*_lib.c", AUTHOR, "a stub the author fills in."),
    Rule(
        _native_glob("test"),
        AUTHOR,
        "the author's C tests; the scaffold is a seed (gh-806 counts its"
        " checks precisely because it is expected to grow).",
    ),
    Rule(_native_glob("bench"), AUTHOR, "the author's C bench."),
    # gh-1404: ABOVE the author's-tests rule below, because that rule's
    # `*.py` matches this file too and first-match-wins -- the invariants would
    # otherwise be classified as the author's and never refreshed, which is
    # the exact wall that put them in a file of their own.
    Rule(
        "src/**/tests/test_*_invariants.py",
        DERIVED,
        "the element contract jm derives from `[[<obj>.records]]` and the"
        " members referencing it (gh-1404). jm's, not the author's.",
    ),
    # gh-1489: ABOVE the author's-tests rule for the same first-match reason.
    # Born carrying the ownership token, and `apply` renders it whole while
    # the token is there -- so `status`'s copy/diff sees its drift. Once the
    # author deletes the token (or on a project scaffolded before it) apply
    # never writes it; classified here all the same, which only means it is
    # never reported OUTDATED -- the safe direction for a file that is theirs.
    Rule(
        "src/**/tests/test_*.py",
        RECONCILED,
        "the scaffolded test, jm's while it carries `# jm:generated` and the"
        " author's once they delete it (gh-1489).",
    ),
    Rule(
        "src/**/tests/*.py",
        AUTHOR,
        "the author's Python tests, plus the empty package __init__.",
    ),
    # gh-1528: the scaffolded benchmark, owned exactly as the test above is,
    # and ABOVE the author's-benchmarks rule for the same first-match reason.
    Rule(
        "src/**/benchmarks/bench_*.py",
        RECONCILED,
        "the scaffolded benchmark, jm's while it carries `# jm:generated`"
        " and the author's once they delete it (gh-1528).",
    ),
    Rule("src/**/benchmarks/*.py", AUTHOR, "the author's Python benchmarks."),
    Rule(
        "benchmarks/history/**",
        AUTHOR,
        "a placeholder and the project's own dated snapshots.",
    ),
    # BELOW the two rules above, deliberately: `**` crosses `/`, so this
    # also matches `src/pkg/tests/__init__.py`, and first-match-wins is
    # what keeps those empty package markers with the author's files.
    Rule(
        "src/**/__init__.py",
        PARTIAL,
        "`apply` splices each component's import line in and leaves the rest,"
        " including whatever the package re-exports, alone. gh-959.",
    ),
    Rule(
        f"{INC.SRC_DIR}/*/*_ext_*.c",
        PARTIAL,
        "a module's per-object binding fragment — sacred, but `_docsync`"
        " refreshes its runtime __doc__ on every apply. gh-959.",
    ),
    Rule(
        "objects/*.toml",
        AUTHOR,
        "a split-layout manifest fragment: jm's INPUT, not its output. Nothing"
        " here has a jm version to be behind.",
    ),
    Rule("modules/*.toml", AUTHOR, "as objects/*.toml above."),
    # ── not create-only: `status` already covers these ───────────────────
    # Declared rather than omitted so the derivation gate can assert they are
    # ABSENT from the measured create-only set. An omitted entry proves
    # nothing; this one fails the moment `apply` stops rewriting one of them,
    # which is exactly how a file becomes invisible without anyone noticing.
    Rule(
        "inc:{pkg}.h",
        RECONCILED,
        "the umbrella header — `apply` refreshes its include list. Matched by"
        " its name: an `inc:*.h` glob claimed every author header beside it"
        " as jm's (gh-1659).",
    ),
    # gh-1659: these two were classified only by that glob crossing `/`,
    # which is why neither had a rule of its own.
    Rule(
        "inc:**/*_bridge.h",
        RECONCILED,
        "a composer module's seam prototypes (gh-998): jm's, reconciled from"
        " the replay like the module's `_ext.c`.",
    ),
    Rule(
        "inc:**/*_procglobal.h",
        RECONCILED,
        "the `process_global` contract header (gh-1117), reconciled from the"
        " replay (gh-1140).",
    ),
    Rule(
        f"{INC.SRC_DIR}/*/CMakeLists.txt",
        RECONCILED,
        "regenerated per component from the manifest.",
    ),
    Rule(f"{INC.SRC_DIR}/*/*_ext.c", RECONCILED, "generated CPython glue."),
    Rule(
        _native_glob("symbols"),
        DERIVED,
        "the link-check table `apply` derives from the binding and header as"
        " they stand in the tree -- which is what compiles (gh-1361).",
    ),
    Rule(
        f"{INC.APP_DIR}/*",
        RECONCILED,
        "`jm app`'s executable. Classified from the measurement, against the"
        " first guess: `[[app]]` is in the manifest, so a replay re-runs the"
        " verb and `apply` rewrites the file wholesale. Its banner invites"
        " the author to edit it anyway and nothing preserves that — gh-962.",
    ),
    Rule("src/**/*.pyi", RECONCILED, "generated type stubs."),
)


#: Files jm used to write under another name: ``(old, new)``. gh-1472.
#:
#: The one declaration three commands read, so they cannot disagree about a
#: rename: `apply` does not create *new* while *old* is there (a fresh
#: default beside the author's file silently drops whatever they added to
#: it -- ``[runtime.*]`` packages, for ``jb.toml``); `upgrade` renames *old*
#: to *new*, edits and all; and `status` names *old* until it is gone.
#:
#: A pair may name the project: ``{pkg}`` is its name, ``{pkg_hyphen}`` the
#: same with ``-`` for ``_``. Such a pair is read only in a project whose
#: manifest names it, and is no rename at all when the two spell the same.
RENAMED: "tuple[tuple[str, str], ...]" = (
    # gh-935: the bootstrap declaration is named for what it is, not for
    # the tool that first read it.
    ("jb.toml", "bootstrap.toml"),
    # gh-1581: the .pc template is named for the library, as the .pc it
    # configures is -- the file name IS the pkg-config package name.
    ("cmake/{pkg_hyphen}.pc.in", "cmake/{pkg}.pc.in"),
)


def _renames(root: Path) -> "list[tuple[str, str]]":
    """`RENAMED` with the project's name filled in for *root*, then every
    generated native file's move from the other layout's place to the one
    *root*'s ``[project] layout`` declares (gh-2423,
    :func:`_incpath.relocations`) -- a rename by another name: `apply` must
    not create the file beside the author's copy, and the copy moves."""
    from . import _config as C

    pkg = ""
    out: "list[tuple[str, str]]" = []
    if LK.is_file(
        root / C.FILENAME,
        LK.absent("whether a path _renames writes or reads is there"),
    ):
        out += INC.relocations(root)
    for old, new in RENAMED:
        if "{" in old + new:
            if not pkg:
                if not LK.is_file(
                    root / C.FILENAME,
                    LK.absent(
                        "whether a path _renames writes or reads is there"
                    ),
                ):
                    continue
                pkg = C.project_name(C.load(root))
            names = {"pkg": pkg, "pkg_hyphen": pkg.replace("_", "-")}
            old, new = old.format(**names), new.format(**names)
            if old == new:
                continue
        out.append((old, new))
    return out


def superseded(root: Path) -> "list[tuple[str, str]]":
    """The `RENAMED` pairs whose OLD file is still in *root*.

    >>> import tempfile
    >>> d = Path(tempfile.mkdtemp())
    >>> superseded(d)
    []
    >>> _ = (d / "jb.toml").write_text("")
    >>> superseded(d)
    [('jb.toml', 'bootstrap.toml')]
    """
    return [
        (old, new)
        for old, new in _renames(root)
        if LK.is_file(
            root / old,
            LK.check("whether a path superseded asks about is there"),
        )
    ]


def relocating(root: Path) -> "list[tuple[str, str]]":
    """The :func:`superseded` pairs `apply` moves itself: the native
    layout's (gh-2423, :func:`_incpath.relocations`), whose new place the
    build already names. Every other rename waits for `upgrade` (gh-1472).

    gh-2429: `status` lists one of these once, as the move it is, not also
    as a file `apply` will create, and names `apply` as the command.
    """
    from . import _config as C

    if not LK.is_file(
        root / C.FILENAME,
        LK.check("whether a path relocating asks about is there"),
    ):
        return []
    moves = set(INC.relocations(root))
    return [pair for pair in superseded(root) if pair in moves]


@functools.lru_cache(maxsize=None)
def _compile(pattern: str, pkg: str) -> "re.Pattern[str]":
    """*pattern* as an anchored regex, with ``{pkg}`` filled in.

    ``**`` matches anything, ``/`` included; ``*`` anything but ``/``; every
    other character itself. Nothing else is special -- no rule needs ``?`` or
    a character class, and a grammar with fewer meanings has fewer ways to
    match what it was not written for.

    >>> bool(_compile("inc:*.h", "p").match("inc:p/helper.h"))
    False
    >>> bool(_compile("src/**/tests/*.py", "p").match("src/p/a/b/tests/t.py"))
    True
    >>> bool(_compile("inc:{pkg}.h", "p").match("inc:p.h"))
    True
    """
    parts = re.split(r"(\*\*|\*)", pattern.replace("{pkg}", pkg))
    body = "".join(
        ".*" if p == "**" else "[^/]*" if p == "*" else re.escape(p)
        for p in parts
    )
    return re.compile(body + r"\Z")


def _name(rel_posix: str, owner: "INC.Owner") -> str:
    """The name *rel_posix* is matched by: a header below the ``-I`` root by
    its layout-free ``inc:`` name, so ``native/inc/p.h`` and
    ``native/inc/p/p.h`` are both ``inc:p.h``; a file in a component's
    source directory by the name it has in the flat layout
    (:func:`_incpath.src_layout_free`, gh-2459); anything else by its path.

    Only below the ``-I`` root: :func:`_incpath.layout_free` also names an
    INSTALLED copy ``inc:``, and a copy under ``install/include/`` is not a
    file `apply` writes."""
    if rel_posix.startswith(INC.INC_DIR + "/"):
        return INC.layout_free(rel_posix, owner)
    if rel_posix.startswith(INC.SRC_DIR + "/"):
        return INC.src_layout_free(rel_posix, owner)
    return rel_posix


def classify(rel_posix: str, owner: "INC.Owner") -> Rule | None:
    """Return the first rule matching *rel_posix*, or None if unclassified.

    *owner* is the project (its root, or its manifest), because the
    umbrella header is named for it: ``native/inc/<pkg>.h``, or
    ``native/inc/<pkg>/<pkg>.h`` in the prefixed layout. Any other header
    beside it is the author's, and is None here (gh-1659).

    An unclassified path is never reported outdated — the safe direction at
    runtime, since the cost of a false OUTDATED is a user chasing a difference
    that is their own work. It is a hard failure in the test suite instead,
    where the cost of missing one is a line nobody reads.

    >>> o = {"project": {"name": "p", "schema": "8"}}
    >>> classify("native/inc/p/p.h", o).kind
    'reconciled'
    >>> classify("native/inc/p.h", o).kind
    'reconciled'
    >>> classify("native/inc/p/helper.h", o) is None
    True
    """
    from . import _config as C

    name = _name(rel_posix, owner)
    pkg = C.project_name(INC.manifest(owner))
    for rule in RULES:
        if _compile(rule.pattern, pkg).match(name):
            return rule
    return None


def is_versioned(
    path: str, root: "INC.Owner | str | os.PathLike[str]"
) -> bool:
    """Whether jm compares *path* against its current render.

    Public as ``just_makeit.is_versioned`` (gh-2455). ``jm status``
    reports a file OUTDATED when it is versioned and its bytes differ
    from what jm renders today. A file that is not versioned is never
    reported, however far it has drifted: either its render is only
    starting content (the author's ``<comp>_core.c``), or jm writes
    all or part of it on every ``jm apply``, and ``jm status`` sees its
    drift another way.

    That makes an empty OUTDATED list ambiguous to a gate built on
    ``jm status --check``: it reads the same whether every compared file
    is current or jm has stopped comparing one. Asking this function,
    per committed file, whether jm still compares it tells the two
    apart -- a release that reclassified a vendored header would turn
    that question red instead of leaving the gate green for good.

    The answer comes from the same classification ``jm status`` uses, so
    it cannot disagree with what ``status`` reports. It depends only on
    *path* and the project's manifest: *path* need not exist, and its
    contents are never read.

    Parameters
    ----------
    path : str
        The file, relative to the project root, with ``/`` separators
        on every platform: ``"native/tests/jm_test.h"``.
    root : str or os.PathLike
        The project root: the directory holding ``just-makeit.toml``.
        The manifest decides the header layout and the package name,
        which the umbrella header and every header under ``native/inc``
        are matched by.

    Returns
    -------
    bool
        True when a difference between *path* and jm's current render
        of it means ``jm status`` reports it OUTDATED. False for a file
        whose differences are the author's own work, for one jm
        writes all or part of on every ``jm apply``, and for one jm
        does not write.

    Raises
    ------
    FileNotFoundError
        If *root* holds no ``just-makeit.toml``. A root that is not the
        project -- the wrong working directory, a typo -- would
        otherwise be answered from an empty manifest, and a gate handed
        it would get a confident answer about no project at all.

    See Also
    --------
    ``just_makeit.load_manifest`` reads the manifest this consults.

    Examples
    --------
    In a project, the test harness jm vendors is compared, and the
    author's algorithm is not:

    >>> import pathlib, shutil, tempfile
    >>> from just_makeit import is_versioned
    >>> root = pathlib.Path(tempfile.mkdtemp())
    >>> _ = (root / "just-makeit.toml").write_text(
    ...     '[project]\\nname = "demo"\\nversion = "0.1.0"\\n'
    ... )
    >>> is_versioned("native/tests/jm_test.h", root)
    True
    >>> is_versioned("native/src/gain/gain_core.c", root)
    False
    >>> is_versioned("native/tests/jm_test.h", str(root))
    True

    A directory that is not a project is refused, not answered:

    >>> is_versioned("native/tests/jm_test.h", root / "native")
    ... # doctest: +ELLIPSIS
    Traceback (most recent call last):
    ...
    FileNotFoundError: no just-makeit.toml in ...
    >>> shutil.rmtree(root)
    """
    # A str root is a path, as everywhere else in the public API; inside
    # jm a str owner is refused as a bare package name (gh-1583), so it
    # is made a Path here rather than passed through. A manifest dict is
    # jm's own owner form and is passed as is.
    if isinstance(root, (str, os.PathLike)):
        from . import _config as C

        root = Path(root)
        # `_incpath.manifest` searches upward and reads no manifest as an
        # empty one, which is right for jm probing a path and wrong for a
        # caller who named a project root (`load_manifest` refuses it the
        # same way). `outdated`'s root is `status`'s, which has already
        # refused a root with no manifest.
        if not LK.is_file(
            root / C.FILENAME,
            LK.check("whether a path is_versioned asks about is there"),
        ):
            raise FileNotFoundError(f"no {C.FILENAME} in {root}")
    rule = classify(path, root)
    return rule is not None and rule.versioned


def outdated(root: Path, replay_root: Path) -> list[str]:
    """Versioned files in *root* whose bytes differ from *replay_root*.

    *replay_root* is the tree `apply` builds by replaying the manifest from
    scratch — jm's current render of the whole project, already put through the
    project's own C and Python formatting passes so both sides are comparable.
    It is used rather than re-rendering the templates here because a second
    template-to-path map beside the one `apply` already builds is a peer
    implementation, and peer implementations in this codebase have drifted
    every time.

    Returned paths are project-relative POSIX strings, sorted.

    `.clang-format` was the one file this could never report, and the reason
    was structural rather than an omission here: the replay grew no
    `.clang-format` of its own, and `apply` copied the *real* one in before
    the formatting passes, so the file compared was the project's own and was
    equal by construction. gh-960 closed that by threading the project's
    ``c_style`` / ``c_format_command`` through `_apply._replay` — the replay
    renders its own style file, and the copy that formats both trees alike is
    now undone before the snapshot this function reads.
    """
    from . import _apply

    found: list[str] = []
    for src in sorted(
        LK.rglob(
            replay_root,
            "*",
            why=LK.check("the create-only files that are behind"),
        )
    ):
        if not LK.is_file(
            src, LK.check("whether a path outdated asks about is there")
        ):
            continue
        rel = src.relative_to(replay_root)
        if _apply.is_skipped(rel):
            continue
        rel_posix = rel.as_posix()
        if not is_versioned(rel_posix, root):
            continue
        dst = root / rel
        # A file absent from the real tree is MISSING, which `apply` fixes and
        # `status` already reports. Outdated is only about a file that is
        # there and behind.
        if not LK.is_file(
            dst, LK.check("whether a path outdated asks about is there")
        ):
            continue
        # gh-1641: modulo line endings. A CRLF checkout of a current file is
        # not behind, and "adopt today's render" is the wrong advice for it.
        if _textio.lf(dst.read_bytes()) != _textio.lf(src.read_bytes()):
            found.append(rel_posix)
    return sorted(found)


def missing_anchors(root: Path, replay_root: Path) -> list[tuple[str, str]]:
    """`PARTIAL` files in *root* that have lost a splice anchor jm renders.

    Returns ``(path, anchor)`` pairs, project-relative POSIX and sorted.

    A `PARTIAL` file cannot be diffed whole — `apply` writes only into the
    regions it owns and the rest is the author's, so a byte comparison would
    report their work as jm being behind, forever. What *can* be compared
    without reading a line the author wrote is whether the **anchors those
    writes are placed against** are still there. They are machine-written
    comments that exist for nothing else, so a project is missing one because
    an older jm never emitted it or because an edit removed it — never because
    the author meant something by it.

    This is not a cosmetic finding. Every cmake splice locates its anchor by
    string and returns "nothing changed" when it is absent, which is
    indistinguishable from "already correct" — so gh-975's project lost its
    module wiring entirely with `apply` printing nothing and `status --check`
    exiting 0 over a tree whose extension was never built.

    Compared against the replay for `outdated`'s reason: it is jm's current
    render, so the anchor set follows the templates with nothing here to keep
    in step. An anchor jm no longer emits stops being required the moment the
    template drops it, and one it starts emitting is required from that moment.
    Which strings are anchors is `_apply.CMAKE_SPLICE_ANCHORS`, the same map the
    splices themselves read.
    """
    from . import _apply

    found: list[tuple[str, str]] = []
    for src in sorted(
        LK.rglob(
            replay_root,
            "*",
            why=LK.check("the anchors a create-only file lacks"),
        )
    ):
        if not LK.is_file(
            src, LK.check("whether a path missing_anchors asks about is there")
        ):
            continue
        rel = src.relative_to(replay_root)
        if _apply.is_skipped(rel):
            continue
        rel_posix = rel.as_posix()
        rule = classify(rel_posix, root)
        if rule is None or rule.kind != PARTIAL:
            continue
        dst = root / rel
        # Absent altogether is MISSING, which `apply` fixes and `status`
        # already reports; there is no anchor question to ask about it.
        if not LK.is_file(
            dst, LK.check("whether a path missing_anchors asks about is there")
        ):
            continue
        rendered = src.read_text(encoding="utf-8")
        real = dst.read_text(encoding="utf-8")
        for anchor in _apply.CMAKE_SPLICE_ANCHORS:
            if anchor in rendered and anchor not in real:
                found.append((rel_posix, anchor))
    return sorted(found)
