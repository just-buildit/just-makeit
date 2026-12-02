"""
_function.py — `just-makeit function` command.

Adds a module-level C function to an existing module.

    just-makeit function fft_global_setup --module fft
    just-makeit function window_kaiser    --module fft

The C implementation stub is written to its own sacred source file at
native/src/{cname}/{fn_name}.c and the declaration is injected into
native/inc/{cname}/{cname}_core.h.  The module CMakeLists compiles every
such per-function .c into the module's OBJECT library.  The Python wrapper
(_bind_{fn_name}) is generated into {cname}_ext.c the next time
_regenerate_module runs (called here after updating the config).

`{cname}` is the module's id with dots replaced by underscores
(`C.module_paths(id).cname`) — it names every native directory and C
identifier, while the dotted id stays a manifest key. The helpers below take
the cname for that reason, and gh-983 is what happens when they are handed
the id instead: `dsp.filters` addressed a directory `jm module` never wrote.
"""

from __future__ import annotations

from . import _textio

import sys
from pathlib import Path
from typing import Union

from . import _config as C
from . import _csym as CSYM
from . import _record
from . import _render as T
from . import _incpath as INC
from . import _fncontract
from ._builtins import require_param_names
from ._object import _regenerate_module
from ._report import Refusal
from . import _links as LK

# A function param is ``(name, type)``; ``(name, type, is_out)`` for an output
# param (``--out-param``), where a truthy third element renders an array as a
# non-const ``T *`` + writable NumPy view (gh-197/#221) and a scalar as a
# ``T *`` the binding passes a local's address to and returns (gh-2683);
# ``(name, type, is_out, default)`` where a non-empty fourth element makes a
# scalar param optional with that default (gh-240); or
# ``(name, type, is_out, default, enum)`` where a non-empty fifth element names
# the ``[[enum]]`` an ``enum`` param validates against (gh-353; ``type`` is
# ``"int"`` for an enum, ``"path"`` for a filesystem-path arg).  ``Union`` (not
# ``A | B``) because this is a runtime module-level value, and ``GenericAlias |
# GenericAlias`` raises on Python 3.9 (`from __future__ import annotations` only
# defers annotations).
#
# Or the manifest's own ``[[module.<mod>.functions.params]]`` row, a ``dict``:
# what `apply` replays (gh-1760). A row carries every key the manifest
# declared, including the ones no CLI flag can spell, so `run` stores it
# verbatim -- see `_param_row`.
FnParam = Union[
    tuple[str, str],
    tuple[str, str, bool],
    tuple[str, str, bool, str],
    tuple[str, str, bool, str, str],
    dict,
]


def _param_row(p: FnParam) -> dict:
    """The manifest row a function param is stored as.

    A ``dict`` IS a manifest row -- `apply` replays the project's own -- and
    is copied whole. Copying it is the point: the replay used to rebuild each
    row from a positional tuple, and any key the tuple had no slot for was
    silently absent from the replayed manifest the binding is rendered from.
    `doc` (gh-1493) and `str_hint` (gh-1756) were each patched in as one more
    slot; `rank` and `elements_per_sample` were not, so the binding lost its
    rank guard and its interleave divisor (gh-1760). A row passed whole has
    no slot to forget.

    A tuple is the CLI's ``(name, type[, is_out[, default[, enum]]])``, and
    only the keys it can carry are written; a falsy slot writes nothing.

    Examples
    --------
    >>> _param_row(("x", "float[]", True))
    {'name': 'x', 'type': 'float[]', 'out': True}
    >>> _param_row(("k", "int", False, "", "mode"))
    {'name': 'k', 'type': 'int', 'enum': 'mode'}
    >>> _param_row({"name": "x", "type": "float[]", "rank": 1})
    {'name': 'x', 'type': 'float[]', 'rank': 1}
    """
    if isinstance(p, dict):
        return dict(p)
    entry: dict = {"name": p[0], "type": p[1]}
    if len(p) > 2 and p[2]:
        entry["out"] = True
    # gh-240: a defaulted scalar is optional in the binding.
    if len(p) > 3 and p[3]:
        entry["default"] = p[3]
    # gh-353: an enum param stores its [[enum]] name (type stays "int") so
    # the binding validates the choice string to its SSOT index.
    if len(p) > 4 and p[4]:
        entry["enum"] = p[4]
    return entry


def _param_tuple(row: dict) -> tuple[str, str, bool, str, str]:
    """The positional form the C prototype writers (`_render.fn_c_*`) read.

    Only what reaches the C declaration: name, type, whether the array is the
    caller's buffer (`out`, or its synonym `mutable`, gh-170 -- one question,
    `_types.param_writable`), and the default and enum the checks below read.
    Everything else stays in the row, which is what the binding renders from.

    >>> _param_tuple({"name": "y", "type": "float[]", "mutable": True})
    ('y', 'float[]', True, '', '')
    """
    from ._types import param_writable

    return (
        row["name"],
        row["type"],
        param_writable(row),
        row.get("default", ""),
        row.get("enum", ""),
    )


def _write_function_c(
    path: Path,
    cname: str,
    fn_name: str,
    params: list[FnParam],
    return_type: str,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    variable_output: bool = False,
    impl_body: str | None = None,
    why: bool = False,
    single: bool = False,
    *,
    c_name: str,
) -> None:
    """Write the standalone <fn_name>.c for a module-level function.

    Each module function lives in its own sacred translation unit that
    includes the module's public header and carries exactly one definition.
    """
    stub = T.fn_c_stub(
        c_name,
        params,
        return_type,
        out_type=out_type,
        result_fields=result_fields,
        max_results_param=max_results_param,
        variable_output=variable_output,
        why=why,
        single=single,
    )
    if impl_body is not None:
        from . import _impl as I

        stub = I.inject_body_into_stub(stub, impl_body)
    text = (
        f"/*\n"
        f" * {fn_name}.c — {cname} module-level function.\n"
        f" */\n"
        f'#include "{INC.core_include(cname, path)}"\n\n'
        f"{stub}"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    _textio.write_text(path, text)
    print(f"  create  {path}")


def _inject_into_core_h(
    path: Path,
    fn_name: str,
    params: list[FnParam],
    return_type: str,
    cname: str,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    variable_output: bool = False,
    why: bool = False,
    single: bool = False,
    *,
    c_name: str,
    csym: str,
) -> None:
    decl = T.fn_c_decl(
        c_name,
        params,
        return_type,
        out_type=out_type,
        result_fields=result_fields,
        max_results_param=max_results_param,
        variable_output=variable_output,
        why=why,
        single=single,
    )
    existing = path.read_text(encoding="utf-8")
    # Inject inside the extern "C" block so the declaration has C linkage in
    # C++ translation units.  Preferred anchor: the closing #ifdef __cplusplus
    # guard.  Fall back to the #endif guard if the header omits the C++ block.
    cplusplus_end = "#ifdef __cplusplus\n}\n#endif"
    if cplusplus_end in existing:
        existing = existing.replace(
            cplusplus_end, f"{decl}\n\n{cplusplus_end}"
        )
    else:
        marker = f"#endif /* {csym.upper()}_CORE_H */"
        existing = existing.replace(marker, f"{decl}\n{marker}")
    _textio.write_text(path, existing)
    print(f"  update  {path}")


def _inject_inline_into_core_h(
    path: Path,
    fn_name: str,
    params: list[FnParam],
    return_type: str,
    cname: str,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    variable_output: bool = False,
    impl_body: str | None = None,
    why: bool = False,
    single: bool = False,
    *,
    c_name: str,
    csym: str,
) -> None:
    """Inject a ``static inline`` body stub into ``_core.h``.

    Used when ``inline=True``: the full definition goes into the header so
    every translation unit that includes it sees the body and the compiler can
    inline at call sites.  No entry is written to ``_core.c``. It takes the
    same shape, and the same ``--impl`` body, as the out-of-line stub: the
    binding does not know which of the two it is calling.
    """
    stub = T.fn_c_inline_stub(
        c_name,
        params,
        return_type,
        out_type=out_type,
        result_fields=result_fields,
        max_results_param=max_results_param,
        variable_output=variable_output,
        why=why,
        single=single,
    )
    if impl_body is not None:
        from . import _impl as I

        stub = I.inject_body_into_stub(stub, impl_body)
    existing = path.read_text(encoding="utf-8")
    cplusplus_end = "#ifdef __cplusplus\n}\n#endif"
    if cplusplus_end in existing:
        existing = existing.replace(
            cplusplus_end, f"{stub}\n\n{cplusplus_end}"
        )
    else:
        marker = f"#endif /* {csym.upper()}_CORE_H */"
        existing = existing.replace(marker, f"{stub}\n{marker}")
    _textio.write_text(path, existing)
    print(f"  update  {path}")


def homes(cfg: dict, cname: str, fn_name: str) -> "tuple[str, str, str]":
    """Every file a module function's C can live in, project-relative: its
    own ``<fn>.c``, the module's ``_core.c`` (``functions_in_core``, gh-247)
    and the module header (``inline``). Which one holds it is a manifest
    choice that can change, so all three are the function's (gh-1657).

    >>> homes({"project": {"name": "p", "schema": "8"}}, "m", "calc")
    ('native/src/m/calc.c', 'native/src/m/m_core.c', 'native/inc/p/m/m_core.h')
    """
    src = INC.src_dir(cname, cfg)
    return (
        f"{src}/{fn_name}.c",
        f"{src}/{cname}_core.c",
        INC.core_rel(cname, cfg),
    )


def run(
    root: Path,
    fn_name: str,
    module: str,
    doc: str = "",
    params: list[FnParam] | None = None,
    return_type: str = "void",
    impl_body: str | None = None,
    out_type: str = "",
    result_fields: list[dict] | None = None,
    max_results_param: str = "",
    max_results: int = 64,
    variable_output: bool = False,
    out_size: str = "",
    inline: bool = False,
    check_return: bool = False,
    why: bool = False,
    status_errors: list[dict] | None = None,
    single: bool = False,
    record_name: str = "",
    record_module: str = "",
    record_doc: str = "",
) -> None:
    C.require_name(fn_name, "function")
    # gh-2889: `jm method`'s rule (see `_method.run`). A `--single` record
    # whose struct a component declares takes its columns from there; the
    # manifest row keeps only what this command line stated.
    _stated_fields = list(result_fields or [])
    if (
        single
        and not result_fields
        and LK.is_file(
            root / C.FILENAME,
            LK.absent("whether a path run writes or reads is there"),
        )
    ):
        result_fields = _record.resolved(
            {"single": True, "return_type": return_type},
            C.record_scope(C.load(root), ""),
        ).get("result_fields")
    # gh-1760: one row per param is what the manifest stores; the C writers
    # below read the positional form derived from it.
    rows = [_param_row(p) for p in params or []]
    params = [_param_tuple(r) for r in rows]
    # gh-1064: the same two rules as `jm method`. This face accepts
    # `result_fields` too and generated the identical non-compiling binding
    # from the identical bad declaration -- fixing one of a pair is what
    # gh-1060 looked like a release later.
    _shape_err = _record.validate_record_shape(
        "function",
        fn_name,
        return_type,
        result_fields,
        variable_output=variable_output,
        single=single,
    )
    if _shape_err:
        print(f"error: {_shape_err}", file=sys.stderr)
        sys.exit(1)
    # gh-2755: a single record's keys, refused by the check `_config.load`
    # makes, before any C is written. `max_results` is this command's own
    # default for a list of records, so it is not asked about here.
    record_keys = {
        "single": single,
        "record_name": record_name,
        "record_module": record_module,
        "record_doc": record_doc,
    }
    _single_err = _record.function_single_why_not(
        {
            "name": fn_name,
            "return_type": return_type,
            "result_fields": _stated_fields,
            "out_type": out_type,
            "variable_output": variable_output,
            "out_size": out_size,
            "max_results_param": max_results_param,
            "check_return": check_return,
            "why": why,
            "status_errors": status_errors,
            **record_keys,
        },
        C.record_scope(C.load(root), "")
        if LK.is_file(
            root / C.FILENAME,
            LK.absent("whether a path run writes or reads is there"),
        )
        else None,
    )
    if _single_err:
        raise Refusal(_single_err)
    # gh-910: the function's own name was already checked; its parameters and
    # result fields were not, and this command writes the module's C before it
    # saves the manifest — so `save`'s gate fired only after `gaïn` had reached
    # the generated source. Same reason as the matching block in `_init.run`.
    C.require_declared_names(
        {
            "module": {
                module: {
                    "functions": [
                        {
                            "name": fn_name,
                            "params": C.as_named_tables(params),
                            "result_fields": C.as_named_tables(result_fields),
                        }
                    ]
                }
            }
        }
    )
    # gh-2926: likewise a function whose C name would be CPython's.
    CSYM.refuse_reserved(
        {
            "project": C.load(root).get("project", {}),
            "module": {module: {"functions": [{"name": fn_name}]}},
        }
    )
    # gh-1512: the same refusal as `jm method` -- a param named after a C
    # identifier the generated wrapper declares does not compile.
    require_param_names(
        f"function '{fn_name}'",
        params,
        outbuf=bool(variable_output or out_type),
    )

    # gh-1706: `why` appends a C parameter named `why`, so a declared param
    # of that name would be a duplicate in the prototype; and the reason is
    # raised only by a check_return refusal, so without one it is read by
    # nobody. Both refused here, before any C is written.
    if why:
        _why_err = ""
        if any(p[0] == "why" for p in params or []):
            _why_err = (
                f"function '{fn_name}' declares why = true and a parameter "
                "named `why`; jm appends `const char **why` itself. Rename "
                "the parameter."
            )
        elif not check_return or result_fields:
            _why_err = T._why_unreadable(fn_name)
        if _why_err:
            print(f"error: {_why_err}", file=sys.stderr)
            sys.exit(1)

    # gh-1614: refused here, before any C is written, by the same check the
    # renderer makes -- a table on a function that never reads a status, or
    # a row the borrow face would refuse too.
    _status_err = T.status_errors_why_not(
        {
            "name": fn_name,
            "params": rows,
            "check_return": check_return,
            "out_type": out_type,
            "result_fields": result_fields,
            "status_errors": status_errors,
        }
    )
    if _status_err:
        print(f"error: {_status_err}", file=sys.stderr)
        sys.exit(1)

    # gh-2683: a scalar `out` param is an output the binding returns, which
    # only some shapes have room for. Refused here, before any C is written,
    # by the check `_config.load` and the renderer make.
    _out_err = T.scalar_out_why_not(
        {
            "name": fn_name,
            "params": rows,
            "return_type": return_type,
            "check_return": check_return,
            "out_type": out_type,
            "result_fields": result_fields,
            "variable_output": variable_output,
        }
    )
    if _out_err:
        raise Refusal(_out_err)

    # gh-1888: an output the binding allocates and the C fills blind needs a
    # length the call carries -- an array param's, or the integer param a
    # `T[n]` names. Without one it got ONE element, and a kernel filling
    # `n` wrote past it. Refused here, before any C is written, by the check
    # the renderer makes; `apply`'s replay comes through here too.
    _len_err = T.out_length_why_not(
        {
            "name": fn_name,
            "params": rows,
            "out_type": out_type,
            "out_size": out_size,
            "variable_output": variable_output,
            "result_fields": result_fields,
            # gh-2205: a records capacity is `out_size` or this, not both.
            "max_results_param": max_results_param,
        }
    )
    if _len_err:
        raise Refusal(_len_err)

    cfg_path = root / C.FILENAME
    if not LK.exists(
        cfg_path, LK.absent("whether a path run writes or reads is there")
    ):
        print(
            f"error: no {C.FILENAME} found in {root}.\nRun 'just-makeit new' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    cfg = C.load(root)

    # gh-1517: a kind module exists but is not in `modules()` (that lists the
    # object-group modules), so it used to fall through to "not found" and the
    # advice to `jm module` a second, conflicting module of the same name.
    kind = C.module_kind(cfg, module)
    if kind in ("handle", "capsule", "composer"):
        print(
            f"error: module '{module}' is a `kind = \"{kind}\"` module; jm "
            f"generates module-level functions on a plain module only.\n"
            f"Declare them on one: `just-makeit module <name>`, then "
            f"`just-makeit function <fn> --module <name>`.",
            file=sys.stderr,
        )
        sys.exit(1)

    if module not in C.modules(cfg):
        print(
            f"error: module '{module}' not found. "
            f"Run 'just-makeit module {module}' first.",
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-2116: before anything is written. `apply` writes nothing of a
    # `no_generate` module, so the function would reach none of its files;
    # the verb rewrote its header, binding, `__init__.py` and `.pyi`.
    from . import _regenerate

    _regenerate.refuse_hand_written_member(
        cfg, module, f"add function '{fn_name}' to module '{module}'"
    )

    existing = [f["name"] for f in C.module_functions(cfg, module)]
    if fn_name in existing:
        print(
            f"error: function '{fn_name}' already exists in module '{module}'.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-1268 / gh-2755: the module publishes one type per record name, so
    # a record claiming a name an object, view or function already
    # publishes with other fields is refused -- the check `jm method` and
    # the load make, before this command writes anything.
    _conflict = _record.name_conflict(
        C.module_record_regs(cfg, module, "")
        + _record.function_registrations(
            [
                {
                    "name": fn_name,
                    "return_type": return_type,
                    "result_fields": result_fields,
                    **record_keys,
                }
            ]
        )
    )
    if _conflict:
        raise Refusal(_conflict)

    # gh-353: an enum param (5th tuple element) must name a declared [[enum]].
    # The CLI parser has no cfg, so the name is validated here against the
    # project's enum SSOT (C.enums) with a clear error.
    _declared_enums = C.enums(cfg)
    for p in params or []:
        ename = p[4] if len(p) > 4 else ""
        if ename and ename not in _declared_enums:
            print(
                f"error: --param enum '{ename}' is not a declared [[enum]].\n"
                f"Declared enums: "
                f"{', '.join(sorted(_declared_enums)) or '(none)'}\n"
                f"Add it to {C.FILENAME} first:\n"
                f'  [[enum]]\n  name = "{ename}"\n  values = [...]',
                file=sys.stderr,
            )
            sys.exit(1)

    pkg = C.project_name(cfg)
    print(
        f"just-makeit: adding function '{fn_name}' to module '{module}' "
        f"in project '{pkg}'"
    )
    print()

    params = params or []

    # gh-983: the module's `cname` — dots to underscores — is what names the
    # native directory, the header, and every C identifier; the dotted id is
    # only a manifest key. This function used the dotted id for all of them,
    # so `jm function --module dsp.filters` looked for
    # `native/inc/dsp.filters/dsp.filters_core.h`, which `jm module` had never
    # written, and died with a traceback. The split is `C.module_paths`, the
    # same call `_module.run` makes when it writes those files.
    cname = C.module_paths(module).cname
    # gh-1591: the function's C symbol and the module's stem (its header's
    # include guard) -- the manifest names through the project's `_csym`.
    # The FILE stays `<fn_name>.c`.
    c_name = CSYM.stem(cfg, fn_name)
    csym = CSYM.stem(cfg, cname)

    fn_rel, core_rel, _ = homes(cfg, cname, fn_name)
    fn_c = root / fn_rel
    core_h = INC.core_h(root, cname, cfg)

    core_c = root / core_rel
    # gh-247: a module may opt to keep all its free functions in one TU
    # (<module>_core.c) rather than one .c per function.
    in_core = C.functions_in_core(cfg, module)
    # Warn if the monolithic _core.c already defines this symbol — both it and
    # the new per-function stub would be compiled, causing duplicate
    # definitions. In functions-in-core mode the body BELONGS in _core.c, so
    # the warning would be spurious.
    if (
        LK.exists(
            core_c, LK.absent("whether a path run writes or reads is there")
        )
        and not in_core
        and not inline
    ):
        core_text = core_c.read_text(encoding="utf-8")
        full_name = c_name
        if full_name in core_text:
            print(
                f"WARNING: '{full_name}' appears to be implemented in "
                f"{core_c.relative_to(root)}.\n"
                f"  The new stub {fn_name}.c will define it too — "
                f"remove the body from {cname}_core.c to avoid a\n"
                f"  duplicate-symbol linker error.",
                file=sys.stderr,
            )

    if inline:
        # Inline functions live entirely in the header — no .c entry.
        _inject_inline_into_core_h(
            core_h,
            fn_name,
            params,
            return_type,
            cname,
            out_type=out_type,
            result_fields=result_fields,
            max_results_param=max_results_param,
            variable_output=variable_output,
            impl_body=impl_body,
            why=why,
            single=single,
            c_name=c_name,
            csym=csym,
        )
    elif in_core:
        # gh-247: append the stub to the shared <module>_core.c (which already
        # includes the header), exactly like `jm method` appends to an object
        # core. Shared `static` helpers can then live once, and CMakeLists
        # lists only <module>_core.c.
        stub = T.fn_c_stub(
            c_name,
            params,
            return_type,
            out_type=out_type,
            result_fields=result_fields,
            max_results_param=max_results_param,
            variable_output=variable_output,
            why=why,
            single=single,
        )
        if impl_body is not None:
            from . import _impl as I

            stub = I.inject_body_into_stub(stub, impl_body)
        existing = core_c.read_text(encoding="utf-8")
        _textio.write_text(core_c, existing.rstrip() + "\n\n" + stub + "\n")
        print(f"  update  {core_c}")
        _inject_into_core_h(
            core_h,
            fn_name,
            params,
            return_type,
            cname,
            out_type=out_type,
            result_fields=result_fields,
            max_results_param=max_results_param,
            variable_output=variable_output,
            why=why,
            single=single,
            c_name=c_name,
            csym=csym,
        )
    else:
        # Each function gets its own sacred <fn_name>.c translation unit.
        _write_function_c(
            fn_c,
            cname,
            fn_name,
            params,
            return_type,
            out_type=out_type,
            result_fields=result_fields,
            max_results_param=max_results_param,
            variable_output=variable_output,
            impl_body=impl_body,
            why=why,
            single=single,
            c_name=c_name,
        )

        # Inject declaration into <module>_core.h
        _inject_into_core_h(
            core_h,
            fn_name,
            params,
            return_type,
            cname,
            out_type=out_type,
            result_fields=result_fields,
            max_results_param=max_results_param,
            variable_output=variable_output,
            why=why,
            single=single,
            c_name=c_name,
            csym=csym,
        )

    # Update config
    fn_entry: dict = {"name": fn_name}
    if doc:
        fn_entry["doc"] = doc
    if rows:
        # gh-1760: the rows `_param_row` built above, whole -- a replayed
        # manifest row keeps every key it declared (gh-1493's `doc`,
        # gh-1756's `str_hint`, gh-805 §C's `rank`/`elements_per_sample`).
        fn_entry["params"] = rows
    if return_type != "void":
        fn_entry["return_type"] = return_type
    if out_type:
        fn_entry["out_type"] = out_type
    if _stated_fields:
        fn_entry["result_fields"] = result_fields
        # gh-2755: a single record has no buffer for a capacity to size.
        if not max_results_param and not single:
            fn_entry["max_results"] = max_results
    # gh-2755: the record's keys, each only when declared.
    for key, value in record_keys.items():
        if value:
            fn_entry[key] = value
    if max_results_param:
        fn_entry["max_results_param"] = max_results_param
    # #318 / gh-335: a stateless self-sizing output. The C stub/decl place
    # `out` LAST (above, via variable_output) and the binding appends the
    # self-allocated buffer last with `_dim = out_size`; both must agree. These
    # fields must round-trip through the manifest unchanged — apply replays this
    # run() and would otherwise drop them, sending make_functions_ctx down the
    # wrong (out-first, _dim = first array length) branch and under-allocating.
    if variable_output:
        fn_entry["variable_output"] = True
    if out_size:
        fn_entry["out_size"] = out_size
    if inline:
        fn_entry["inline"] = True
    if check_return:
        fn_entry["check_return"] = True
    if why:
        fn_entry["why"] = True
    if status_errors:
        fn_entry["status_errors"] = C.as_named_tables(status_errors)
    C.add_module_function(cfg, module, fn_entry)
    C.save(root, cfg)
    print(f"  update  {cfg_path}")

    # Regenerate module ext.c (updates _bind_ wrappers + PyMethodDef)
    _regenerate_module(root, cfg, module, pkg)
    # gh-2127: a functions-only module's contract test, which calls each
    # wrapper it just bound. Written from the manifest, so the replay's last
    # call leaves the file listing every function.
    _fncontract.sync(root, cfg, module)

    print()
    if inline:
        print(f"Done!  Implement {fn_name}() in {core_h.name}")
    elif in_core:
        print(f"Done!  Implement {fn_name}() in {core_c.name}")
    else:
        print(f"Done!  Implement {fn_name}() in {fn_c.name}")
    # gh-2760: the gh-1319 note a record method prints, for a record
    # function: last on screen, naming the struct no header jm reads defines.
    _note = _record.record_type_note(
        root,
        core_h,
        return_type if result_fields else "",
        _record.fields({"result_fields": result_fields or []}, {}),
    )
    if _note:
        print(_note, end="")
