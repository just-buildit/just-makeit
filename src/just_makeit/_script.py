"""
_script.py — `just-makeit script` command.

Reads just-makeit.toml in the current directory and emits a shell script
that would reconstruct the project from scratch via the CLI.

Note: lifted ``--impl`` bodies are not reproduced here. ``jm object --impl
create::`` and ``reset::`` record their bodies in TOML as ``create_impl``
(gh-2959) and ``reset_impl`` (gh-2991), which this command does not yet
replay (gh-2998). The other ``--impl`` forms are not stored: the body is
patched directly into the generated files.
"""

from __future__ import annotations

import json

import sys
from pathlib import Path

from . import _config as C
from . import _context as Ctx
from . import _record
from ._config import _truthy


# Characters that make a bare shell word mean something other than itself.
# `>` is the one that bit: a `count_default` of `state->num_taps` emitted
# unquoted is a REDIRECT, so replaying the script wrote a file called
# `num_taps` and passed `state-` as the value. Quoting on spaces alone is not
# enough for values that are C expressions.
_SHELL_ACTIVE = set(" ()[]<>|&;$`*?!#'\"\\~{}")


def _q(s: str) -> str:
    """Quote a CLI value if it contains spaces or special characters.

    >>> _q("float")
    'float'
    >>> _q("float _Complex")
    '"float _Complex"'
    >>> _q("float _Complex[]")
    '"float _Complex[]"'
    >>> _q("fir_create_poly(d0,d1,ptr)")
    '"fir_create_poly(d0,d1,ptr)"'
    >>> _q("state->num_taps")
    '"state->num_taps"'
    """
    if any(c in _SHELL_ACTIVE for c in s):
        return f'"{s}"'
    return s


def _flag(name: str, val: str) -> str:
    """Format a single CLI flag line.

    >>> _flag("--arg-type", "float")
    '    --arg-type float \\\\\\n'
    >>> _flag("--arg-type", "float _Complex")
    '    --arg-type "float _Complex" \\\\\\n'
    """
    return f"    {name} {_q(val)} \\\n"


#: `[project]` dependency keys and the `jm new` flag that spells one entry.
_DEP_FLAGS = (
    ("find_packages", "--find-package"),
    ("pkg_modules", "--pkg-module"),
    ("c_deps", "--c-dep"),
)


def _bool_flag(name: str) -> str:
    """Format a boolean CLI flag line.

    >>> _bool_flag("--mutable")
    '    --mutable \\\\\\n'
    """
    return f"    {name} \\\n"


def _module_flags(cfg: dict, mod: str) -> list[str]:
    """CLI flags reconstructing a ``[module.X]`` table.

    The module command used to be emitted bare, so every key `jm module`
    accepts was lost on replay — including ``doc``, which gh-645 had just
    finished wiring through the other two writers. ``objects`` is not a flag
    (each object names its own ``--module``). ``package`` is one since
    gh-2064; until then the caller emitted a NOTE asking the reader to
    re-add it by hand, which is the route that left the module id's
    directory behind.
    """
    parts: list[str] = []

    for d in C.extra_include_dirs(cfg, mod):
        parts.append(_flag("--extra-include-dirs", d))

    for lib in C.extra_link_libs(cfg, mod):
        parts.append(_flag("--extra-link-libs", lib))

    for t in C.extra_types(cfg, mod):
        parts.append(_flag("--extra-types", t))

    if C.functions_in_core(cfg, mod):
        parts.append(_bool_flag("--functions-in-core"))

    if C.module_doc(cfg, mod):
        parts.append(_flag("--doc", C.module_doc(cfg, mod)))

    if C.module_package(cfg, mod):
        parts.append(_flag("--package", C.module_package(cfg, mod)))

    return parts


def _init_param_carry(p: dict) -> tuple[str, frozenset[str]]:
    """The ``--init-param`` argument for *p*, and the keys it spells.

    gh-838. Both replay paths — an object's `init_params` and a view's
    (gh-504) — reconstruct this spec, and they disagreed: the object path
    grew the gh-790 capsule grammar, the view path never did. That was
    invisible while `_dump` dropped a view's `capsule`/`header` keys, because
    the replay had nothing to lose. Making those keys persist is what would
    have turned it into a live divergence — `jm script` emitting
    ``clk:dp_clk_t *:required`` for a capsule param, i.e. a script claiming to
    rebuild the project as a scalar of a type jm does not know.

    So there is one emitter. The object path reaches it by projecting its
    tuple back through `C.init_param_tuple_to_dict`, which is the same
    conversion `add_component` uses to persist one.

    The order of the branches is the grammar's, not a preference: `optional`
    and `required` are positional words in slot 3, so a param carrying either
    cannot also spell a default there.

    gh-1765: each branch also returns the manifest keys its spelling
    CARRIES. :func:`_param_notes` names every other key the row declares,
    so a key this grammar cannot spell -- one of today's, or one added to
    `_keys.INIT_PARAM_KEYS` later -- is never dropped in silence. The
    spelling and its carried set come from the same branch, so they cannot
    disagree.

    >>> spec, carried = _init_param_carry(
    ...     {"name": "g", "type": "double", "default": "1.0"})
    >>> spec, sorted(carried)
    ('g:double:1.0', ['default', 'name', 'type'])
    """
    name, typ = p["name"], p.get("type", "")
    # gh-1224. FIRST, because an `object` param's `capsule`/`header` are
    # stripped by the writer (they are derived), so it would otherwise reach
    # the scalar branch below and replay as `frame:frame_state_t *:required`
    # -- a script claiming to rebuild the project as a scalar of a type jm
    # does not know, which is the exact failure this docstring warns about
    # for the capsule grammar.
    if p.get("object"):
        spec = f"{name}:object:{p['object']}"
        if not _truthy(p.get("required")):
            spec += ":optional"
        # `type`, `capsule` and `header` are what `object` RESOLVES to
        # (`_config.resolve_object_ref`), so the reference carries them.
        return spec, frozenset(
            {"name", "object", "required", "type", "capsule", "header"}
        )
    if p.get("capsule"):
        spec = f"{name}:{typ}:capsule:{p['capsule']}"
        if p.get("header"):
            spec += f":{p['header']}"
        # gh-805 §H: a capsule param carries `required` like any other, and a
        # nullable one is the absence of it. Omitting the token here would
        # replay a NULLABLE handle as a mandatory one — a script that rebuilds
        # a constructor which rejects the `None` the original accepted, which
        # is the same silent-divergence class as dropping the capsule grammar
        # itself.
        if not _truthy(p.get("required")):
            spec += ":optional"
        return spec, frozenset(
            {"name", "type", "capsule", "header", "required"}
        )
    # gh-900: also a slot-3 positional word, so it belongs among these rather
    # than after the default. Dropping it replays the array with jm's trailing
    # `<name>_len` instead of the author's leading named length — a script
    # that rebuilds the project with a DIFFERENT create() prototype, which is
    # the divergence class this docstring is about.
    #
    # gh-2409: `derived` is a name or, in gh-1097's spelling, a list of them.
    # The CLI names one 1-D length, so a one-name list spells as that name
    # (formatting the list printed `derived:['nx']`). A 2-D array's extent
    # list has no CLI spelling: it stays out of the carried set, so
    # `_param_notes` names it rather than the script replaying a different
    # prototype.
    _derived = p.get("derived")
    if isinstance(_derived, (list, tuple)) and len(_derived) == 1:
        _derived = _derived[0]
    if _derived and isinstance(_derived, str):
        spec = f"{name}:{typ}:derived:{_derived}"
        return spec, frozenset({"name", "type", "derived"})
    if _truthy(p.get("optional")):
        spec = f"{name}:{typ}:optional"
        if p.get("create_fn"):
            spec += f":{p['create_fn']}"
        return spec, frozenset({"name", "type", "optional", "create_fn"})
    if _truthy(p.get("required")):
        spec = f"{name}:{typ}:required"
        return spec, frozenset({"name", "type", "required"})
    if p.get("default") not in (None, ""):
        spec = f"{name}:{typ}:{p['default']}"
        return spec, frozenset({"name", "type", "default"})
    return f"{name}:{typ}", frozenset({"name", "type"})


def _init_param_spec(p: dict) -> str:
    """The ``--init-param`` argument alone; see :func:`_init_param_carry`.

    >>> _init_param_spec({"name": "x", "type": "int", "doc": "n taps"})
    'x:int'
    """
    return _init_param_carry(p)[0]


def _declares(value: object) -> bool:
    """True when a manifest value declares something a replay must keep.

    ``required = false``, ``default = ""`` and an empty list say the same
    as the key being absent, so replaying without them loses nothing and
    a NOTE about them would be noise. ``0`` is a value, not an absence:
    compared by identity so ``rank = 0`` is not read as ``False``.

    >>> [_declares(v) for v in (None, False, "", [], 0, 1, "x", True)]
    [False, False, False, False, True, True, True, True]
    """
    if value is None or value is False:
        return False
    if isinstance(value, (str, list, dict)) and not value:
        return False
    return True


def _param_notes(
    what: str, row: dict, carried: frozenset[str], flag: str
) -> list[str]:
    """``# NOTE`` lines for every key *row* declares that *carried* omits.

    gh-1765. A param's spelling (``--param name:type``, ``--init-param
    name:type:default``, ...) carries a fixed handful of keys; the rest of
    the row -- `rank`, `elements_per_sample`, `doc`, `str_hint`, and any key
    the vocabulary gains later -- has no flag. Hand-listing the ones that
    get a NOTE is how they were dropped: gh-1021 noted `enum` and nothing
    else. This is the complement, so it is registration-free: what the
    emitter did not spell is named, whatever it is called.

    Returned as WHOLE lines for the caller to place before the command, the
    gh-1021 rule: a ``#`` among the flags comments out every flag after it.

    >>> print("".join(_param_notes(
    ...     "param", {"name": "x", "type": "float[]", "rank": 1},
    ...     frozenset({"name", "type"}), "--param")), end="")
    # NOTE: param 'x' declares rank = 1, which `--param` cannot spell.
    #       Re-add it to just-makeit.toml after replaying.
    """
    dropped = [k for k, v in row.items() if k not in carried and _declares(v)]
    if not dropped:
        return []
    said = ", ".join(
        f"{k} = {json.dumps(row[k], default=str)}" for k in dropped
    )
    # Newline-terminated: the caller's list is joined verbatim, and
    # `_render_cmd` supplies its own, so a note without one glues itself to
    # the command it is meant to precede.
    return [
        f"# NOTE: {what} '{row.get('name')}' declares {said},"
        f" which `{flag}` cannot spell.\n",
        f"#       Re-add {'it' if len(dropped) == 1 else 'them'}"
        " to just-makeit.toml after replaying.\n",
    ]


def _init_param_notes(params: list[dict]) -> list[str]:
    """NOTE lines for the `init_params` of an object or a view (gh-1765)."""
    out: list[str] = []
    for p in params:
        _spec, carried = _init_param_carry(p)
        out += _param_notes("init-param", p, carried, "--init-param")
    return out


def _object_flags(
    cfg: dict, comp: str, module: str | None = None
) -> list[str]:
    """Return the CLI flag lines for a single object."""
    parts: list[str] = []

    if module:
        parts.append(_flag("--module", module))

    for name, dtype in C.array_args(cfg, comp):
        parts.append(_flag("--array-arg", f"{name}:{dtype}"))

    for name, typ, default in C.state_vars(cfg, comp):
        val = f"{name}:{typ}:{default}" if default else f"{name}:{typ}"
        parts.append(_flag("--state", val))

    # gh-1489: the DECLARED tables, not `C.init_params`. That accessor
    # resolves `enum:<name>` to its `string_enum:` expansion for the
    # renderer, so projecting its tuples back replayed `type = "enum:level"`
    # as `level:string_enum:a,b` -- a script that rebuilds the project with
    # the enum's values copied inline and its [[enum]] table no longer
    # referenced by anything.
    for p in cfg.get(comp, {}).get("init_params", []):
        parts.append(_flag("--init-param", _init_param_spec(p)))

    at = C.arg_type(cfg, comp)
    if at != "float _Complex":
        parts.append(_flag("--arg-type", at))

    # Only omit --return-type when it matches the CLI default for this
    # arg-type, which is the resolver's. This kept a copy without its void
    # branch (gh-1880); once the manifest writer used the resolver, a
    # deliberate `--arg-type void --return-type void` object would have
    # scripted without its --return-type and replayed as a generator.
    rt = C.return_type(cfg, comp)
    if rt != Ctx.resolve_return_type(at, None):
        parts.append(_flag("--return-type", rt))

    if C.is_perf(cfg):
        parts.append(_bool_flag("--perf"))

    if C.is_mutable(cfg, comp):
        parts.append(_bool_flag("--mutable"))

    if C.is_no_state(cfg, comp):
        parts.append(_bool_flag("--no-state"))

    if C.is_no_step(cfg, comp):
        parts.append(_bool_flag("--no-step"))

    # gh-2215: written by `jm object --opaque-state` and dropped here, so a
    # replayed object published the struct it declared opaque.
    if C.is_opaque_state(cfg, comp):
        parts.append(_bool_flag("--opaque-state"))

    if C.is_no_reset(cfg, comp):
        parts.append(_bool_flag("--no-reset"))

    if C.is_serializable(cfg, comp):
        parts.append(_bool_flag("--serializable"))
        # gh-2470: the colon spec `_record_flags` writes for a method's
        # `--status-error`, one flag per row.
        for row in C.set_state_status_errors(cfg, comp):
            parts.append(
                _flag("--set-state-status-error", _status_error_spec(row))
            )
    if C.is_exclusive(cfg, comp):
        parts.append(_bool_flag("--exclusive"))  # gh-3073

    if C.step_delegates(cfg, comp):
        parts.append(_bool_flag("--step-delegates-to-steps"))

    if C.is_streamable(cfg, comp):
        # --async-stream implies --streamable; emit the most specific flag.
        # --stream-block also implies --streamable, so prefer it when a
        # non-default block was recorded.
        if C.is_async_stream(cfg, comp):
            parts.append(_bool_flag("--async-stream"))
        if "stream_block_default" in cfg.get(comp, {}):
            parts.append(
                _flag("--stream-block", str(C.stream_block_default(cfg, comp)))
            )
        elif not C.is_async_stream(cfg, comp):
            parts.append(_bool_flag("--streamable"))

    # gh-808: the Python class name, when it is not derived from the
    # component. Emitted for VIEWS since gh-504 but never for the object
    # itself, so a replayed `dp_tlm` came back as `DpTlm` rather than the
    # declared `Telemetry` — a script that claims to reproduce the project and
    # does not, which is the gh-720 silent-divergence trap.
    #
    # This is the shape gh-805 §A documents as the way to adopt existing C:
    # name the component after the C prefix, keep the Python face with
    # `class_name`. Every project taking that advice was affected.
    cn = C.class_name(cfg, comp)
    if cn:
        parts.append(_flag("--class-name", cn))

    # gh-509: object-level C constructor override.
    cf = C.object_create_fn(cfg, comp)
    if cf:
        parts.append(_flag("--create-fn", cf))

    return parts


def _record_flags(entry: dict) -> list[str]:
    """CLI flags reconstructing the record keys of a method or function.

    `jm method` and `jm function` both accept ``--result-field``, so the
    emitter is shared rather than copied — a second copy is what let
    ``result_fields`` be dropped from one writer while the other kept it.
    Both accept the ``--single`` shape and its three modifiers too (a
    function since gh-2755), which are emitted only when the manifest
    declares them.

    Dropping these was gh-720: the replayed script rebuilt a method that
    returned a bare scalar instead of a record — the gh-490 silent-divergence
    trap, one shape further on.

    >>> _record_flags({"result_fields": [{"name": "enob", "type": "double"}]})
    ['    --result-field enob:double \\\\\\n']
    >>> _record_flags({"result_fields": [{"name": "n", "type": "int",
    ...                                   "doc": "Peak count."}],
    ...                "single": True, "record_name": "Peaks"})
    ['    --result-field "n:int:Peak count." \\\\\\n', '    --single \\\\\\n', \
'    --record-name Peaks \\\\\\n']
    """
    parts: list[str] = []

    for f in entry.get("result_fields", []) or []:
        spec = f"{f['name']}:{f['type']}"
        if f.get("doc"):
            spec += f":{f['doc']}"
        parts.append(_flag("--result-field", spec))

    if _truthy(entry.get("single")):
        parts.append(_bool_flag("--single"))

    # gh-257 / gh-261 / gh-646. Each only means anything under --single, and
    # the CLI rejects them without it, so they ride behind the same guard.
    for key, flagname in (
        ("record_name", "--record-name"),
        ("record_module", "--record-module"),
        ("record_doc", "--record-doc"),
    ):
        if entry.get(key):
            parts.append(_flag(flagname, str(entry[key])))

    # gh-788: NOT behind the --single guard -- it is the other record shape.
    # `--single` returns one record as a named tuple; `--record-dtype`
    # returns an array of them as a structured ndarray, and the CLI rejects
    # the two together.
    if entry.get("record_dtype"):
        parts.append(_flag("--record-dtype", str(entry["record_dtype"])))
    # gh-2204: dropped on replay, the rebuilt method offers its input once and
    # loses every record past the first full buffer -- exit 0.
    if entry.get("consumed_fn"):
        parts.append(_flag("--consumed-fn", str(entry["consumed_fn"])))
    if not _truthy(entry.get("consumed_exact", True)):
        parts.append(_bool_flag("--consumed-inexact"))
    # `_bool_flag`, not a bare append: the raw form emitted the flag with no
    # indent and no continuation, so it ran into whatever followed it on one
    # line. It happened to shell-split correctly and so was never wrong, only
    # unreadable -- and the next flag added beside it would not have been.
    if _truthy(entry.get("borrow")):
        parts.append(_bool_flag("--borrow"))
    if entry.get("borrow_count"):
        parts.append(_flag("--borrow-count", str(entry["borrow_count"])))
    if _truthy(entry.get("borrow_writeable")):
        parts.append(_bool_flag("--borrow-writeable"))
    # gh-1418: the key was honoured and had no flag, so a replayed script
    # rebuilt a method that RAISES where the original returned None -- exit
    # 0, different project, which is the gh-490 divergence this emitter's
    # own docstring is about.
    if _truthy(entry.get("none_on_empty")):
        parts.append(_bool_flag("--none-on-empty"))
    # gh-1426 B: dropped on replay, the rebuilt method CASTS where the
    # original refused -- exit 0, a different project.
    if _truthy(entry.get("strict")):
        parts.append(_bool_flag("--strict"))
    # gh-1418 part 2: the table is what makes a NULL mean something, so a
    # replay that dropped it would rebuild the method with end-of-stream
    # raising `ValueError` again -- the same silent divergence one level up
    # that `--none-on-empty` was missing above.
    # gh-1426 A: dropped on replay, the rebuilt release takes a REQUIRED
    # count where the original defaulted it -- exit 0, a different API.
    if entry.get("releases"):
        parts.append(
            _flag("--releases", ",".join(str(r) for r in entry["releases"]))
        )
    if entry.get("release_count"):
        parts.append(_flag("--release-count", str(entry["release_count"])))
    if entry.get("status_fn"):
        parts.append(_flag("--status-fn", str(entry["status_fn"])))
    for row in entry.get("status_errors", []) or []:
        parts.append(_flag("--status-error", _status_error_spec(row)))

    return parts


def _create_why_note(where: str) -> str:
    """The NOTE for a ``create_why = true`` no verb can spell (gh-2552).

    >>> print(_create_why_note("[cor]"), end="")
    # NOTE: [cor] create_why = true has no CLI flag — re-add it to
    # just-makeit.toml and run `just-makeit apply`.
    """
    return (
        f"# NOTE: {where} create_why = true has no CLI flag — re-add it to\n"
        "# just-makeit.toml and run `just-makeit apply`.\n"
    )


def _create_nogil_note(where: str) -> str:
    """The NOTE for a ``create_nogil = true`` no verb can spell (gh-3204).

    >>> print(_create_nogil_note("[rd]"), end="")
    # NOTE: [rd] create_nogil = true has no CLI flag — re-add it to
    # just-makeit.toml and run `just-makeit apply`.
    """
    return _create_why_note(where).replace("create_why", "create_nogil")


def _create_errno_notes(where: str, table: dict) -> "list[str]":
    """The NOTEs for ``create_errno`` and ``create_filename`` (gh-3208).

    >>> print("".join(_create_errno_notes("[w]", {"create_errno": True})),
    ...       end="")
    # NOTE: [w] create_errno = true has no CLI flag — re-add it to
    # just-makeit.toml and run `just-makeit apply`.
    """
    said = []
    if "create_errno" in table:
        on = _truthy(table.get("create_errno"))
        said.append("create_errno = " + ("true" if on else "false"))
    if "create_filename" in table:
        said.append(f'create_filename = "{table["create_filename"]}"')
    return [
        _create_why_note(where).replace("create_why = true", s) for s in said
    ]


def _status_error_spec(row: dict) -> str:
    """``STATUS:ExcName[:message]`` for one ``status_errors`` row.

    The inverse of `_borrow.parse_status_error`, shared by a method's
    ``--status-error`` and an object's ``--set-state-status-error``
    (gh-2470), so one row is spelled one way on replay.

    Examples
    --------
    >>> _status_error_spec({"status": "E", "error": "OSError"})
    'E:OSError'
    >>> _status_error_spec({"status": "E", "error": "OSError",
    ...                     "message": "gone: really"})
    'E:OSError:gone: really'
    """
    spec = f"{row.get('status', '')}:{row.get('error', '')}"
    if row.get("message"):
        spec += f":{row['message']}"
    return spec


def _record_decl_flags(rec: dict) -> list[str]:
    """CLI flags reconstructing one ``[[<obj>.records]]`` declaration.

    gh-1407. The peer of :func:`_record_flags`, which spells the record keys
    a METHOD carries; this one spells the declaration those keys point at.

    >>> _record_decl_flags({"name": "iq16_t",
    ...                     "fields": [{"name": "i", "type": "int16_t"}]})
    ['    --field i:int16_t \\\\\\n']
    >>> _record_decl_flags({"name": "sample", "type": "double"})
    ['    --type double \\\\\\n']
    >>> _record_decl_flags({"name": "r", "fields": [], "doc": "Rows."})
    ['    --doc Rows. \\\\\\n']
    """
    # gh-1404: a SCALAR element declares `type`, not `fields`. Dropped here
    # the replay would emit `just-makeit record <obj> <name>` with neither,
    # which `_recorddecl.run` refuses outright -- a script that cannot run.
    if rec.get("type"):
        parts = [_flag("--type", str(rec["type"]))]
    else:
        parts = [
            _flag("--field", f"{f['name']}:{f['type']}")
            for f in rec.get("fields", []) or []
        ]
    if rec.get("doc"):
        parts.append(_flag("--doc", str(rec["doc"])))
    return parts


def _record_notes(rec: dict) -> list[str]:
    """Comment lines for record keys `jm record` cannot spell (gh-1407).

    ``--field`` takes ``name:type`` and nothing more (`_recorddecl.parse_field`
    refuses a second colon), so a column's ``doc =`` has no flag. Same rule as
    :func:`_method_notes`: where the CLI cannot express a manifest key, say so
    rather than replay a lie.
    """
    out: list[str] = []
    for f in rec.get("fields", []) or []:
        if f.get("doc"):
            out.append(
                f"# NOTE: record '{rec.get('name')}' field '{f['name']}'"
                " carries a doc,\n"
            )
            out.append(
                "#       which `--field name:type` cannot spell. Re-add it"
                " to just-makeit.toml\n#       after replaying.\n"
            )
    return out


def _method_notes(m: dict) -> list[str]:
    """Comment lines for manifest keys `jm method` cannot spell (gh-1021).

    `enum` on a param changes the C parse, the call argument, the stub and the
    docstring — a param carrying it is a `str` in Python, not an `int`. There
    is no `--param` grammar for it, so the emitted line CANNOT rebuild that
    param and a bare emission is a script that silently reconstructs a
    different project. Same class as the capsule-grammar reasoning on
    `_init_param_spec`: where the CLI cannot express a manifest key, say so
    rather than replay a lie.

    Returned as WHOLE lines placed before the command, never appended to its
    flags — `_render_cmd` joins flags with a backslash continuation, so a `#`
    among them comments out every flag that follows it. The first attempt did
    exactly that and swallowed `--return-type`, which is a worse bug than the
    one being fixed: silently lossy became silently wrong.

    gh-1765: `enum` was the only key noted, so `rank`,
    `elements_per_sample`, `doc`, `str_hint`, `capsule` and `role` replayed
    as a bare ``--param name:type``. Every key :func:`_method_param_spec`
    does not carry is now named, by :func:`_param_notes`.
    """
    out: list[str] = []
    for p in m.get("params", []):
        flag, _val, carried = _method_param_spec(p)
        out += _param_notes("param", p, carried, flag)
    return out


def _method_param_spec(p: dict) -> tuple[str, str, frozenset[str]]:
    """The flag, value and carried keys that re-declare one method param.

    ``jm method --param`` spells ``name:type[=default]``, and the flag
    itself (:func:`_param_flag`) spells writability. Nothing else: the
    default was not emitted before gh-1765, so a defaulted method param
    replayed as a required one.

    >>> flag, val, carried = _method_param_spec(
    ...     {"name": "k", "type": "int", "default": "3", "rank": 1})
    >>> flag, val, sorted(carried)
    ('--param', 'k:int=3', ['default', 'mutable', 'name', 'out', 'type'])
    """
    val = f"{p['name']}:{p['type']}"
    if p.get("default") not in (None, ""):
        val += f"={p['default']}"
    carried = frozenset({"name", "type", "default", "out", "mutable"})
    return _param_flag(p), val, carried


def _function_param_spec(p: dict) -> tuple[str, str, frozenset[str]]:
    """The flag, value and carried keys that re-declare one function param.

    gh-353: ``jm function --param`` has three shapes::

        name:path                   -> type "path"
        name:enum:<ename>[=<dflt>]  -> type "int", enum <ename>
        name:type[=<dflt>]          -> a plain scalar or array

    The flag spells writability (:func:`_param_flag`). A `path` param's
    shape takes no default, so a declared one is NOT carried and gets a
    NOTE; an enum's type is carried only when it is the `int` the enum
    shape writes.

    >>> _function_param_spec({"name": "x", "type": "float[]", "rank": 1})[1]
    'x:float[]'
    >>> _function_param_spec({"name": "m", "type": "int", "enum": "e",
    ...                       "default": "a"})[1]
    'm:enum:e=a'
    """
    writable = frozenset({"name", "out", "mutable"})
    if p["type"] == "path":
        val = f"{p['name']}:path"
        carried = writable | {"type"}
    elif p.get("enum"):
        val = f"{p['name']}:enum:{p['enum']}"
        if p.get("default") not in (None, ""):
            val += f"={p['default']}"
        carried = writable | {"enum", "default"}
        if p["type"] == "int":
            carried |= {"type"}
    else:
        val = f"{p['name']}:{p['type']}"
        if p.get("default") not in (None, ""):
            val += f"={p['default']}"
        carried = writable | {"type", "default"}
    return _param_flag(p), val, frozenset(carried)


def _function_notes(fn: dict) -> list[str]:
    """NOTE lines for a module function's params (gh-1765)."""
    out: list[str] = []
    for p in fn.get("params", []):
        flag, _val, carried = _function_param_spec(p)
        out += _param_notes("param", p, carried, flag)
    return out


def _param_flag(p: dict) -> str:
    """The flag that re-declares one method or function param.

    ``--out-param`` for the caller's writable buffer (``out`` or its synonym
    ``mutable``, :func:`_types.param_writable`), ``--param`` otherwise. Both
    `jm method` and `jm function` spell it the same way (gh-1491).

    Examples
    --------
    >>> _param_flag({"name": "y", "type": "float[]", "out": True})
    '--out-param'
    >>> _param_flag({"name": "y", "type": "float[]", "mutable": True})
    '--out-param'
    >>> _param_flag({"name": "x", "type": "float[]"})
    '--param'
    """
    from ._types import param_writable

    return "--out-param" if param_writable(p) else "--param"


def _method_flags(m: dict, module: str | None) -> list[str]:
    parts: list[str] = []

    if module:
        parts.append(_flag("--module", module))

    for p in m.get("params", []):
        # gh-1491: a writable param replayed as `--param` comes back const
        # and read-only -- exit 0, and a kernel that can no longer write.
        flag, val, _carried = _method_param_spec(p)
        parts.append(_flag(flag, val))

    at = m.get("arg_type", "")
    if at:
        parts.append(_flag("--arg-type", at))

    rt = m.get("return_type", "")
    if rt:
        parts.append(_flag("--return-type", rt))

    if _truthy(m.get("varargs")):
        parts.append(_bool_flag("--varargs"))

    if _truthy(m.get("batch")):
        parts.append(_bool_flag("--batch"))

    # gh-2215: `jm method --no-bench` writes `bench = false`; dropped here,
    # the replayed method was benchmarked again.
    if not _truthy(m.get("bench", True)):
        parts.append(_bool_flag("--no-bench"))

    if _truthy(m.get("variable_output")):
        parts.append(_bool_flag("--variable-output"))
    if _truthy(m.get("error_on_empty")):
        parts.append(_bool_flag("--error-on-empty"))
    # gh-2012: the count's type and its unsigned refusal value.
    if m.get("count_type"):
        parts.append(_flag("--count-type", str(m["count_type"])))
    if m.get("error_sentinel"):
        parts.append(_flag("--error-sentinel", str(m["error_sentinel"])))
    if _truthy(m.get("short_count")):  # gh-3207
        parts.append(_bool_flag("--short-count"))
    if _truthy(m.get("error_errno")):  # gh-3208
        parts.append(_bool_flag("--error-errno"))
    if m.get("error_filename"):
        parts.append(_flag("--error-filename", str(m["error_filename"])))
    if m.get("why_fn"):
        parts.append(_flag("--why-fn", str(m["why_fn"])))
    if m.get("count_default"):
        parts.append(_flag("--count-default", str(m["count_default"])))
    if m.get("count_name"):
        parts.append(_flag("--count-name", str(m["count_name"])))
    if _truthy(m.get("no_count")):  # gh-2233
        parts.append(_bool_flag("--no-count"))
    if m.get("out_cols"):
        parts.append(_flag("--out-cols", str(m["out_cols"])))
    if _truthy(m.get("pass_capacity")):
        parts.append(_bool_flag("--pass-capacity"))
    if _truthy(m.get("exact_max_out")):
        parts.append(_bool_flag("--exact-max-out"))
    if _truthy(m.get("short_out")):
        parts.append(_bool_flag("--short-out"))
    # gh-684: the worst-case output count. Dropping it replayed the method
    # with jm's derived default instead of the declared bound.
    if m.get("max_out"):
        parts.append(_flag("--max-out", str(m["max_out"])))

    for mo in m.get("multi_output", []):
        parts.append(_flag("--multi-output", mo))

    # gh-805 §A2/§B: `jm script` reconstructs the CLI history from the
    # manifest, so a key it does not emit replays as a DIFFERENT project.
    if m.get("fn"):
        parts.append(_flag("--fn", str(m["fn"])))
    if m.get("max_out_fn"):  # gh-2680
        parts.append(_flag("--max-out-fn", str(m["max_out_fn"])))
    for _a in m.get("max_out_args") or []:  # gh-3171
        parts.append(_flag("--max-out-arg", str(_a)))
    if _truthy(m.get("error_negative")):
        parts.append(_bool_flag("--error-negative"))
    # gh-823 Ask D. `status_return` was forwarded by `_apply` and emitted by
    # nobody, so a replayed script rebuilt the method WITHOUT it — gh-808's
    # shape exactly. Now load-bearing as well as wrong: `--error` below may
    # accompany it, and would replay with nothing to attach to.
    if _truthy(m.get("status_return")):
        parts.append(_bool_flag("--status-return"))
    # gh-2574: dropped here, a replayed method's kernel lost its trailing
    # `const char **why` and the author's `_core.c` stopped compiling.
    if _truthy(m.get("why")):
        parts.append(_bool_flag("--why"))
    # gh-2584: likewise the kernel's `int *status`.
    if _truthy(m.get("status_out")):
        parts.append(_bool_flag("--status-out"))
    if m.get("error"):
        parts.append(_flag("--error", str(m["error"])))
    if m.get("error_message"):
        parts.append(_flag("--error-message", str(m["error_message"])))
    # gh-2498: a method's manifest `doc` is its docstring; dropped here, a
    # replayed method fell back to the header's or jm's text, and a view's
    # doc-only override replayed as a line stating nothing.
    if m.get("doc"):
        parts.append(_flag("--doc", str(m["doc"])))

    # gh-1074: found by the enumerator gate added with `count_name`, not by
    # a report — three flags `jm method` accepts that `jm script` never
    # emitted, so a replayed script rebuilt a method WITHOUT a hand-written
    # stub, WITHOUT the GIL release, and with jm's derived Python return type
    # instead of the declared one. The gh-490 silent-divergence trap again,
    # three more times; the gate now measures every key rather than waiting
    # for the next one to be noticed.
    if _truthy(m.get("manual_stub")):
        parts.append(_bool_flag("--manual-stub"))
    if _truthy(m.get("nogil")):
        parts.append(_bool_flag("--nogil"))
    if m.get("py_return_type"):
        parts.append(_flag("--py-return-type", str(m["py_return_type"])))

    if m.get("out_type"):
        parts.append(_flag("--out-type", m["out_type"]))

    if m.get("out_divisor") and m["out_divisor"] != 1:
        parts.append(_flag("--out-divisor", str(m["out_divisor"])))

    parts += _record_flags(m)

    return parts


def _property_flags(p: dict, module: str | None) -> list[str]:
    """CLI flags reconstructing a ``[[<comp>.properties]]`` entry.

    Emits every key the manifest can hold. It used to drop ``doc``, ``expr``,
    ``buf_field``, ``len_field`` and ``valid_field`` (gh-490), so `jm script`
    silently produced a script that rebuilt a *different* project — a
    buf-backed ndarray property came back as a plain scalar getter, and an
    expr-backed one lost its expression entirely. A reconstruction that
    quietly differs from the original is worse than one that fails loudly.

    >>> _property_flags({"name": "n", "type": "size_t"}, None)
    ['    --type size_t \\\\\\n']
    >>> _property_flags({"name": "buf", "type": "float[]",
    ...                  "buf_field": "data", "len_field": "n"}, None)[1:]
    ['    --buf-field data \\\\\\n', '    --len-field n \\\\\\n']
    >>> _property_flags({"name": "kw", "type": "dict",
    ...                  "value_type": "object",
    ...                  "count_fn": "r_nkw"}, None)[1:]
    ['    --value-type object \\\\\\n', '    --count-fn r_nkw \\\\\\n']
    >>> _property_flags({"name": "ann", "type": "json",
    ...                  "py_type": "list[dict[str, Any]]"}, None)[1:]
    ['    --py-type "list[dict[str, Any]]" \\\\\\n']
    """
    parts: list[str] = []

    if module:
        parts.append(_flag("--module", module))

    parts.append(_flag("--type", p.get("type") or p.get("ctype", "size_t")))

    if _truthy(p.get("writable")):
        parts.append(_bool_flag("--writable"))

    if _truthy(p.get("field")):
        parts.append(_bool_flag("--field"))

    # gh-2182: a setter that refuses a value. Dropped, the replay rebuilds a
    # setter that discards the C return -- the silent drop the key exists to
    # end.
    if p.get("error"):
        parts.append(_flag("--error", p["error"]))
    if p.get("error_message"):
        parts.append(_flag("--error-message", p["error_message"]))
    # gh-2538: a getter that can fail. Dropped, the replay declares a getter
    # returning the value, which the author's status getter does not match.
    if _truthy(p.get("getter_status")):
        parts.append(_bool_flag("--getter-status"))
    # gh-2543: a writable property's getter failure; `error` is the setter's.
    if p.get("getter_error"):
        parts.append(_flag("--getter-error", p["getter_error"]))
    if p.get("getter_error_message"):
        parts.append(
            _flag("--getter-error-message", p["getter_error_message"])
        )

    if p.get("buf_field"):
        parts.append(_flag("--buf-field", p["buf_field"]))
        # len_field only means anything alongside buf_field, and defaults to
        # "n" — emit it explicitly so a non-default survives the round-trip.
        parts.append(_flag("--len-field", p.get("len_field", "n")))

    if p.get("valid_field"):
        parts.append(_flag("--valid-field", p["valid_field"]))

    if p.get("expr"):
        parts.append(_flag("--expr", p["expr"]))

    # gh-2347: a json property's stub annotation; dropped, the replay
    # annotates it Any.
    if p.get("py_type"):
        parts.append(_flag("--py-type", p["py_type"]))

    # gh-519: the [[enum]] the property decodes through. Dropping it would
    # rebuild the property as a bare int — the exact silent-divergence the
    # gh-490 note above warns about.
    if p.get("enum"):
        parts.append(_flag("--enum", p["enum"]))

    # gh-543: a container property's accessors. Only what the manifest
    # actually records is emitted -- an unspecified accessor is re-derived
    # from the same default on replay, so omitting it round-trips exactly.
    if p.get("value_type"):
        parts.append(_flag("--value-type", p["value_type"]))
    for _fn, _flagname in (
        ("count_fn", "--count-fn"),
        ("key_fn", "--key-fn"),
        ("value_fn", "--value-fn"),
    ):
        if p.get(_fn):
            parts.append(_flag(_flagname, p[_fn]))

    # gh-788 gap 4 / gh-1235. Measured while adding `--capsule-type`: the
    # replay emitted NEITHER, so `jm script` reproduced a capsule property as
    # a plain one -- a producer that publishes nothing, and after gh-1224
    # every `object` reference to it fails to resolve. Same class as gh-1242
    # one face over: the dumper lost it on `split-objects`, this lost it on
    # replay, and each was invisible from the other.
    if p.get("capsule"):
        parts.append(_flag("--capsule", p["capsule"]))
    if p.get("capsule_type"):
        parts.append(_flag("--capsule-type", p["capsule_type"]))

    if p.get("doc"):
        parts.append(_flag("--doc", p["doc"]))

    return parts


def _view_flags(v: dict, module: str | None) -> list[str]:
    """CLI flags reconstructing a ``[[<comp>.views]]`` entry (gh-504).

    Every key the manifest can hold is emitted, so `jm script` round-trips a
    view faithfully (the gh-490 lesson: a reconstruction that silently differs
    from the original is worse than one that fails loudly). The view's class
    name is a positional on the command, not a flag, so it is not emitted here.

    >>> _view_flags({"class_name": "Burst", "create_fn": "acq_create_burst",
    ...              "init_params": [{"name": "reps", "type": "int"}],
    ...              "exclude_properties": ["symbol_rate"],
    ...              "exclude_methods": ["tune"]}, "dsp")
    ['    --module dsp \\\\\\n', '    --create-fn acq_create_burst \\\\\\n', \
'    --init-param reps:int \\\\\\n', '    --exclude-property symbol_rate \\\\\\n', \
'    --exclude-method tune \\\\\\n']
    """
    parts: list[str] = []

    if module:
        parts.append(_flag("--module", module))

    parts.append(_flag("--create-fn", v["create_fn"]))

    if v.get("create_core"):  # gh-2681
        parts.append(_flag("--create-core", v["create_core"]))

    for p in v.get("init_params", []):
        parts.append(_flag("--init-param", _init_param_spec(p)))

    for name in v.get("exclude_properties", []):
        parts.append(_flag("--exclude-property", name))

    for name in v.get("exclude_methods", []):
        parts.append(_flag("--exclude-method", name))

    if v.get("doc"):
        parts.append(_flag("--doc", v["doc"]))

    return parts


def _warning_flags(w: dict, module: str | None) -> list[str]:
    """CLI flags reconstructing a ``[[<comp>.warnings]]`` entry (gh-481).

    Every key the manifest can hold is emitted. A `jm script` that quietly
    lost the warning text would recreate the very bug this feature fixes, one
    layer up — the reconstruction would rebuild a *different* project without
    saying so. (`_property_flags` did exactly that until gh-490.)

    >>> _warning_flags({"condition": "underpowered", "message": "best effort",
    ...                 "category": "UserWarning"}, None)
    ['    --condition underpowered \\\\\\n', '    --message "best effort" \\\\\\n']
    """
    parts: list[str] = []

    if module:
        parts.append(_flag("--module", module))

    parts.append(_flag("--condition", w["condition"]))
    parts.append(_flag("--message", w["message"]))

    # Defaults are omitted so the reconstructed script reads like one a human
    # would have typed, but anything non-default must survive.
    if w.get("category", "UserWarning") != "UserWarning":
        parts.append(_flag("--category", w["category"]))

    if w.get("after", "__init__") != "__init__":
        parts.append(_flag("--after", w["after"]))

    if int(w.get("stacklevel", 1) or 1) != 1:
        parts.append(_flag("--stacklevel", str(w["stacklevel"])))

    return parts


def _function_flags(fn: dict, module: str) -> list[str]:
    parts: list[str] = [_flag("--module", module)]

    for p in fn.get("params", []):
        flag, val, _carried = _function_param_spec(p)
        parts.append(_flag(flag, val))

    rt = fn.get("return_type", "")
    if rt:
        parts.append(_flag("--return-type", rt))

    # gh-318/gh-335: a self-sizing output. Emit these so the reconstructed
    # command regenerates the out-last / out_size-sized binding rather than the
    # plain-out_type path (which would under-allocate).
    if fn.get("out_type"):
        parts.append(_flag("--out-type", fn["out_type"]))
    if _truthy(fn.get("variable_output")):
        parts.append(_bool_flag("--variable-output"))
    if fn.get("out_size"):
        parts.append(_flag("--out-size", fn["out_size"]))
    if _truthy(fn.get("check_return")):
        parts.append(_bool_flag("--check-return"))
    if _truthy(fn.get("why")):
        parts.append(_bool_flag("--why"))

    parts += _record_flags(fn)

    if fn.get("doc"):
        parts.append(_flag("--doc", fn["doc"]))

    return parts


def _render_cmd(cmd_parts: list[str], flag_lines: list[str]) -> str:
    """Combine a command head with continuation flag lines."""
    head = " ".join(cmd_parts)
    if not flag_lines:
        return head + "\n"
    # Strip trailing backslash-newline from last flag line
    all_flags = flag_lines[:-1] + [flag_lines[-1].rstrip(" \\\n") + "\n"]
    return head + " \\\n" + "".join(all_flags)


def run(root: Path) -> None:
    cfg_path = root / C.FILENAME
    if not cfg_path.exists():
        print(
            f"error: no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)
    project = C.project_name(cfg)
    version = C.project_version(cfg)
    bs = C.build_system(cfg)
    perf = C.is_perf(cfg)
    mods = C.modules(cfg)
    # gh-1310: a template instance is declared by its template, which has no
    # CLI verb. Emitting `jm object` for each would round-trip into N
    # hand-spelled components -- exactly what the template exists to remove --
    # so instances are left out and the template is named in a NOTE instead.
    templated = {
        c
        for c in C.components(cfg)  # gh-2974: tables only
        if cfg[c].get(C.TEMPLATE_ORIGIN_KEY)
    }
    module_owned = {obj for mod in mods for obj in C.module_objects(cfg, mod)}
    standalone = [
        c
        for c in C.components(cfg)
        if c not in module_owned and c not in templated
    ]

    lines: list[str] = [
        "#!/usr/bin/env sh\n",
        f"# Reconstructed from {C.FILENAME}\n\n",
    ]

    # ── new ──────────────────────────────────────────────────────────────────
    new_flags: list[str] = []
    if bs == "make":
        new_flags.append("--build-system make")
    if perf:
        new_flags.append(_bool_flag("--perf"))
    if C.is_pytest(cfg):
        new_flags.append(_bool_flag("--pytest"))
    if C.is_pytest_benchmark(cfg):
        new_flags.append(_bool_flag("--pytest-benchmark"))
    # gh-1591: first, because every component the script adds after derives
    # its C symbols from it -- a prefix applied later would leave them bare.
    # A project WITHOUT one says so: `jm new` defaults the prefix to the
    # package name, so a bare `jm new` would replay a different project.
    if C.c_prefix(cfg):
        new_flags.append(_flag("--c-prefix", C.c_prefix(cfg)))
    else:
        new_flags.append(_bool_flag("--no-c-prefix"))
    # gh-1587: the `[project]` dependencies `jm new` spells as flags. The
    # replay enumerated only the four above, so every dependency was dropped
    # and the replayed project's external-deps block, installed config and
    # `.pc` lost it -- gh-808's class, a key a hand-written enumeration never
    # named. A table entry (`{ name = "Hdr", cflags = ... }`, gh-1576/gh-1579)
    # has no CLI spelling and is named in a NOTE below instead.
    dep_tables: "list[tuple[str, dict]]" = []
    for key, flag in _DEP_FLAGS:
        for entry in cfg.get("project", {}).get(key) or []:
            if isinstance(entry, str):
                new_flags.append(_flag(flag, entry))
            else:
                dep_tables.append((key, dict(entry)))
    lines.append(_render_cmd(["just-makeit", "new", project], new_flags))
    lines.append(f"cd {project}\n\n")
    for key, entry in dep_tables:
        fields = ", ".join(f"{k} = {json.dumps(v)}" for k, v in entry.items())
        lines.append(
            f"# NOTE: [project] {key} entry {{ {fields} }} has no CLI flag —\n"
            f"# re-add it to just-makeit.toml and run `just-makeit apply`.\n"
        )

    if version != "0.1.0":
        lines.append(f"just-makeit config version {version}\n\n")

    # gh-1599: manifest-only keys, like `[module.X] platforms` below. Dropped
    # in silence, the replayed project would install headers its consumers
    # can no longer compile or link against.
    for key in ("public_link_libs", "public_defines"):
        declared = cfg.get("project", {}).get(key)
        if declared:
            listed = ", ".join(f'"{v}"' for v in declared)
            lines.append(
                f"# NOTE: [project] {key} = [{listed}] has no\n"
                f"# CLI flag — re-add it to just-makeit.toml and run"
                f" `just-makeit apply`.\n"
            )
    # gh-1600: an additional library is a manifest-only table too; dropped in
    # silence, the replayed project would install lib<pkg> alone.
    for name in cfg.get("project", {}).get("libraries") or {}:
        lines.append(
            f"# NOTE: [project.libraries.{name}] has no CLI flag — re-add"
            " the table to just-makeit.toml and run `just-makeit apply`.\n"
        )

    # gh-1489: [[enum]] has no CLI verb, and every `enum:<name>` a later
    # command replays -- an `--init-param`, a function `--param` -- is
    # refused as an undefined enum unless the table is already declared. So
    # it is re-declared here, BEFORE any command that references it, through
    # the manifest's own writer rather than a second TOML spelling.
    if cfg.get("enum"):
        lines.append(
            f"cat >> {C.FILENAME} <<'EOF'\n\n"
            f"{C._dump_generic('enum', cfg['enum'])}EOF\n\n"
        )

    # ── modules ──────────────────────────────────────────────────────────────
    for mod in mods:
        # gh-2711: a `kind` module (handle, capsule, composer) is declared in
        # the manifest alone -- no verb spells `kind`, `backing` or any of
        # its sub-tables -- so `jm module` replayed an ordinary empty module
        # in its place. Its whole table is re-declared through the
        # manifest's own writer, as `[[enum]]` is above, here where the
        # module stood: a component's `object` init-param may name a handle
        # or composer module, and is refused until the table exists. Its
        # glue is written by the `apply` that closes the script, once every
        # component it composes or backs has been created.
        if C.module_kind(cfg, mod):
            lines.append(
                f"cat >> {C.FILENAME} <<'EOF'\n\n"
                f"{C._dump_generic('module', {mod: cfg['module'][mod]})}"
                "EOF\n"
            )
            continue
        # gh-1463: `platforms` has no CLI flag, so the reader is told to
        # re-add it. Dropped in silence, the replayed project would build
        # the module on a platform whose core does not exist (the gh-490
        # silent-divergence trap). `package` replays as a flag (gh-2064).
        declared = cfg.get("module", {}).get(mod, {}).get("platforms")
        if declared:
            listed = ", ".join(f'"{p}"' for p in declared)
            lines.append(
                f"# NOTE: [module.{mod}] platforms = [{listed}] has no\n"
                f"# CLI flag — re-add it to just-makeit.toml and run"
                f" `just-makeit apply`.\n"
            )
        # gh-2955: nor has a `test_only` link library, which the flag
        # would replay as a shipped one.
        for lib in C.test_only_libs(C.module_link_entries(cfg, mod)):
            lines.append(
                f"# NOTE: [module.{mod}] extra_link_libs entry"
                f' {{ name = "{lib}", test_only = true }} has no\n'
                f"# CLI flag — re-add it to just-makeit.toml and run"
                f" `just-makeit apply`.\n"
            )
        lines.append(
            _render_cmd(
                ["just-makeit", "module", mod], _module_flags(cfg, mod)
            )
        )

    if mods:
        lines.append("\n")

    for tname in C.templates(cfg):
        ids = [
            c
            for c in C.components(cfg)
            if cfg[c].get(C.TEMPLATE_ORIGIN_KEY) == tname
        ]
        lines.append(
            f"# NOTE: [template.{tname}] declares {', '.join(ids) or 'no instances'}"
            " -- manifest-only, with no CLI verb.\n"
            f"# Keep the [template.{tname}] table in {C.FILENAME} and run"
            " `just-makeit apply` (gh-1310).\n\n"
        )

    all_comps = list(standalone)
    for mod in mods:
        all_comps += [
            c for c in C.module_objects(cfg, mod) if c not in templated
        ]

    # gh-1893, gh-2215: an `object` init-param is resolved when its
    # consumer's `jm object` line runs -- it has to be, because the type it
    # resolves to goes into the consumer's `_core.c` and `_core.h`, which
    # are written once. So the component it names (the PRODUCER) must be
    # fully declared first: its object line, then its records, properties,
    # methods and views (a reference may name a view class), each list in
    # its own order so the replayed manifest is the same manifest. Those
    # members are emitted right after the producer's object line and
    # skipped in the sections below.
    def _refs(comp: str) -> "list[str]":
        """The emitted components *comp*'s `object` init-params name, and
        the ones whose declared struct one of its methods returns.

        gh-2889: a `--single` method with no `--result-field` reads its
        columns from the struct's declaration, which may be another
        component's (`C.record_scope`); its `jm record` line must have run.
        """
        owners = {
            o
            for m in C.methods(cfg, comp)
            if _truthy(m.get("single")) and not m.get("result_fields")
            for o in all_comps
            if o != comp
            and C.record(cfg, o, _record.c_struct(m)).get("fields")
        }
        return [
            t
            for t in C.object_ref_edges(cfg, comp)
            if t in all_comps and t != comp
        ] + sorted(owners - set(C.object_ref_edges(cfg, comp)))

    producers = {p for c in all_comps for p in _refs(c)}

    def _record_lines(comp: str) -> "list[str]":
        out: list[str] = []
        for rec in C.records(cfg, comp):
            out.extend(_record_notes(rec))
            out.append(
                _render_cmd(
                    ["just-makeit", "record", comp, str(rec["name"])],
                    _record_decl_flags(rec),
                )
            )
        return out

    def _method_lines(comp: str, mod: "str | None") -> "list[str]":
        out: list[str] = []
        for m in C.methods(cfg, comp):
            out.extend(_method_notes(m))
            out.append(
                _render_cmd(
                    ["just-makeit", "method", comp, m["name"]],
                    _method_flags(m, mod),
                )
            )
        return out

    def _property_lines(comp: str, mod: "str | None") -> "list[str]":
        return [
            _render_cmd(
                ["just-makeit", "property", comp, p["name"]],
                _property_flags(p, mod),
            )
            for p in C.properties(cfg, comp)
        ]

    def _view_lines(comp: str, mod: "str | None") -> "list[str]":
        out: list[str] = []
        for v in C.views(cfg, comp):
            out += _init_param_notes(v.get("init_params", []))
            out.append(
                _render_cmd(
                    ["just-makeit", "view", comp, v["class_name"]],
                    # gh-2516: `--module` names where the view's class
                    # lives, which is the parent's module unless it says.
                    _view_flags(v, C.view_module(cfg, comp, v) or mod),
                )
            )
            # gh-504: the view's OWN added/overriding members, after its
            # `jm view` line (methods before properties, matching apply
            # replay).
            cls = v["class_name"]
            for m in C.view_methods(v):
                out.extend(_method_notes(m))
                out.append(
                    _render_cmd(
                        ["just-makeit", "method", comp, m["name"]],
                        _method_flags(m, mod) + [_flag("--view", cls)],
                    )
                )
            for p in C.view_properties(v):
                out.append(
                    _render_cmd(
                        ["just-makeit", "property", comp, p["name"]],
                        _property_flags(p, mod) + [_flag("--view", cls)],
                    )
                )
            if C.view_create_why(v):
                out.append(_create_why_note(f"[[{comp}.views]] {cls!r}"))
            if C.view_create_nogil(v):
                out.append(_create_nogil_note(f"[[{comp}.views]] {cls!r}"))
            out += _create_errno_notes(f"[[{comp}.views]] {cls!r}", v)
            # gh-509: the view's OWN warnings, reusing the object-warning
            # flag builder plus --view (mirrors the members above).
            for w in C.view_warnings(v):
                out.append(
                    _render_cmd(
                        ["just-makeit", "warning", comp],
                        _warning_flags(w, mod) + [_flag("--view", cls)],
                    )
                )
            # gh-580: the view's OWN create_error, if it declared one. Read
            # the raw key rather than C.view_create_error() — the accessor
            # resolves the parent's value, and re-emitting an inherited
            # translation as an explicit `jm error --view` would turn
            # inheritance into a frozen copy on every round-trip.
            if v.get("create_error"):
                err_flags = []
                if mod:
                    err_flags.append(_flag("--module", mod))
                err_flags.append(_flag("--category", v["create_error"]))
                err_flags.append(
                    _flag("--message", v.get("create_error_message", ""))
                )
                out.append(
                    _render_cmd(
                        ["just-makeit", "error", comp],
                        err_flags + [_flag("--view", cls)],
                    )
                )
        return out

    created: "set[str]" = set()
    pending: "set[str]" = set()

    def _create(comp: str, out: "list[str]") -> None:
        """Emit *comp*'s object line, after every producer it names.

        A producer the manifest lists LATER is pulled forward. For a
        standalone object that changes nothing in the manifest (components
        are keyed, and fragments load sorted by path). In a module it would
        change the `objects` list, so a module object created ahead of a
        member listed before it is placed with `--before <that member>`:
        the first already-created object the manifest lists after it. A
        project built by the CLI is created in its declared order, so its
        script has no `--before` at all.
        """
        if comp in created or comp in pending:
            return
        pending.add(comp)
        for producer in _refs(comp):
            _create(producer, out)
        pending.discard(comp)
        mod = C.component_module(cfg, comp)
        flags = _object_flags(cfg, comp, module=mod)
        if mod:
            order = C.module_objects(cfg, mod)
            later = [o for o in order[order.index(comp) + 1 :] if o in created]
            if later:
                flags.append(_flag("--before", later[0]))
        out += _init_param_notes(cfg[comp].get("init_params", []))
        out.append(_render_cmd(["just-makeit", "object", comp], flags))
        created.add(comp)
        if comp in producers:
            out += _record_lines(comp)
            out += _property_lines(comp, mod)
            out += _method_lines(comp, mod)
            out += _view_lines(comp, mod)

    # ── standalone objects ───────────────────────────────────────────────────
    for comp in standalone:
        _create(comp, lines)

    if standalone:
        lines.append("\n")

    # ── module objects ────────────────────────────────────────────────────────
    for mod in mods:
        for comp in C.module_objects(cfg, mod):
            if comp in templated:
                continue
            _create(comp, lines)
        lines.append("\n")

    members = [c for c in all_comps if c not in producers]

    # ── records ───────────────────────────────────────────────────────────────
    # gh-1407: BEFORE the methods, because a method referencing a declared
    # record is refused until it exists -- `--arg-type 'iq16_t[]'` and
    # `--record-dtype iq16_t` both consult the declaration. Emitting these
    # after the methods, or not at all, is a script that dies on replay.
    record_lines = [ln for c in members for ln in _record_lines(c)]
    if record_lines:
        lines += record_lines
        lines.append("\n")

    # ── methods ───────────────────────────────────────────────────────────────
    method_lines = [
        ln
        for c in members
        for ln in _method_lines(c, C.component_module(cfg, c))
    ]
    if method_lines:
        lines += method_lines
        lines.append("\n")

    # ── properties ────────────────────────────────────────────────────────────
    prop_lines = [
        ln
        for c in members
        for ln in _property_lines(c, C.component_module(cfg, c))
    ]
    if prop_lines:
        lines += prop_lines
        lines.append("\n")

    # ── views ─────────────────────────────────────────────────────────────────
    # After properties: a view's --exclude-property names properties that must
    # already be declared for the reconstruction to make sense.
    view_lines = [
        ln
        for c in members
        for ln in _view_lines(c, C.component_module(cfg, c))
    ]
    if view_lines:
        lines += view_lines
        lines.append("\n")

    # ── warnings ──────────────────────────────────────────────────────────────
    # After properties: a warning's condition is often a field-backed property,
    # and the reconstructed script should declare the field before referencing
    # it — jm warns on an unknown condition.
    warn_lines: list[str] = []
    for comp in all_comps:
        mod = C.component_module(cfg, comp)
        for w in C.warnings(cfg, comp):
            warn_lines.append(
                _render_cmd(
                    ["just-makeit", "warning", comp], _warning_flags(w, mod)
                )
            )
    if warn_lines:
        lines += warn_lines
        lines.append("\n")

    # ── create() error translation ────────────────────────────────────────────
    err_lines: list[str] = []
    for comp in all_comps:
        mod = C.component_module(cfg, comp)
        cat = C.create_error(cfg, comp)
        if not cat:
            continue
        flags: list[str] = []
        if mod:
            flags.append(_flag("--module", mod))
        flags.append(_flag("--category", cat))
        flags.append(_flag("--message", C.create_error_message(cfg, comp)))
        err_lines.append(_render_cmd(["just-makeit", "error", comp], flags))
        # gh-2552: manifest-only -- it changes the sacred create()
        # signature, which `apply` reconciles and a verb does not.
        if C.object_create_why(cfg, comp):
            err_lines.append(_create_why_note(f"[{comp}]"))
    # gh-3172: manifest-only.
    for comp in C.components(cfg):
        if C.object_create_nogil(cfg, comp):
            err_lines.append(_create_nogil_note(f"[{comp}]"))
        err_lines += _create_errno_notes(f"[{comp}]", cfg[comp])
        held = cfg[comp].get("stream_block_default")
        if isinstance(held, dict):
            err_lines.append(
                f"# NOTE: [{comp}] stream_block_default is held to the C "
                f"constant {held['constant']},\n# which has no CLI flag — "
                "re-add it to the manifest after replaying.\n"
            )
        for stream_key in ("stream_flag", "stream_hooks", "stream_doc"):
            if stream_key in cfg[comp]:
                err_lines.append(
                    f"# NOTE: [{comp}] {stream_key} has no CLI flag — "
                    "re-add it to\n"
                    "# the manifest after replaying.\n"
                )
    if err_lines:
        lines += err_lines
        lines.append("\n")

    # ── destructor contract (gh-541/gh-544) ───────────────────────────────────
    # Manifest-only, exactly like `package` above: five interacting keys is not
    # a CLI shape. Emitting nothing would be the gh-490 silent-divergence trap
    # (the replayed script would quietly produce a void `destroy()` again), so
    # the reader is told to carry the table over.
    destroy_lines: list[str] = []
    for comp in all_comps:
        if not C.destroy_spec(cfg, comp):
            continue
        destroy_lines.append(
            f"# NOTE: [{comp}.destroy] has no CLI flag — copy the table into\n"
            f"# just-makeit.toml and run `just-makeit apply`.\n"
        )
    if destroy_lines:
        lines += destroy_lines
        lines.append("\n")

    # ── hand-written methods' rows (gh-1997) ──────────────────────────────────
    # Manifest-only for the reason `destroy` is: a repeatable row of six keys
    # is TOML's to spell, not a flag's. Named, so a replayed script does not
    # quietly lose the methods the author's `_extra.c` defines.
    extra_lines: list[str] = []
    for comp in all_comps:
        names = [str(r.get("name")) for r in C.extra_methods(cfg, comp)]
        if not names:
            continue
        extra_lines.append(
            f"# NOTE: [[{comp}.extra_methods]] ({', '.join(names)}) has no"
            " CLI flag — copy\n# the rows into just-makeit.toml and run"
            " `just-makeit apply`.\n"
        )
    if extra_lines:
        lines += extra_lines
        lines.append("\n")

    # ── module-level functions ─────────────────────────────────────────────────
    fn_lines: list[str] = []
    for mod in mods:
        for fn in C.module_functions(cfg, mod):
            flags = _function_flags(fn, mod)
            fn_lines += _function_notes(fn)
            fn_lines.append(
                _render_cmd(["just-makeit", "function", fn["name"]], flags)
            )
    if fn_lines:
        lines += fn_lines
        lines.append("\n")

    # ── apps (gh-2074) ────────────────────────────────────────────────────────
    # Last: an app is built from an object or a module function, which has to
    # exist when its `jm app` line runs. One line per [[app]] row, in order,
    # each naming itself, so no two replay to one default name.
    app_lines: list[str] = []
    for entry in C.apps(cfg):
        app_lines += _app_notes(entry)
        app_lines.append(
            _render_cmd(["just-makeit", "app"], _app_flags(entry))
        )
    if app_lines:
        lines += app_lines
        lines.append("\n")

    # gh-2711: a `kind` module re-declared above as a manifest table has no
    # verb to write its glue; `apply` does, now that every component it
    # backs or composes exists.
    if any(C.module_kind(cfg, mod) for mod in mods):
        lines.append("just-makeit apply\n")

    sys.stdout.write("".join(lines))


def _app_flags(entry: dict) -> list[str]:
    """CLI flags reconstructing one ``[[app]]`` row (gh-2074).

    >>> row = {"target": "c", "name": "t", "object": "o",
    ...        "flags": [{"name": "g", "type": "double", "help": "gain"}]}
    >>> for line in _app_flags(row):
    ...     print(line.split()[:2])
    ['--target', 'c']
    ['--name', 't']
    ['--object', 'o']
    ['--flag', 'g:double::gain']
    """
    parts = [
        _flag("--target", entry["target"]),
        _flag("--name", entry["name"]),
    ]
    source = "function" if entry.get("function") is not None else "object"
    if entry.get(source) is not None:
        parts.append(_flag(f"--{source}", entry[source]))
        if entry.get("module"):
            parts.append(_flag("--module", entry["module"]))
    for f in entry.get("flags", []):
        spec = f"{f['name']}:{f['type']}"
        if f.get("default") or f.get("help"):
            spec += f":{f.get('default', '')}"
        if f.get("help"):
            spec += f":{f['help']}"
        parts.append(_flag("--flag", spec))
    for c in entry.get("commands", []):
        spec = f"{c['name']}:{c['help']}" if c.get("help") else c["name"]
        parts.append(_flag("--command", spec))
    return parts


def _app_notes(entry: dict) -> list[str]:
    """NOTE lines for an app's command flags, which no CLI flag spells."""
    named = [c["name"] for c in entry.get("commands", []) if c.get("flags")]
    if not named:
        return []
    return [
        f"# NOTE: the flags of app '{entry['name']}' command(s)"
        f" {', '.join(named)} have no CLI flag — copy\n# those"
        " [[app.commands]] rows into just-makeit.toml and run"
        " `just-makeit apply`.\n"
    ]
