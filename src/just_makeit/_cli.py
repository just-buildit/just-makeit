"""_cli.py — just-makeit command-line interface."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path


_USAGE = """\

Usage: just-makeit  (alias: jm)  <command> [options]

Commands:
  new <proj> [dir] [OPTIONS]    Create a new project scaffold.
    --object name               Also scaffold a standalone object; repeatable.
    --module name               Also scaffold an extension module; repeatable.
    --state name:type[:default] Initial state variable; repeatable.
    --arg-type TYPE             step() input type (default: float _Complex).
    --return-type TYPE          step() return type (default: --arg-type).
    --perf                      Annotate step() with JM_HOT/JM_FORCEINLINE.
    --mutable                   Remove const from state pointer in step().
    --build-system <cmake|make> Build system to use (default: cmake).
    --basic                     Deprecated alias for --build-system make.
    --pytest                    Generate pure pytest tests (no unittest shim).
    --pytest-benchmark          Generate pytest-benchmark bench files.
    --find-package NAME         CMake `find_package(NAME REQUIRED)` (repeatable; e.g. Doppler).
    --pkg-module NAME           pkg-config module via `pkg_check_modules` (repeatable;
                                may carry a bound, e.g. "zlib >= 1.2").
    --c-dep DIR                 Vendored C subdir under native/src/DIR (repeatable; no Python).
    --windows                   Retired (gh-1368): does nothing. Windows builds with clang-cl
                                as generated; see docs/faq.md "Does it work on Windows?".
    --no-c-prefix               Derive bare C symbols (fir_create), as projects made before
                                gh-1591 do; the default prefixes them with the package name.
    --c-prefix P                Prefix every C symbol jm derives with P_ (`[project] c_prefix`:
                                fir_create -> P_fir_create), so two installed packages may
                                share a component name; never an author-named one (gh-1591).
                                Default: the project name, so `jm new dsp` derives dsp_fir_*.
    --c-style STYLE             Reformat generated C to the project's style after every
                                mutating command (`[project] c_style`). Only `clang-format`
                                is supported; seeds a `.clang-format` and runs it on native/.
    --no-fragments              Use the legacy single-manifest layout (all sections inlined
                                in just-makeit.toml). Default is the per-component fragment
                                layout: objects -> objects/<name>.toml, modules -> modules/
                                <name>.toml. (--fragments is now a deprecated no-op.)

  module <name> [OPTIONS]       Add an extension module subpackage to a project.
    --extra-include-dirs DIR    CMake include path; repeatable (e.g. ${DOPPLER_INCLUDE_DIR}).
    --extra-link-libs TARGET    CMake link target; repeatable (e.g. PkgConfig::DOPPLER).
    --extra-types NAME          Hand-written Python type to register in PyInit_; repeatable.
    --doc TEXT                  Module documentation (`[module.X] doc`). Reaches both
                                faces: the extension's m_doc and a real module
                                docstring on the re-export __init__.py.
    --functions-in-core         Keep this module's functions in <module>_core.c (one TU,
                                shared static helpers) instead of one .c per function.
    --package DIR               Put the module's Python in src/<pkg>/DIR/ (`[module.X]
                                package`), e.g. beside an existing package's classes;
                                they import from <pkg>.DIR. DIR is identifiers
                                separated by / (dsp/io), or . for the package itself.
                                The C symbols keep the module's own name, and so
                                does native/src/; under [project] layout = "nested"
                                the headers (and their C, tests and benches) follow
                                DIR.

  object <name> [OPTIONS]       Add a Python-wrapped C type to a project.
    --preset NAME               Named shorthand for a common shape:
                                processor (default), blockwise, generator,
                                consumer, reader. Expands into the
                                equivalent flag combination; passing the
                                flags directly is always equivalent.
    --module name               Place object inside this module's .so.
    --before OBJ                With --module: insert ahead of OBJ in the
                                module's objects list (its load order)
                                instead of appending.
    --state name:type[:default] State variable; repeatable.
    --arg-type TYPE             step() input type (default: float _Complex).
    --return-type TYPE          step() return type (default: --arg-type).
    --perf                      Annotate step() with JM_HOT/JM_FORCEINLINE.
    --mutable                   Remove const from state pointer in step().
    --no-state                  Generate empty state struct; user fills in fields manually.
    --no-step                   Omit step() method.
    --header-only               The core is entirely `static inline` in the header:
                                no `<comp>_core.c` is scaffolded and the CMake core
                                library is INTERFACE rather than OBJECT, so it
                                contributes no object files to lib<pkg>.so.
    --opaque-state              Forward-declare the state struct in the header and
                                define it in _core.c, so its members stay private.
                                Requires --no-step; excludes --state.
    --no-reset                  Omit reset(): no binding, no C function, no
                                .pyi entry. For an object with nothing
                                coherent to reset.
    --step-delegates-to-steps   Generate step() as a thin delegator to steps()
                                (one impl; step()==steps(..,1) byte-for-byte
                                under -ffast-math). Scalar/void-arg objects only.
    --serializable              Generate state_bytes()/get_state()/set_state()
                                over a C triplet scaffolded in _core.c (the
                                elastic / pure-transducer face): a byte copy
                                of the declared state when every field is
                                plain, else a stub whose set_state() raises.
    --exclusive                 A --nogil method refuses a second call on the
                                same object while one is running (raises
                                RuntimeError) instead of running a stateful
                                kernel twice at once.
    --set-state-status-error STATUS:ExcName[:message]
                                Raise ExcName when <obj>_set_state returns
                                STATUS; repeatable, needs --serializable.
                                Any other non-zero status keeps ValueError.
    --init-param name:type[:default]  User-facing constructor param; repeatable.
                                      Composes with --state: init params drive the ctor,
                                      state stays internal (manage via --impl create::...).
                                      Optional array form: name:type[]:optional[:create_fn]
                                      Required scalar form: name:type:required (no default;
                                      omitting it raises TypeError, not a late MemoryError).
                                      Enum form: name:enum:<enum>[:default] (a declared
                                      [[enum]]) or name:string_enum:a,b[:default].
                                      Capsule form: name:ctype:capsule:<capsule-name>[:header]
                                      — construct from a handle another module published
                                      (e.g. 'tlm:dp_tlm_t *:capsule:doppler.telemetry.tlm:
                                      telemetry/telemetry.h'). Accepts the capsule or any
                                      object exposing it as ._capsule; always required; the
                                      object keeps the owner alive so the pointer cannot
                                      dangle. ctype is your C spelling, not a jm type.
    --array-arg name:dtype      Fixed-size array constructor argument; repeatable.
                                dtype is a NumPy name (float32, complex64, …);
                                C spellings are accepted and normalised.
    --method-name NAME          Name of the generated --variable-output method
                                (default: run).
    --streamable                Generate stream(block, *, count, on_block) and
                                __iter__, so callers write
                                `for blk in obj.stream(4096)` instead of a
                                hand-rolled drain loop.
    --stream-block N|CONST      Default block size for __iter__ and stream().
                                Implies --streamable.
    --async-stream              Also generate __aiter__/__anext__ so
                                `async for blk in obj` works alongside the sync
                                forms. Implies --streamable.
    --class-name NAME           Override Python class name (e.g. NCO instead of Nco).
    --create-fn fn              C constructor tp_init calls (default <name>_create);
                                same arg list, different name (e.g. acq_create_continuous).
    --extra-include-dirs DIR    CMake include path for this component; repeatable.
    --impl file::funcname       Lift step() body from funcname in file.
    --impl file::N:M            Lift lines N..M (inclusive) instead of a function.
    --impl SLOT::file::funcname Lift body into SLOT = create / reset / destroy.
    --replace old::new          String substitution on --impl body; repeatable.

  method <obj> <name> [OPTIONS] Add a named execute variant to an object.
    --module name               Module the object lives in.
    --param name:type           Input parameter; repeatable.
    --arg-type TYPE             Bulk-input array type.
    --return-type TYPE          Return type.
    --variable-output           Output length determined at runtime.
    --error-on-empty            A zero count is a REFUSAL, not an empty
                                result: raise instead of returning an
                                empty array. Pairs with --error /
                                --error-message.
    --count-type TYPE           The C type a --variable-output kernel
                                returns its count in (default size_t). A
                                signed one (int64_t, ...) goes with
                                --error-negative: a negative count raises,
                                with (rc=N) appended, and 0 stays a normal
                                empty result.
    --error-sentinel EXPR       A C constant (e.g. SIZE_MAX) a size_t count
                                returns to REFUSE: it raises --error with
                                --error-message, and 0 stays a normal empty
                                result.
    --none-on-empty             The opposite reading: nothing yet is a
                                NORMAL answer, so the call returns None.
                                On a --borrow, a NULL view means "not
                                yet" rather than a failure.
    --strict                    Refuse an array INPUT whose dtype, rank
                                or contiguity is wrong, instead of
                                casting, copying and flattening it.
                                TypeError for dtype, ValueError for shape.
    --releases A[,B]            This method RELEASES the named --borrow
                                method(s). Its count param then defaults,
                                when omitted, to the outstanding borrow's
                                count; an explicit 0 is passed through.
                                With no count param it just clears the
                                record.
    --release-count NAME        Which param carries that count, when the
                                method has more than one. Must be last.
    --status-fn NAME            C function saying WHY a --borrow returned
                                NULL. Called as fn(state, <borrow count>)
                                after the NULL, once signals are checked.
    --status-error SPEC         STATUS:ExcName[:message] — map one answer
                                of --status-fn to one exception. Repeatable.
                                A status with no row falls through to
                                --none-on-empty, else the blanket raise, so
                                two borrows can share one table. With
                                --status-return, the row matches the status
                                the method returns; others keep --error.
    --pass-capacity             Append a trailing `size_t max_out` to the C
                                signature and pass the buffer capacity at the
                                call site (for a bounds-checking C API).
                                Composes with --variable-output.
    --exact-max-out             Assert <comp>_<name>_max_out() bounds ANY call,
                                so the binding allocates it exactly instead of
                                max(max_out, n). Say this when the bound is
                                call-independent -- a `max_out(state)` that
                                never sees the count cannot claim it, and is
                                clamped without this flag (gh-920).
    --short-out                 Accept an out= SMALLER than max_out(), any
                                size down to empty (whole rows, with
                                --out-cols), for a backpressure kernel: it
                                writes what fits and the object reports the
                                input it took. Needs --pass-capacity.
    --nogil                     Release the GIL across the pure-C kernel so a
                                thread-per-shard worker scales across cores.
                                Numpy accessors are hoisted out first. Sound
                                only when the object is not shared across
                                threads concurrently (one object per stream).
    --fn SYMBOL                 C function this method binds, when it is not the
                                derived <comp>_<name>. For adopting existing C
                                under its own prefix, or binding a validating
                                variant (--fn dp_tlm_emit_checked) under the
                                plain Python name. The Python face is unchanged.
    --max-out-fn SYMBOL         C capacity function the binding sizes the
                                output by, when it is not the derived
                                <fn>_max_out -- e.g. a status twin bound with
                                --fn dp_x_run_why that shares dp_x_run_max_out.
                                Called as written; the Python <name>_max_out
                                keeps its name and reads this function's doc.
    --max-out-arg NAME          Also pass the parameter NAME to <fn>_max_out(),
                                for an output whose length depends on it, such
                                as a rate converter's control (repeatable).
    --error-negative            The int return is a VALUE unless it is negative,
                                in which case it is an error code and the method
                                raises. Distinct from a status return, where the
                                int carries nothing but status. Signed integer
                                return types only; on --variable-output the
                                value is the count, typed by --count-type.
    --short-count               The size_t return counts the elements taken from
                                the one array input, as fwrite's does: fewer
                                than it holds raises --error, and the message
                                gives both numbers.
    --error EXC                 Exception a declared refusal raises (default
                                ValueError); one of jm's error categories.
    --error-message TEXT        Text for that exception; jm appends (rc=%d)
                                where there is a code to append.
    --error-errno               With --error OSError: the exception carries the
                                errno the C call left, and its text ends with
                                the system's reason.
    --error-filename NAME       The constructor's path parameter that exception
                                gives as its filename.
    --why-fn SYMBOL             The C function, const char *fn(const state *),
                                asked for the sentence after a failed call.
    --count-default EXPR        C expression seeding the synthesized leading count
                                argument of a void-input --variable-output method,
                                e.g. "state->num_taps". Its default IS the zero-arg
                                behaviour, and jm cannot derive it.
    --count-name NAME           What that synthesized argument is CALLED (default
                                "count"). Say it when your C API names the quantity
                                something else -- the paired <comp>_<name>_max_out()
                                already takes its name from the C signature.
    --no-count                  Drop that synthesized argument altogether: the
                                method is called f(), the kernel f(state, out
                                [, max_out]), and <comp>_<name>_max_out(state)
                                alone sizes the result. For a kernel that
                                writes one result sized by the object (gh-2233).
    --out-cols EXPR             Make a --variable-output result a MATRIX: the
                                kernel still fills a flat buffer and returns an
                                element count, and the binding returns
                                (count / EXPR, EXPR). EXPR is an integer or a C
                                expression over the object ("state->nfft").
                                A caller-supplied out= must then be 2-D with
                                that many columns.
    --varargs                   Generate a *args/**kwargs binding. Mutually
                                exclusive with --arg-type, --param and
                                --variable-output.
    --extra-arg name:type       Synonym for --param; repeatable.
    --out-param name:type[]     Writable array param the kernel fills (drops
                                const); the caller's array must match the dtype
                                exactly, be C-contiguous and writable, or the
                                call raises TypeError. Repeatable.
    --manual-stub              This method's binding is hand-written in a sacred
                                _ext_<obj>_extra.c fragment. jm declares nothing
                                for it and preserves its .pyi placeholder verbatim.
    --status-return             The int return carries ONLY status (0 = ok): the
                                binding raises on non-zero and the method returns
                                None. Mutually exclusive with --error-negative.
    --why                       The C function takes a trailing
                                `const char **why`; a declared refusal raises
                                the sentence it writes there, else the
                                --error-message. Needs a refusal to raise.
    --status-out                The C function takes `int *status` (before
                                `why`): when its count is refused, the
                                code it wrote picks a --status-error row,
                                else the declared --error. Needs
                                --error-sentinel, --error-negative or
                                --error-on-empty.
    --py-return-type STR        Override the .pyi return annotation; --return-type
                                still drives the C signature.
    --single                    With --result-field, return ONE named record (a
                                PyStructSequence) instead of a list[tuple]. The C
                                kernel returns the --return-type struct by value.
    --record-name NAME          With --single, the record type's public name,
                                overriding the one derived from --return-type.
    --record-module MOD         With --single, the record type's __module__, so
                                repr() matches the project's import path.
    --record-doc "text"         With --single, the record type's own docstring.
    --max-out N                 Worst-case output count returned by <comp>_<name>_max_out().
                                Composes with --variable-output (skips the IMPLEMENT stub).
    --multi-output TYPE         Emit a second output array of this type.
    --out-type TYPE             Allocate an output array per call; length = in_len / out-divisor,
                                in_len being the first array input's length, else the
                                first integer --param. With two or more array --params
                                and no array --arg-type it is refused, not guessed.
    --out-divisor N             Divide input length by N for output array (default: 1).
    --result-field name:type    Append a field to a returned record list; repeatable.
    --consumed-fn NAME          With --result-field and an --arg-type input: the C
                                function saying how much input the last call took
                                (size_t NAME(const state *)). The binding re-offers
                                the rest until none is left, so a kernel that stops
                                at a full buffer loses no records. With
                                --variable-output it raises RuntimeError instead.
    --consumed-inexact          With --consumed-fn and --variable-output: the count is
                                not one of input samples; the error says "some of".
    --record-dtype STRUCT       With --variable-output: return ONE numpy structured
                                array whose dtype is that C struct's own layout
                                (offsetof/sizeof), one row per record. The
                                --result-field list names its columns.
    --borrow                    Return a zero-copy numpy VIEW of memory the C state
                                already owns: the kernel returns a pointer instead
                                of filling a buffer, and the view pins the object.
                                Returning NULL raises (see --error/--error-message).
                                A usage contract -- the view is valid until the
                                author's own release call; see docs/memory-ownership.md.
    --borrow-count NAME         Which param carries the borrowed view's element
                                count. Defaulted from the sole param; required
                                when there is more than one.
    --borrow-writeable          Let the caller write through a borrowed view
                                (default: read-only).
    --batch                     Generate 1:1-rate array transform (allocates output per call).
    --no-bench                  Exclude this method from the C benchmark.
    --impl file::funcname       Lift method body from funcname in file.
    --replace old::new          String substitution on --impl body; repeatable.
    --view ClassName            Attach the method to a VIEW of the object (add a
                                view-only method, or override a parent method by
                                reusing its name). --fn decides which override:
                                with it, the view binds its own symbol and may
                                differ in signature; without it, the signature
                                must match the parent's and only the doc
                                changes. Requires --module.

  view <obj> <ClassName> [OPTIONS]  Add a second Python class over an object's
                                same generated C core (module objects only).
                                Shares <obj>_state_t and _core.c; differs only in
                                its constructor and property surface.
    --module name               Module the view's class lives in (required):
                                the object's own, or another object module,
                                whose extension then links the object's core
                                (gh-2516).
    --create-fn fn              C constructor the view's __init__ calls, e.g.
                                acq_create_burst (required; must differ from
                                <obj>_create). Scaffolded as a stub in the core.
    --create-core object        An object of the view's module whose core
                                declares and defines --create-fn instead of
                                the parent's; it must depends_on the parent
                                with link = true (gh-2681).
    --init-param name:type[:default]  The view's own constructor param;
                                repeatable. Omit to inherit the parent's.
    --exclude-property name     Parent property to omit from the view;
                                repeatable.
    --exclude-method name       Parent method to omit from the view;
                                repeatable.
    --doc "text"                Docstring for the view class.

  property <obj> <name> [OPTIONS]  Add a Python property to an object.
    --module name               Module the object lives in.
    --type TYPE                 C type of the property value. enum:<name>
                                is the same as --type int --enum <name>.
    --writable                  Generate a setter in addition to the getter.
    --field                     Back property with a struct field (no getter C fn).
    --buf-field name            Back property with a buffer field (ndarray view).
    --len-field name            Length field for --buf-field (default: n).
    --valid-field name          Field gating whether the buffer is populated.
    --expr "C expr"             Back property with an inline C expression.
    --enum name                 Decode the value through a top-level [[enum]]:
                                the C side keeps the int, Python sees the string.
    --value-type TYPE           Element type of a dict/list/tuple property. A C
                                type means jm converts it; "object" means
                                --value-fn returns a PyObject * itself.
    --count-fn name             Entry count accessor  (default <stem>_num_<name>).
    --key-fn name               Key accessor, dict only (default <stem>_<name>_key).
    --value-fn name             Value accessor      (default <stem>_<name>_value).
    --error EXC                 With --writable: the setter's C function returns
                                int, and a non-zero return refuses the value and
                                raises EXC (e.g. ValueError). Not with --field.
    --getter-status             The read can fail: a scalar's getter returns int
                                and writes the value to *out; a --buf-field
                                view calls int <stem>_<name>_status(state)
                                first. Non-zero raises --error (default
                                ValueError) on read.
    --error-message text        Text for that exception (rc appended).
    --getter-error EXC          With --getter-status and --writable: what a
                                failing read raises (--error is the setter's).
    --getter-error-message text Text for that exception (rc appended).
    --doc "text"                Explicit docstring override.
    --view ClassName            Attach the property to a VIEW of the object
                                instead of the object itself (a view can add a
                                property the parent lacks, or override one's doc
                                by reusing its name). Requires --module.

  warning <obj> [OPTIONS]       Warn after construction when a state flag is set.
    --condition name            Bool state field that triggers the warning (required).
    --message text              Warning text shown to the caller (required).
    --category name             Warning class (default: UserWarning).
    --module name               Module the object lives in.
    --stacklevel N              PyErr_WarnEx stacklevel (default: 1).
    --view ClassName            Attach the warning to a view instead of the object
                                (requires --module; the view's own PyErr_WarnEx).

  error <obj> [OPTIONS]         Translate a create() failure to a Python exception.
    --category name             Exception class, e.g. ValueError (required).
    --message text              Exception text (required).
    --module name               Module the object lives in.
    --view ClassName            Give a view its OWN translation instead of the
                                object's (requires --module). A view inherits the
                                parent's unless you declare this.
                                Note: applies to EVERY create() failure, a real
                                allocation failure included — NULL cannot say why.

  function <name> [OPTIONS]     Add a module-level C function.
    --module name               Module to add the function to (required).
    --param name:type           Input parameter; repeatable.
    --out-param name:type[]     Writable output array param (drops const); repeatable.
    --out-param name:type       Scalar output: C takes `type *name`, Python does
                                not pass it and gets it back (a tuple for
                                several). Needs a void return or --check-return.
    --return-type TYPE          Return type (default: void).
    --out-type TYPE[N]          Return a fresh ndarray of TYPE, as long as the
                                integer param N says ('float[n]'); without [N],
                                as long as --out-size, else the ONLY array param.
                                With none of these, or two or more array params
                                and neither, it is refused.
    --out-size EXPR             Length of that output, as a verbatim C expression
                                over the function's own arguments — each array
                                param's generated <name>_len included
                                (e.g. "x_len * factor", or "a_len" with several
                                arrays). With --result-field,
                                the number of records the C is handed room
                                for (default: max_results, 64).
    --check-return             Treat a non-zero int return as failure: raise
                                RuntimeError(rc), return None on success.
                                Requires an integer --return-type.
    --why                       The C function takes a trailing
                                `const char **why`; a refusal raises the
                                sentence it writes there (ValueError).
                                Requires --check-return.
    --status-error SPEC         STATUS:ExcName[:message] — raise ExcName when
                                the returned status is STATUS; other non-zero
                                statuses keep the --check-return error.
                                Repeatable. Requires --check-return.
    --result-field name:type    Append a field to a returned record list; repeatable.
    --single                    With --result-field, return ONE named record (a
                                PyStructSequence) instead of a list[tuple]. The C
                                function returns the --return-type struct by value.
    --record-name NAME          With --single, the record type's public name,
                                overriding the one derived from --return-type.
    --record-module MOD         With --single, the record type's __module__.
    --record-doc "text"         With --single, the record type's own docstring.
    --doc "text"                Docstring shown in Python help().
    --inline                    Emit static inline body in _core.h (no _core.c entry).
    --impl file::funcname       Lift function body from funcname in file.
    --replace old::new          String substitution on --impl body; repeatable.

  add [OPTIONS]                 Add state to an object, then rebuild it from
                                the manifest. State is structural, so this
                                discards the sacred _core.c (keep your body in
                                impl/create_impl, or git stash, first). A
                                module object's binding fragment is kept and
                                updated in place: its constructor is
                                re-rendered, the rest of it stays yours.
    --state name:type[:default] Add a state variable.
    --param name:type[:default] Add a constructor parameter.
    --object name               Object to modify (default: the only object).
    --force, -f                 Skip the rebuild confirmation.

  remove <kind> <name> [OPTIONS]  Delete a scaffolded object/module/method/etc.
    kind is object|module|state|method|property|warning|error|function|app|view.
    --object name               Object the method/property lives on (required for those).
    --module name               Module the function lives in (required for function).
    --view ClassName            The view whose own method/property/warning/error
                                to remove (as `--view` added it). `remove view
                                <ClassName> --object <obj>` removes the view.
    --force, -f                 Skip the confirmation prompt.

  app [OPTIONS]                 Add a shippable standalone application ([[app]] row).
    --target c|console|pep723   Output target (default: c).
    --object name               Component to scaffold from (default: first object).
    --function name             Bind the app to a module-level function
                                instead of an object.
    --module name               Module the object or function lives in.
    --name name                 App/script name, unique per project (default:
                                the function's, else the project's name).
    --flag name:type[:default[:help]]
                                Extra CLI flag wired into both the C and
                                Python parsers ([[app.flags]]); repeatable.
    --command name[:help]       Subcommand ([[app.commands]]); repeatable.
    --argc-argv                 For object shapes with no generated I/O loop,
                                emit an argv-parsing skeleton instead of a
                                (void)argc/argv stub.

  perf                          Retrofit JM_HOT/JM_FORCEINLINE without touching user code.
  apply [fragment]              Materialize just-makeit.toml: create missing files,
                                regenerate glue (binding/stub/cmake), preserve sacred
                                _core.c. With a fragment path, copy it into objects/,
                                add to include, then materialize.
    --renumber ENUM             Accept a deliberate renumbering of [[enum]] ENUM
                                (repeatable): its order moved off the one jm last
                                applied by more than an append, which apply
                                otherwise refuses (gh-2941).
  regenerate <component>        Delete a component's generated files and rebuild them
                                from just-makeit.toml, lifting hand-written _core.c/
                                _core.h bodies back in afterward (--discard skips this
                                for a clean reset; stash first regardless). --force
                                skips the confirmation.
  bind <component> [--check]    Synthesise <component>_ext.c + .pyi from a
                                hand-written <component>_core.h (the "port an
                                existing C API" path). --check exits 1 if the
                                generated binding differs from the file on disk
                                (a CI drift gate; nothing is written). Refuses
                                a component the manifest declares: `regenerate`
                                and `apply` render that one from the manifest.
  ci [--provider NAME]          Generate a CI workflow (make && make test). NAME is
                                github (default, .github/workflows/ci.yml) or woodpecker
                                (.woodpecker.yml). --force overwrites an existing file.
  migrate-to-fragments          Move every [obj] -> objects/<name>.toml and every
                                [module.X] -> modules/<name>.toml, leaving the manifest
                                with [project] + include globs. Idempotent.
  split-objects                 Objects-only subset of migrate-to-fragments (modules stay
                                inline). Prefer migrate-to-fragments.
  upgrade                       Migrate an older project's just-makeit.toml to the
                                current schema, unlocking newer features.
  script                        Print a shell script that fully reconstructs this project via CLI.
  manifest --json               Print the merged manifest (just-makeit.toml plus
                                every fragment its include names) as JSON on
                                stdout: what `apply` reads. From Python:
                                just_makeit.load_manifest(root).
  adopt --check [--module ID | --all]
                                Would a module object's binding fragment be safe as jm's
                                content? The whole project unless --module narrows it.
                                Reports, per object, `would flip`,
                                `needs acknowledgement` or `REFUSES`. Writes nothing.
  adopt <obj>... | --module ID | --all [--accept UNIT]... [--accept-additions]
                                Make those fragments jm's (`fragment = "generated"`)
                                where nothing is lost: a unit that differs is taken
                                only when accepted -- by name, or, if the render only
                                adds code to it, by --accept-additions.
  adopt --packaging [--check] [--accept PATH]...
                                Make cmake/'s packaging templates (.pc.in,
                                -config.cmake.in) jm's, so apply renders them and
                                every packaging fix reaches this project. A template
                                that would drop a line is refused unless accepted.
  record <obj> <Struct>        Name a C struct and its columns, once, for both
                                directions (gh-1405). The struct is yours, in the
                                sacred header; this says which fields are exposed
                                and under what names. Reference it with
                                `--arg-type '<Struct>[]'` (rows in) or
                                `--record-dtype <Struct>` (rows out), so the two
                                faces cannot describe different bytes.
    --field name:type           A column; repeatable, order is the exposed order.
    --doc TEXT                  One line describing what a row is.
  status [OPTIONS]              Show what `jm apply` would change (read-only):
                                files it would create (missing) or rewrite from
                                the manifest (stale). Your _core.c is never
                                touched. Exits 1 on drift. A stale .pyi with a
                                class/method/function that has zero manifest
                                trace and would vanish on regen is additionally
                                reported as DROPPED (gh-426).
    --allow PATH                Treat PATH (exact or fnmatch glob) as a known
                                deviation, which is not counted. Repeatable;
                                combines with [project] status_allow. Cannot
                                exempt: CTOR, DANGLING, DRIFT, DROPPED, FAMILY,
                                GUARD, ORDER, RENUMBER, STRICT EXAMPLES,
                                UNDEFINED, UNEXPLAINED OPT-OUT, UNPARSEABLE,
                                WHY.
    --json                      Emit a structured report ({path, state, allowed,
                                dropped_symbols}).
    --diff                      Print a unified diff per stale file (and the
                                root CMakeLists.txt vs today's render when
                                ROOT CMAKE reports a fix it lacks).
    --shared-cores              List component cores statically linked into more
                                than one extension module — each .so holds its
                                own copy of their file-scope state (gh-1117).
                                Reported, never counted: a shared pure kernel is
                                correct, and jm does not read your C to tell
                                which is which. Always present in --json.
    --check                     CI mode: advisory listings collapse; every
                                counted finding still prints.
    --strict-examples           Fail on an authored @code line too wide for its
                                generated stub (else reported as a count).
                                [project] strict_examples is the durable form.
    --docs                      List properties and record fields whose
                                docstring is only their name, and where each
                                would read its text from. Read-only and never
                                fails: whether a member deserves a sentence is
                                yours to decide (gh-1394).
  config [key value]            Show all config keys, or get/set one value.
  bench [comp …] [file.py …] [OPTIONS]
                                Build, run C + Python benchmarks; save a dated
                                snapshot to benchmarks/history/. A .py path
                                runs only that benchmark file (gh-3047).
    --tag TAG                   Snapshot tag (default: UTC timestamp).
    --c-only / --python-only    Restrict to one benchmark side.
    --check                     Gate mode: compare against a baseline snapshot
                                and exit 1 on regression (saves nothing).
    --threshold N               Fractional slowdown that fails --check
                                (default 0.10 = 10%).
    --baseline TAG              Baseline snapshot for --check (default: latest).
    --allow NAME                Benchmark exempt from --check (repeatable).
    --json                      With --check, emit the comparison as JSON.
    --timeout S                 Seconds one benchmark run may take before it
                                is skipped (default: [project.bench] timeout,
                                else 600; 0 = no limit).
  build [dir]                   Build C extensions and package a wheel (default: dist/).
  test                          Build then run CTest + pytest.
  dry-run                       Show what would be compiled without building.
  install-deps [OPTIONS] [path] Install the C build toolchain and create a venv.
    --check                     Report status only; exit 1 if anything is missing.
    -h, --help                  Show detailed help for this command.
  example [name]                Run a bundled end-to-end example (omit name to list).
  version, --version, -V        Show just-makeit's version.
  help                          Show this message.

Types (--arg-type / --return-type / --param / --state):
  void  float  double  float _Complex  double _Complex
  int  int8_t…int64_t  uint8_t…uint64_t  size_t  ptrdiff_t
  Append [] for array params:    float _Complex[]  int16_t[]  …
  Append [N] for fixed-length state: float[64]  double _Complex[32]

Examples:
  # project scaffold only
  jm new my_filter

  # project + first object
  jm new my_filter --object my_filter

  # object with state variables
  jm new my_bpf --object bpf --state center:double --state bw:double

  # project + one module / two modules
  jm new my_filters --module filter
  jm new my_dsp --module osc --module env

  # sink object (no return value)
  jm object sink --arg-type "float _Complex" --return-type void

  # generator object (no input)
  jm object gen --arg-type void --return-type "float _Complex"

  # mutable generator (NCO, counter)
  jm object nco --arg-type void --return-type "float _Complex" --mutable

  # standalone stateful object / object with state var / object in a module
  jm object engine --state rate:double:1.0
  jm object norm --state scale:double:1.0
  jm object fir --module filter

  # named execute method with params
  just-makeit method nco configure --module dsp \\
      --param freq:float --param phase:float --return-type void

  # method returning runtime-length array
  just-makeit method resamp execute_ctrl --module dsp \\
      --param ctrl:"float _Complex[]" --return-type size_t

  # variable-output generator method
  just-makeit method nco execute_cf32 --module dsp \\
      --arg-type void --return-type "float _Complex" --variable-output

  # dual-output method
  just-makeit method nco execute_u32_ovf --module dsp \\
      --arg-type void --return-type uint32_t --variable-output --multi-output uint8_t

  # module-level function
  just-makeit function apply_window --module fft \\
      --param data:"float _Complex[]" --return-type void

  # properties (read-only and writable)
  jm property nco phase --module dsp --type uint32_t
  jm property buffer dropped --type size_t

  # add state var / constructor param
  jm add --state order:int:4
  jm add --param n_taps:int:16

  # scaffold a C executable from an existing object
  jm app --target c --object engine --name dsp_tool

  # scaffold a Python console script (updates pyproject.toml [project.scripts])
  jm app --target console --object engine --name dsp_tool_py

  # scaffold a PEP 723 inline script (runnable via uv run, no install needed)
  jm app --target pep723 --object engine --name dsp_tool_script

  # config, build, test
  jm config
  jm config version 0.2.0
  jm build
  jm test
  jm dry-run
"""


def _color_supported() -> bool:
    return (
        hasattr(sys.stdout, "isatty")
        and sys.stdout.isatty()
        and "NO_COLOR" not in os.environ
        and os.environ.get("TERM") != "dumb"
    )


def _colorize(text: str) -> str:
    if not _color_supported():
        return text

    RST = "\x1b[0m"
    DIM = "\x1b[2m"
    ITALIC = "\x1b[3m"
    CYAN = "\x1b[36m"
    BOLD_CYAN = "\x1b[1;36m"
    BOLD_GREEN = "\x1b[1;32m"
    BOLD_YELLOW = "\x1b[1;33m"

    def c(code: str, s: str) -> str:
        return code + s + RST

    def colorize_flags(s: str) -> str:
        return re.sub(r"(--[\w-]+)", lambda m: c(CYAN, m.group(1)), s)

    def italicize_desc(s: str) -> str:
        # Case A: no signature — leading spaces then description (perf, script,
        # dry-run, etc.). Without this, the non-greedy .*?\S latches onto a
        # capital mid-description (e.g. JM_HOT, CLI) and starts italic there.
        m = re.match(r"^(\s{2,})([A-Z].*)$", s)
        if m:
            desc = m.group(2).replace(RST, RST + ITALIC)
            return m.group(1) + ITALIC + desc + RST
        # Case B: signature + whitespace + description. \s+ (not \s{2,}) so
        # that 1-space gaps like --state name:type[:default] Initial... match.
        m = re.match(r"^(.*?\S)(\s+)([A-Z].*)$", s)
        if m:
            desc = m.group(3).replace(RST, RST + ITALIC)
            return m.group(1) + m.group(2) + ITALIC + desc + RST
        return s

    lines = text.splitlines(keepends=True)
    out = []
    section = ""

    for line in lines:
        raw = line.rstrip("\n")
        nl = "\n" if line.endswith("\n") else ""

        if raw.startswith("Usage:"):
            colored = (
                c(BOLD_CYAN, "Usage:")
                + " "
                + c(BOLD_GREEN, "just-makeit")
                + c(DIM, "  (alias: jm)  ")
                + c(BOLD_GREEN, "<command>")
                + " "
                + c(CYAN, "[options]")
            )
            out.append(colored + nl)
            continue

        if raw.startswith("Commands:"):
            section = "commands"
            out.append(c(BOLD_CYAN, raw) + nl)
            continue

        if raw.startswith("Types ("):
            section = "types"
            out.append(c(BOLD_CYAN, colorize_flags(raw)) + nl)
            continue

        if raw.startswith("Examples:"):
            section = "examples"
            out.append(c(BOLD_CYAN, raw) + nl)
            continue

        if section == "commands":
            m = re.match(r"^(  )([a-z][\w-]*)(.*)$", raw)
            if m:
                indent, cmd, rest = m.groups()
                rest = italicize_desc(colorize_flags(rest))
                out.append(indent + c(BOLD_GREEN, cmd) + rest + nl)
            else:
                out.append(italicize_desc(colorize_flags(raw)) + nl)

        elif section == "types":
            # Bold the type-list lines; colorize flags on the Append lines
            if re.match(r"^  \w", raw) and "Append" not in raw:
                out.append(c(BOLD_YELLOW, raw) + nl)
            else:
                out.append(colorize_flags(raw) + nl)

        elif section == "examples":
            # Group header comments (leading "  # ...")
            if re.match(r"^  # ", raw):
                out.append(c(DIM, raw) + nl)
                continue
            # Dim trailing comments, bold command name, cyan flags
            raw = re.sub(r"(\s+#.*)$", lambda m: c(DIM, m.group(1)), raw)
            raw = re.sub(
                r"^(  )(just-makeit|jm)(\s+)([a-z][\w-]*)",
                lambda m: (
                    m.group(1)
                    + c(BOLD_GREEN, m.group(2))
                    + m.group(3)
                    + c(BOLD_GREEN, m.group(4))
                ),
                raw,
            )
            raw = re.sub(r"(--[\w-]+)", lambda m: c(CYAN, m.group(1)), raw)
            out.append(raw + nl)

        else:
            out.append(line)

    return "".join(out)


def _warn_version_skew(cfg: dict) -> None:
    """Warn when the running jm differs from the one that generated the project.

    A stale CLI on $PATH silently produces glue in an older format (gh-183);
    this turns that footgun into an immediate, actionable warning. Advisory
    only — `jm apply` reconciles a newer CLI onto an older tree.
    """
    from . import _config as C

    recorded = C.jm_version(cfg)
    running = C.jm_cli_version()
    if not recorded or running == "unknown" or recorded == running:
        return
    print(
        f"warning: this project was last generated with just-makeit "
        f"{recorded}, but you are running {running}. Generated glue may be "
        f"incorrect.\n         Install the matching version "
        f"(uvx --from 'just-makeit=={recorded}' just-makeit …) or re-apply "
        f"with the current CLI to move the project forward.",
        file=sys.stderr,
    )


def _warn_schema() -> None:
    """Warn if the project's schema or generating jm version is stale."""
    from . import _config as C

    cfg = C.load(Path.cwd())
    if not cfg:
        return
    v = C.schema_version(cfg)
    if v < C.CURRENT_SCHEMA:
        print(
            f"warning: project schema is v{v}, current is v{C.CURRENT_SCHEMA}. "
            "Run 'just-makeit upgrade' to get new features.",
            file=sys.stderr,
        )
    _warn_version_skew(cfg)


def _debug() -> bool:
    """Whether ``JM_DEBUG`` asks for a refusal's traceback (gh-1777).

    Any value but empty or ``0``, so ``JM_DEBUG=0`` reads as off the way a
    reader expects it to.
    """
    return os.environ.get("JM_DEBUG", "") not in ("", "0")


def main() -> None:
    """The ``just-makeit`` / ``jm`` console script.

    A :class:`~just_makeit._report.Refusal` that reaches here is jm declining
    on purpose, with a message already written for the author: it prints as
    one ``error: <message>`` line and exits 1 (gh-1777). The stack frames
    above it would make the author's own mistake read as a crash in jm.

    Only that subclass is caught. A plain ``ValueError`` -- or anything else
    jm did not raise deliberately -- is a bug, and still tracebacks. With
    ``JM_DEBUG=1`` a refusal tracebacks too.

    A command that changes the project (`COMMANDS`, MUTATING) and does not
    return leaves the tree as it found it, whatever it had written by then:
    a refusal, an exit, a crash (gh-1867, gh-2040). `_undo` holds the
    record, and returning is what commits it. A command that creates its
    project (CREATES) that does not return leaves no project behind: it
    names its root to `_undo.creating`, which removes it (gh-2111).
    """
    from ._report import Refusal
    from . import _links
    from . import _scratch
    from . import _undo

    args = sys.argv[1:]
    creates = bool(args) and COMMANDS.get(args[0]) == CREATES
    try:
        # gh-2947: outermost, so what the undo guard puts back is asked too.
        # gh-3135: and outside both, so a command that is stopped puts back
        # and cleans up before it ends.
        with (
            _scratch.stoppable(),
            _links.confined(_confinement(args)),
            _undo.guard(_project_changed_by(args), creates=creates),
        ):
            try:
                _refuse_while_files_wait(sys.argv[1:])
                changes = _project_changed_by(args)
                _main()
                # gh-2948: what it regenerated, its hand-written hooks
                # compile against; refused here, `_undo` puts the tree back.
                if changes is not None and not _HELP & set(args[1:]):
                    from ._apply import refuse_stale_hooks

                    refuse_stale_hooks(changes)
                    # gh-3003: the commands that declare a param, and `apply`.
                    if args[0] in ("apply", "object", "view", "method"):
                        from . import _config, _report
                        from ._init import omitted_param_headers

                        cfg = _config.load(changes)
                        for *_row, note in omitted_param_headers(changes, cfg):
                            _report.warn(note)
                _undo.commit()
            except _links.REFUSALS as exc:
                _stop(exc)
            except Refusal as exc:
                if _debug():
                    raise
                sys.stdout.flush()
                # gh-2440: one `error:` line per problem the refusal names.
                print(exc.report(), file=sys.stderr)
                sys.exit(1)
            except OSError as exc:
                _refuse_dangling(exc)
    except _links.REFUSALS as exc:
        # Raised by the undo record's own listing, before the command ran:
        # nothing had been changed, so there is nothing to put back.
        _stop(exc)
    finally:
        # gh-2947: what a command went on without is said once, however it
        # ended.
        _links.report_unchecked()


def _stop(exc: BaseException) -> None:
    """End the command on a refusal `_links` raised: one ``error:`` line,
    exit 1 (the traceback with ``JM_DEBUG=1``)."""
    if _debug():
        raise exc
    sys.stdout.flush()
    print(f"error: {exc}", file=sys.stderr)
    sys.exit(1)


def _refuse_dangling(exc: OSError) -> None:
    """Print *exc* as one ``error:`` line and exit 1 when a dangling
    symlink, or a path that cannot be reached, is what stopped the command;
    raise it otherwise (gh-2947).

    A dangling link jm only passes by reads as no file. One at a file the
    command needs -- a fragment the manifest includes, a ``_core.c`` it
    edits, a directory it writes in -- leaves it nothing to read and
    nowhere to write, and the stack above that is not what the author has
    to fix.
    """
    from . import _links

    name = exc.filename
    link = None if name is None else _links.dangling_on(Path(name))
    if link is None:
        # The net under `_links.unreadable`: a path the command itself names
        # that cannot be reached is one line, not a traceback.
        said = _links.explain(exc)
        if said is None or _debug():
            raise exc
        sys.stdout.flush()
        print(f"error: {said}", file=sys.stderr)
        sys.exit(1)
    if _debug():
        raise exc
    sys.stdout.flush()
    print(
        f"error: {link} is a symlink to {os.readlink(link)}, which does not"
        " exist, and jm needs a file there. Create the target or remove the"
        " link.",
        file=sys.stderr,
    )
    sys.exit(1)


#: The tokens that ask a command for its usage instead of running it.
_HELP = frozenset({"-h", "--help"})

#: The commands that hand their argv to another program, which answers
#: ``--help`` itself: `test` to pytest, `install-deps` to its script.
_FORWARDS_ARGV = frozenset({"test", "install-deps"})


def command_usage(cmd: str) -> str:
    """The usage of *cmd*: its own entries of the top-level ``_USAGE``.

    An entry starts on a line indented two spaces whose first word is the
    command, and runs over its deeper-indented continuation lines to the
    next entry or blank line. A command with several forms (``adopt``) has
    several entries, and all of them are returned. The one usage text
    serves both ``jm --help`` and ``jm <cmd> --help``, so the two cannot
    disagree.

    Parameters
    ----------
    cmd : str
        A command `_main` dispatches.

    Returns
    -------
    str
        ``Usage: just-makeit`` followed by the command's entries.

    Examples
    --------
    >>> print(command_usage("perf"))  # doctest: +NORMALIZE_WHITESPACE
    Usage: just-makeit
      perf                          Retrofit JM_HOT/JM_FORCEINLINE without
      touching user code.
    """
    lines: "list[str]" = []
    inside = False
    for line in _USAGE.splitlines():
        if re.match(r"  \S", line):
            inside = line.split()[0].rstrip(",") == cmd
        elif not line.strip():
            inside = False
        if inside:
            lines.append(line)
    return "\n".join(["Usage: just-makeit", *lines])


def _refuse_argument(cmd: str, arg: str) -> None:
    """Exit 2 on *arg*, an argument *cmd* does not take (gh-2434).

    A command that took no arguments used to ignore them, so a typo, or
    an option it does not have, ran the command anyway -- which, for a
    MUTATING one, changed the project.
    """
    print(
        f"error: '{cmd}' does not take '{arg}'; "
        f"see 'just-makeit {cmd} --help'.",
        file=sys.stderr,
    )
    sys.exit(2)


def _json_toml_value(value):
    """The JSON for a TOML value `json` cannot encode itself (gh-2440).

    TOML has date, time and date-time values; JSON has none. Each becomes
    its RFC 3339 text (``isoformat``, with the ``T``), which is what a TOML
    reader and a JSON consumer both parse back. A merged manifest holds
    nothing else `json` lacks, so anything else is a bug, and raises rather
    than printing as some ``str()`` a consumer cannot read back.

    Parameters
    ----------
    value : object
        What `json.dumps` could not encode.

    Returns
    -------
    str
        The ISO 8601 / RFC 3339 text of a date, time or date-time.

    Raises
    ------
    TypeError
        For any other type, as `json.dumps` itself would.

    Examples
    --------
    >>> import datetime, json
    >>> when = datetime.datetime(2024, 1, 2, 3, 4, 5,
    ...                          tzinfo=datetime.timezone.utc)
    >>> json.dumps(when, default=_json_toml_value)
    '"2024-01-02T03:04:05+00:00"'
    >>> _json_toml_value(datetime.date(2024, 1, 2))
    '2024-01-02'
    >>> _json_toml_value(datetime.time(3, 4, 5))
    '03:04:05'
    >>> _json_toml_value(object())
    Traceback (most recent call last):
    ...
    TypeError: manifest value of type object is not JSON serializable
    """
    import datetime

    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    raise TypeError(
        f"manifest value of type {type(value).__name__} "
        "is not JSON serializable"
    )


def _no_arguments(cmd: str, args: "list[str]") -> None:
    """Refuse the first of *args* (argv after *cmd*), if there is one."""
    if args:
        _refuse_argument(cmd, args[0])


#: The commands that make the moves a layout or ``package`` change leaves
#: waiting (gh-2459): every other MUTATING command waits for them.
_MOVERS = frozenset({"apply", "upgrade"})


def _refuse_while_files_wait(args: "list[str]") -> None:
    """Refuse a MUTATING command, other than the ones that move
    (:data:`_MOVERS`), while files wait to move (gh-2459).

    A layout or ``package`` change leaves each component's files where jm
    last put them until `jm apply` (or `jm upgrade`) moves them, and jm's
    record of what it placed is written by that run. A command that writes
    a component meanwhile writes it where the new layout puts it, beside
    files still at the old place -- a module's glue at its new directory,
    its C at the old one, both wired. So it waits. Keyed off `COMMANDS`'
    MUTATING classification, the same one `_undo` reads: a command added
    tomorrow waits too, with nothing to register.
    """
    root = _project_changed_by(args)
    if root is None or args[0] in _MOVERS or _HELP & set(args[1:]):
        return
    from . import _incpath as INC
    from ._report import Refusal

    # Fails closed: a manifest the move computation cannot read raises
    # here, before the command, never lets it run unguarded.
    waiting = [o for o, _n in INC.relocations(root) if (root / o).is_file()]
    if waiting:
        raise Refusal(
            f"files are waiting to move ({len(waiting)}, first"
            f" {waiting[0]}): run `jm apply` first. A layout or `package`"
            f" change is made by `jm apply`; `jm {args[0]}` writes where the"
            " new layout puts things, so it runs once the files have moved"
            " (gh-2459)"
        )


def _project_changed_by(args: "list[str]") -> "Path | None":
    """The project *args* would change, if they name a MUTATING command.

    The working directory, when it holds a manifest: every mutating
    command reads its project there. Without one there is no project to
    protect, and a walk of an arbitrary directory (a home directory, say)
    is not one to take; the command refuses for want of a manifest anyway.
    """
    from . import _config as C

    if not args or COMMANDS.get(args[0]) != MUTATING:
        return None
    root = Path.cwd()
    return root if (root / C.FILENAME).is_file() else None


def _confinement(args: "list[str]") -> "Path | None":
    """The project *args*' command may not write out of, if it has one yet
    (gh-2947).

    A command that changes a project works on the working directory, with a
    manifest there or not (`jm bind` reads the tree). Any other works on it
    only when it is a project. A command that creates one has none until it
    names the directory (`_undo.creating`): nothing above that directory is
    the project, and a link on the way to it is the user's.
    """
    from . import _config as C

    kind = COMMANDS.get(args[0]) if args else None
    if kind == CREATES:
        return None
    root = Path.cwd()
    if kind == MUTATING or (root / C.FILENAME).is_file():
        return root
    return None


def _main() -> None:
    # gh-1387: before anything prints -- a pipe on Windows is cp1252.
    from ._textio import utf8_stdio

    utf8_stdio()
    args = sys.argv[1:]
    # `prog --version` is the universal idiom; alias it (and `-V`) to the
    # `version` command when given as the first/only argument.
    if args and args[0] in ("--version", "-V"):
        from . import __version__

        print(__version__)
        return
    if not args or args[0] in ("-h", "--help", "help"):
        print(_colorize(_USAGE), end="")
        return

    cmd = args[0]

    # gh-2434: `<cmd> --help` prints the command's usage and runs nothing.
    # Asked here, before any branch, so no command can forget it: three
    # never read their argv, `migrate-to-fragments --help` migrated, and
    # `build --help` built a wheel into a directory named `--help`.
    if cmd in COMMANDS and cmd not in _FORWARDS_ARGV and _HELP & set(args[1:]):
        print(command_usage(cmd))
        return

    if cmd == "new":
        from ._cli_new import run as _cmd_new

        _cmd_new(args[1:])

    elif cmd == "module":
        _warn_schema()
        if len(args) < 2:
            print("error: 'module' requires a module name.", file=sys.stderr)
            sys.exit(1)
        from . import _module

        mod_name = args[1]
        mod_extra_inc: list[str] = []
        mod_extra_libs: list[str] = []
        mod_extra_types: list[str] = []
        mod_functions_in_core = False
        mod_doc = ""
        mod_package = ""
        rest = args[2:]
        j = 0
        while j < len(rest):
            tok = rest[j]
            if tok == "--extra-include-dirs":
                j += 1
                if j >= len(rest):
                    print(
                        "error: --extra-include-dirs requires a path or ${VAR}",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                mod_extra_inc.append(rest[j])
                j += 1
            elif tok == "--extra-link-libs":
                j += 1
                if j >= len(rest):
                    print(
                        "error: --extra-link-libs requires a target name",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                mod_extra_libs.append(rest[j])
                j += 1
            elif tok == "--extra-types":
                j += 1
                if j >= len(rest):
                    print(
                        "error: --extra-types requires a Python type name",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                mod_extra_types.append(rest[j])
                j += 1
            elif tok == "--functions-in-core":
                mod_functions_in_core = True
                j += 1
            elif tok == "--doc":
                j += 1
                if j >= len(rest):
                    print(
                        "error: --doc requires a documentation string",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                mod_doc = rest[j]
                j += 1
            elif tok == "--package":
                # gh-2064: `[module.X] package` (gh-523), declared before
                # anything is written. Set by hand after `jm module`, the
                # key came too late: the module id's directory was already
                # on disk, and nothing owns it once the module lives
                # elsewhere.
                j += 1
                if j >= len(rest):
                    print(
                        "error: --package requires a package directory",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                mod_package = rest[j]
                j += 1
            else:
                print(f"error: unexpected argument '{tok}'", file=sys.stderr)
                sys.exit(1)
        _module.run(
            Path.cwd(),
            mod_name,
            extra_include_dirs=mod_extra_inc or None,
            extra_link_libs=mod_extra_libs or None,
            extra_types=mod_extra_types or None,
            functions_in_core=mod_functions_in_core,
            package=mod_package,
            doc=mod_doc,
        )

    elif cmd == "object":
        _warn_schema()
        from ._cli_object import run as _cmd_object

        _cmd_object(args[1:])

    elif cmd == "method":
        _warn_schema()
        from ._cli_method import run as _cmd_method

        _cmd_method(args[1:])

    elif cmd == "view":
        _warn_schema()
        from ._cli_view import run as _cmd_view

        _cmd_view(args[1:])

    elif cmd == "remove":
        _warn_schema()
        from ._cli_remove import run as _cmd_remove

        _cmd_remove(args[1:])

    elif cmd == "property":
        _warn_schema()
        if len(args) < 3:
            print(
                "error: 'property' requires an object name and a property name.",
                file=sys.stderr,
            )
            sys.exit(1)
        from . import _property

        object_name = args[1]
        prop_name = args[2]
        module = None
        ctype = "size_t"
        writable = False
        field = False
        doc = ""
        buf_field = ""
        len_field = "n"
        valid_field = ""
        expr = ""
        view = ""
        enum = ""  # gh-519
        value_type = ""  # gh-543
        count_fn = ""
        key_fn = ""
        value_fn = ""
        capsule = ""  # gh-788
        capsule_type = ""  # gh-1235
        error = ""  # gh-2182
        error_message = ""
        py_type = ""  # gh-2347
        getter_status = False  # gh-2538
        getter_error = ""  # gh-2543
        getter_error_message = ""

        remaining = args[3:]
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
            elif tok == "--view":
                i += 1
                if i >= len(remaining):
                    print(
                        "error: --view requires a class name", file=sys.stderr
                    )
                    sys.exit(1)
                view = remaining[i]
                i += 1
            elif tok == "--type":
                i += 1
                if i >= len(remaining):
                    print("error: --type requires a type", file=sys.stderr)
                    sys.exit(1)
                # gh-490: do NOT validate here. This duplicated the rule
                # _property.run already owns, and the copies disagreed: a
                # buf/expr-backed property legitimately takes a non-scalar
                # type ("float[]"), which _property.run allows and this
                # eager check rejected — before it could even know whether
                # --buf-field was coming later in argv. One owner, and it is
                # the one that can see every flag.
                ctype = remaining[i]
                i += 1
            elif tok == "--writable":
                writable = True
                i += 1
            elif tok == "--field":
                field = True
                i += 1
            elif tok == "--getter-status":
                getter_status = True  # gh-2538
                i += 1
            elif tok == "--doc":
                i += 1
                if i >= len(remaining):
                    print("error: --doc requires a string", file=sys.stderr)
                    sys.exit(1)
                doc = remaining[i]
                i += 1
            # gh-490: _property.run has always accepted these, but the parser
            # never wired them — so they were reachable only through
            # `jm apply`'s replay of a hand-written manifest. A user could not
            # author a buf/expr-backed property at all, and `jm script` could
            # not round-trip one.
            elif tok in (
                "--buf-field",
                "--len-field",
                "--valid-field",
                "--expr",
                "--enum",
                # gh-543: the container accessors.
                "--value-type",
                "--count-fn",
                "--key-fn",
                "--value-fn",
                # gh-788: publish a borrowed pointer as a named PyCapsule.
                "--capsule",
                # gh-1235: and what that pointer IS, so a consumer naming
                # this producer with `object` can line up against it.
                "--capsule-type",
                # gh-2182: the exception a refused assignment raises.
                "--error",
                "--error-message",
                # gh-2543: a writable property's getter failure.
                "--getter-error",
                "--getter-error-message",
                # gh-2347: a json property's stub annotation.
                "--py-type",
            ):
                i += 1
                if i >= len(remaining):
                    print(f"error: {tok} requires a value", file=sys.stderr)
                    sys.exit(1)
                val = remaining[i]
                if tok == "--buf-field":
                    buf_field = val
                elif tok == "--len-field":
                    len_field = val
                elif tok == "--valid-field":
                    valid_field = val
                elif tok == "--enum":
                    enum = val  # gh-519
                elif tok == "--value-type":
                    value_type = val
                elif tok == "--count-fn":
                    count_fn = val
                elif tok == "--key-fn":
                    key_fn = val
                elif tok == "--value-fn":
                    value_fn = val
                elif tok == "--capsule":
                    capsule = val  # gh-788
                elif tok == "--capsule-type":
                    capsule_type = val  # gh-1235
                elif tok == "--error":
                    error = val  # gh-2182
                elif tok == "--error-message":
                    error_message = val
                elif tok == "--getter-error":
                    getter_error = val  # gh-2543
                elif tok == "--getter-error-message":
                    getter_error_message = val
                elif tok == "--py-type":
                    py_type = val  # gh-2347
                else:
                    expr = val
                i += 1
            else:
                print(f"error: unexpected argument '{tok}'", file=sys.stderr)
                sys.exit(1)

        if len_field != "n" and not buf_field:
            print(
                "error: --len-field only applies alongside --buf-field",
                file=sys.stderr,
            )
            sys.exit(1)
        if buf_field and expr:
            print(
                "error: --buf-field and --expr are mutually exclusive — a "
                "property is backed by a buffer or by an expression, not both",
                file=sys.stderr,
            )
            sys.exit(1)
        if capsule_type and not capsule:
            print(
                "error: --capsule-type names the C type a capsule lends, so "
                "it needs --capsule to say which capsule — on its own it "
                "describes a pointer nothing publishes",
                file=sys.stderr,
            )
            sys.exit(1)
        # gh-2652: `--type enum:<name>` is the init_param spelling; rewrite
        # it to the property's own before anything else reads either flag.
        ctype, enum = _property.enum_type_flag(ctype, enum)

        _property.run(
            Path.cwd(),
            object_name,
            prop_name,
            module,
            ctype,
            writable,
            field,
            buf_field=buf_field,
            len_field=len_field,
            valid_field=valid_field,
            expr=expr,
            doc=doc,
            view=view,
            enum=enum,
            value_type=value_type,
            count_fn=count_fn,
            key_fn=key_fn,
            value_fn=value_fn,
            capsule=capsule,
            capsule_type=capsule_type,
            error=error,
            error_message=error_message,
            py_type=py_type,
            getter_status=getter_status,
            getter_error=getter_error,
            getter_error_message=getter_error_message,
        )

    elif cmd == "warning":
        _warn_schema()
        if len(args) < 2:
            print(
                "error: 'warning' requires an object name.",
                file=sys.stderr,
            )
            sys.exit(1)
        from . import _warning

        object_name = args[1]
        module = None
        condition = ""
        message = ""
        category = "UserWarning"
        after = "__init__"
        stacklevel = 1
        view = ""

        remaining = args[2:]
        i = 0
        while i < len(remaining):
            tok = remaining[i]
            if tok in (
                "--module",
                "--condition",
                "--message",
                "--category",
                "--after",
                "--stacklevel",
                "--view",
            ):
                i += 1
                if i >= len(remaining):
                    print(f"error: {tok} requires a value", file=sys.stderr)
                    sys.exit(1)
                val = remaining[i]
                if tok == "--module":
                    module = val
                elif tok == "--condition":
                    condition = val
                elif tok == "--message":
                    message = val
                elif tok == "--category":
                    category = val
                elif tok == "--after":
                    after = val
                elif tok == "--view":
                    view = val
                else:
                    if not val.isdigit():
                        print(
                            "error: --stacklevel requires a positive integer",
                            file=sys.stderr,
                        )
                        sys.exit(1)
                    stacklevel = int(val)
                i += 1
            else:
                print(f"error: unexpected argument '{tok}'", file=sys.stderr)
                sys.exit(1)

        if not condition:
            print("error: --condition is required", file=sys.stderr)
            sys.exit(1)

        _warning.run(
            Path.cwd(),
            object_name,
            condition,
            message,
            module=module,
            category=category,
            after=after,
            stacklevel=stacklevel,
            view=view,
        )

    elif cmd == "error":
        _warn_schema()
        if len(args) < 2:
            print("error: 'error' requires an object name.", file=sys.stderr)
            sys.exit(1)
        from . import _error

        object_name = args[1]
        module = None
        category = ""
        message = ""
        view = ""

        remaining = args[2:]
        i = 0
        while i < len(remaining):
            tok = remaining[i]
            if tok in ("--module", "--category", "--message", "--view"):
                i += 1
                if i >= len(remaining):
                    print(f"error: {tok} requires a value", file=sys.stderr)
                    sys.exit(1)
                val = remaining[i]
                if tok == "--module":
                    module = val
                elif tok == "--category":
                    category = val
                elif tok == "--view":
                    view = val
                else:
                    message = val
                i += 1
            else:
                print(f"error: unexpected argument '{tok}'", file=sys.stderr)
                sys.exit(1)

        if not category:
            print("error: --category is required", file=sys.stderr)
            sys.exit(1)

        _error.run(
            Path.cwd(),
            object_name,
            category,
            message,
            module=module,
            view=view,
        )

    elif cmd == "function":
        _warn_schema()
        from ._cli_function import run as _cmd_function

        _cmd_function(args[1:])

    elif cmd == "add":
        _warn_schema()
        from . import _add
        from ._cli_parse import parse_state_flag

        component = None
        force = False
        state_vars: list[tuple[str, str, str]] = []
        flags: list[str] = []
        remaining = args[1:]
        i = 0
        while i < len(remaining):
            tok = remaining[i]
            if tok == "--object":
                i += 1
                if i >= len(remaining):
                    print("error: --object requires a name", file=sys.stderr)
                    sys.exit(1)
                component = remaining[i]
                i += 1
            elif tok in ("--force", "-f"):
                force = True
                i += 1
            elif tok in ("--state", "--param"):
                var, i = parse_state_flag(remaining, i)
                state_vars.append(var)
                flags.append(tok)
            else:
                print(f"error: unexpected argument '{tok}'", file=sys.stderr)
                sys.exit(1)

        if not state_vars:
            print(
                "error: 'add' requires at least one --state or --param flag.",
                file=sys.stderr,
            )
            sys.exit(1)

        _add.run(Path.cwd(), component, state_vars, force=force, flags=flags)

    elif cmd == "perf":
        _no_arguments(cmd, args[1:])
        from . import _perf

        _perf.run(Path.cwd())

    elif cmd == "script":
        _no_arguments(cmd, args[1:])
        from . import _script

        _script.run(Path.cwd())

    elif cmd == "manifest":
        # gh-2440: the merged manifest for a tool that is not Python, through
        # the one public reader, so the CLI and the API cannot disagree.
        # `--json` is required rather than implied, so another format can
        # be added later without changing what a bare `manifest` prints.
        import json

        from . import load_manifest

        for a in args[1:]:
            if a != "--json":
                _refuse_argument(cmd, a)
        if "--json" not in args[1:]:
            print(
                "error: 'manifest' requires --json; "
                "see 'just-makeit manifest --help'.",
                file=sys.stderr,
            )
            sys.exit(2)
        try:
            cfg = load_manifest(Path.cwd())
        except FileNotFoundError as exc:
            print(f"error: {exc}.", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(cfg, indent=2, default=_json_toml_value))

    elif cmd == "adopt":
        # gh-1448. `--check` reads; without it, adopt WRITES -- but only for
        # targets named on this command line (objects, `--module`, `--all`).
        # A command whose subject is files a downstream has hand-edited does
        # not default to "everything".
        from . import _adopt
        from . import _config as _C
        from . import _undo

        _usage = (
            "Usage: just-makeit adopt --check [--module <id> | --all]\n"
            "       just-makeit adopt <obj>... | --module <id> | --all\n"
            "                   [--accept <unit>]... [--accept-additions]\n"
            "       just-makeit adopt --packaging [--check]"
            " [--accept <path>]..."
        )
        # gh-1569: the options this parser accepts are READ from the usage
        # text, and those followed by `<...>` take a value -- so an option
        # cannot be accepted without the usage naming it, and the two cannot
        # drift the way `--check --all` did (accepted, advertised nowhere).
        _flags = set(re.findall(r"--[a-z][a-z-]*", _usage))
        _valued = set(re.findall(r"(--[a-z][a-z-]*) <", _usage))
        _mod = None
        _accept: set = set()
        _objs: list = []
        _i = 1
        while _i < len(args):
            _a = args[_i]
            if _a in _valued:
                if _i + 1 >= len(args):
                    print(
                        f"error: {_a} requires a value.\n{_usage}",
                        file=sys.stderr,
                    )
                    sys.exit(2)
                if _a == "--module":
                    _mod = args[_i + 1]
                else:
                    _accept.add(args[_i + 1])
                _i += 2
                continue
            if _a.startswith("-") and _a not in _flags:
                print(
                    f"error: unknown option {_a}.\n{_usage}", file=sys.stderr
                )
                sys.exit(2)
            if not _a.startswith("-"):
                _objs.append(_a)
            _i += 1
        _root = Path.cwd()
        _cfg = _C.load(_root)
        # gh-1589: the packaging templates, a separate subject -- mixing it
        # with fragment targets would make one refusal stand for two.
        if "--packaging" in args:
            if (
                _objs
                or _mod
                or "--all" in args
                or "--accept-additions" in args
            ):
                print(
                    "error: --packaging takes no objects, --module, --all or"
                    f" --accept-additions.\n{_usage}",
                    file=sys.stderr,
                )
                sys.exit(2)
            _chk = "--check" in args
            print(
                "adopt --packaging"
                + (" --check" if _chk else "")
                + " — jm owns cmake/'s packaging templates where nothing"
                " is lost"
            )
            _code = _adopt.adopt_packaging(
                _root, _cfg, check=_chk, accept=frozenset(_accept)
            )
            # gh-1867: a template refused is reported in the exit status,
            # and the ones written beside it are kept.
            _undo.commit()
            sys.exit(_code)
        if _mod is not None and _mod not in _C.modules(_cfg):
            print(f"error: --module: no module '{_mod}'.", file=sys.stderr)
            sys.exit(2)
        if "--check" in args:
            # gh-1569: the survey is per module or whole-project; an object
            # named here was silently ignored and every object reported.
            if _objs:
                print(
                    "error: adopt --check takes --module or --all, not"
                    f" object names ({', '.join(_objs)}).\n{_usage}",
                    file=sys.stderr,
                )
                sys.exit(2)
            print('adopt --check — would `fragment = "generated"` be safe?')
            sys.exit(_adopt.report(_adopt.survey(_root, _cfg, only_mod=_mod)))
        if not (_objs or _mod or "--all" in args):
            print(
                "error: 'adopt' writes only for the objects you name.\n"
                f"{_usage}\n"
                "  `--check` first shows what each would do.",
                file=sys.stderr,
            )
            sys.exit(2)
        print('adopt — `fragment = "generated"` where it is safe')
        _code = _adopt.adopt(
            _root,
            _objs,
            only_mod=_mod,
            accept=frozenset(_accept),
            accept_additions="--accept-additions" in args,
        )
        # gh-1867: all or nothing per OBJECT. One that did not flip is
        # reported in the exit status; the ones that did keep their files.
        _undo.commit()
        sys.exit(_code)

    elif cmd == "record":
        from . import _recorddecl

        if len(args) < 3:
            print(
                "error: 'record' requires an object name and an element "
                "name.\n"
                "Usage: just-makeit record <obj> <Element> "
                "--type <scalar>\n"
                "   or: just-makeit record <obj> <RecordStruct> "
                "--field name:type [--field ...]",
                file=sys.stderr,
            )
            sys.exit(1)
        _rec_fields: list[dict] = []
        _rec_doc = ""
        _rec_type = ""
        _i = 3
        while _i < len(args):
            if args[_i] == "--field":
                _i += 1
                if _i >= len(args):
                    print("error: --field requires name:type", file=sys.stderr)
                    sys.exit(1)
                try:
                    _rec_fields.append(_recorddecl.parse_field(args[_i]))
                except ValueError as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    sys.exit(1)
            elif args[_i] == "--type":
                # gh-1404: the SCALAR kind. Refused beside --field in
                # `_recorddecl.run`, with the rest of the declaration's
                # rules, rather than here -- `jm apply` reaches those too.
                _i += 1
                if _i >= len(args):
                    print(
                        "error: --type requires a scalar C type",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                _rec_type = args[_i]
            elif args[_i] == "--doc":
                _i += 1
                if _i >= len(args):
                    print("error: --doc requires text", file=sys.stderr)
                    sys.exit(1)
                _rec_doc = args[_i]
            else:
                print(
                    f"error: unexpected argument '{args[_i]}'",
                    file=sys.stderr,
                )
                sys.exit(1)
            _i += 1
        _recorddecl.run(
            Path.cwd(),
            args[1],
            args[2],
            _rec_fields,
            doc=_rec_doc,
            elem_type=_rec_type,
        )

    elif cmd == "status":
        from . import _status

        # Exit 1 when `_status.run` counts any finding (`_report.GATES`),
        # so CI can gate on it; 0 when it counts none.
        _args = args[1:]
        _allow: list[str] = []
        _as_json = "--json" in _args
        _show_diff = "--diff" in _args
        _check = "--check" in _args
        # gh-760: the one-off form of [project] strict_examples.
        _strict_examples = "--strict-examples" in _args
        # gh-1117: opt-in, because on a real multi-module project the list is
        # long and almost entirely correct.
        _shared_cores = "--shared-cores" in _args
        # gh-1394: a documentation report, not drift. Exits 0 whatever it
        # finds -- a ratchet here would fail a project on the day it declares
        # a property it has not documented yet, which is the normal order of
        # work.
        if "--docs" in _args:
            from . import _config as _C
            from . import _docgaps

            _root = Path.cwd()
            _cfg = _C.load(_root)
            if not _cfg:
                print(
                    f"error: no {_C.FILENAME} found in {_root}.",
                    file=sys.stderr,
                )
                sys.exit(1)
            print(_docgaps.report(_docgaps.gaps(_root, _cfg)))
            return
        _i = 0
        while _i < len(_args):
            if _args[_i] == "--allow":
                _i += 1
                if _i >= len(_args):
                    print("error: --allow requires a path", file=sys.stderr)
                    sys.exit(1)
                _allow.append(_args[_i])
            elif _args[_i] not in (
                "--json",
                "--diff",
                "--check",
                "--strict-examples",
                "--shared-cores",
            ):
                # gh-2434: ignored, so `--chek` ran a plain status.
                _refuse_argument(cmd, _args[_i])
            _i += 1
        sys.exit(
            min(
                _status.run(
                    Path.cwd(),
                    allow=tuple(_allow),
                    as_json=_as_json,
                    show_diff=_show_diff,
                    check=_check,
                    strict_examples=_strict_examples,
                    shared_cores=_shared_cores,
                ),
                1,
            )
        )

    elif cmd == "config":
        from . import _config as C

        root = Path.cwd()
        cfg = C.load(root)
        if not cfg:
            print(
                f"error: no {C.FILENAME} found in {root}.",
                file=sys.stderr,
            )
            sys.exit(1)

        if len(args) == 1:
            proj = cfg.get("project", {})
            print(f"project:  {proj.get('name', '?')}")
            print(f"version:  {proj.get('version', '0.1.0')}")
            for comp in C.components(cfg):
                print(f"\n{comp}:")
                for s in cfg[comp].get("state", []):
                    print(f"  {s['name']}:  {s['type']} = {s['default']}")
        elif len(args) == 3:
            key, value = args[1], args[2]
            if key == "version":
                # gh-2069: the author declares the version, so every copy
                # follows -- the generated ones `_projversion` owns, and the
                # app `apply` re-renders (a PEP 723 script carries it).
                # Reported by the bytes each write leaves, as `apply` does.
                from . import _apply, _app, _projversion
                from . import _report

                before = _apply._tree_digests(root)
                cfg.setdefault("project", {})["version"] = value
                C.save(root, cfg)
                written, unwritable = _projversion.sync(root, cfg)
                app_written = _app.replay(root, cfg)
                print(f"version = {value!r}")
                for verb, rel in _apply._changed_report(
                    root, before, [C.FILENAME, *written, *app_written]
                ):
                    print(f"  {verb:<6}  {rel}")
                for msg in unwritable:
                    _report.warn(msg, gates=_report.gates_on("VERSION"))
            else:
                print(f"error: unknown config key '{key}'", file=sys.stderr)
                sys.exit(1)
        else:
            print(
                "Usage: just-makeit config [key value]\nSupported keys: version",
                file=sys.stderr,
            )
            sys.exit(1)

    elif cmd == "bench":
        from . import _bench

        rest = args[1:]
        tag: str | None = None
        do_c = True
        do_python = True
        comps: list[str] = []
        bench_check = False
        bench_threshold = 0.10
        bench_baseline: str | None = None
        bench_json = False
        bench_allow: list[str] = []
        bench_timeout: float | None = None
        bench_files: list[str] = []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--tag" and i + 1 < len(rest):
                tag = rest[i + 1]
                i += 2
            elif a == "--c-only":
                do_python = False
                i += 1
            elif a == "--python-only":
                do_c = False
                i += 1
            elif a == "--check":
                bench_check = True
                i += 1
            elif a == "--json":
                bench_json = True
                i += 1
            elif a == "--threshold" and i + 1 < len(rest):
                try:
                    bench_threshold = float(rest[i + 1])
                except ValueError:
                    print(
                        "error: --threshold requires a number "
                        "(e.g. 0.10 for 10%)",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                i += 2
            elif a == "--baseline" and i + 1 < len(rest):
                bench_baseline = rest[i + 1]
                i += 2
            elif a == "--allow" and i + 1 < len(rest):
                bench_allow.append(rest[i + 1])
                i += 2
            elif a == "--timeout" and i + 1 < len(rest):
                # Parsed to a number here, checked (negative, NaN) by the one
                # reader of the budget, `C.bench_timeout`, which also reads
                # the manifest key -- so both spellings refuse alike.
                try:
                    bench_timeout = float(rest[i + 1])
                except ValueError:
                    print(
                        "error: --timeout requires a number of seconds "
                        "(0 = no limit)",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                i += 2
            elif a.startswith("-"):
                # gh-2434: taken for a component name, after the build.
                _refuse_argument(cmd, a)
            elif a.endswith(".py"):
                # The file filter (just-makeit#3047): a component is never a
                # .py path, so the suffix names the Python side.
                bench_files.append(a)
                i += 1
            else:
                comps.append(a)
                i += 1
        _bench.run(
            Path.cwd(),
            components=comps or None,
            tag=tag,
            do_c=do_c,
            do_python=do_python,
            check=bench_check,
            threshold=bench_threshold,
            baseline=bench_baseline,
            as_json=bench_json,
            allow=tuple(bench_allow),
            timeout=bench_timeout,
            files=bench_files or None,
        )

    elif cmd == "bind":
        from . import _bind

        rest = args[1:]
        check = False
        comp: str | None = None
        for a in rest:
            if a == "--check":
                check = True
            elif a.startswith("-"):
                print(f"error: unknown flag for bind: {a}", file=sys.stderr)
                sys.exit(1)
            else:
                if comp is not None:
                    print(
                        "error: bind takes one component name", file=sys.stderr
                    )
                    sys.exit(1)
                comp = a
        if comp is None:
            print(
                "Usage: just-makeit bind <component> [--check]",
                file=sys.stderr,
            )
            sys.exit(1)
        if check:
            code = _bind.check(Path.cwd(), comp)
            if code:
                sys.exit(code)
        else:
            _bind.run(Path.cwd(), comp)

    elif cmd == "build":
        from . import _build

        # gh-2434: one optional wheel directory. An option, or a second
        # path, was taken for it (or ignored) and the build ran anyway.
        for extra in [a for a in args[1:] if a.startswith("-")] + args[2:]:
            _refuse_argument(cmd, extra)
        _build.cmd_build(args[1:])

    elif cmd == "test":
        from . import _build

        _build.cmd_test(args[1:])

    elif cmd == "dry-run":
        _no_arguments(cmd, args[1:])
        from . import _build

        _build.cmd_dry_run()

    elif cmd == "install-deps":
        from . import _scripts

        sys.argv = [sys.argv[0]] + args[1:]
        _scripts.install_deps()

    elif cmd == "app":
        _warn_schema()
        from . import _app

        from . import _types as _T

        target = "c"
        name: str | None = None
        object_: str | None = None
        function_: str | None = None
        app_module: str | None = None
        argc_argv = False
        app_flags: list[dict] = []
        app_commands: list[dict] = []

        def _parse_command(spec: str) -> dict:
            # name[:help]
            n, _, h = spec.partition(":")
            return {"name": n, "help": h}

        def _parse_flag(spec: str) -> dict:
            # name:type[:default[:help]] — `:` may appear in help, so split 3x.
            parts = spec.split(":", 3)
            if len(parts) < 2:
                print(
                    f"error: --flag '{spec}' must be name:type[:default[:help]]",
                    file=sys.stderr,
                )
                sys.exit(1)
            fname, ftype = parts[0], parts[1]
            if ftype not in _T._CTYPE_META:
                print(
                    f"error: --flag type '{ftype}' is not a supported scalar "
                    f"type.\nSupported: {', '.join(sorted(_T._CTYPE_META))}",
                    file=sys.stderr,
                )
                sys.exit(1)
            return {
                "name": fname,
                "type": ftype,
                "default": parts[2] if len(parts) >= 3 else "",
                "help": parts[3] if len(parts) >= 4 else "",
            }

        i = 1
        while i < len(args):
            tok = args[i]
            if tok in ("--target", "-t") and i + 1 < len(args):
                i += 1
                target = args[i]
            elif tok.startswith("--target="):
                target = tok[len("--target=") :]
            elif tok == "--object" and i + 1 < len(args):
                i += 1
                object_ = args[i]
            elif tok.startswith("--object="):
                object_ = tok[len("--object=") :]
            elif tok == "--function" and i + 1 < len(args):
                i += 1
                function_ = args[i]
            elif tok.startswith("--function="):
                function_ = tok[len("--function=") :]
            elif tok == "--module" and i + 1 < len(args):
                i += 1
                app_module = args[i]
            elif tok.startswith("--module="):
                app_module = tok[len("--module=") :]
            elif tok == "--name" and i + 1 < len(args):
                i += 1
                name = args[i]
            elif tok.startswith("--name="):
                name = tok[len("--name=") :]
            elif tok == "--flag" and i + 1 < len(args):
                i += 1
                app_flags.append(_parse_flag(args[i]))
            elif tok.startswith("--flag="):
                app_flags.append(_parse_flag(tok[len("--flag=") :]))
            elif tok == "--command" and i + 1 < len(args):
                i += 1
                app_commands.append(_parse_command(args[i]))
            elif tok.startswith("--command="):
                app_commands.append(_parse_command(tok[len("--command=") :]))
            elif tok == "--argc-argv":
                argc_argv = True
            else:
                # gh-2434: skipped, it scaffolded the app anyway.
                _refuse_argument(cmd, tok)
            i += 1
        _app.run(
            Path.cwd(),
            target=target,
            name=name,
            object_=object_,
            function_=function_,
            module=app_module,
            flags=app_flags,
            commands=app_commands,
            argc_argv=argc_argv,
        )

    elif cmd == "example":
        from . import _example

        _example.run(args[1] if len(args) > 1 else None)

    elif cmd == "upgrade":
        _no_arguments(cmd, args[1:])
        from . import _upgrade

        _upgrade.run(Path.cwd())

    elif cmd == "split-objects":
        _no_arguments(cmd, args[1:])
        _warn_schema()
        from . import _split_objects

        _split_objects.run(Path.cwd())

    elif cmd == "migrate-to-fragments":
        _no_arguments(cmd, args[1:])
        _warn_schema()
        from . import _migrate

        _migrate.run(Path.cwd())

    elif cmd == "apply":
        _warn_schema()
        from . import _apply

        only: str | None = None
        positional: list[str] = []
        renumber: set[str] = set()
        rest = iter(args[1:])
        for a in rest:
            if a.startswith("--only="):
                only = a[len("--only=") :]
            elif a.startswith("--renumber="):
                renumber.add(a[len("--renumber=") :])
            elif a == "--renumber":
                name = next(rest, None)
                if not name or name.startswith("-"):
                    print(
                        "error: --renumber requires an [[enum]] name.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                renumber.add(name)
            elif a == "--only":
                print(
                    "error: --only requires a value (--only=NAME).",
                    file=sys.stderr,
                )
                sys.exit(1)
            else:
                positional.append(a)
        if len(positional) > 1:
            print(
                "error: 'apply' takes at most one fragment path.",
                file=sys.stderr,
            )
            sys.exit(1)
        fragment = Path(positional[0]) if positional else None
        _apply.run(
            Path.cwd(),
            fragment=fragment,
            only=only,
            renumber=frozenset(renumber),
        )

    elif cmd == "regenerate":
        _warn_schema()
        from . import _regenerate

        force = False
        discard = False
        names: list[str] = []
        for a in args[1:]:
            if a == "--force":
                force = True
            elif a == "--discard":
                discard = True
            else:
                names.append(a)
        if len(names) != 1:
            print(
                "error: 'regenerate' takes exactly one component name.\n"
                "Usage: just-makeit regenerate <component> "
                "[--force] [--discard]",
                file=sys.stderr,
            )
            sys.exit(1)
        _regenerate.run(Path.cwd(), names[0], force=force, discard=discard)

    elif cmd == "ci":
        from . import _ci

        provider = "github"
        force = False
        i = 1
        while i < len(args):
            a = args[i]
            if a == "--provider":
                i += 1
                if i >= len(args):
                    print(
                        "error: --provider requires a value "
                        "(github, woodpecker).",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                provider = args[i]
            elif a == "--force":
                force = True
            else:
                print(f"error: unexpected argument '{a}'", file=sys.stderr)
                sys.exit(1)
            i += 1
        _ci.run(Path.cwd(), provider=provider, force=force)

    elif cmd == "version":
        _no_arguments(cmd, args[1:])
        from . import __version__

        print(__version__)

    else:
        print(f"just-makeit: unknown command '{cmd}'", file=sys.stderr)
        print("Run 'just-makeit help' for usage.", file=sys.stderr)
        sys.exit(1)

    # gh-265: optional house-style pass over the generated C. No-op unless the
    # manifest opts in via [project] c_style. Every command that changes the
    # project in cwd is swept (`COMMANDS`, gh-2057); `new` formats its own
    # freshly created tree (its root is a subdir, not cwd) in _new.run, and
    # query/build commands leave the tree alone.
    if cmd in _C_EMITTING_COMMANDS:
        from . import _cfmt
        from . import _config as C
        from . import _pyfmt

        root = Path.cwd()
        if (root / C.FILENAME).exists():
            _cfg = C.load(root)
            _cfmt.format_project(root, _cfg)
            # gh-746: every command that regenerates the binding also
            # regenerates the stub beside it, so the two passes share a
            # trigger set rather than drifting apart.
            _pyfmt.format_project(root, _cfg)


# ── What each command does to the project tree (gh-2057) ──────────────────────
#
# One classification of every command `_main` dispatches, held complete
# against the dispatch by `tests/test_gh2057_verb_leaves_what_apply_writes.py`
# (an unclassified command fails it). Everything that asks "which commands
# change the tree" reads this table: the post-command format pass below,
# `_project_changed_by` (whose answer `main` records, to put back if the
# command fails: gh-1867), and that gate, which requires every MUTATING
# command to leave the tree `jm apply` would write -- or, failing, the tree
# it found. A second, hand-kept list of the same answer had already lost
# `record` and `app`.

#: Writes a NEW project, in a subdirectory of the working directory. Not
#: swept by the format pass, whose root is the working directory: `_new.run`
#: formats its own tree. One that fails leaves no project behind: `main`
#: guards it, and the command names its root to `_undo.creating` (gh-2111).
CREATES = "creates"

#: Changes the project in the working directory. After one, the tree is the
#: one `jm apply` would write -- `status --check` exits 0 and `apply` changes
#: nothing -- and the format pass runs over it. One that fails leaves the
#: tree it found (`_undo`, gh-1867). A read-only MODE of one
#: (`adopt --check`, `bind --check`, a bare `config`) does not change what
#: the command is.
MUTATING = "mutating"

#: Reads the project and writes nothing.
READ_ONLY = "read-only"

#: Builds, tests, benchmarks or installs: writes build output, a scratch
#: project or an environment, never a file `apply` owns.
BUILD = "build"

COMMANDS: "dict[str, str]" = {
    "new": CREATES,
    "adopt": MUTATING,
    "add": MUTATING,
    "app": MUTATING,
    "apply": MUTATING,
    "bind": MUTATING,
    "ci": MUTATING,
    "config": MUTATING,
    "error": MUTATING,
    "function": MUTATING,
    "method": MUTATING,
    "migrate-to-fragments": MUTATING,
    "module": MUTATING,
    "object": MUTATING,
    "perf": MUTATING,
    "property": MUTATING,
    "record": MUTATING,
    "regenerate": MUTATING,
    "remove": MUTATING,
    "split-objects": MUTATING,
    "upgrade": MUTATING,
    "view": MUTATING,
    "warning": MUTATING,
    "dry-run": READ_ONLY,
    "manifest": READ_ONLY,
    "script": READ_ONLY,
    "status": READ_ONLY,
    "version": READ_ONLY,
    "bench": BUILD,
    "build": BUILD,
    "example": BUILD,
    "install-deps": BUILD,
    "test": BUILD,
}

# The commands the optional house-style pass sweeps (gh-265): every one that
# changes the project in the working directory. Derived, never listed. The
# pass is a no-op unless the project opts in, and idempotent when it does, so
# running it after a command that wrote no C costs a manifest read; skipping
# it after one that did leaves the glue in jm's style while `apply` writes the
# project's, which `status --check` then reports. `adopt` never reaches the
# pass -- it ends in `sys.exit` -- and does not need it: it hands a fragment
# to `apply`, which formats what it writes (gh-917), and its packaging
# templates are not C.
_C_EMITTING_COMMANDS = frozenset(
    cmd for cmd, kind in COMMANDS.items() if kind == MUTATING
)
