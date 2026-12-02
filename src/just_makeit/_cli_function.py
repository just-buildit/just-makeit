"""CLI handler for `just-makeit function`."""

from __future__ import annotations

import sys
from pathlib import Path

from . import _borrow
from ._report import Refusal
from . import _links as LK


def _required_after_default_ok(
    fn_params: list[tuple], pname: str, pdefault: str
) -> bool:
    """Enforce the PyArg ``|`` ordering rule: a required param may not follow a
    defaulted one (gh-240). Returns True if OK; prints + returns False if not.

    Shared by the scalar, path, and enum (gh-353) ``--param`` paths so all three
    obey the same "defaulted params come last" constraint.
    """
    if not pdefault and any(len(fp) > 3 and fp[3] for fp in fn_params):
        print(
            f"error: required param '{pname}' cannot follow a"
            f" defaulted param; defaulted params must come last.",
            file=sys.stderr,
        )
        return False
    return True


def run(args: list[str]) -> None:
    if len(args) < 1:
        print("error: 'function' requires a function name.", file=sys.stderr)
        sys.exit(1)
    from . import _function
    from . import _record
    from . import _types as T

    fn_name = args[0]
    module = None
    doc = ""
    fn_params: list[tuple] = []
    fn_return_type = "void"
    fn_out_type: str = ""
    fn_variable_output = False
    fn_check_return = False
    fn_why = False
    fn_status_errors: list[dict] = []
    fn_out_size: str = ""
    fn_result_fields: list[dict] = []
    # gh-2755: ONE record returned by value, and its type's keys -- the
    # spellings `jm method` takes (gh-244, gh-257, gh-261, gh-646).
    fn_single = False
    fn_record: dict[str, str] = {
        "record_name": "",
        "record_module": "",
        "record_doc": "",
    }
    impl_spec_f: str | None = None
    replacements_f: list[tuple[str, str]] = []
    fn_inline = False

    remaining = args[1:]
    i = 0
    while i < len(remaining):
        tok = remaining[i]
        if tok == "--module":
            i += 1
            if i >= len(remaining):
                print("error: --module requires a name", file=sys.stderr)
                sys.exit(1)
            module = remaining[i]
            i += 1
        elif tok == "--doc":
            i += 1
            if i >= len(remaining):
                print("error: --doc requires a string", file=sys.stderr)
                sys.exit(1)
            doc = remaining[i]
            i += 1
        elif tok in ("--param", "--out-param"):
            is_out_flag = tok == "--out-param"
            i += 1
            if i >= len(remaining):
                print(f"error: {tok} requires name:type", file=sys.stderr)
                sys.exit(1)
            val = remaining[i]
            if ":" not in val:
                print(
                    f"error: {tok} '{val}' must be name:type", file=sys.stderr
                )
                sys.exit(1)
            pname, ptype = val.split(":", 1)
            # gh-353: two new arg kinds, handled BEFORE the scalar/array type
            # validation below (which would reject them). They mirror the handle
            # generator's path/enum semantics.
            #   --param name:path        -> str | os.PathLike, const char *
            #   --param name:enum:<e>    -> str validated to int via _enumfind
            # Both may take a trailing `=<default>` like a plain scalar; an
            # enum's default is its choice string, a path's a quoted literal.
            if ptype == "path" and not is_out_flag:
                if not _required_after_default_ok(fn_params, pname, ""):
                    sys.exit(1)
                fn_params.append((pname, "path", False, "", ""))
                i += 1
                continue
            if ptype.startswith("enum:") and not is_out_flag:
                ename = ptype[len("enum:") :]
                edefault = ""
                if "=" in ename:
                    ename, edefault = ename.split("=", 1)
                if not ename:
                    print(
                        f"error: {tok} '{val}' must be name:enum:<enum_name>",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                if not _required_after_default_ok(fn_params, pname, edefault):
                    sys.exit(1)
                # type stays "int" (the C function receives a plain int); the
                # enum name rides in the 5th tuple slot. Name validity against
                # the declared [[enum]] tables is checked in _function.run()
                # (the CLI parser has no loaded cfg here).
                fn_params.append((pname, "int", False, edefault, ename))
                i += 1
                continue
            # gh-240: an optional `=default` suffix makes a scalar param
            # omittable (the binding applies the default when the caller leaves
            # it out). Scoped to scalars: arrays and out-params stay required.
            pdefault = ""
            if "=" in ptype:
                ptype, pdefault = ptype.split("=", 1)
            if T.is_array_param_type(ptype):
                # gh-1908, gh-2132: the one predicate the manifest asks too.
                _arr_why = T.array_type_error(ptype)
                if _arr_why:
                    print(f"error: {tok} {_arr_why}", file=sys.stderr)
                    sys.exit(1)
            elif ptype not in T._CTYPE_META:
                print(
                    f"error: {tok} type '{ptype}' is not a supported type.\n"
                    f"Supported scalar: {', '.join(sorted(T._CTYPE_META))}\n"
                    f"Array syntax: name:type[]"
                    f'  e.g. ctrl:"float _Complex[]"'
                    # gh-2652: `enum:` is taken above, so what reaches here
                    # is an inline list, which a function cannot spell.
                    + T.enum_spelling_hint(
                        ptype, f"--param {pname}:enum:<enum>"
                    ),
                    file=sys.stderr,
                )
                sys.exit(1)
            # gh-2683: a scalar `--out-param` is a value the function writes
            # back and returns; `_render.scalar_out_why_not`, asked in
            # `_function.run`, refuses the shapes it cannot be.
            # gh-2679: a `parse_type` scalar takes a default, as on
            # `jm method` -- the shared `scalar_arg_c` seeds it.
            if pdefault and (T.is_array_param_type(ptype) or is_out_flag):
                print(
                    f"error: --param default (=...) is only supported on plain"
                    f" scalar params; '{pname}:{ptype}' cannot take a default.",
                    file=sys.stderr,
                )
                sys.exit(1)
            # gh-1946: a default Python has no spelling of, refused before
            # anything is written -- the backstop in `_py_default` fires
            # only once the manifest already carries it.
            _why = T.literal_default_error(ptype, pdefault)
            if _why:
                raise Refusal(f"param '{pname}': {_why}")
            # A defaulted param makes everything after it optional too: a
            # required param may not follow a defaulted one (PyArg `|` rule).
            if not pdefault and any(len(fp) > 3 and fp[3] for fp in fn_params):
                print(
                    f"error: required param '{pname}' cannot follow a"
                    f" defaulted param; defaulted params must come last.",
                    file=sys.stderr,
                )
                sys.exit(1)
            fn_params.append((pname, ptype, is_out_flag, pdefault))
            i += 1
        elif tok == "--return-type":
            i += 1
            if i >= len(remaining):
                print("error: --return-type requires a type", file=sys.stderr)
                sys.exit(1)
            # gh-244: a result_fields function's --return-type names the
            # user's record struct, not a scalar — validate post-loop, once
            # --result-field is known (mirrors jm method's CLI parser).
            fn_return_type = remaining[i]
            i += 1
        elif tok == "--out-type":
            i += 1
            if i >= len(remaining):
                print("error: --out-type requires a type", file=sys.stderr)
                sys.exit(1)
            val = remaining[i]
            # Same allowlist as the function param scalar slot — must be a
            # type we can return as a numpy array element. gh-1888: and the
            # manifest's `T[n]` form, naming the integer param that holds
            # the length -- asked of its element, as `_out_type_error` asks
            # the manifest's.
            if not T.is_out_type(T.parse_out_type(val)[0]):
                print(
                    f"error: --out-type '{val}' must be an array-element type"
                    ", optionally\nwith the integer param holding its length"
                    " ('float[n]').\n"
                    f"Supported: {', '.join(sorted(T.SUPPORTED_ARRAY_CTYPES))}",
                    file=sys.stderr,
                )
                sys.exit(1)
            fn_out_type = val
            i += 1
        elif tok == "--variable-output":
            # #318 / gh-335: the function allocates its own 1-D output (sized by
            # --out-size); `out` is appended last to the C call.
            fn_variable_output = True
            i += 1
        elif tok == "--check-return":
            # gh-363: the C fn returns an int status (0 = ok); the binding raises
            # RuntimeError on non-zero instead of returning it (-> None). The
            # module-function analog of the handle generator's close_returns.
            fn_check_return = True
            i += 1
        elif tok == "--why":
            # gh-1706: the C fn takes a trailing `const char **why`; the
            # binding passes `&_why` and a refusal raises what it wrote.
            fn_why = True
            i += 1
        elif tok == "--status-error":
            # gh-1614: the gh-1418 table on a check_return function -- one
            # repeatable colon spec, parsed by the method face's parser.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --status-error requires STATUS:ExcName[:message]",
                    file=sys.stderr,
                )
                sys.exit(1)
            fn_status_errors.append(_borrow.parse_status_error(remaining[i]))
            i += 1
        elif tok == "--out-size":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --out-size requires a C size expression",
                    file=sys.stderr,
                )
                sys.exit(1)
            fn_out_size = remaining[i]
            i += 1
        elif tok == "--result-field":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --result-field requires name:type", file=sys.stderr
                )
                sys.exit(1)
            # gh-646: one parser, shared with `jm method` — the two copies of
            # this split-and-validate would each have needed the optional
            # `:doc` component, and only one of them would have got it.
            try:
                fn_result_fields.append(
                    _record.parse_result_field(remaining[i])
                )
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                sys.exit(1)
            i += 1
        elif tok == "--single":
            fn_single = True
            i += 1
        elif tok in ("--record-name", "--record-module", "--record-doc"):
            i += 1
            if i >= len(remaining):
                print(f"error: {tok} requires a value", file=sys.stderr)
                sys.exit(1)
            fn_record[tok[2:].replace("-", "_")] = remaining[i]
            i += 1
        elif tok == "--impl":
            i += 1
            if i >= len(remaining):
                print("error: --impl requires file::funcname", file=sys.stderr)
                sys.exit(1)
            impl_spec_f = remaining[i]
            i += 1
        elif tok == "--replace":
            i += 1
            if i >= len(remaining):
                print("error: --replace requires old::new", file=sys.stderr)
                sys.exit(1)
            from . import _impl as _I

            replacements_f.append(_I.parse_replace(remaining[i]))
            i += 1
        elif tok == "--inline":
            fn_inline = True
            i += 1
        else:
            print(f"error: unexpected argument '{tok}'", file=sys.stderr)
            sys.exit(1)

    if module is None:
        print(
            "error: 'function' requires --module (functions must belong to a module).",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-646: a per-field doc renders on the PyStructSequence a `--single`
    # result builds (gh-2755 gave a free function one). A list of records has
    # no named field surface, so the text would be accepted, round-tripped,
    # and never seen — say so instead.
    if not fn_single and any(f.get("doc") for f in fn_result_fields):
        print(
            "error: --result-field docs require --single.\n"
            "Without it the function returns a list of plain tuples, which "
            "has no named field surface to carry them.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2755: the single record's own refusal first, so `--single` with no
    # `--result-field` reads as the load reads it, not as a bad return type.
    # gh-2889: a struct a component declares supplies the columns.
    from . import _config as C

    _scope = (
        C.record_scope(C.load(Path.cwd()), "")
        if LK.is_file(
            Path.cwd() / C.FILENAME,
            LK.absent("whether a path run writes or reads is there"),
        )
        else []
    )
    _single_err = _record.single_why_not(
        {
            "single": fn_single,
            "result_fields": fn_result_fields,
            "return_type": fn_return_type,
            **fn_record,
        },
        f"function {fn_name!r}",
        type_keys=True,
        records=_scope,
    )
    if _single_err:
        print(f"error: {_single_err}", file=sys.stderr)
        sys.exit(1)

    # gh-244: a result_fields function's --return-type names the user's
    # record struct (the buffer element type for a list), not a scalar — so
    # it's exempt from the scalar allowlist.
    _declared = fn_single and _record.declared_struct(
        {"single": True, "return_type": fn_return_type}, _scope
    )
    if (
        not T.is_supported_return_type(fn_return_type)
        and not fn_result_fields
        and not _declared
    ):
        print(
            f"error: --return-type '{fn_return_type}' must be void or a scalar.\n"
            f"{T.unsupported_return_type_help(fn_return_type)}",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-335: --out-size only makes sense for a self-sizing output, and a
    # self-sizing output needs a type to allocate. Reject the half-specified
    # forms rather than silently ignoring a flag. gh-2205: a list of records
    # is the other output jm allocates, and --out-size is its capacity too.
    if fn_out_size and not (fn_variable_output or fn_result_fields):
        print(
            "error: --out-size requires --variable-output or --result-field.",
            file=sys.stderr,
        )
        sys.exit(1)
    if fn_variable_output and not fn_out_type:
        print(
            "error: --variable-output requires --out-type (the element type"
            " of the allocated output array).",
            file=sys.stderr,
        )
        sys.exit(1)
    # gh-363: --check-return raises on a non-zero int return, so the function
    # must return an integer status and have no array output to return instead.
    if fn_check_return:
        meta = T._CTYPE_META.get(fn_return_type)
        if fn_out_type or fn_variable_output or fn_result_fields:
            print(
                "error: --check-return is for a status-returning function;"
                " it cannot combine with an array/result output.",
                file=sys.stderr,
            )
            sys.exit(1)
        if not meta or meta.get("kind") != "int":
            print(
                "error: --check-return requires --return-type to be an integer"
                f" status type (got '{fn_return_type}').",
                file=sys.stderr,
            )
            sys.exit(1)

    impl_body_f: str | None = None
    if impl_spec_f is not None:
        from . import _impl as _I

        impl_body_f = _I.load_impl(impl_spec_f, replacements_f)
    _function.run(
        Path.cwd(),
        fn_name,
        module,
        doc,
        params=fn_params,
        return_type=fn_return_type,
        impl_body=impl_body_f,
        inline=fn_inline,
        out_type=fn_out_type,
        result_fields=fn_result_fields or None,
        variable_output=fn_variable_output,
        out_size=fn_out_size,
        check_return=fn_check_return,
        why=fn_why,
        status_errors=fn_status_errors or None,
        single=fn_single,
        **fn_record,
    )
