"""
_upgrade.py — schema migration for existing just-makeit projects.

Each migration entry in MIGRATIONS maps a schema version N to a list of
steps that advance the project from schema N to schema N+1.  Steps are
applied in order; each is idempotent (safe to run repeatedly).

Step types
----------
AddFile(path, template_attr)
    Write the named template to `path` (relative to project root) if and
    only if the file does not already exist.  `path` supports the same
    ``<<package>>`` / ``<<project>>`` placeholders used by template strings.
    `template_attr` is the attribute name on the ``_templates`` module.

AddTomlKey(section, key, default)
    Add `key = default` under `[section]` in the TOML if the key is absent.
    `section` is a list of strings, e.g. ``["project"]``.

PrefixHeaders()
    Schema 8 (gh-1583): move the project's headers under
    ``native/inc/<pkg>/`` and respell every reference to them.

AppRows()
    Schema 9 (gh-2074): the one ``[app]`` table becomes a one-row
    ``[[app]]``.

Usage
-----
    just-makeit upgrade          # advance to CURRENT_SCHEMA
"""

from __future__ import annotations

from . import _textio

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import _config as C
from . import _context as Ctx
from . import _keys
from . import _render as R
from . import _incpath as INC
from . import _csym as CSYM
from . import _links as LK


@dataclass
class AddFile:
    """Write a rendered template file if it does not already exist."""

    path: str  # relative path; may contain <<package>>/<<project>>
    template_attr: str  # attribute name on the _templates module


@dataclass
class AddTomlKey:
    """Insert a key with a default value into a top-level TOML section if absent."""

    section: str  # top-level section name, e.g. "project"
    key: str
    default: str


@dataclass
class RegenBench:
    """Re-render bench_<comp>_core.c for every standalone component.

    Unlike AddFile, this overwrites existing files so that new template
    features (e.g. method timing blocks) land in projects that were
    scaffolded before the feature was added.
    """


@dataclass
class MigrateBenchHistory:
    """Schema 5: dated, trimmed benchmark snapshots.

    Ensures ``benchmarks/history/.gitkeep`` exists and rewrites the
    Makefile so ``make bench`` delegates to ``just-makeit bench`` — which
    drops raw per-iteration arrays before writing a snapshot, so a single
    run no longer bloats the JSON to 100+ MB.  Any older ``bench-python``
    / ``bench-c`` targets and ``BENCH_*`` variables are removed.
    """


@dataclass
class PrefixHeaders:
    """Schema 8 (gh-1583): the project's headers move under their package.

    ``native/inc`` stays the ``-I`` directory; everything in it moves one
    level down, into ``native/inc/<pkg>/``, so the installed tree is
    ``include/<pkg>/`` and two projects' headers cannot collide. That rule
    is right for EVERY schema-7 tree, because ``native/inc`` was its header
    root: whatever was at ``native/inc/X`` was included as ``"X"`` and is now
    ``"<pkg>/X"`` -- a component named after the package included.

    What moves is read from the tree, not listed, and so is what gets
    respelled -- a reference is rewritten only if it RESOLVES to a moved file
    (:func:`_prefix_headers`), so a hand-written header is carried along and
    a vendored library's own ``"config.h"`` is not.
    """


@dataclass
class AppRows:
    """Schema 9 (gh-2074): a manifest holds any number of apps.

    Schema 8 and earlier spelled the one app a manifest could hold as a
    single ``[app]`` table, so a second `jm app` replaced the first. From
    schema 9 each app is a row of ``[[app]]``, keyed by its name, and
    `_config.apps` reads that spelling alone. This rewrites the table as a
    one-row array (:func:`_app_rows`); nothing else about the app moves.
    """


def _app_rows(root: Path) -> None:
    """Rewrite the manifest's ``[app]`` table as a one-row ``[[app]]``.

    In place, through tomlkit: the table itself becomes the array's only
    row, so its keys, comments and the ``[[app.flags]]`` /
    ``[[app.commands]]`` under it keep their text -- only the header
    changes. Idempotent: a manifest with no ``[app]`` table, or already
    spelling ``[[app]]``, is left as it is.
    """
    import tomlkit
    from tomlkit.items import Table

    path = root / C.FILENAME
    doc = tomlkit.loads(path.read_text(encoding="utf-8"))
    table = doc.get("app")
    if not isinstance(table, Table):
        return
    rows = tomlkit.aot()
    rows.append(table)
    doc["app"] = rows
    _textio.write_text(path, tomlkit.dumps(doc))
    print(f"  update  {C.FILENAME}  ([app] -> [[app]])")


# `make bench` after migration: a one-line delegation to the jm CLI,
# which owns building, running, trimming, and snapshotting.
_BENCH_TARGET = "bench:\n\tjust-makeit bench\n"


def _rewrite_makefile_bench(text: str) -> str:
    """Return *text* with the bench target(s) collapsed to _BENCH_TARGET.

    Drops the ``bench`` / ``bench-python`` / ``bench-c`` target blocks and
    every ``BENCH_*`` variable line, then re-emits a single ``bench``
    target where the old ``bench`` target stood.  Idempotent: a Makefile
    already in the target form is returned unchanged.
    """
    lines = text.splitlines(keepends=True)
    drop_targets = {"bench", "bench-python", "bench-c"}
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        body = lines[i].rstrip("\n")
        # Orphan BENCH_* variable assignment → drop it and any
        # backslash-continued lines that belong to it.
        if re.match(r"BENCH_[A-Z_]+\s*[:?]?=", body):
            while True:
                cont = body.endswith("\\")
                i += 1
                if not cont or i >= n:
                    break
                body = lines[i].rstrip("\n")
            continue
        m = re.match(r"([A-Za-z0-9_.-]+)\s*:(?!=)", body)
        if m and m.group(1) in drop_targets:
            is_bench = m.group(1) == "bench"
            i += 1
            # A recipe is the run of tab-indented lines that follows.
            while i < n and lines[i].startswith("\t"):
                i += 1
            # Absorb one blank line that trailed the dropped block.
            if i < n and lines[i].strip() == "":
                i += 1
            if is_bench:
                out.append(_BENCH_TARGET + "\n")
            continue
        out.append(lines[i])
        i += 1
    return "".join(out)


# ── schema-independent repairs (gh-1248) ─────────────────────────────────────
#
# A repair is not a migration: it is keyed to nothing, runs on every `upgrade`,
# and is idempotent. gh-887 already established that `upgrade` is where "your
# project is current by schema number and still needs work" lives -- it reports
# stale manifest keys there rather than claiming "already up to date", because
# the schema number is not a compatibility statement.
#
# gh-887 also refuses to REWRITE what it reports, and states its reason: "the
# replacement can alter what your API does, so it is yours to make, not a
# migration's." That is the line, and this falls on the other side of it.
# `complex` is a `<complex.h>` macro for `_Complex`, so the two spellings are
# the same tokens after preprocessing -- the rewrite cannot change what the
# project does, which is exactly what makes it a migration's to make.
#
# gh-1246 changed what jm EMITS. An existing project keeps the old spelling in
# its own C; `apply` cannot reach it (the inline `step()` lives in the sacred
# header) and neither can `regenerate`. Before this, the answer in
# `docs/upgrading.md` was a `perl -pi -e` block the author ran by hand.
_COMPLEX_DIRS = (
    INC.INC_DIR,
    INC.SRC_DIR,
    *INC.HARNESS,
)

#: Longest first. Not load-bearing -- rewriting `double complex` inside
#: `long double complex` yields the same string either way -- but the order
#: states the intent, and a future pair may not be so forgiving.
_COMPLEX_SPELLING = (
    (re.compile(r"\blong double complex\b"), "long double _Complex"),
    (re.compile(r"\bfloat complex\b"), "float _Complex"),
    (re.compile(r"\bdouble complex\b"), "double _Complex"),
)


def _respell_code_only(text: str, pairs=None, repl=None) -> str:
    """*text* with *pairs* (``(pattern, replacement)``, longest first;
    default the old complex spelling) rewritten in CODE only. A pair whose
    replacement is None takes it from ``repl(match)`` instead -- one pattern
    over a whole rename map (gh-1591).

    gh-1382: comments and string literals are prose, and rewriting prose
    changes what it says. doppler's `dp_complex.h` explains why the UCRT's
    `#define complex _complex` breaks the spelling `float complex`; respelled,
    the comment claimed doppler writes `float _Complex` -- which that macro
    cannot touch -- and so contradicted itself. The "identical tokens after
    preprocessing" argument that licenses this rewrite covers code tokens,
    and nothing else.

    Matches are found on `_docsync._code_mask` (same length, comments and
    literal contents blanked) and the spans replaced in the original.

    Examples
    --------
    >>> print(_respell_code_only(
    ...     "/* writes float complex */ float complex x;"
    ... ))
    /* writes float complex */ float _Complex x;
    """
    from ._docsync import _code_mask

    mask = _code_mask(text)
    spans = []
    for pat, fixed in _COMPLEX_SPELLING if pairs is None else pairs:
        for m in pat.finditer(mask):
            # Longest first: a span inside one already taken (`double complex`
            # inside `long double complex`) is the same rewrite, once.
            if not any(a <= m.start() < b for a, b, _ in spans):
                # The mask keeps code characters as they are, so a match on
                # it is the original's text there.
                spans.append(
                    (
                        m.start(),
                        m.end(),
                        fixed if fixed is not None else repl(m),
                    )
                )
    for a, b, new in sorted(spans, reverse=True):
        text = text[:a] + new + text[b:]
    return text


def _repair_complex_spelling(root: Path) -> "list[Path]":
    """Rewrite the pre-gh-1246 complex spelling in the project's own C.

    Returns the files changed, in path order; empty when there is nothing to
    do -- which is the second run of this, and every run on a project
    scaffolded after gh-1246.

    Code only (gh-1382, :func:`_respell_code_only`). That also retires the
    special case this used to need: `clib_common.h` was skipped by name
    because its comment QUOTES the old spelling while explaining why it was a
    problem, and a blanket pass rewrote that prose into a false statement. A
    comment is now never touched, in that file or any other.
    """
    changed: list[Path] = []
    walked: "set[Path]" = set()
    for rel in _COMPLEX_DIRS:
        base = root / rel
        if not LK.is_dir(
            base,
            LK.absent(
                "whether a path _repair_complex_spelling writes or reads is there"
            ),
        ):
            continue
        for path in sorted(
            LK.rglob(base, "*", why=LK.whole("the C an upgrade respells"))
        ):
            if not LK.is_file(
                path,
                LK.absent(
                    "whether a path _repair_complex_spelling writes or reads is there"
                ),
            ):
                continue
            if path.suffix not in (".c", ".h"):
                continue
            walked.add(path.resolve())
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            new = _respell_code_only(text)
            if new != text:
                _textio.write_text(path, new)
                changed.append(path)
    # gh-1647: and the bodies jm renders a header FROM. Respelling only the
    # header left `apply` to put `float complex` back from the manifest, and
    # every later upgrade re-reported the same file.
    for path in C.manifest_files(root):
        text = path.read_text(encoding="utf-8")
        # gh-1684: a `replace` key is matched against its body, so it moves
        # only when the body did -- not when that body is an `impl_file`
        # this walk leaves alone, exactly as the `c_prefix` respell reads it.
        frozen = CSYM.unfollowed_bodies(text, root, walked)
        new = CSYM.respell_manifest_c(
            text, _respell_code_only, CSYM.IMPL_KEYS, frozen
        )
        if new != text:
            _textio.write_text(path, new)
            changed.append(path)
    return changed


def _respell_flags(root: Path) -> "list[str]":
    """Respell every flag an older jm wrote as ``"True"`` / ``"False"``.

    Before gh-2046 the manifest writer put a TOML bool through ``str()`` in
    quotes, so a project that ran `split-objects`, `migrate-to-fragments`
    or any whole-manifest rewrite on such a release says ``streamable =
    "True"``. `_keys.truthy` reads only ``true``, so the feature was off in
    silence, and `load` now refuses the spelling (`_keys.flag_errors`). Only
    that writer produced it, so each becomes the bool it was (gh-2120).

    Schema-independent, like the ``_Complex`` respell: the bug spans
    releases at the current schema. It runs BEFORE anything loads the
    manifest, because `load` refuses what it repairs. Each manifest file is
    rewritten through tomlkit, so comments and layout stay, and only when a
    key changed. The walk is `_keys.flag_values`, the one the refusal
    reads, so the two agree on which keys are flags.

    Returns one ``<file>: <path>.<key>`` line per respelled key; empty on
    a manifest that has none, which is the second run of this.
    """
    import tomlkit

    changed: "list[str]" = []
    for path in C.manifest_files(root):
        text = path.read_text(encoding="utf-8")
        doc = tomlkit.loads(text)
        hits = [
            (where, table, key)
            for where, table, key in _keys.flag_values(doc)
            if isinstance(table[key], str)
            and str(table[key]) in _keys.PYTHON_SPELLINGS
        ]
        if not hits:
            continue
        rel = path.relative_to(root).as_posix()
        for where, table, key in hits:
            table[key] = _keys.PYTHON_SPELLINGS[str(table[key])]
            changed.append(f"{rel}: {'.'.join((*where, key))}")
        _textio.write_text(path, tomlkit.dumps(doc))
    return changed


def _report_flag_respell(fixed: "list[str]") -> None:
    """Say what :func:`_respell_flags` changed."""
    if not fixed:
        return
    print(
        f"respelled {len(fixed)} manifest flag(s) an older jm wrote as "
        '"True" / "False" (gh-2120):'
    )
    for line in fixed:
        print(f"  {line}")
    print(
        '  A "True" was read as false. Run `just-makeit apply` to generate '
        "what it turns on.\n"
    )


# Migration table: schema N → N+1.
# Keep migrations append-only; never modify an existing entry.
MIGRATIONS: dict[int, list] = {
    1: [
        # Schema 2 adds docs/coverage scaffolding (zensical.toml + docs/).
        AddFile("zensical.toml", "ZENSICAL_TOML"),
        AddFile("docs/index.md", "DOCS_INDEX_MD"),
        AddFile("docs/api.md", "DOCS_API_MD"),
    ],
    2: [
        # Schema 3 regenerates bench files so method timing blocks appear
        # in projects that were scaffolded before this feature was added.
        RegenBench(),
    ],
    3: [
        # Schema 4 adds jm_bench.h (per-round stats + pytest-benchmark JSON)
        # and regenerates bench C files to use the new timing structure.
        AddFile(INC.harness_rel(INC.BENCH_DIR), "JM_BENCH_H"),
        RegenBench(),
    ],
    4: [
        # Schema 5 moves benchmarking under `just-makeit bench`, which
        # trims raw per-iteration arrays and writes dated snapshots to
        # benchmarks/history/.
        MigrateBenchHistory(),
    ],
    5: [
        # Schema 6 gates the `include = [...]` key for split per-object
        # TOMLs. Projects stay single-file unless they opt in by adding
        # `include`; the bump alone is the migration.
    ],
    6: [
        # Schema 7 gates the top-level `[[enum]]` single-source-of-truth and
        # the `type = "enum:<name>"` parameter reference (gh-285). Projects
        # keep inlining `string_enum:a,b,c` unless they opt in by declaring an
        # `[[enum]]`; the bump alone is the migration. (Older jm cannot read a
        # manifest that declares `[[enum]]`, so the bump also signals the
        # minimum tool version.)
    ],
    7: [
        # Schema 8 prefixes the header layout (gh-1583): headers move under
        # native/inc/<pkg>/ and every include of one is spelled "<pkg>/...".
        PrefixHeaders(),
    ],
    8: [
        # Schema 9 holds several apps (gh-2074): the one [app] table becomes
        # a one-row [[app]].
        AppRows(),
    ],
}


def _build_ctx(cfg: dict) -> dict[str, str]:
    """Build a minimal render context from project config."""
    name = C.project_name(cfg)
    return {
        "package": name,
        "project": name.replace("_", "-"),
        "project_underscore": name,
        "version": C.project_version(cfg),
        **INC.ctx_slots(cfg),
    }


def _apply_step(root: Path, step, ctx: dict[str, str]) -> None:
    if isinstance(step, AddFile):
        dest = root / R.render(step.path, ctx)
        if LK.exists(
            dest,
            LK.absent("whether a path _apply_step writes or reads is there"),
        ):
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        template = getattr(R, step.template_attr)
        _textio.write_text(dest, R.render(template, ctx))
        print(f"  create  {dest.relative_to(root).as_posix()}")

    elif isinstance(step, AddTomlKey):
        target = C.load(root)
        section = target.setdefault(step.section, {})
        if step.key not in section:
            section[step.key] = step.default
            C.save(root, target)
            print(f"  update  just-makeit.toml  [{step.section}] {step.key}")

    elif isinstance(step, MigrateBenchHistory):
        gitkeep = root / "benchmarks" / "history" / ".gitkeep"
        if not LK.exists(
            gitkeep,
            LK.absent("whether a path _apply_step writes or reads is there"),
        ):
            gitkeep.parent.mkdir(parents=True, exist_ok=True)
            _textio.write_text(gitkeep, "")
            print(f"  create  {gitkeep.relative_to(root).as_posix()}")
        makefile = root / "Makefile"
        if LK.exists(
            makefile,
            LK.absent("whether a path _apply_step writes or reads is there"),
        ):
            old = makefile.read_text(encoding="utf-8")
            new = _rewrite_makefile_bench(old)
            if new != old:
                _textio.write_text(makefile, new)
                print("  update  Makefile  (bench → just-makeit bench)")

    elif isinstance(step, PrefixHeaders):
        _prefix_headers(root)

    elif isinstance(step, AppRows):
        _app_rows(root)

    elif isinstance(step, RegenBench):
        cfg = C.load(root)
        pkg = C.project_name(cfg)
        version = C.project_version(cfg)
        perf = C.is_perf(cfg)
        for comp in C.components(cfg):
            bench_c = INC.native_path(root, "bench", comp, cfg)
            if not LK.exists(
                bench_c,
                LK.absent(
                    "whether a path _apply_step writes or reads is there"
                ),
            ):
                continue
            no_step = C.is_no_step(cfg, comp)
            tmpl = R.NO_STEP_BENCH_C if no_step else R.COMPONENT_BENCH_C
            comp_ctx: dict = {"component": comp, "Component": comp.title()}
            comp_ctx.update(
                {
                    "package": pkg,
                    "PACKAGE": pkg.upper(),
                    "project": pkg.replace("_", "-"),
                    "project_underscore": pkg,
                    "version": version,
                    **INC.ctx_slots(cfg),
                    **CSYM.slots(cfg, comp),
                    **INC.native_slots(cfg, comp),
                }
            )
            arg_type = C.arg_type(cfg, comp)
            return_type = C.return_type(cfg, comp)
            comp_ctx.update(Ctx.make_sample_ctx(arg_type, return_type))
            comp_ctx.update(
                Ctx.make_state_ctx(
                    comp,
                    comp_ctx["Component"],
                    C.state_vars(cfg, comp),
                    array_args=C.array_args(cfg, comp),
                    no_state=C.is_no_state(cfg, comp),
                    init_params=C.init_params(cfg, comp),
                    csym=comp_ctx["csym"],
                    reset_impl=bool(Ctx.declared_reset_impl(cfg, comp)),
                    # gh-2552: the C test and bench call create() too.
                    create_why=C.object_create_why(cfg, comp),
                )
            )
            comp_ctx.update(Ctx.make_perf_ctx(perf))
            comp_ctx.update(
                Ctx.make_step_ctx(
                    comp_ctx,
                    arg_type,
                    return_type,
                    no_step=no_step,
                    mutable=C.is_mutable(cfg, comp),
                )
            )
            comp_ctx.update(
                Ctx.make_methods_ctx(
                    comp,
                    comp_ctx["Component"],
                    C.methods(cfg, comp),
                    pkg=pkg,
                    py_create_args=comp_ctx.get("py_create_args", ""),
                    no_state=C.is_no_state(cfg, comp),
                    serializable=C.is_serializable(cfg, comp),
                    codecs=C.codecs(cfg),
                    csym=comp_ctx["csym"],
                    set_state_status_errors=C.set_state_status_errors(
                        cfg, comp
                    ),
                )
            )
            # NO_STEP components with no init_params have an empty
            # c_create_args — the _create() signature is user-managed.
            # In that case suppress method blocks (obj is unavailable)
            # and emit a TODO comment instead of a broken _create() call.
            if no_step:
                csym = comp_ctx["csym"]
                c_args = comp_ctx.get("c_create_args", "")
                if c_args:
                    comp_ctx["bench_create_stmt"] = (
                        f"    {csym}_state_t *obj = {csym}_create({c_args});"
                    )
                    comp_ctx["bench_destroy_stmt"] = (
                        f"    {csym}_destroy(obj);"
                    )
                else:
                    comp_ctx["bench_create_stmt"] = (
                        f"    /* TODO: {csym}_state_t *obj"
                        f" = {csym}_create(...); */"
                    )
                    comp_ctx["bench_destroy_stmt"] = ""
                    comp_ctx["bench_methods_timing_block"] = ""
            _textio.write_text(bench_c, R.render(tmpl, comp_ctx))
            print(f"  update  {bench_c.relative_to(root).as_posix()}")


#: The files whose ``#include`` lines the header move respells.
_C_SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"}
_INCLUDE_LINE = re.compile(
    r'^([ \t]*#[ \t]*include[ \t]*)(["<])([^">\n]+)([">])', re.M
)
#: A TOML string value -- a manifest's header references (gh-1583). The one
#: pattern `_csym` also rewrites the C-bearing values with (gh-1653).
_TOML_STRING = CSYM.TOML_STRING


def _nested_projects(root: Path, *, why: "LK.Why") -> "list[Path]":
    """Directories below *root* holding a manifest of their own.

    Each is ANOTHER project -- a downstream example, a test fixture -- with
    its own ``native/inc`` and its own layout. doppler carries one
    (``examples/downstream-jm``), and respelling its ``"clib_common.h"`` as
    this project's would have pointed it at the wrong file. Its own `jm
    upgrade` is what moves it.

    *why* says what the caller does with the answer (`_links.whole` for the
    upgrade that rewrites, `_links.check` for a check that must see what it
    would): a directory that cannot be read is answered by `_links`.
    """
    return sorted(
        m.parent
        for m in LK.rglob(root, C.FILENAME, why=why, prune=_is_skipped_name)
        if m.parent != root and not _skipped_dir(m.relative_to(root).parts)
    )


def _is_skipped_name(name: str) -> bool:
    """Whether a directory named *name* is one `_skipped_dir` drops."""
    return name.startswith((".", "build"))


def _skipped_dir(parts: "tuple[str, ...]") -> bool:
    return any(_is_skipped_name(p) for p in parts[:-1])


def _project_files(root: Path, want, *, why: "LK.Why") -> "list[Path]":
    """The project's own files *want* accepts: not build trees, not dot-dirs,
    not the virtualenv, and nothing inside a nested project.

    A directory it would drop is not entered, so one that cannot be read
    stops nothing; any other that cannot is answered by `_links` for *why*
    (`_links.whole` where the files are rewritten, `_links.check` where they
    are only read).
    """
    nested = _nested_projects(root, why=why)
    away = LK.parked()
    out = []
    for path in sorted(LK.rglob(root, "*", why=why, prune=_is_skipped_name)):
        if _skipped_dir(path.relative_to(root).parts):
            continue
        if any(n in path.parents for n in nested):
            continue
        # gh-2947: the file a link now set aside led to is not a second
        # file while the rebuild renders the link's name afresh.
        if away and os.path.realpath(path) in away:
            continue
        if LK.is_file(path, why) and want(path):
            out.append(path)
    return out


def respell_includes(root: Path, moved: "dict[str, str]") -> "list[str]":
    """Respell every reference to a moved header; the files rewritten.

    *moved* maps each header's old spelling below the ``-I`` root to its new
    one. The one respeller of a header move -- gh-1583's move under the
    package and gh-2427's move into or out of the nested layout -- and it
    rewrites, each only where it names a header that moves:

    - an ``#include`` in any of the project's C or C++ files. A quoted
      include that resolves beside its own file to a DIFFERENT file from
      the ``-I`` lookup is left alone: C finds that one first, so the
      author's spelling decides what is included (a vendored library's own
      ``"config.h"``);
    - a quoted string in the manifest or a fragment it includes (``header =
      "wfm/wfm.h"`` and its kin: jm emits them into ``#include`` verbatim).
    """

    def spell(match: "re.Match[str]", here: Path) -> str:
        lead, open_, name, close = match.groups()
        if name not in moved:
            return match.group(0)
        # The same file -- every header directly in native/inc, the
        # umbrella among them -- takes the canonical spelling, as jm renders
        # it.
        beside = here.parent / name
        if (
            open_ == '"'
            and LK.is_file(
                beside, LK.check("whether a path spell asks about is there")
            )
            and beside.resolve() != INC.resolve(root, name).resolve()
        ):
            return match.group(0)
        return f"{lead}{open_}{moved[name]}{close}"

    touched: "list[str]" = []
    for f in _project_files(
        root,
        lambda p: p.suffix in _C_SUFFIXES,
        why=LK.whole("every C file whose includes an upgrade respells"),
    ):
        text = f.read_text(encoding="utf-8", errors="surrogateescape")
        new = _INCLUDE_LINE.sub(lambda m: spell(m, f), text)
        if new != text:
            _textio.write_text(f, new)
            touched.append(f.relative_to(root).as_posix())

    for f in C.manifest_files(root):
        text = f.read_text(encoding="utf-8")
        new = _TOML_STRING.sub(
            lambda m: (
                f"{m.group(1)}{moved[m.group(2)]}{m.group(1)}"
                if m.group(2) in moved
                else m.group(0)
            ),
            text,
        )
        if new != text:
            _textio.write_text(f, new)
            touched.append(f.relative_to(root).as_posix())
    return touched


def _prefix_headers(root: Path) -> None:
    """Move ``native/inc/*`` under ``native/inc/<pkg>/`` and respell every
    reference to a moved header (gh-1583, schema 7 -> 8).

    Respelled, each only where it resolves to a file that moves:

    - an ``#include`` in any of the project's C or C++ files. A quoted
      include that resolves beside its own file is left alone, because C
      finds it there first and the two move together;
    - a quoted string in the manifest or a fragment it includes (``header =
      "wfm/wfm.h"`` and its kin: jm emits them into ``#include`` verbatim);
    - a ``native/inc/<entry>`` path in any CMake file.

    Every rewrite is printed, so the author can review what changed. The
    references are rewritten BEFORE the move, while the old tree still says
    what resolves.
    """
    cfg = C.load(root)
    inc = INC.inc_dir(root)
    if not LK.is_dir(
        inc,
        LK.absent("whether a path _prefix_headers writes or reads is there"),
    ):
        return
    pkg = C.project_name(cfg)
    # The spellings of the layout the project is moving TO. The manifest still
    # says schema 7 while the step runs, so `_incpath` is asked about a
    # schema-8 owner explicitly rather than about this project.
    to = INC.prefixed_owner(pkg)
    # A tree already in the prefixed layout is not moved again, whatever its
    # manifest says: jm's own clib_common.h sits under the package and not at
    # the include root. Moving it would nest it twice (`<pkg>/<pkg>/`).
    if LK.is_file(
        INC.path(root, "clib_common.h", to),
        LK.absent("whether a path _prefix_headers writes or reads is there"),
    ) and not LK.is_file(
        INC.path(root, "clib_common.h", cfg),
        LK.absent("whether a path _prefix_headers writes or reads is there"),
    ):
        print(
            f"  skip    {INC.rel('', to)}  (headers already under the package)"
        )
        return
    moved = {
        p.relative_to(inc).as_posix()
        for p in LK.rglob(
            inc, "*", why=LK.whole("the headers an upgrade moves")
        )
        if LK.is_file(
            p,
            LK.absent(
                "whether a path _prefix_headers writes or reads is there"
            ),
        )
    }
    # A configured template moves the header it produces, too: doppler's
    # `wfm/wfm_plan_dsp_hash.h.in` becomes `${CMAKE_BINARY_DIR}/native/inc/
    # wfm/wfm_plan_dsp_hash.h`, whose output path is respelled below with the
    # rest of the CMake -- so the include naming the GENERATED file must be
    # respelled with it, though that file is never in the source tree.
    moved |= {m[: -len(".in")] for m in moved if m.endswith(".in")}
    entries = sorted(p.name for p in inc.iterdir())

    touched = respell_includes(
        root, {name: INC.include(name, to) for name in moved}
    )

    old_rel = re.compile(
        rf"{re.escape(INC.INC_DIR)}/({'|'.join(map(re.escape, entries))})(?=[/\s\")}}$]|$)",
        re.M,
    )
    for f in _project_files(
        root,
        lambda p: p.name == "CMakeLists.txt" or p.suffix == ".cmake",
        why=LK.whole("every CMake file whose paths an upgrade respells"),
    ):
        text = f.read_text(encoding="utf-8")
        new = (
            old_rel.sub(lambda m: INC.rel(m.group(1), to), text)
            if entries
            else text
        )
        if new != text:
            _textio.write_text(f, new)
            touched.append(f.relative_to(root).as_posix())

    # The move itself: every entry, one level down. Through a staging
    # directory so a component named after the package moves too, and entry
    # by entry so a linked `native/inc` stays the link it is (gh-2947).
    held = sorted(inc.iterdir())
    staging = inc / ".jm-upgrade"
    staging.mkdir()
    for entry in held:
        LK.move(entry, staging / entry.name)
    LK.move(staging, INC.header_root(root, to))
    print(
        f"  move    {INC.INC_DIR}/* -> {INC.rel('', to)}"
        f"  ({len(moved)} file(s))"
    )
    # Named where each file IS now: a header respelled above has moved since.
    moved_prefix = INC.INC_DIR + "/"
    for rel in touched:
        if rel.startswith(moved_prefix):
            rel = INC.rel(rel[len(moved_prefix) :], to)
        print(f"  update  {rel}  (header references)")
    for nested in _nested_projects(
        root, why=LK.whole("the projects an upgrade leaves alone")
    ):
        print(
            f"  skip    {nested.relative_to(root).as_posix()}/  (its own"
            f" project: run `jm upgrade` there; an include of this"
            f' project\'s headers becomes "{INC.prefix(to)}...")'
        )


def _where_declared(root: Path, unknown) -> str:
    """``"objects/<name>.toml: "`` when that fragment exists, else ``""``.

    `_config.load` merges split-layout fragments before anything sees them, so
    provenance is gone by the time a key is judged. A project with forty
    fragment files gets told *which object* and left to find the file, which is
    the same "left to the reader" gap this whole report exists to close.

    Derived by **existence**, never guessed: the owning object is the first
    dotted segment of `where`, and the path is only printed when that file is
    really there. A module function or a single-file manifest yields nothing
    and the message is unchanged — a wrong path would be worse than none.
    """
    owner = unknown.where.split(".")[0]
    frag = root / "objects" / f"{owner}.toml"
    return (
        f"{frag.relative_to(root).as_posix()}: "
        if LK.exists(
            frag,
            LK.check("whether a path _where_declared asks about is there"),
        )
        else ""
    )


def _rename_superseded(
    root: Path, pairs: "list[tuple[str, str]] | None" = None
) -> None:
    """Move each file jm has renamed to its new name (gh-1472).

    *pairs* narrows it to those renames, each still pending; `apply` passes
    the native layout's moves (gh-2423), which it makes itself.

    A rename, not a re-render: the old file may carry the author's additions
    (a ``jb.toml`` with ``[runtime.*]`` packages), and a fresh default under
    the new name would drop them. When both names exist jm cannot tell which
    holds the edits, so it renames nothing and says so -- the same advice
    `apply` and `status` print, from the same function.
    """
    from . import _apply
    from . import _createonly

    for old, new in _createonly.superseded(root) if pairs is None else pairs:
        if LK.exists(
            root / new,
            LK.absent(
                "whether a path _rename_superseded writes or reads is there"
            ),
        ):
            print(f"\n{_apply.superseded_advice(root, old, new)}")
            continue
        (root / new).parent.mkdir(parents=True, exist_ok=True)
        LK.move(root / old, root / new)
        # An owned file's token names it (gh-1589): carry the ownership
        # across the rename, or the moved file silently becomes the author's.
        from . import _render as R

        moved = root / new
        text = moved.read_text(encoding="utf-8")
        was = R.owned_token(Path(old).name)
        if R.is_owned_render(text, Path(old).name) and text.count(was) == 1:
            _textio.write_text(
                moved, text.replace(was, R.owned_token(Path(new).name))
            )
        print(f"\nrenamed {old} -> {new}; your edits came along.")


def _respell_c_prefix(root: Path) -> "tuple[list[Path], dict[str, str]]":
    """Respell the project's own C onto its ``[project] c_prefix`` (gh-1591
    phase 3): every derived identifier jm renders prefixed, where the tree
    still spells it bare.

    The rename set is not a pattern: it is :func:`_csym.renames` of a replay
    -- exactly the identifiers jm's render of THIS manifest declares, old
    spelling to new -- the same map `apply`'s refusal asks about. The
    matcher is the refusal's too (:func:`_csym.references`): whole
    identifier and case-sensitive, so ``acc_state_t`` moves and an author's
    ``ACC_STATE_MAGIC`` does not; code only, so a comment or string that
    quotes a name keeps it; and references only, so a struct member, a
    parameter or a local spelled like a derived name keeps it (gh-1668).
    A stem passed to a macro that pastes it into derived names moves with
    them (:func:`_csym.pasted_stems`, gh-1669). The file set is gh-1583's walk (:func:`_project_files`):
    every C/C++ file of the project, ``native/examples/`` included, nested
    projects not.

    Idempotent: a respelled ``zz_fir_create`` cannot match ``fir_create``.
    Returns the files changed and the map, both empty when nothing changed.
    """
    import tempfile

    from . import _apply

    cfg = C.load(root)
    # A prefix changed or REMOVED is refused before anything else, so
    # upgrade never reports "nothing to do" over a tree `apply` would then
    # refuse -- and a removed key is exactly the case with no prefix to read.
    if CSYM.stray_prefixes(root, cfg):
        _apply.prefix_errors(cfg, root, root)
    if CSYM.prefix(cfg) is None:
        return [], {}
    with tempfile.TemporaryDirectory() as tmp:
        _apply.replay_project(cfg, Path(tmp), root, prefix_checks=False)
        # gh-1653: plus `<stem>_step_batch`, which no render declares but
        # `JM_DEFINE_STEPS` pastes from the stem.
        names = CSYM.with_macro_names(CSYM.renames(Path(tmp), cfg))
    stems = CSYM.macro_stems(cfg)
    if not names and not stems:
        return [], {}
    # gh-1669: the macros that paste a stem, read before any file moves.
    macros = CSYM.project_macros(root)
    changed = []
    for path in _project_files(
        root,
        lambda p: p.suffix in _C_SUFFIXES,
        why=LK.whole("every C file whose names an upgrade respells"),
    ):
        text = path.read_text(encoding="utf-8")
        new = CSYM.respell_c(text, names, stems, macros)
        if new != text:
            _textio.write_text(path, new)
            changed.append(path)
    # gh-1653: the author's C that lives in the MANIFEST -- `*_impl` bodies,
    # a sibling's `type`, and (gh-1666) an expression such as `out_size` --
    # which jm copies into the C verbatim (`CSYM.MANIFEST_C_KEYS`). Each
    # value is replaced in place; the file is never re-serialised.
    # An `*_impl_file`'s function follows its file when the walk above
    # respelled that file (`CSYM.IMPL_FILE_VALUE`).
    followed = CSYM.walked(root)
    for path in C.manifest_files(root):
        text = path.read_text(encoding="utf-8")
        new = CSYM.respell_manifest(text, names, stems, root, followed, macros)
        if new != text:
            _textio.write_text(path, new)
            changed.append(path)
    return changed, names if changed else {}


def _report_c_prefix(root: Path) -> None:
    changed, names = _respell_c_prefix(root)
    if not changed:
        return
    cfg = C.load(root)
    print(
        f"\nrespelled {len(changed)} file(s) onto [project] c_prefix = "
        f"{C.c_prefix(cfg)!r} (gh-1591):"
    )
    for path in changed:
        print(f"  {path.relative_to(root).as_posix()}")
    # One line per rename, `old<TAB>new` and nothing else on it, so the
    # table is a TSV as printed -- `awk -F'\t' 'NF == 2'` lifts it for
    # code jm does not own (another language's FFI, docs) with no flag or
    # file this command would otherwise need.
    print(f"\nthe rename table ({len(names)}), old<TAB>new:")
    for old in sorted(names):
        print(f"{old}\t{names[old]}")
    print(
        "\n  Comments, strings, and members, parameters and locals spelled"
        " like a derived\n  name are unchanged; a stem your macro pastes"
        " into derived names moved with them.\n  Review the files above,"
        " then `jm apply` and rebuild. Consumers of the"
        " installed library see a new ABI."
    )


def _report_repairs(root: Path) -> None:
    """Run the schema-independent repairs and say what they changed.

    Called from BOTH exits of :func:`run`. A project already at
    `CURRENT_SCHEMA` is the common case for this one -- gh-1246 needed no
    schema bump -- so wiring it only into the migration loop would have meant
    it never ran for anybody who was up to date, which is everybody it is for.
    """
    # gh-2459: the native moves are renames too, and only out of a place jm
    # can show is its own -- the same check `apply` asks before it moves.
    from . import _apply
    from . import _config as C

    _apply._refuse_unverified_moves(root, C.load(root), None)
    _rename_superseded(root)
    # Every native move landed: jm placed those files, so it records where
    # (the root wiring follows on the next `apply`, which also records). A
    # move left waiting -- a file in both places -- keeps the old record,
    # so it is still found.
    from . import _incpath as INC

    if not [
        o
        for o, _n in INC.relocations(root)
        if LK.is_file(
            root / o,
            LK.check("whether a path _report_repairs asks about is there"),
        )
    ]:
        C.record_applied(root, C.load(root))
    _report_c_prefix(root)
    fixed = _repair_complex_spelling(root)
    if not fixed:
        return
    print(
        f"\nrespelled the complex types in {len(fixed)} file(s) "
        f"(`complex` -> `_Complex`, gh-1246):"
    )
    for path in fixed:
        print(f"  {path.relative_to(root).as_posix()}")
    print(
        "  Same type, same ABI -- identical tokens after preprocessing.\n"
        "  Rebuild and run your tests. If you adopted jm's new "
        "clib_common.h,\n  a C++11 caller can use `std::complex` again."
    )


def _refuse_prefix_collisions(root: Path, cfg: dict) -> None:
    """Refuse, before ANY step writes, a ``c_prefix`` whose derived names the
    author's C already declares (gh-1657, :func:`_csym.collisions`), whose
    renamed symbols an author-named manifest key still names (gh-1671,
    :func:`_csym.author_named`), and a prefix changed or removed after the
    tree was prefixed (gh-1650).

    First, not inside :func:`_respell_c_prefix`: a schema migration runs
    before the repairs, so a refusal there would leave a project half
    upgraded. The replay is of the manifest as it stands, so its owning
    files are at the tree's current paths.
    """
    import tempfile

    from . import _apply

    # gh-1660: a prefix REMOVED is refused here too, before the no-prefix
    # return below. Asked only in `_respell_c_prefix`, it came after the
    # migrations and `_rename_superseded` had already written.
    if CSYM.stray_prefixes(root, cfg):
        _apply.prefix_errors(cfg, root, root)
    if CSYM.prefix(cfg) is None:
        return
    with tempfile.TemporaryDirectory() as tmp:
        _apply.replay_project(cfg, Path(tmp), root, prefix_checks=False)
        clash = CSYM.collisions(root, Path(tmp), cfg)
        # gh-1671: and an author-named key naming a symbol the prefix
        # renames, which this upgrade never respells.
        clash += CSYM.author_named(root, cfg, Path(tmp))
    if clash:
        C._refuse(clash)


def run(root: Path) -> None:
    """Advance the project at *root* to CURRENT_SCHEMA.

    Every line the upgrade says -- the flag respell, each migration step,
    the repairs, whatever a step it calls prints -- goes through ONE
    buffer, written only once the whole upgrade has succeeded (gh-2840).
    A refusal after the first write puts the project back (`_undo`), so a
    line already printed would describe a change that did not happen; a
    refused upgrade prints nothing but its refusal. Nothing in the path
    needs registering: the buffer is ``sys.stdout`` for the whole call, so
    a ``print`` added anywhere under it is held too. (The ``error:`` line
    for a missing manifest and a refusal go to stderr, unbuffered.)
    """
    import contextlib
    import io

    held = io.StringIO()
    with contextlib.redirect_stdout(held):
        # gh-2120: first, since `load` refuses the spelling it repairs.
        _report_flag_respell(_respell_flags(root))
        _advance(root)
    sys.stdout.write(held.getvalue())


def _advance(root: Path) -> None:
    """The steps of :func:`run` after the flag respell (its buffer is held)."""
    cfg = C.load(root)
    if not cfg:
        print("error: no just-makeit.toml found.", file=sys.stderr)
        sys.exit(1)
    # gh-2427: the layout's moves first, through `apply`'s mover, so a moved
    # header takes the includes naming it along -- the renames
    # `_report_repairs` makes would move it bare -- and before the replay
    # below compares the tree with jm's render, which puts every header
    # where this layout does: a header still in the other place reads there
    # as an author's file declaring jm's names.
    from . import _apply

    if _apply._relocate_native(root):
        cfg = C.load(root)
    _refuse_prefix_collisions(root, cfg)

    current = C.schema_version(cfg)
    target = C.CURRENT_SCHEMA

    if current >= target:
        # gh-887: the schema number is not a compatibility statement, and
        # "already up to date" is read as one. doppler sat at schema 7 —
        # genuinely current — while carrying `check_return` on a method, a
        # function-only key this jm no longer honours. `upgrade` reported up
        # to date, changed nothing, and the next `jm apply` refused with a
        # message naming neither the key nor the file. The connection was
        # left to the reader, across two commands.
        #
        # Reported, never rewritten. The replacement is mechanically trivial
        # and the warning already states it — but `check_return` ->
        # `status_return` changes whether a non-zero return raises, and that
        # is the author's call. A schema migration moves jm-owned structure;
        # silently editing a *declaration* changes what the project says its
        # own API does. A migration that quietly alters runtime behaviour is
        # worse than one that refuses.
        #
        # gh-1702: and it says what `apply` will DO with each key, which is
        # accept it and ignore it. An unknown key never refuses: the walk is
        # advisory by design (`_keys` module docstring; `warn_unknown_keys`
        # reports with `gates=False`). gh-887's refusal was not the key but
        # the declaration it left incoherent -- `error` with no
        # `status_return` -- and that is refused inside `C.load`, which this
        # command has already passed through above: a manifest `apply`
        # refuses for such a reason stops `upgrade` too, with the same
        # message. Claiming a refusal here was therefore always false, and a
        # permanent false "not up to date" trains the reader to skip the
        # line on the day it is true. `tests/test_gh1702_*` runs both real
        # commands over each shape and holds their verdicts equal.
        stale = _keys.unknown_keys(cfg)
        if not stale:
            print(f"already up to date (schema {current})")
            _report_repairs(root)
            return
        print(f"schema {current} — current.")
        print(
            f"\n{len(stale)} manifest key(s) just-makeit "
            f"{C.jm_cli_version()} does not read:"
        )
        for unknown in stale:
            print(f"  {_where_declared(root, unknown)}{unknown.message()}")
        print(
            "\nAdvisory: `just-makeit apply` accepts these and ignores them "
            "(it warns and exits 0),\nso each declares something the "
            "generated code does not do. Change or remove\neach by hand — "
            "a replacement can alter what your API does, so it is yours\n"
            "to make, not a migration's."
        )
        _report_repairs(root)
        return

    ctx = _build_ctx(cfg)

    for version in range(current, target):
        steps = MIGRATIONS.get(version, [])
        print(f"migrating schema {version} → {version + 1}")
        for step in steps:
            # Reload cfg each step so AddTomlKey changes are cumulative.
            cfg = C.load(root)
            _apply_step(root, step, ctx)

        cfg = C.load(root)
        C.set_schema_version(cfg, version + 1)
        C.save(root, cfg)

    print(f"project is now at schema {target}")
    _report_repairs(root)
