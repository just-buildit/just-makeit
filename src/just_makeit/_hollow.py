"""_hollow.py — targets that pass without covering anything (gh-806).

Three findings, one failure mode: **a build target that reports success
while covering nothing.** All are silent by construction, which is why they are
expensive — a red target gets fixed the day it appears.

Orphans
-------
`jm apply` materialises ``native/tests/test_<comp>_core.c`` and
``native/benchmarks/bench_<comp>_core.c`` for every component in the manifest,
and re-renders the CMake that builds *those names*. Rename a component and the
old files stay on disk under the old name, referenced by nothing, while a fresh
scaffold takes over their target.

Measured on doppler, twice in the same component: a hand-written 5.5 KB
four-arm benchmark and a **500-line** test suite were both displaced by
scaffolds during a ``telemetry`` -> ``dp_tlm`` migration. The benchmark half at
least wrote an empty ``benchmarks[]`` array. The test half was worse, for the
one reason that decides everything here: **it passed.** A scaffold compiles,
runs, prints ``test_dp_tlm_core PASSED`` and is counted, so ``ctest`` reports
"100% tests passed" with the real suite missing from the denominator. That tree
was green for weeks.

The detected property is not "was renamed" — jm has no memory of the previous
name and does not need one. It is the thing that is actually wrong and is
directly checkable: **a C source sitting in the canonical test/bench directory
that no build file compiles.** That is strictly more general than rename
detection (it also catches a target deleted by hand, or a file added to the
directory and never wired) and it cannot go stale.

Silent benchmarks
-----------------
A ``no_step`` component's benchmark has no ``step()`` to time, and every one of
its methods may be a shape `_bench_method_block` skips — ``variable_output``,
``out_type``, ``varargs``, ``codec``. doppler's had **eight** methods and timed
none of them, so the target built, ran, and wrote an empty ``benchmarks[]``.
That is defensible behaviour and a terrible thing to discover from an empty
JSON file six months later, so jm says it once, at apply time, where it is
actionable.

Read from the emitted source, never predicted from the manifest — the
`_codecheck` precedent. A hand-edited benchmark that added its own timing loop
is not silent, and a manifest-side prediction would call it one.

What the source scan looks at is the ONE thing every measurement has to pass
through: the ``jm_bench_t`` accumulator the file hands to
``jm_bench_write_json`` (gh-1691). It used to look for a call spelled
``jm_bench_add(``, which is a guess about the author's call graph, and doppler
showed where that guess is wrong -- its benchmarks record through
``dp_bench_record(&_bench, ...)``, a helper in a project header that calls
``jm_bench_add`` itself, and every one of them was reported as measuring
nothing while writing 4-7 entries. A source scan cannot see into that header,
and getting smarter about which calls might record is the wrong direction. So
the scan says less instead: a file is silent only when its accumulator is
declared in it and touched by nothing but that declaration and the write. Any
other mention -- a ``jm_bench_add``, a wrapper defined in the file or in a
header, a pointer taken to it -- is code jm cannot see the end of, and it
stays quiet.

What still escapes it, stated: a helper that receives the accumulator and
records nothing is not reported (the miss is in the cheap direction, and
`jm bench` reports that binary as ``silent`` from the JSON it actually wrote);
and a header MACRO that names the accumulator itself, so the file never spells
it, would still be called silent. The runtime verdict is the authoritative
one; this scan is the advance notice for a tree nobody has benchmarked yet.

Unrun benchmarks
----------------
``jm bench`` runs exactly one target per benchmark it knows of:
``bench_<s>_core`` for each ``s`` in `_bench.runnable_comps` (gh-1023). A
target over a benchmark source under any other name is built on every build
and run by nothing, and neither finding above sees it: its source IS compiled,
so it is no orphan, and it never runs, so it cannot be silent (gh-2494).

Measured on doppler: a component merge moved one benchmark into a hand-owned
``*_extra.cmake`` as ``add_executable(bench_correlator_1d ...)``, and an A/B
of the merge found all ten of its rows missing while ``make bench`` and
``jm status --check`` were both green.

The detected property is lexical, like everything here: an
``add_executable(<name> ...)`` in a build file this module already reads,
where the name starts with ``bench_`` or the call names a file under the
benchmark tree, and the name is not one ``jm bench`` runs. The run set is
asked of `_bench.runnable_comps`, never restated, so "what ``jm bench``
runs" has one definition. A target run some other way on purpose (doppler's
``bench_stream`` has its own ``make bench-stream``) is allowed by the key
``<build file>:<target>``.

What this does *not* fix
------------------------
The generated C is create-only, so the runtime half of gh-806 — a test that
prints how many checks it ran, a `jm_bench_write_json` that says when it wrote
nothing — reaches new components only. Existing trees are served by this scan,
which needs nothing but the files already on disk.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import _config as C
from . import _incpath as INC
from . import _render as R
from . import _targets
from . import _links as LK

#: Where jm puts each kind of generated C target, and the filename shape it
#: uses. A file in one of these directories matching the pattern is jm-shaped
#: whether or not jm wrote it, which is exactly the population worth checking.
#: gh-2423: read off `_incpath.NATIVE_FILES`, the one table of where they go.
_KINDS = tuple(
    (
        kind,
        tree,
        name,
        re.compile("^" + re.escape(name).replace(r"\{\}", r"(\w+)") + r"\Z"),
    )
    for kind, (tree, name) in INC.NATIVE_FILES.items()
    if kind != "symbols"
)

#: The call that writes a benchmark's JSON, capturing the accumulator it is
#: written FROM (``&_bench`` in every file jm scaffolds). Matched on the code
#: mask, never the raw text: gh-840 put a worked ``jm_bench_add(&_bench, ...)``
#: into the ``TODO`` comment of every benchmark jm could not populate -- the
#: exact population this detector exists to find -- and a scan that read
#: comments matched the instructions saying the file is empty and called it
#: full.
_BENCH_WRITE = re.compile(r"\bjm_bench_write_json\s*\(\s*&?\s*(\w+)\b")

#: A build file that enumerates sources by wildcard tells us nothing about
#: which ones it picked up, so the scan stands down rather than guessing.
#: False positives here send an author to delete a file that *is* built.
_GLOB_HINT = re.compile(r"file\s*\(\s*glob", re.I)


#: What a reader is told when `orphans` returns ``None``. One string, because
#: `jm status` and `jm apply` both report the stand-down and a gate that is
#: described two ways is a gate a reader learns to skim. Phrased as "did not
#: run", never as a finding: there is nothing to fix, and nothing `jm apply`
#: could do about it if there were.
UNCHECKED_NOTE = (
    "the unbuilt-source scan did not run — a build file enumerates its\n"
    "  sources by wildcard, so whether a test/bench source is compiled\n"
    "  cannot be read. This is NOT a clean result; the gh-806 check is\n"
    "  simply not covering this tree."
)


@dataclass(frozen=True)
class Orphan:
    """A generated-shape C source that no build file compiles."""

    rel: str  #: POSIX path relative to the project root
    kind: str  #: "test" or "bench"
    stem: str  #: the ``<X>`` in ``test_<X>_core.c``
    lines: int  #: how much content is going unbuilt
    declared: bool  #: whether ``<X>`` is a component in the manifest

    def describe(self) -> str:
        """One warning line, plus the reason it is worth reading."""
        what = (
            "CTest never runs it" if self.kind == "test" else "it never runs"
        )
        why = (
            f"'{self.stem}' is not a component in {C.FILENAME}, which is\n"
            "  the shape a component rename leaves behind."
            if not self.declared
            else f"'{self.stem}' is a declared component, so its\n"
            "  target should exist — the wiring was removed or hand-edited."
        )
        return (
            f"{self.rel}\n"
            f"  is compiled by no build file ({self.lines} lines), so"
            f" {what}.\n"
            f"  {why}\n"
            "  Wire it up, rename it onto the component it belongs to, or"
            " delete it."
        )


@dataclass(frozen=True)
class SilentBench:
    """A benchmark source that records no measurement at all."""

    rel: str  #: POSIX path relative to the project root
    component: str
    methods: int  #: declared methods, none of which produced a timing block
    #: gh-1034: free functions, when the source is a MODULE's benchmark rather
    #: than an object's. jm scaffolds that file and cannot populate it — only
    #: a human knows what question it asks — so it is silent from the moment
    #: it is written, and the detector has to be able to say why in the
    #: module's own vocabulary rather than reporting "no step(), no methods"
    #: about a thing that never had a step().
    functions: int = 0

    def describe(self) -> str:
        """One warning line naming why the JSON will come out empty."""
        if self.functions:
            return (
                f"{self.rel} — records no measurement; jm scaffolded it for "
                f"this module's {self.functions} function(s) and only you "
                f"know what to time"
            )
        detail = (
            f"no step(), and none of its {self.methods} method(s)\n"
            "  has a benchable shape"
            if self.methods
            else "no step() and no methods"
        )
        return (
            f"{self.rel}\n"
            f"  has {detail}, so it measures nothing and writes an empty\n"
            '  "benchmarks": [] array. It still builds, runs and exits 0.'
        )


@dataclass(frozen=True)
class UnrunBench:
    """A benchmark target that ``jm bench`` never runs (gh-2494)."""

    rel: str  #: POSIX path of the build file that defines the target
    target: str  #: the ``add_executable`` name

    @property
    def key(self) -> str:
        """The ``status_allow`` entry that exempts this one target.

        ``<build file>:<target>``, the shape of gh-984's per-component
        ``CMakeLists.txt:<core>``: a finding key rather than a path, so
        allowing it says only what is meant. Allowing the build file itself
        would also silence every bench target added to it later, and a
        jm-rendered ``CMakeLists.txt`` is the file most likely to be in
        ``status_allow`` already, for unrelated drift.
        """
        return f"{self.rel}:{self.target}"

    def describe(self) -> str:
        """One warning line, plus the reason it is worth reading."""
        return (
            f"{self.key}\n"
            "  is a benchmark target `jm bench` never runs: it runs only\n"
            "  bench_<s>_core for each benchmark it knows of, so this one\n"
            "  builds on every build and none of its rows reach a report.\n"
            "  Rename it bench_<s>_core over a bench_<s>_core.c source, or\n"
            f"  add '{self.key}' to status_allow if something else runs it."
        )


def _build_files(root: Path) -> list[tuple[str, str]] | None:
    """Every file that can name a C target, read once, with its path.

    Each entry is ``(project-relative POSIX path, text)``. The path is what
    `unrun_benches` names a finding by; every other reader wants only the
    text, through `_build_texts`, so the two cannot come to read different
    sets of files.

    Returns ``None`` when one of them enumerates sources by wildcard, which
    makes "is this file compiled?" unanswerable by reading — see `_GLOB_HINT`.
    """
    from . import _apply

    files: list[tuple[str, str]] = []
    for cml in sorted(
        LK.rglob(
            root,
            "CMakeLists.txt",
            why=LK.check("the CMakeLists that compile the sources"),
        )
    ):
        # gh-1031: `build/` is generated output. `vendor/` is somebody else's
        # build system, and reading it was actively harmful: one vendored
        # dependency globbing its own sources stood this scan down for the
        # WHOLE tree, so gh-1023's discovery delivered nothing on doppler and
        # the gh-806 detector below reported clean there for as long as nats.c
        # had been vendored — a gate green on nothing.
        #
        # The scan is deliberately not smarter than this. It briefly tried to
        # decide whether a given wildcard could *reach* the directory being
        # scanned, by reading the pattern for `..`, an absolute path or a
        # project-root variable. That is inference about a foreign build
        # system's semantics, and it fails in the expensive direction: a
        # pattern jm reads as irrelevant, that in fact matches, makes jm call
        # a compiled file unbuilt and send someone to delete it. A directory
        # jm declines to read at all cannot be misread.
        #
        # The stated cost: `third_party/` and `external/` are the same
        # situation under a different name and are still read. That is a known
        # gap with an obvious fix (name them) rather than a wrong answer.
        rel = cml.relative_to(root)
        if {"build", "vendor"} & set(rel.parts):
            continue
        # gh-1473: a build tree under any other name -- CLion's
        # `cmake-build-debug`, say -- holds FetchContent's `_deps/*-src`,
        # which is somebody else's build system exactly as `vendor/` is.
        if any(
            _apply.is_build_tree(root.joinpath(*rel.parts[:i]))
            for i in range(1, len(rel.parts))
        ):
            continue
        try:
            files.append((rel.as_posix(), cml.read_text(encoding="utf-8")))
        except OSError:
            continue
        # gh-1432: every CMakeLists jm renders under `native/src/<d>/`
        # includes `<d>_extra.cmake` beside it, and that hook is where jm
        # itself tells an author to put hand CMake -- a benchmark target
        # included. Not reading it reported a compiled file as UNBUILT and
        # gated `status --check` on correct work (doppler's
        # `bench_buffer_core.c`). The name comes from the renderer that
        # writes the include, so the two cannot disagree; whether the hook
        # exists is a fact about the directory, so it is simply looked for.
        # A wildcard in the hook stands the scan down like any other build
        # file's, which is the point of reading it through this list.
        hook = cml.parent / R.extra_cmake_name(cml.parent.name)
        if LK.is_file(
            hook, LK.check("whether a path _build_files asks about is there")
        ):
            try:
                files.append(
                    (
                        hook.relative_to(root).as_posix(),
                        hook.read_text(encoding="utf-8"),
                    )
                )
            except OSError:
                pass
    # `build = "make"` projects name their C tests in the root Makefile's
    # C_TESTS list instead, so the same question has a second place to look.
    for extra in ("Makefile", "local.mk"):
        path = root / extra
        if LK.is_file(
            path, LK.check("whether a path _build_files asks about is there")
        ):
            try:
                files.append((extra, path.read_text(encoding="utf-8")))
            except OSError:
                pass
    if any(_GLOB_HINT.search(t) for _rel, t in files):
        return None
    return files


def _build_texts(root: Path) -> list[str] | None:
    """The text of every file `_build_files` reads; ``None`` likewise."""
    files = _build_files(root)
    return None if files is None else [t for _rel, t in files]


def _is_built(stem: str, texts: list[str]) -> bool:
    r"""Does any build file name this target?

    Word-anchored, and that matters more than it looks. `orphans` used a bare
    ``stem in text``, which is lenient in the direction that is safe FOR IT —
    a false "built" is a missed finding, and a false "orphan" sends someone to
    delete a file that is compiled. gh-1023 gave the same question a second
    consumer with the opposite asymmetry: a false "built" makes `jm bench`
    build a target that does not exist, which is fatal to the whole run.

    ``bench_util_core`` is a substring of ``bench_util_core_simd``, so the
    bare test conflated them. ``_`` is a word character, so ``\b`` separates
    the two correctly while still matching the target wherever a build file
    names it — a CMake source path, a ``C_BENCHES`` list entry, either.

    One helper for both readers, so "jm knows this target exists" cannot come
    to mean two things.
    """
    pattern = re.compile(rf"\b{re.escape(stem)}\b")
    return any(pattern.search(t) for t in texts)


def built_stems(root: Path, kind: str) -> set[str] | None:
    """The ``<X>`` of every ``<kind>_<X>_core.c`` that a build file compiles.

    The complement of :func:`orphans`, sharing its scanner, its ``_KINDS``
    shapes and its stem-substring reference test — so "jm knows this target
    exists" has exactly one definition and the pair cannot come to disagree
    about what is built.

    gh-1023 is why the complement is wanted. ``jm bench`` enumerated
    ``C.components(cfg)``, which is the manifest's top-level tables — the
    objects — and used it as both the run set AND the validator's whitelist.
    A benchmark for anything else (a ``[project] c_deps`` directory carrying
    its own hand-written ``CMakeLists.txt``) could therefore be written,
    reviewed, compiled by every build, and executed by nothing, while
    ``jm bench <that name>`` answered ``unknown component``. Auditing doppler
    turned up four in exactly that state.

    Discovery by scan rather than by a manifest key is deliberate: a benchmark
    is already not manifest-owned (``jm status --check`` does not track one),
    the Python half of ``jm bench`` already discovers by collection rather
    than by declaration, and a list you must remember to append to fails the
    same silent way the bug does.

    Returns
    -------
    set of str or None
        ``None`` when a build file enumerates sources by wildcard, which makes
        "is this compiled?" unanswerable by reading (see `_GLOB_HINT`). That
        is a distinct answer from the empty set: the caller falls back to the
        manifest and should SAY it did, rather than quietly running fewer
        benchmarks than the tree holds.
    """
    texts = _build_texts(root)
    if texts is None:
        return None
    for k, subdir, _fmt, pattern in _KINDS:
        if k != kind:
            continue
        return {
            m.group(1)
            for src in INC.native_sources(root, subdir, root)
            if (m := pattern.match(src.name))
            and _is_built(src.name[: -len(".c")], texts)
        }
    raise ValueError(f"unknown kind {kind!r}")


def orphans(root: Path, cfg: dict) -> list[Orphan] | None:
    """Every ``test_*_core.c`` / ``bench_*_core.c`` that nothing compiles.

    The reference is looked up by **target stem** (``test_fir_core``) rather
    than by filename, because the two build systems spell it differently: CMake
    names the source path, the generated Makefile names the executable in
    ``C_TESTS``. The stem is the substring both contain.

    Returns
    -------
    list of Orphan or None
        ``None`` when the scan stood down — a build file enumerates its
        sources by wildcard, so "is this compiled?" is unanswerable by
        reading (see `_GLOB_HINT`).

        gh-1033: that is a **different answer** from the empty list, and
        returning the empty list for both is the bug. The gh-806 gate exists
        because its failure mode is a green CI run, and a stand-down reported
        as "no orphans" reproduces exactly that silence one layer up — the
        gate says clean about a tree it never read. `built_stems` has had the
        right shape since gh-1023, so the pair that already share a scanner
        now also share what "could not tell" looks like.

        gh-1032 removed the *common* cause (a vendored ``file(GLOB)`` no
        longer stands the whole tree down), which makes a surviving stand-down
        mean something sharper: a wildcard that genuinely could compile the
        scanned sources. That is precisely the tree where a reader most needs
        telling that the gate did not run.
    """
    texts = _build_texts(root)
    if texts is None:
        return None
    # A kind is only worth reporting if the tree builds *any* target of that
    # kind. gh-832 arrived as a backend special case — the make backend had
    # never emitted a bench rule, so every one of its bench sources was
    # unbuilt by construction and gating on them would fail the gate for
    # something no `jm apply` could clear (the gh-767 rule). Keying on the
    # capability instead of on `build_system` is strictly better: it covers a
    # cmake project that stripped its bench targets by hand, and it
    # **self-clears** — a make project that regenerates its Makefile with a
    # `C_BENCHES` list is under the gate from that moment, with nothing here
    # to update.
    #
    # The cost, stated because it is a real hole: a project with exactly one
    # component whose only bench went orphaned looks identical to a project
    # that builds no benchmarks. Accepted — a false positive here sends
    # someone to delete a file that *is* built, which is worse than a missed
    # finding in the narrowest possible tree.
    kinds = [
        k
        for k in _KINDS
        if any(re.search(rf"\b{k[0]}_\w+_core\b", t) for t in texts)
    ]
    declared = set(C.components(cfg))

    found: list[Orphan] = []
    for kind, subdir, _fmt, pattern in kinds:
        for src in INC.native_sources(root, subdir, root):
            m = pattern.match(src.name)
            if not m:
                continue
            stem = src.name[: -len(".c")]
            if _is_built(stem, texts):
                continue
            try:
                body = src.read_text(encoding="utf-8")
            except OSError:
                continue
            found.append(
                Orphan(
                    rel=src.relative_to(root).as_posix(),
                    kind=kind,
                    stem=m.group(1),
                    lines=len(body.splitlines()),
                    declared=m.group(1) in declared,
                )
            )
    return found


def _own_build_file(root: Path, rel: str) -> bool:
    """Is *rel* a build file of THIS project, whose benchmarks it runs?

    `_build_files` reads more than that, and for the orphan scan reading
    more is the safe direction: a stray name read as "built" only misses a
    finding. `unrun_benches` has the opposite asymmetry -- every extra file
    read is a target it may call unrun and gate on -- so it answers for this
    project's files alone. Measured on doppler, which the first draft gated
    on ninety-odd targets from three kinds of file that are not its own:

    * a **nested project**: a directory below *root* with its own manifest
      (doppler's ``examples/downstream-jm``) is benchmarked by its own
      ``jm bench``, from its own run set;
    * a **hidden directory** (``.venv``, a ``.claude/worktrees`` checkout):
      an installed jm's bundled example trees and whole second copies of
      the project live there, and none of it is built by this tree.

    Both are facts about a directory, read off the tree, never a guess about
    what a foreign build file means.
    """
    parts = Path(rel).parts[:-1]
    if any(p.startswith(".") for p in parts):
        return False
    return not any(
        LK.is_file(
            root.joinpath(*parts[:i]) / C.FILENAME,
            LK.check("whether a path _own_build_file asks about is there"),
        )
        for i in range(1, len(parts) + 1)
    )


def unrun_benches(root: Path, cfg: dict) -> list[UnrunBench] | None:
    """Every benchmark target in the build files that ``jm bench`` never runs.

    A target is a benchmark when its name starts with ``bench_`` or its
    ``add_executable`` call names a file under the benchmark tree
    (`_incpath.BENCH_DIR`): either is how a reader of the build file would
    recognise one, and the doppler case had both. It is unrun when its name
    is not ``bench_<s>_core`` for any ``s`` in `_bench.runnable_comps` --
    the run set itself, asked rather than restated, so this and ``jm bench``
    cannot disagree about what runs.

    Lexical, for `_targets._ADD_EXECUTABLE_RE`'s reasons: a name spelled
    inside an ``if()`` jm cannot evaluate is still reported, which errs
    toward a finding with a ``status_allow`` escape rather than toward
    silence. The call's argument list is read to its first ``)``, which
    covers CMake's ``${...}`` and ``$<...>`` spellings; a parenthesis inside
    a source path is not one this tries to understand. jm's own app block
    is skipped, as `_targets.declared_in_cmake` skips it: its targets are
    jm's, and an app is not a benchmark. Only this project's own build
    files are read (`_own_build_file`): a nested project's targets are run
    by its own ``jm bench``.

    Returns
    -------
    list of UnrunBench or None
        ``None`` when a build file enumerates sources by wildcard -- the
        stand-down `orphans` takes, for the same reason and on the same
        files, and distinct from the empty list (gh-1033).

    Examples
    --------
    >>> import tempfile, pathlib
    >>> d = pathlib.Path(tempfile.mkdtemp())
    >>> _ = (d / "CMakeLists.txt").write_text(
    ...     "add_executable(\\n  bench_corr_1d\\n"
    ...     "  native/benchmarks/corr/bench_corr_1d.c)\\n")
    >>> [u.key for u in unrun_benches(d, {"project": {"name": "d"}})]
    ['CMakeLists.txt:bench_corr_1d']
    """
    from . import _bench

    files = _build_files(root)
    if files is None:
        return None
    _tree, fmt = INC.NATIVE_FILES["bench"]
    runs = {
        fmt.format(s)[: -len(".c")]
        for s in _bench.runnable_comps(root, cfg)[0]
    }
    found: list[UnrunBench] = []
    for rel, text in files:
        if not _own_build_file(root, rel):
            continue
        text = _targets._without_jm_app_block(text)
        for m in _targets._ADD_EXECUTABLE_RE.finditer(text):
            name = m.group(1)
            close = text.find(")", m.end())
            args = text[m.end() : close if close != -1 else len(text)]
            if not (name.startswith("bench_") or INC.BENCH_DIR in args):
                continue
            if name in runs:
                continue
            found.append(UnrunBench(rel=rel, target=name))
    return found


def records_nothing(body: str) -> bool:
    r"""Whether a benchmark source visibly cannot record a measurement.

    True only when every accumulator the file writes with
    ``jm_bench_write_json`` is declared in this file and mentioned nowhere
    else in its code: nothing in the file hands it to anything, so nothing
    can have put a timing in it. Anything else -- no write jm can see, an
    accumulator declared elsewhere, or one passed to any call at all -- is
    False: jm cannot see the end of that code, so it does not claim the file
    is empty (gh-1691). Comments and string literals are blanked first, by
    the one C mask every scanner here shares.

    Examples
    --------
    >>> records_nothing(
    ...     "jm_bench_t _bench = {0};\n"
    ...     "/* jm_bench_add(&_bench, ...) */\n"
    ...     'jm_bench_write_json(&_bench, "x");\n'
    ... )
    True
    >>> records_nothing(
    ...     "jm_bench_t _bench = {0};\n"
    ...     'my_record(&_bench, "step", t, 200);\n'
    ...     'jm_bench_write_json(&_bench, "x");\n'
    ... )
    False
    >>> records_nothing('jm_bench_write_json(&g_bench, "x");\n')
    False
    """
    from ._docsync import _code_mask

    code = _code_mask(body)
    accumulators = {m.group(1) for m in _BENCH_WRITE.finditer(code)}
    if not accumulators:
        return False
    rest = _BENCH_WRITE.sub(" ", code)
    for acc in accumulators:
        decl = re.compile(rf"\bjm_bench_t\s+{re.escape(acc)}\b")
        if not decl.search(rest):
            return False
        if re.search(rf"\b{re.escape(acc)}\b", decl.sub(" ", rest)):
            return False
    return True


def silent_benches(root: Path, cfg: dict) -> list[SilentBench]:
    """Every component benchmark whose source visibly records nothing.

    Decided by `records_nothing`: the file's accumulator reaches
    ``jm_bench_write_json`` and nothing else. That is narrower than "no
    ``jm_bench_add`` call", deliberately -- see the module docstring for the
    wrapper case it stopped misreporting (gh-1691) and what still escapes.
    """
    out: list[SilentBench] = []
    # gh-836: `C.components` is ALREADY every component, module objects
    # included — a module object keeps its own top-level `[<obj>]` section and
    # `components` returns every top-level key that is not reserved. Unioning
    # `module_objects` on top of it therefore visited each module object twice
    # and reported its benchmark twice, so the count came out at exactly 2x
    # the files (doppler: 31 files, `SILENT (62)`). The two orderings doppler
    # saw in the listing are the two sources: `components` follows manifest
    # key order, `module_objects` follows the `objects = [...]` array.
    for comp in C.components(cfg):
        src = INC.native_path(root, "bench", comp, cfg)
        if not LK.is_file(
            src, LK.check("whether a path silent_benches asks about is there")
        ):
            continue
        try:
            body = src.read_text(encoding="utf-8")
        except OSError:
            continue
        if not records_nothing(body):
            continue
        out.append(
            SilentBench(
                rel=src.relative_to(root).as_posix(),
                component=comp,
                methods=len(C.methods(cfg, comp)),
            )
        )
    # gh-1034: a module that declares free functions gets a jm-scaffolded
    # benchmark it cannot populate. The loop above walks `C.components`, which
    # is objects only — so the detector written to find exactly this shape was
    # blind to the one file jm creates already in it.
    for mod in C.modules(cfg):
        fns = C.module_functions(cfg, mod)
        if not fns:
            continue
        cname = C.module_paths(mod).cname
        src = INC.native_path(root, "bench", cname, cfg)
        if not LK.is_file(
            src, LK.check("whether a path silent_benches asks about is there")
        ):
            continue
        try:
            body = src.read_text(encoding="utf-8")
        except OSError:
            continue
        if not records_nothing(body):
            continue
        out.append(
            SilentBench(
                rel=src.relative_to(root).as_posix(),
                component=cname,
                methods=0,
                functions=len(fns),
            )
        )
    return out


def report(root: Path, cfg: dict, *, stream=None, indent: str = "  ") -> None:
    """Print every finding through `_report`, weighted.

    An orphan **gates**: `jm status --check` counts it, because "a real test
    suite is on disk and nothing runs it" is not a matter of taste, and the
    only reason it survived weeks on doppler is that nothing said it. A silent
    benchmark is advisory — measuring nothing is a legitimate state for a
    ``no_step`` component, and the bug gh-806 reports is the silence, which
    this line ends.
    """
    from . import _report

    # The one matcher every other check already honours -- imported here
    # rather than reimplemented, so a `status_allow` glob means the same
    # thing for an orphan as it does for a stale header. Lazy because
    # `_status` reaches back into this module for its own section.
    from ._status import _is_allowed

    allow = C.status_allow(cfg)
    found = orphans(root, cfg)
    if found is None:
        # gh-1033: say it. `apply` previously printed nothing here, which is
        # also what it prints for a tree with no orphans — so the one output
        # a reader could use to tell "checked and clean" from "not checked"
        # was identical in both cases. Advisory, not gating: `apply` cannot
        # clear a wildcard, and the gh-767 rule is that a gate must name a
        # command that clears it.
        _report.warn(UNCHECKED_NOTE, stream=stream, indent=indent)
        found = []
    for orphan in found:
        _report.warn(
            orphan.describe(),
            gates=_report.gates_on(
                "UNBUILT", allowed=_is_allowed(orphan.rel, allow)
            ),
            stream=stream,
            indent=indent,
        )
    # gh-2494: gates like an orphan, on the same argument -- a benchmark
    # nothing runs is a green `make bench` over missing rows. `None` was
    # already said above: both scans read the same files and stand down
    # together.
    for unrun in unrun_benches(root, cfg) or []:
        _report.warn(
            unrun.describe(),
            gates=_report.gates_on(
                "UNRUN", allowed=_is_allowed(unrun.key, allow)
            ),
            stream=stream,
            indent=indent,
        )
    for silent in silent_benches(root, cfg):
        _report.warn(silent.describe(), stream=stream, indent=indent)
