"""CLI handler for `just-makeit method`."""

from __future__ import annotations

import keyword
import sys
from pathlib import Path

from ._report import Refusal


def run(args: list[str]) -> None:
    if len(args) < 2:
        print(
            "error: 'method' requires an object name and a method name.",
            file=sys.stderr,
        )
        sys.exit(1)
    from . import _method
    from . import _borrow
    from . import _record
    from . import _config as C
    from . import _types as T

    #: The only flags a doc-only view override needs. Anything else means
    #: the caller stated a signature, so it gets compared. Kept narrow on
    #: purpose: a flag missing here causes a refusal, never a silent ignore.
    _DOC_ONLY_FLAGS = frozenset(
        {"--view", "--module", "--doc", "--error-message"}  # gh-2498
    )

    object_name = args[0]
    method_name = args[1]
    module = None
    arg_type = "void"
    return_type = "float _Complex"
    #: Every `--flag` the caller actually typed, captured generically at the
    #: top of the token loop so no per-flag edit can forget one (gh-1011).
    seen_flags: set[str] = set()
    variable_output = False
    pass_capacity = False
    exact_max_out = False
    count_default = ""
    count_name = ""
    no_count = False
    out_cols = ""
    short_out = False
    nogil = False
    varargs = False
    manual_stub = False
    arg_type_explicit = False
    return_type_explicit = False
    single = False
    record_name = ""
    record_module = ""
    record_doc = ""
    record_dtype = ""
    consumed_fn = ""
    borrow = False
    borrow_count = ""
    borrow_writeable = False
    # gh-805 §A2 / §B
    fn = ""
    max_out_fn = ""
    max_out_args: list[str] = []
    error_negative = False
    status_return = False
    why = False
    status_out = False
    error = ""
    error_message = ""
    batch_method = False
    error_on_empty = False
    count_type = ""
    error_sentinel = ""
    short_count = False
    error_errno = False
    error_filename = ""
    why_fn = ""
    none_on_empty = False
    strict = False
    releases: list[str] = []
    release_count = ""
    status_fn = ""
    status_errors: list[dict] = []
    doc = ""
    multi_output: list[str] = []
    method_params: list[tuple[str, str, str, bool]] = []
    out_type: str | None = None
    out_divisor: int = 1
    max_out: int = 0
    no_bench = False
    consumed_exact = True
    py_return_type: str = ""
    result_fields: list[dict] = []
    impl_spec_m: str | None = None
    replacements_m: list[tuple[str, str]] = []
    view = ""

    remaining = args[2:]
    i = 0
    while i < len(remaining):
        tok = remaining[i]
        if tok.startswith("--"):
            seen_flags.add(tok)
        if tok == "--module":
            i += 1
            if i >= len(remaining):
                print("error: --module requires a name", file=sys.stderr)
                sys.exit(1)
            module = remaining[i]
            i += 1
        elif tok == "--no-bench":
            no_bench = True
            i += 1
        elif tok == "--variable-output":
            variable_output = True
            i += 1
        elif tok == "--borrow":
            # gh-1312: the kernel lends a pointer into the state's own
            # memory instead of filling a buffer sized for the call.
            borrow = True
            i += 1
        elif tok == "--borrow-writeable":
            borrow_writeable = True
            i += 1
        elif tok == "--borrow-count":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --borrow-count requires a param name",
                    file=sys.stderr,
                )
                sys.exit(1)
            borrow_count = remaining[i]
            i += 1
        elif tok == "--error-on-empty":
            # gh-1159: an empty result is a REFUSAL, not an empty answer.
            error_on_empty = True
            i += 1
        # gh-2012: a variable_output kernel whose zero is a real answer
        # refuses with a value no count can be -- a negative one in a signed
        # `--count-type` (with --error-negative), or an unsigned count's
        # `--error-sentinel`, a C constant such as SIZE_MAX.
        elif tok == "--count-type":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --count-type requires a C integer type",
                    file=sys.stderr,
                )
                sys.exit(1)
            count_type = remaining[i]
            i += 1
        elif tok == "--error-sentinel":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --error-sentinel requires a C constant expression",
                    file=sys.stderr,
                )
                sys.exit(1)
            error_sentinel = remaining[i]
            i += 1
        elif tok == "--none-on-empty":
            # gh-1418: the opposite reading -- nothing yet is a normal
            # answer, so the call returns None. The key existed and was
            # honoured, with no flag to set it: reachable only by hand-
            # editing the manifest, which is the foot-gun this project
            # refuses ("every shape jm supports has a command that produces
            # it"). doppler hit exactly that adopting a non-blocking peek.
            none_on_empty = True
            i += 1
        elif tok == "--pass-capacity":
            pass_capacity = True
            i += 1
        elif tok == "--exact-max-out":
            exact_max_out = True
            i += 1
        elif tok == "--short-out":
            # gh-2230: accept an `out=` smaller than `max_out()`, for a
            # backpressure kernel. Checked below with the manifest's rules.
            short_out = True
            i += 1
        elif tok == "--count-default":
            # gh-657: C expression seeding a void-input variable_output
            # method's `count` kwarg, e.g. --count-default "state->num_taps".
            i += 1
            if i >= len(remaining):
                print(
                    "error: --count-default requires a C expression",
                    file=sys.stderr,
                )
                sys.exit(1)
            count_default = remaining[i]
            i += 1
        elif tok == "--no-count":
            # gh-2233: a void-input --variable-output method takes NO count:
            # no Python `count`, no `size_t n` in the kernel, and a
            # `_max_out(state)` that sizes the result from the object alone.
            no_count = True
            i += 1
        elif tok == "--out-cols":
            # gh-2115: the width of a matrix result. A --variable-output
            # kernel still fills a flat buffer; the binding hands back
            # (count / width, width). A C expression like `state->nfft`
            # (the same convention --count-default uses) or an integer.
            i += 1
            if i >= len(remaining) or not remaining[i].strip():
                print(
                    "error: --out-cols requires an integer or a C expression",
                    file=sys.stderr,
                )
                sys.exit(1)
            out_cols = remaining[i].strip()
            i += 1
        elif tok == "--count-name":
            # gh-1074: what that synthesized kwarg is CALLED. `count_default`
            # made its value settable; a project whose C API names the
            # quantity something else had no way to say so, while jm's own
            # `<m>_max_out(self, n)` derives its name from the C signature —
            # so the pair jm generates disagreed with itself.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --count-name requires a name",
                    file=sys.stderr,
                )
                sys.exit(1)
            count_name = remaining[i]
            if not count_name.isidentifier() or keyword.iskeyword(count_name):
                print(
                    f"error: --count-name {count_name!r} is not a usable "
                    "Python parameter name.",
                    file=sys.stderr,
                )
                sys.exit(1)
            if count_name == "out":
                # The binding parses `{<count>, "out", NULL}`; two slots of
                # one name is a kwlist that cannot be satisfied.
                print(
                    "error: --count-name out collides with the generated "
                    "out= buffer.",
                    file=sys.stderr,
                )
                sys.exit(1)
            i += 1
        elif tok == "--nogil":
            nogil = True
            i += 1
        elif tok == "--fn":
            # gh-805 §A2: the C symbol to bind, when it is not the derived
            # `<comp>_<method>`. Adopting existing C, or binding a validating
            # variant of a hot-path function under the plain Python name.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --fn requires a C function name",
                    file=sys.stderr,
                )
                sys.exit(1)
            fn = remaining[i]
            i += 1
        elif tok == "--max-out-fn":
            # gh-2680: the capacity function, when it is not the derived
            # `<fn>_max_out` -- a status twin sharing its plain form's.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --max-out-fn requires a C function name",
                    file=sys.stderr,
                )
                sys.exit(1)
            max_out_fn = remaining[i]
            i += 1
        elif tok == "--max-out-arg":
            # gh-3171: a param the capacity function is given too.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --max-out-arg requires a parameter name",
                    file=sys.stderr,
                )
                sys.exit(1)
            max_out_args.append(remaining[i])
            i += 1
        elif tok == "--error-negative":
            error_negative = True
            i += 1
        elif tok == "--short-count":  # gh-3207
            short_count = True
            i += 1
        elif tok == "--error-errno":  # gh-3208
            error_errno = True
            i += 1
        elif tok == "--error-filename":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --error-filename requires an init param name",
                    file=sys.stderr,
                )
                sys.exit(1)
            error_filename = remaining[i]
            i += 1
        elif tok == "--why-fn":
            i += 1
            if i >= len(remaining):
                print("error: --why-fn requires a name", file=sys.stderr)
                sys.exit(1)
            why_fn = remaining[i]
            i += 1
        # gh-823 Ask D: `status_return` was manifest-only, so `jm script`
        # replayed a project WITHOUT it — the gh-808 divergence class, and it
        # became load-bearing the moment `--error` could accompany it, since
        # the replay would otherwise emit `--error` with nothing to attach to.
        elif tok == "--status-return":
            status_return = True
            i += 1
        # gh-2574: the kernel takes a trailing `const char **why`; the
        # binding passes `&_why` and a refusal raises what it wrote --
        # `jm function --why`'s flag (gh-1706), on a method.
        elif tok == "--why":
            why = True
            i += 1
        # gh-2584: the kernel takes `int *status`; a refused count's cause
        # picks a `--status-error` row.
        elif tok == "--status-out":
            status_out = True
            i += 1
        elif tok == "--error":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --error requires an exception name",
                    file=sys.stderr,
                )
                sys.exit(1)
            error = remaining[i]
            i += 1
        elif tok == "--error-message":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --error-message requires text",
                    file=sys.stderr,
                )
                sys.exit(1)
            error_message = remaining[i]
            i += 1
        elif tok == "--varargs":
            varargs = True
            i += 1
        elif tok == "--manual-stub":
            # gh-428: the method's C binding already lives, hand-written, in
            # a sacred _ext_<obj>_extra.c fragment -- jm declares nothing for
            # it and only preserves its .pyi placeholder verbatim on regen.
            manual_stub = True
            i += 1
        elif tok == "--single":
            # gh-244: with --result-field, return ONE named record
            # (PyStructSequence) instead of a list[tuple].
            single = True
            i += 1
        elif tok == "--record-name":
            # gh-257: chosen public name for the --single record, overriding
            # the C-return-type derivation.
            i += 1
            if i >= len(remaining):
                print("error: --record-name requires a name", file=sys.stderr)
                sys.exit(1)
            record_name = remaining[i]
            i += 1
        elif tok == "--record-module":
            # gh-261: module qualifier for the --single record's __module__,
            # so its repr matches the project's import path.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --record-module requires a name", file=sys.stderr
                )
                sys.exit(1)
            record_module = remaining[i]
            i += 1
        elif tok == "--record-doc":
            # gh-646: the record type's own documentation — what
            # `help(ToneMetrics)` shows, and the record class's .pyi docstring.
            i += 1
            if i >= len(remaining):
                print("error: --record-doc requires text", file=sys.stderr)
                sys.exit(1)
            record_doc = remaining[i]
            i += 1
        elif tok == "--record-dtype":
            # gh-788: the POD C struct whose layout becomes the returned
            # array's numpy dtype. Pairs with --variable-output and one
            # --result-field per member.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --record-dtype requires a C struct type name",
                    file=sys.stderr,
                )
                sys.exit(1)
            record_dtype = remaining[i]
            i += 1
        elif tok == "--doc":
            i += 1
            if i >= len(remaining):
                print("error: --doc requires a string", file=sys.stderr)
                sys.exit(1)
            doc = remaining[i]
            i += 1
        elif tok == "--view":
            i += 1
            if i >= len(remaining):
                print("error: --view requires a class name", file=sys.stderr)
                sys.exit(1)
            view = remaining[i]
            i += 1
        elif tok == "--batch":
            batch_method = True
            i += 1
        elif tok == "--multi-output":
            i += 1
            if i >= len(remaining):
                print("error: --multi-output requires a type", file=sys.stderr)
                sys.exit(1)
            val = remaining[i]
            if not T.is_multi_output_type(val):
                print(
                    f"error: --multi-output '{val}' is not a supported type.",
                    file=sys.stderr,
                )
                sys.exit(1)
            multi_output.append(val)
            i += 1
        elif tok in ("--param", "--extra-arg", "--out-param"):
            # gh-1491: `--out-param name:T[]` is the caller's buffer to write
            # into, as on `jm function` -- a non-const pointer in the
            # prototype, and a binding that refuses any array it cannot hand
            # over as the caller's own memory.
            is_out_flag = tok == "--out-param"
            i += 1
            if i >= len(remaining):
                print(f"error: {tok} requires name:type", file=sys.stderr)
                sys.exit(1)
            val = remaining[i]
            if ":" not in val:
                print(
                    f"error: {tok} '{val}' must be name:type",
                    file=sys.stderr,
                )
                sys.exit(1)
            pname, ptype = val.split(":", 1)
            # gh-240: an optional `=default` makes a scalar param omittable.
            pdefault = ""
            if "=" in ptype:
                ptype, pdefault = ptype.split("=", 1)
            if T.is_array_param_type(ptype):
                # gh-1908, gh-2132: the one predicate the manifest asks too.
                _arr_why = T.array_type_error(ptype)
                if _arr_why:
                    print(f"error: --param {_arr_why}", file=sys.stderr)
                    sys.exit(1)
            elif ptype not in T._CTYPE_META:
                print(
                    f"error: --param type '{ptype}' is not a supported type.\n"
                    f"Supported scalar: {', '.join(sorted(T._CTYPE_META))}\n"
                    f'Array syntax: name:type[]  e.g. ctrl:"float _Complex[]"'
                    # gh-2652: a method param's enum is manifest-only until
                    # gh-2665 gives `jm method --param` jm function's form.
                    + T.enum_spelling_hint(
                        ptype,
                        "the manifest (a method's --param has no enum form"
                        " yet):\n  in its [[<obj>.methods]] params, then"
                        " `just-makeit apply`:"
                        f'\n  {{ name = "{pname}", type = "int", '
                        'enum = "<enum>" }',
                    ),
                    file=sys.stderr,
                )
                sys.exit(1)
            if is_out_flag and not T.is_array_param_type(ptype):
                print(
                    f"error: --out-param '{pname}' must be an array type"
                    f" (got '{ptype}'); --out-param only applies to writable"
                    f" array params.",
                    file=sys.stderr,
                )
                sys.exit(1)
            # gh-2679: a `parse_type` scalar (`uint32_t`, `size_t`, a
            # complex) takes a default too. This refused it from gh-240,
            # when its raw local was seeded with the type's zero; the one
            # tuple-parse slot (`scalar_arg_c`) has seeded it with the
            # default since gh-432, so the manifest accepted what this flag
            # refused, and `jm script` printed a replay jm then rejected.
            if pdefault and T.is_array_param_type(ptype):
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
            if not pdefault and any(
                len(mp) > 2 and mp[2] for mp in method_params
            ):
                print(
                    f"error: required param '{pname}' cannot follow a"
                    f" defaulted param; defaulted params must come last.",
                    file=sys.stderr,
                )
                sys.exit(1)
            method_params.append((pname, ptype, pdefault, is_out_flag))
            i += 1
        elif tok == "--out-divisor":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --out-divisor requires an integer", file=sys.stderr
                )
                sys.exit(1)
            try:
                out_divisor = int(remaining[i])
                if out_divisor < 1:
                    raise ValueError
            except ValueError:
                print(
                    "error: --out-divisor must be a positive integer",
                    file=sys.stderr,
                )
                sys.exit(1)
            i += 1
        elif tok == "--max-out":
            i += 1
            if i >= len(remaining):
                print("error: --max-out requires an integer", file=sys.stderr)
                sys.exit(1)
            try:
                max_out = int(remaining[i])
                if max_out < 1:
                    raise ValueError
            except ValueError:
                print(
                    "error: --max-out must be a positive integer",
                    file=sys.stderr,
                )
                sys.exit(1)
            i += 1
        elif tok == "--out-type":
            i += 1
            if i >= len(remaining):
                print("error: --out-type requires a type", file=sys.stderr)
                sys.exit(1)
            val = remaining[i]
            if not T.is_out_type(val):
                print(
                    f"error: --out-type '{val}' has no numpy equivalent.\n"
                    f"Supported: {', '.join(sorted(T.SUPPORTED_ARRAY_CTYPES))}",
                    file=sys.stderr,
                )
                sys.exit(1)
            out_type = val
            i += 1
        elif tok == "--strict":
            # gh-1426 B: an array input is REFUSED when its dtype, rank
            # or contiguity is wrong, instead of being cast, copied and
            # flattened. For a DSP execute() the coercion is a kindness;
            # for a ring buffer it is a hidden copy per write and a
            # (4, 2) array accepted as 8 samples.
            strict = True
            i += 1
        elif tok == "--releases":
            # gh-1426 A: comma-separated, because it is a LIST of names
            # and not a multi-attribute record -- `--status-error`'s
            # colon spec would be ceremony for one field.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --releases requires borrow method name(s)",
                    file=sys.stderr,
                )
                sys.exit(1)
            releases = [
                t.strip() for t in remaining[i].split(",") if t.strip()
            ]
            i += 1
        elif tok == "--release-count":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --release-count requires a param name",
                    file=sys.stderr,
                )
                sys.exit(1)
            release_count = remaining[i]
            i += 1
        elif tok == "--status-fn":
            # gh-1418: the C function that owns WHY a borrow returned NULL.
            i += 1
            if i >= len(remaining):
                print("error: --status-fn requires a name", file=sys.stderr)
                sys.exit(1)
            status_fn = remaining[i]
            i += 1
        elif tok == "--consumed-inexact":
            consumed_exact = False
            i += 1
        elif tok == "--consumed-fn":
            # gh-2204: the C function saying how much input a
            # list-of-records kernel took before its buffer filled.
            i += 1
            if i >= len(remaining):
                print("error: --consumed-fn requires a name", file=sys.stderr)
                sys.exit(1)
            consumed_fn = remaining[i]
            i += 1
        elif tok == "--status-error":
            # Repeatable, and a colon spec rather than a family of parallel
            # flags -- the `--result-field` precedent, and the division this
            # project states: the CLI handles simple declarations, a colon
            # spec handles a repeatable multi-attribute one.
            i += 1
            if i >= len(remaining):
                print(
                    "error: --status-error requires STATUS:ExcName[:message]",
                    file=sys.stderr,
                )
                sys.exit(1)
            status_errors.append(_borrow.parse_status_error(remaining[i]))
            i += 1
        elif tok == "--result-field":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --result-field requires name:type", file=sys.stderr
                )
                sys.exit(1)
            try:
                result_fields.append(
                    _record.parse_result_field(remaining[i], "method")
                )
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                sys.exit(1)
            i += 1
        elif tok in ("--arg-type", "--return-type"):
            i += 1
            if i >= len(remaining):
                print(f"error: {tok} requires a type", file=sys.stderr)
                sys.exit(1)
            val = remaining[i]
            if val.endswith("[]"):
                if tok == "--return-type":
                    print(
                        "error: --return-type cannot be an array type.\n"
                        "Use a scalar type or void.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                elem = T.array_elem_ctype(val)
                # gh-1405: a DECLARED record is a legal element too -- rows of
                # the author's struct, crossing as a structured array. Read
                # from the manifest rather than a second list, so `jm record`
                # is the only way to add one and the check cannot fall behind
                # what the project declares.
                _cfg = C.load(Path.cwd())
                _declared = C.record_names(_cfg, object_name)
                # gh-2132: a declared SCALAR element is an alias for its
                # type, so `s[]` over `type = "bool"` is `bool[]`.
                _resolved = _record.resolve_element(
                    val, C.records(_cfg, object_name)
                )
                elem = T.array_elem_ctype(_resolved)
                _why = T.array_type_error(_resolved, frozenset(_declared))
                if _why and _resolved != val:
                    _why = f"(record '{val[:-2]}') {_why}"
                if _why:
                    # gh-1908, gh-2132: the predicate the manifest asks too.
                    # An element jm has no row for is the record case, so it
                    # also says how to declare one.
                    _hint = ""
                    if elem not in T._CTYPE_META:
                        _hint = (
                            f"\nDeclared records on '{object_name}': "
                            f"{', '.join(sorted(_declared))}"
                            if _declared
                            else f"\nTo pass rows of a struct, declare it "
                            f"first: just-makeit record {object_name} "
                            f"{elem} --field <name>:<type> ..."
                        )
                    print(
                        f"error: --arg-type {_why}{_hint}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            elif (
                tok == "--arg-type"
                and val != "void"
                and val not in T._CTYPE_META
            ):
                print(
                    f"error: {tok} '{val}' is not a supported scalar type.\n"
                    f"Supported: void, {', '.join(sorted(T._CTYPE_META))}",
                    file=sys.stderr,
                )
                sys.exit(1)
            # gh-244: --return-type may name a record struct for a result_fields
            # method; validate it post-loop (once --result-field is known).
            if tok == "--arg-type":
                arg_type = val
                arg_type_explicit = True
            else:
                return_type = val
                return_type_explicit = True
            i += 1
        elif tok == "--py-return-type":
            i += 1
            if i >= len(remaining):
                print(
                    "error: --py-return-type requires a Python type string",
                    file=sys.stderr,
                )
                sys.exit(1)
            py_return_type = remaining[i]
            i += 1
        elif tok == "--impl":
            i += 1
            if i >= len(remaining):
                print("error: --impl requires file::funcname", file=sys.stderr)
                sys.exit(1)
            impl_spec_m = remaining[i]
            i += 1
        elif tok == "--replace":
            i += 1
            if i >= len(remaining):
                print("error: --replace requires old::new", file=sys.stderr)
                sys.exit(1)
            from . import _impl as _I

            replacements_m.append(_I.parse_replace(remaining[i]))
            i += 1
        else:
            print(f"error: unexpected argument '{tok}'", file=sys.stderr)
            sys.exit(1)

    # gh-244: --single returns ONE named record; only meaningful with
    # --result-field (which supplies the field names/types). gh-646:
    # --record-doc documents that record TYPE, which needs --single too
    # (the reasoning is below). gh-2755: one refusal, which a module
    # function's faces ask as well, and it comes before the return-type
    # check so `--single` alone reads as the load reads it.
    _single_err = _record.single_why_not(
        {
            "single": single,
            "result_fields": result_fields,
            "record_doc": record_doc,
            "return_type": return_type,
        },
        f"method {method_name!r}",
        # gh-2889: a declared struct supplies the columns, in any component.
        records=C.record_scope(C.load(Path.cwd()), object_name),
    )
    if _single_err:
        print(f"error: {_single_err}", file=sys.stderr)
        sys.exit(1)

    # gh-244: a result_fields method's --return-type names the user's record
    # struct (the buffer element type for a list, or the returned record for
    # --single), not a scalar — so it's exempt from the scalar allowlist.
    # gh-1404: a DECLARED element is a legal return type too -- it stands
    # for the width the component declared once, which is the whole point of
    # naming it. The sibling escape hatch `--arg-type` got in gh-1405; not
    # giving it one here is what made `--arg-type 'sample[]'` legal beside a
    # `--return-type sample` that was refused, for one declaration.
    _declared_elems = C.record_names(C.load(Path.cwd()), object_name)
    # gh-2889: and a struct another component declares, which a `--single`
    # record returns by value.
    _scope_structs = {
        str(r.get("name") or "")
        for r in C.record_scope(C.load(Path.cwd()), object_name)
        if r.get("fields")
    }
    if single:
        _declared_elems = _declared_elems | _scope_structs
    if (
        not T.is_supported_return_type(return_type)
        and not result_fields
        and return_type not in _declared_elems
    ):
        _elem_hint = (
            f"\nDeclared elements on '{object_name}': "
            f"{', '.join(sorted(_declared_elems))}"
            if _declared_elems
            else ""
        )
        print(
            f"error: --return-type '{return_type}' must be void or a scalar.\n"
            f"{T.unsupported_return_type_help(return_type)}{_elem_hint}",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-646: a per-field doc lands on the PyStructSequence field and the
    # record class in the .pyi — both of which only exist for --single. A
    # list-of-records result has no named field surface to carry it, so
    # accepting the text there would render nowhere and say nothing.
    # gh-788: ...or --record-dtype, whose fields are the columns of a
    # structured array. Those DO have a named surface — `y["value"]` — and
    # the whole point of migrating a hand-written module is that its doc
    # surfaces stop being unlinked, so the field docs are accepted and
    # rendered into the method's runtime docstring below. `--record-doc`
    # still needs --single: there is no record TYPE here to attach it to
    # (refused above, by `_record.single_why_not`).
    if (
        not single
        and not record_dtype
        and any(f.get("doc") for f in result_fields)
    ):
        print(
            "error: --result-field docs require --single or --record-dtype.\n"
            "Without either the method returns a list of plain tuples, which "
            "has no named field surface to carry them.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2115: `out_cols` reshapes ONE flat variable_output array, so the
    # shapes that have none are refused here, by the same validator the
    # manifest loader runs -- the rules live in `_config._out_cols_errors`
    # and are not restated.
    if out_cols:
        from ._config import _out_cols_errors

        _errs = _out_cols_errors(
            {
                "out_cols": out_cols,
                "variable_output": variable_output,
                "multi_output": multi_output,
                "record_dtype": record_dtype,
                "batch": batch_method,
            },
            f"--out-cols on method {method_name!r}",
        )
        if _errs:
            for _e in _errs:
                print(f"error: {_e}", file=sys.stderr)
            sys.exit(1)

    # gh-2230: the same rule as `out_cols` above -- the manifest loader's
    # validator, asked before anything is written.
    if short_out:
        from ._config import _short_out_errors

        _errs = _short_out_errors(
            {
                "short_out": True,
                "variable_output": variable_output,
                "pass_capacity": pass_capacity,
                "multi_output": multi_output,
                "batch": batch_method,
                "arg_type": arg_type,
                "params": [
                    {"name": mp[0], "type": mp[1]} for mp in method_params
                ],
            },
            f"--short-out on method {method_name!r}",
        )
        if _errs:
            for _e in _errs:
                print(f"error: {_e}", file=sys.stderr)
            sys.exit(1)

    # gh-2233: `no_count` applies only to the shape that synthesizes a count;
    # the rules live in `_config._no_count_errors`, which the manifest loader
    # runs too, and are not restated.
    if no_count:
        from ._config import _no_count_errors

        _errs = _no_count_errors(
            {
                "no_count": True,
                "variable_output": variable_output,
                "arg_type": arg_type,
                "params": method_params,
                "count_default": count_default,
                "count_name": count_name,
                "batch": batch_method,
                "result_fields": result_fields,
                "record_dtype": record_dtype,
            },
            f"--no-count on method {method_name!r}",
        )
        if _errs:
            for _e in _errs:
                print(f"error: {_e}", file=sys.stderr)
            sys.exit(1)

    # gh-428: manual_stub's C binding is entirely hand-owned, so combining it
    # with any flag that drives jm's own C-side codegen is nonsensical --
    # silently ignoring the extra flag would be a footgun.
    if manual_stub and (
        arg_type_explicit
        or return_type_explicit
        or variable_output
        or method_params
        or multi_output
    ):
        print(
            "error: --manual-stub cannot be combined with --arg-type, "
            "--return-type, --variable-output, --param/--extra-arg, or "
            "--multi-output -- its C binding is hand-written and jm emits "
            "nothing for it.",
            file=sys.stderr,
        )
        sys.exit(1)

    # gh-2259: `--nogil` on a method whose binding jm does not write, refused
    # by the validator `apply` runs -- the shapes live in
    # `_config._nogil_errors` and are not restated.
    if nogil:
        from ._config import _nogil_errors

        _errs = _nogil_errors(
            {"nogil": nogil, "varargs": varargs, "manual_stub": manual_stub},
            f"--nogil on method {method_name!r}",
        )
        if _errs:
            for _e in _errs:
                print(f"error: {_e}", file=sys.stderr)
            sys.exit(1)

    # gh-1011: this parser's defaults are values, not intent. `--return-type`
    # alone defaults to `float _Complex`, so
    # `jm method acq configure --view V --doc "..."` against a parent
    # returning `int` states no signature and must not read as changing one.
    #
    # The test is deliberately "did the caller pass ONLY the flags a doc-only
    # override needs" rather than a flag-to-key map. A map has to be COMPLETE
    # to be safe — miss one entry and a genuine `--variable-output` quietly
    # stops being compared, which is the defect this whole change is about.
    # Getting this rule wrong instead makes jm compare and refuse: loud, and
    # recoverable by restating the signature.
    _declared_sig: "frozenset[str] | None" = None
    if view and seen_flags <= _DOC_ONLY_FLAGS:
        _declared_sig = frozenset()

    impl_body_m: str | None = None
    if impl_spec_m is not None:
        from . import _impl as _I

        impl_body_m = _I.load_impl(impl_spec_m, replacements_m)
    _method.run(
        Path.cwd(),
        object_name,
        method_name,
        module,
        arg_type,
        return_type,
        variable_output,
        multi_output,
        params=method_params,
        out_type=out_type,
        out_divisor=out_divisor,
        impl_body=impl_body_m,
        batch=batch_method,
        error_on_empty=error_on_empty,
        count_type=count_type,
        error_sentinel=error_sentinel,
        short_count=short_count,
        error_errno=error_errno,
        error_filename=error_filename,
        why_fn=why_fn,
        none_on_empty=none_on_empty,
        strict=strict,
        releases=releases or None,
        release_count=release_count,
        status_fn=status_fn,
        status_errors=status_errors or None,
        no_bench=no_bench,
        py_return_type=py_return_type,
        max_out=max_out,
        result_fields=result_fields or None,
        single=single,
        record_name=record_name,
        record_module=record_module,
        record_doc=record_doc,
        record_dtype=record_dtype,
        consumed_fn=consumed_fn,
        consumed_exact=consumed_exact,
        borrow=borrow,
        borrow_count=borrow_count,
        borrow_writeable=borrow_writeable,
        varargs=varargs,
        manual_stub=manual_stub,
        pass_capacity=pass_capacity,
        exact_max_out=exact_max_out,
        count_default=count_default,
        count_name=count_name,
        no_count=no_count,
        out_cols=out_cols,
        short_out=short_out,
        nogil=nogil,
        fn=fn,
        max_out_fn=max_out_fn,
        max_out_args=max_out_args or None,
        error_negative=error_negative,
        status_return=status_return,
        why=why,
        status_out=status_out,
        error=error,
        error_message=error_message,
        doc=doc,
        view=view,
        declared=_declared_sig,
    )
