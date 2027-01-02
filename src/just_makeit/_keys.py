"""Recognise the keys a manifest table may carry, and say so when it does not.

jm tolerates an unknown key on a manifest table by design: gh-257 made
:func:`_config._dump` round-trip a key it did not itself emit, and gh-2045
made it write every key a table holds, so a hand-authored manifest survives
``save()`` -> ``load()`` instead of being silently rewritten. That tolerance
is deliberate and stays.

What was missing is that the tolerance was also **silent**. A key that belongs
to a different kind of table — ``check_return``, which ``jm function`` reads
and ``jm method`` does not — is accepted, preserved, and never acted on. The
author writes the intent down in a plausible spelling, jm says nothing, exits
0, and generates a binding that does not do it (gh-816). Both reported cases
were someone reaching for the right idea with the wrong key, so naming the kind
the key *is* valid for is most of the value here.

This module is the recognised-key registry plus the check that reads it. It
deliberately does **not** raise: an unknown key has always been accepted, and
turning that into an error would break every manifest already relying on it.

Scope
-----
Only the tables whose key sets can be stated with confidence are checked,
each against its entry in :data:`KIND_KEYS`, by :func:`unknown_keys`:

- the top-level ``[[enum]]`` rows (gh-2606);
- each object, and its state, init-param, init-group, array-arg
  (gh-2008), property, record and record-field (gh-1405), method and
  method-param, and extra-method (gh-1997) rows;
- each object's view rows (gh-2713), with the view's own init-params,
  properties, methods and method params (gh-2709);
- module-level functions and their params;
- the ``kind``-bearing modules -- handle, capsule and composer -- with
  their own method, argument, getter, factory and property rows and the
  composer's sub-tables (gh-1114, gh-1236).

What stays unchecked has no stated key set: an object module's own table
(only its dropped ``depends_on`` is reported, gh-1432), the warning rows of
an object or a view, and the reserved sections other than ``[[enum]]``
(``[project]``, ``[app]``, ``[codec.X]``, ``[[group]]``, ...). A false warning on a valid key is worse than the
silence this replaces: it trains the reader to ignore the channel, so a
table gains a vocabulary only once its readers say what it is.
"""

from __future__ import annotations

from . import _report

# --- object tables ---------------------------------------------------------

#: Keys valid directly on a ``[<component>]`` table.
OBJECT_KEYS = frozenset(
    {
        "arg_type",
        "return_type",
        "class_name",
        "doc",
        "mutable",
        "no_state",
        "no_step",
        "no_reset",
        "opaque_state",
        # gh-1311: the core is entirely `static inline` in the
        # header, so there is no `_core.c` to scaffold and the CMake
        # core library is INTERFACE rather than OBJECT.
        "header_only",
        # gh-1310: a header_only core whose definitions come from one
        # hand-written family macro -- see `_config.CoreFamily`.
        "core_macro",
        "core_args",
        "core_header",
        # gh-1448: who owns the per-object binding fragment's CONTENT.
        # "sacred" (the default, and what an absent key means) is
        # today: created once, only ever gaining missing members.
        # "generated" makes it jm's, rendered whole on every apply
        # and drift-gated -- what `<comp>_ext.c` already is for a
        # standalone object, which is the asymmetry this ends.
        "fragment",
        "process_global",
        # gh-2316: the object has no Python benchmark; the C one stays.
        "no_python_bench",
        "serializable",
        # gh-2470: the status -> exception rows of the serializable
        # `set_state`, named for that member as `create_error` is for
        # `create()`. Refused at load without `serializable`.
        "set_state_status_errors",
        # gh-3073: a `nogil` method refuses a second concurrent call on the
        # same object instead of running its kernel twice at once.
        "exclusive",
        "streamable",
        "stream_block_default",
        # gh-3172: a second method behind a keyword; no `count` / `on_block`.
        "stream_flag",
        "stream_hooks",
        # ...and the docstring `stream()` shows.
        "stream_doc",
        "async_stream",
        "step_delegates_to_steps",
        "array_args",
        "create_fn",
        "create_error",
        "create_error_message",
        # gh-2552: the constructor takes a trailing `const char **why` and a
        # refusal raises the sentence -- the composer's `create_why` below,
        # on an object. A view states its own, as its `create_fn` is its own.
        "create_why",
        # gh-3204: the constructor runs with the GIL released.
        "create_nogil",
        # gh-3208: a refused create()'s OSError carries `errno`, and the path
        # param named here as its filename.
        "create_errno",
        "create_filename",
        "init_post_parse",
        "depends_on",
        "extra_link_libs",
        "extra_include_dirs",
        # `jm apply --fragment` routes an object into a module with this
        # (`_apply.py`'s module_directives): the fragment cannot edit the
        # manifest's `[module.X] objects` list itself.
        "module",
        # The four lifecycle bodies a manifest may supply, each with its
        # `_file` companion — the pairs `_config.impl_key_errors`
        # enforces mutual exclusion over.
        "impl",
        "impl_file",
        "create_impl",
        "create_impl_file",
        "reset_impl",
        "reset_impl_file",
        "destroy_impl",
        "destroy_impl_file",
        "replace",
        # Sub-tables. They arrive as ordinary keys of the component dict, so
        # omitting them here would warn on every object that declares one.
        "state",
        "methods",
        "properties",
        # gh-1405: `[[<obj>.records]]` -- a record struct named ONCE and
        # referenced by both directions, so a method that writes rows and one
        # that reads them cannot describe different bytes.
        "records",
        "init_params",
        # gh-999: `[[<obj>.init_groups]]` — one row instantiates a `[[group]]`
        # under a prefix, so a struct member repeated N times costs one row
        # instead of N copies of its param list.
        "init_groups",
        "views",
        "warnings",
        "destroy",
        # gh-1997: `[[<obj>.extra_methods]]` -- a row for a method whose C
        # the author writes in the object's `_extra.c`; gh-1190's composer
        # key, for an ordinary object.
        "extra_methods",
    }
)

#: Keys valid on a ``[[<component>.views]]`` row (gh-504): a second Python
#: class over the object's C core. Exactly the keys jm's readers take off a
#: view row -- ``_view.run`` writes them, ``_config``'s ``view_*`` helpers
#: and ``_apply``'s replay read them -- and
#: ``tests/test_gh2713_view_row_keys.py`` derives that set from the source
#: and holds the two equal in both directions. Before gh-2713 the row was
#: walked by nothing, so a misspelt ``exclude_propertys`` was accepted, kept,
#: and excluded nothing, in silence.
VIEW_KEYS = frozenset(
    {
        "class_name",
        "doc",
        # gh-2516: the object module the class lives in, when not its
        # parent's (`_config.view_module`).
        "module",
        "create_fn",
        # gh-2681: the object of the view's module whose core declares and
        # defines `create_fn` (`_config.view_create_core`).
        "create_core",
        # gh-580: the view's own create()-failure translation, inheriting
        # the parent's per key when absent.
        "create_error",
        "create_error_message",
        # gh-2552: `create_fn` takes a trailing `const char **why`.
        "create_why",
        # gh-3204: `create_fn` runs with the GIL released.
        "create_nogil",
        # gh-3208: inherited with the parent's `create_error`.
        "create_errno",
        "create_filename",
        # gh-2401: the view's own `tp_init` snippet; inherited from the
        # parent only while the view inherits its `init_params`
        # (`_config.view_init_post_parse`).
        "init_post_parse",
        "exclude_properties",
        "exclude_methods",
        # Sub-tables: the view's own constructor shape (falling back to the
        # parent's), the properties and methods it adds or overrides, and its
        # post-construction warnings (gh-509).
        "init_params",
        "properties",
        "methods",
        "warnings",
    }
)

#: Keys valid on a ``[[<component>.init_groups]]`` row (gh-999). Two, because
#: a group instantiation says only WHICH group and under WHAT prefix — every
#: other property of the params it produces belongs to the group's own field
#: declarations, where it is written once.
INIT_GROUP_KEYS = frozenset({"group", "prefix"})

#: Keys valid on a top-level ``[[group]]`` table (gh-999).
GROUP_KEYS = frozenset({"name", "fields"})

#: Keys valid on a ``[[<component>.array_args]]`` row (gh-2008): a
#: ``--array-arg name:dtype`` constructor array. Exactly the keys
#: :func:`_config.array_args` reads -- the name, and the element type spelled
#: ``type`` or ``dtype`` -- and ``tests/test_gh2008_array_args_keys.py``
#: holds the two equal in both directions.
#:
#: Closed on purpose. A row is the older spelling of a constructor array, and
#: every key a constructor array has grown since -- gh-2004's ``rank`` /
#: ``elements_per_sample``, gh-1756's ``str_hint`` -- is read on an
#: ``[[<component>.init_params]]`` row instead, which is where :data:`HINTS`
#: sends an author who writes a shape key here. Before this the rows were
#: walked by nothing, so such a key was accepted, kept, and did nothing.
ARRAY_ARG_KEYS = frozenset({"name", "type", "dtype"})


#: Keys valid on a ``[[<component>.state]]`` entry. ``opaque`` (struct field
#: with no generated accessors), ``no_ctor`` (field, but not a constructor
#: parameter) and ``controllable`` (per-call ``steps()`` override) are the
#: three flags that change what the field becomes rather than what it is.
STATE_KEYS = frozenset(
    {
        "name",
        "type",
        "default",
        "doc",
        "opaque",
        "no_ctor",
        "controllable",
        # gh-1761: an array field's `set_<name>` converts through gh-1700's
        # converter, and this opts it in to refusing a `str` with the hint
        # appended (gh-1824) -- the gh-1756 key, on the row that declares
        # the setter.
        "str_hint",
    }
)

#: Every key valid on an init-param, **in the order `_dump` writes them**,
#: paired with whether the value is a TOML boolean. The writer reads the
#: order; the type it writes is the value's own (gh-2045).
#:
#: Mirrors the fields :func:`_config.init_param_tuple_to_dict` persists and
#: :func:`_config._project_init_params` reads back — the pair that defines the
#: constructor's shape.
#:
#: gh-838: the order and the bool flag live here, with the names, rather than
#: in a second list beside the serializer. This registry already said `capsule`
#: and `header` were valid keys while `_config._dump` had no branch writing
#: them — so jm's own validator accepted a key the writer then dropped, and a
#: capsule init-param came back as a scalar of an unknown C type. A separate
#: ordered copy next to the emitter would have re-created exactly that gap one
#: key later, which is the shape of the bug it was added to fix.
INIT_PARAM_FIELDS: tuple[tuple[str, bool], ...] = (
    ("name", False),
    ("type", False),
    ("default", False),
    ("default_raw", False),
    ("real_type", False),
    ("real_create_fn", False),
    ("optional", True),
    ("create_fn", False),
    ("required", True),
    ("doc", False),
    ("capsule", False),
    ("header", False),
    # gh-900: pass this array's length as a NAMED scalar argument
    # placed immediately before its data pointer, rather than as the
    # trailing `<name>_len` jm emits by default.
    #
    # gh-1097: a LIST names a 2-D array's two extents instead
    # (`derived = ["ny", "nx"]`), which jm otherwise declares as
    # `<name>_dim0`/`<name>_dim1`. The value is polymorphic by design and the
    # writers branch on its type, not on the key — a second key would have
    # made "which one wins" a question with no good answer.
    ("derived", False),
    # gh-1096: the C type this parameter is DECLARED with, when that is a
    # typedef jm has no vocabulary for — an enum typedef, in every case seen
    # so far. jm still passes an int and C converts at the call, so this
    # changes the injected declaration and nothing else. Restricted to
    # integer-rendered params for that reason; see `_state._ctor_c_type`.
    ("c_type", False),
    # gh-1105: a value jm may use when it needs to CONSTRUCT one of these for
    # a generated smoke test or doctest. Not a default — the parameter stays
    # required and the Python signature is unchanged. It exists because a
    # validating constructor rejects the type's zero, which is the only value
    # jm can invent, so `_unseedable_required` suppressed the construction and
    # the whole generated suite skipped.
    ("example_value", False),
    # gh-1224: `object = "<comp>"` / `"<comp>.<Class>"` -- this parameter is
    # an instance of another generated class. It RESOLVES to `type`,
    # `capsule` and `header` (see `_config.resolve_object_ref`), so it is
    # sugar over the shipped capsule path rather than a new param kind; what
    # it adds is a checked declaration and a `.pyi` naming the real class.
    ("object", False),
    # gh-1756: opts an array param in to refusing a str (gh-1824), and is
    # appended to that refusal, naming what to pass instead
    # (`_coerce.str_hint`).
    ("str_hint", False),
    # gh-2004: gh-805 §C's two array-shape keys, on a constructor array as
    # on a method's. `rank` is the opt-in `PyArray_NDIM` guard -- without
    # it a 2-D array handed to a 1-D `create()` contract flattens through
    # `PyArray_SIZE` -- and `elements_per_sample` divides the `<name>_len`
    # passed to `create()` into the samples the C counts. Each is read by
    # one reader (`_coerce.array_rank`, `_coerce.elements_per_sample`), and
    # `_coerce.shape_key_errors` refuses one no array path could honour.
    ("rank", False),
    ("elements_per_sample", False),
)

#: The same set, unordered, for key validation. Derived so it cannot disagree.
INIT_PARAM_KEYS = frozenset(key for key, _is_bool in INIT_PARAM_FIELDS)

#: gh-805 §C's array-shape keys, in the order a refusal names them -- valid
#: on a method's, a module function's and (gh-2004) an init-param's array.
#: Their values are integers, which `_config._dump` writes as integers
#: (gh-2004, gh-2045), the init-param tuple carries them at their
#: `INIT_PARAM_FIELDS` index (`_coerce._INIT_PARAM_SLOT`), and
#: `_coerce.shape_key_errors` refuses one nothing would read.
SHAPE_KEYS = ("rank", "elements_per_sample")

#: Keys valid on a ``[[<component>.methods]]`` entry.
#:
#: The union of what the manifest's consumers handle: the keys
#: ``_apply._replay_method`` forwards into ``_method.run`` (held to this set
#: by ``tests/test_gh663_apply_threads_method_keys.py``), and the flags
#: ``_script`` re-emits. That is the consumer contract — a key outside it
#: reaches no renderer. (``_config._dump`` writes every key, gh-2045.)
METHOD_KEYS = frozenset(
    {
        "name",
        "doc",
        "arg_type",
        "return_type",
        # gh-805 §A2: bind a C symbol that is not `<comp>_<name>`.
        "fn",
        # call shape
        "params",
        "extra_args",
        "varargs",
        "pass_capacity",
        # gh-805 §D: trust `max_out` as a true bound; drop the
        # `max(max_out, n)` clamp without changing the kernel signature.
        "exact_max_out",
        # gh-2230: an `out=` smaller than `max_out()` is accepted, for a
        # backpressure kernel that clamps and reports what it took.
        "short_out",
        "count_default",
        "count_name",
        # gh-2233: a void-input variable_output method takes NO count: its
        # result is sized by the object alone, through `max_out(state)`.
        "no_count",
        "batch",
        "nogil",
        # result shape
        "variable_output",
        "multi_output",
        # gh-2115: a variable_output result that is a matrix, not a vector.
        "out_cols",
        "out_type",
        "out_divisor",
        "max_out",
        # gh-2680: the C capacity function, when it is not the derived
        # `<fn>_max_out` (`_config.method_max_out_symbol`).
        "max_out_fn",
        # gh-3171: the params `<fn>_max_out` is given besides the count, for
        # an output whose length depends on them (`_outbuf.max_out_params`).
        "max_out_args",
        "max_results",
        "result_fields",
        "single",
        "record_name",
        "record_module",
        "record_doc",
        "record_dtype",
        # gh-2204: a list-of-records kernel that stops at a full buffer
        # says how much input it took; the binding re-offers the rest.
        "consumed_fn",
        # gh-3175: false where its count is not one of input samples.
        "consumed_exact",
        # gh-1312: the method returns a BORROWED view -- a numpy array over
        # memory the C state owns, pinned to `self`. The kernel returns a
        # pointer instead of filling one, which is the shape a fixed-mapping
        # ring buffer needs and the only array shape jm had no method form
        # of. `borrow_count` names the param carrying the element count
        # (defaulted from the sole param); `borrow_writeable` opts out of the
        # read-only default. See docs/memory-ownership.md.
        "borrow",
        "borrow_count",
        "borrow_writeable",
        # gh-1418: WHY a borrow returned NULL. `status_fn` names the C
        # function that owns the precedence (called with the state and the
        # borrow's count, since "never satisfiable" is a property of both);
        # `status_errors` maps its answers to exceptions. Inert apart, so
        # `_borrow.why_not` refuses either alone. gh-2470: on a
        # `status_return` method the rows match the returned status itself.
        "status_fn",
        "status_errors",
        # gh-1426 A: this method RELEASES the named borrows. Its count
        # param then defaults to the outstanding borrow's count, and the
        # record is cleared. `release_count` names it when there is more
        # than one param, exactly as `borrow_count` does.
        "releases",
        "release_count",
        "py_return_type",
        "none_on_empty",
        # gh-1426 B: refuse a wrong-dtype / non-1-D / strided array INPUT
        # rather than casting, copying and flattening it silently. The
        # scalar path was the last array surface still converting.
        "strict",
        # error translation
        # gh-1159: on a `variable_output` method, an empty result is a
        # REFUSAL rather than an empty answer -- the sibling of
        # `none_on_empty`, which reads the same zero the opposite way.
        "error_on_empty",
        # gh-2012: a variable_output kernel's refusal VALUE, for one whose
        # zero is a real answer: `error_negative` over a signed
        # `count_type`, or an unsigned count's `error_sentinel` (C).
        "count_type",
        "error_sentinel",
        # gh-3207: a returned count below the array input's length is a
        # refusal (`fwrite`'s convention).
        "short_count",
        "status_return",
        "error_negative",
        "error",
        "error_message",
        # gh-3208: an OSError carries the call's `errno`, and the path param
        # of the constructor named here as its filename.
        "error_errno",
        "error_filename",
        # gh-3208: the C function asked for the sentence after a failure.
        "why_fn",
        # gh-2574: the kernel takes a trailing `const char **why`, and a
        # refusal raises the sentence it wrote.
        "why",
        # gh-2584: the kernel takes `int *status`, and a refused count's
        # cause picks a `status_errors` row.
        "status_out",
        # misc
        "manual_stub",
        "bench",
        "codec",
        "sink_fn",
        "impl",
        "impl_file",
        "replace",
    }
)

#: The keys on a method entry that describe its CALL SIGNATURE — everything a
#: caller or the generated binding can observe, as opposed to how it reads.
#:
#: Derived by subtraction so it cannot fall behind ``METHOD_KEYS``: a new key
#: is a signature key unless it is explicitly listed as prose or provenance
#: below. Getting that default backwards is what gh-1011 cost — a view method
#: silently kept its parent's ``arg_type`` because nothing compared the two.
#:
#: ``fn`` is deliberately NOT here. It names the C symbol rather than the
#: signature, and on a view override it is the *declaration* that a separate
#: symbol exists to carry a separate signature — so treating it as part of the
#: comparison would make every signature override differ from itself.
METHOD_NON_SIGNATURE_KEYS = frozenset(
    {
        "name",
        "doc",
        "fn",
        # prose about the result, not its shape
        "record_doc",
        # provenance: where the body came from, not what it looks like
        "impl",
        "impl_file",
        "replace",
        "bench",
    }
)

#: Keys whose value must match for two method entries to be the same call.
METHOD_SIGNATURE_KEYS = METHOD_KEYS - METHOD_NON_SIGNATURE_KEYS

#: The keys a ``batch = true`` method entry may carry: the ones its binding,
#: prototype, stub and benchmark read (gh-2261).
#:
#: A batch method is a 1:1-rate block transform, ``void
#: <stem>_<m>(state, const T *in, size_t n, R *out)``, and it is rendered
#: ahead of every other result shape. So any other shape key on its row --
#: a param, a capacity, a divisor, a status, a record, ``variable_output``
#: itself -- was stored and then read by nobody: five issues (gh-1991,
#: gh-2021, gh-2200, gh-2202, gh-2261) found one key each. This is the one
#: answer to all of them, an ALLOW-list, so a method key added later is
#: refused on a batch row until someone decides the batch binding reads it.
#: ``_method.batch_why_not`` asks it, from ``_method.run``, which both
#: ``jm method`` and ``apply``'s replay call; and
#: ``tests/test_gh2261_batch_keys.py`` requires every other key in
#: ``METHOD_KEYS`` to be refused there.
#:
#: ``strict`` reads the input block and ``count_default`` / ``count_name``
#: the count of an input-less one; the rest name or document the method.
BATCH_METHOD_KEYS = frozenset(
    {
        "name",
        "doc",
        "fn",
        "arg_type",
        "return_type",
        "batch",
        "nogil",
        "strict",
        "count_default",
        "count_name",
        "bench",
        "impl",
        "impl_file",
        "replace",
    }
)

#: Method keys that only some RESULT shapes read: each key, and the shapes
#: (`_method.result_shape`) whose binding reads it (gh-2202, gh-2250).
#:
#: ``none_on_empty`` answers ``None`` for an empty result, and only a
#: ``variable_output`` count and a borrow's ``NULL`` can be empty.
#: ``status_return`` reads the kernel's integer return as a status, and only
#: a fixed-output kernel returns one: a single record returns the record, a
#: list of records and a ``variable_output`` result their count, a borrow its
#: pointer. On any other shape each was stored and read by nobody, or (on a
#: fixed ``out_type`` / ``multi_output``) rendered a call that did not
#: compile. ``_method.shape_keys_why_not`` refuses the rest, from
#: ``_method.run``, which ``jm method`` and ``apply``'s replay both call; and
#: ``tests/test_gh2250_shape_bound_method_keys.py`` builds every pair this
#: accepts and refuses every other, over every shape it knows.
RESULT_SHAPE_KEYS: "dict[str, frozenset[str]]" = {
    "none_on_empty": frozenset({"variable_output", "borrow"}),
    "status_return": frozenset({"fixed"}),
}

#: Method keys that read one side of the INPUT: each key, and the input
#: `_method.method_input` must report for the binding to read it (gh-2313).
#:
#: ``strict`` refuses a wrong-dtype input ARRAY rather than converting it, so
#: it needs one: a block input or an array param. ``count_default`` and
#: ``count_name`` size and name the count the binding SYNTHESIZES for an
#: input-less ``variable_output`` or ``batch`` method, so they need that
#: count. On the other side each was stored and generated nothing.
INPUT_SIDE_KEYS: "dict[str, str]" = {
    "strict": "block",
    "count_default": "count",
    "count_name": "count",
}

#: Keys valid on a ``[[<component>.methods.params]]`` entry.
PARAM_KEYS = frozenset(
    {
        "name",
        "type",
        "default",
        "enum",
        "out",
        "mutable",
        "doc",
        "capsule",
        # gh-2327: the kernel keeps the capsule's pointer past the call, so
        # the binding keeps its owner alive (`_retain`).
        "retain",
        # gh-2360: `required = true` makes a capsule param mandatory -- the
        # binding refuses None and the stub drops `| None`. The constructor's
        # spelling of the same choice (gh-805 §H).
        "required",
        "header",
        # gh-805 §C: array shape/interleave metadata. `rank` is the opt-in
        # `PyArray_NDIM` guard; `elements_per_sample` is the interleave factor
        # between numpy's element count and the samples the kernel counts.
        "rank",
        "elements_per_sample",
        # A codec method's params carry the tag/variant role (`_codec.py`).
        "role",
        # gh-1756: opts an array param in to refusing a str (gh-1824).
        "str_hint",
    }
)

#: Keys valid on a ``[[<component>.records]]`` entry (gh-1405, gh-1404).
#:
#: A NAMED ELEMENT TYPE, in one of two kinds, told apart by which key it
#: carries:
#:
#: - `fields` -- a STRUCT. `name` is the C struct, declared by the AUTHOR in
#:   the sacred header; jm never sees its definition, which is why the numpy
#:   dtype is built at runtime from `offsetof`/`sizeof` rather than from this
#:   list's order.
#: - `type` -- a SCALAR (gh-1404). `name` is a jm-level alias, because the
#:   element a width family carries is usually a plain `float _Complex` with
#:   no typedef to point at.
#:
#: Declaring both is refused: they are two elements under one name.
RECORD_KEYS = frozenset({"name", "fields", "type", "doc"})

#: Keys valid on a ``[[<component>.records.fields]]`` row.
RECORD_FIELD_KEYS = frozenset({"name", "type", "doc"})

#: Keys valid on a top-level ``[[enum]]`` row: its choices, the C constant
#: each binds to (gh-1450), and the docstring of the module attribute it is
#: published under (gh-2606). Walked so a misspelt ``doc`` is reported
#: rather than leaving the attribute with its generated docstring.
ENUM_KEYS = frozenset({"name", "values", "enumerators", "doc"})

#: Keys valid on a ``[[<component>.properties]]`` entry.
PROPERTY_KEYS = frozenset(
    {
        "name",
        "type",
        "ctype",
        "doc",
        "writable",
        "mutable",
        "field",
        "buf_field",
        "len_field",
        "valid_field",
        "count_field",
        "type_field",
        "value_field",
        "expr",
        "enum",
        "value_type",
        # gh-2347: a `json` property's stub annotation, e.g.
        # "list[dict[str, Any]]". Deliberately not `value_type`, which names a
        # container's C element type -- one key, one meaning.
        "py_type",
        "entry_type",
        "count_fn",
        "key_fn",
        "value_fn",
        "entry_fn",
        "codec",
        "capsule",
        # gh-1235: what the published pointer IS. Deliberately not `ctype`,
        # which on a property is a legacy synonym for `type` -- and a capsule
        # property's `type` slot is already spent on the word `capsule`, so
        # reusing it would be one key answering two questions. This repo has
        # paid for that four times.
        "capsule_type",
        "default",
        "out",
        # gh-2182: a writable property's setter may refuse a value -- the C
        # setter returns int, and a non-zero return raises `error` with
        # `error_message`, spelled as a method's pair.
        "error",
        "error_message",
        # gh-2538: a read-only property's getter may fail -- it returns an
        # int status and writes the value through an out-pointer, and a
        # non-zero status raises `error` with `error_message` on read.
        "getter_status",
        # gh-2543: on a writable property, what a failing read raises --
        # `error` / `error_message` stay the setter's there (gh-2182).
        "getter_error",
        "getter_error_message",
    }
)

# --- module-level functions ------------------------------------------------

#: Keys valid on a ``[[module.<mod>.functions]]`` entry.
FUNCTION_KEYS = frozenset(
    {
        "name",
        "doc",
        "params",
        "return_type",
        "inline",
        "out_type",
        "out_size",
        "result_fields",
        # gh-2755: ONE record, returned by value as a named structseq --
        # the method's single-record shape (gh-244), through its emitters.
        "single",
        "record_name",
        "record_module",
        "record_doc",
        "max_results",
        "max_results_param",
        "variable_output",
        # gh-816's subject: a `jm function` key, and only that.
        "check_return",
        # gh-1706: the C function takes a trailing `const char **why`.
        "why",
        # gh-1614: the gh-1418 status -> exception table, read on the
        # status a check_return function returns.
        "status_errors",
        "impl",
        "impl_file",
        "replace",
    }
)

#: Keys valid on a ``[[module.<mod>.functions.params]]`` entry.
#:
#: gh-805 §C: `rank` and `elements_per_sample` are here as well as in
#: `PARAM_KEYS` because `_render`'s function-param builder and
#: `_context/_parse`'s method-param builder are the documented peer pair that
#: emits array acquisition — they now share the emitter, so recognising the
#: key on only one side would accept it in the manifest and drop it in the C.
FUNCTION_PARAM_KEYS = frozenset(
    {
        "name",
        "type",
        "out",
        "mutable",
        "default",
        "enum",
        "doc",
        "rank",
        "elements_per_sample",
        # gh-1756, as in `PARAM_KEYS`: the same emitter reads it.
        "str_hint",
    }
)


#: Kind -> its recognised keys. The kind names are what a warning prints, so
#: they read as the thing the author wrote in the manifest.
# --- `kind`-bearing module tables (gh-1114) ---------------------------------
#
# A handle / capsule / composer module was checked by NOTHING: `unknown_keys`
# skipped it outright, so a key from the wrong face and an outright typo both
# reported clean and both did nothing. That silence is what made gh-1111 hard
# to see from outside -- three keys written, one honoured, no warning.
#
# **These vocabularies were validated by running, not by reading.** Assembling
# them from the code alone is not reliable: `error_message` is valid on a
# handle method and is read in `_context/_diagnostics`, so it escapes any grep
# of the three generator files, and the docs' own key tables are partial. What
# makes them trustworthy is that the checker runs over doppler's real manifest,
# every bundled example and the whole test suite with zero findings -- a gate
# keeps that true.
#
# The per-KIND split is load-bearing rather than tidy: a capsule or composer
# method legitimately spells its signature `arg_type` / `return_type`, and a
# handle method spells it `args` / `returns`. One shared set would have to
# accept all four and would then miss the most likely mistake on either face.

_SHARED_MODULE_KEYS = frozenset(
    {
        "kind",
        "backing",
        "package",
        # gh-2459: jm's record of the package `apply` last placed the
        # module under, and the members it placed there
        # (`_config.record_applied`).
        "applied_package",
        "applied_objects",
        # gh-2608: and the reexports submodules its `__init__.py` imports.
        "applied_reexports",
        "header",
        "depends_on",
        "extra_link_libs",
        "extra_include_dirs",
        "extra_types",
        # gh-3174: the C function `PyInit_` ends by calling.
        "module_init_fn",
        "doc",
        "no_generate",
        "no_generate_reason",
        "reexports",
        "capsule_name",
        "functions_in_core",
        "serializable",
        "optional_backend",
        # gh-1463: the platforms the module's extension is built on.
        "platforms",
        "methods",
    }
)
# gh-1517: `functions`, `init_params` and `properties` were shared here, and
# six of the nine (kind, table) pairs that made were read by no generator: a
# correct row validated and vanished. Each face now names only what it reads
# (measured with a real `apply`, `tests/test_gh1517_...`), and HINTS below
# says which table the refused one is spelled as on that face. `functions`
# is on none of them: module-level functions are a plain module's, and on a
# kind module `apply` failed with advice to create a second module.

HANDLE_MODULE_KEYS = _SHARED_MODULE_KEYS | {
    "handle_type",
    "type_name",
    "create_fn",
    "init_fn",
    "create_args",
    "create_post",
    "create_error",
    "create_error_message",
    "close_fn",
    "close_returns",
    "context_manager",
    "getters",
    "factories",
    "capsule",
    # gh-2470: the object face's key, for the handle's serializable
    # `set_state` (gh-403), which only a handle generates.
    "set_state_status_errors",
}
CAPSULE_MODULE_KEYS = _SHARED_MODULE_KEYS | {
    "create_fn",
    "destroy_fn",
    "create_error",
    "create_error_message",
    "type_name",
    "init_params",
    "properties",
}
# gh-1190: `methods` comes OUT for a composer. `_composer.py` never reads a
# methods table — declaring one passed `unknown_keys` in silence and generated
# nothing, which is the gh-816 shape with this registry supplying the silence.
# Removing it makes the key report, and `Unknown.valid_for` then names the two
# kinds it IS valid for. `extra_methods` is the composer's own answer: a row
# for a hand-written wrapper, not a wrapper generated from a signature.
COMPOSER_MODULE_KEYS = (_SHARED_MODULE_KEYS - {"methods"}) | {
    "extra_methods",
    "composer",
    "sample_type",
    "source",
    "segment",
    "timeline",
    "oo",
    "json",
    "cli",
    "serializers",
    "type_name",
    # gh-1758: honoured -- `_composer.composer_create_fn` -- by every face.
    "create_fn",
    # gh-1126: post-construction settings.
    "settings",
    # gh-1755: the create takes a trailing `const char **why` --
    # `[module.X.json] from_json_why`'s shape.
    "create_why",
    # gh-2346: the capsule the composer publishes as `_capsule` -- the same
    # key a handle reads (`_config.published_capsule`); `capsule_name`, the
    # shared spelling, is honoured too.
    "capsule",
}

#: A handle method: `args` / `returns`, and the gh-565/gh-1111 status raise.
#: `status_return` is the object face's key, meaning the same (gh-2186): it
#: is how an array-argument method says its `int` is a status, not a count.
HANDLE_METHOD_KEYS = frozenset(
    {
        "name",
        "fn",
        "returns",
        "nogil",
        "args",
        "error",
        "error_message",
        "status_return",
        # gh-2470: the gh-1418 status -> exception table, matched against
        # the status a status-returning method's C call returns.
        "status_errors",
        "out_len_fn",
        "doc",
        # gh-2407: the C function takes a trailing `const char **why`.
        "why",
        # gh-2584: recognised so its load refusal is the answer: a handle
        # method's status is its return value.
        "status_out",
    }
)
#: A capsule / composer method: the OBJECT spelling of a signature.
CC_METHOD_KEYS = frozenset(
    {
        "name",
        "fn",
        "arg_type",
        "return_type",
        "caller_out",
        "nogil",
        "doc",
        "args",
        "returns",
    }
)
KIND_GETTER_KEYS = frozenset({"fn", "out", "cache", "fields", "doc"})
#: gh-2214: ``error`` / ``error_message`` on a row whose setter is the
#: author's C function -- a handle getter field's ``writable_fn``, a capsule
#: property, a composer setting -- are an object property's pair (gh-2182):
#: the setter returns ``int``, and a non-zero return raises ``error``.
SETTER_ERROR_KEYS = frozenset({"error", "error_message"})
KIND_GETTER_FIELD_KEYS = SETTER_ERROR_KEYS | frozenset(
    {
        "name",
        "from",
        "type",
        "enum",
        "scale",
        "expr",
        "getter",
        "writable_fn",
        "writable",
        "doc",
        # gh-1137. NOT optional decoration: `_handle` REFUSES a field
        # that has an `expr` and no `returns` (gh-333), because
        # `returns` types the `tmp` the expr operates on -- defaulting
        # it to the decoded `type` truncates the getter's value before
        # the expr runs, silently. Omitting it here produced two
        # messages from one manifest, each saying the opposite of the
        # other, and the warning invited the author to delete the key
        # that makes their project stop compiling.
        "returns",
    }
)
KIND_FACTORY_KEYS = frozenset({"name", "create_fn", "init_params", "doc"})
KIND_CREATE_ARG_KEYS = frozenset(
    {"name", "type", "enum", "default", "kwonly", "capsule", "header", "doc"}
)
KIND_CREATE_POST_KEYS = frozenset({"fn", "when", "arg"})
KIND_METHOD_ARG_KEYS = frozenset(
    {
        "name",
        "type",
        "default",
        "writable",
        "enum",
        "capsule",
        "kwonly",
        # gh-1756: a handle method's array arg, as on an object's params.
        "str_hint",
    }
)
KIND_DEPENDS_ON_KEYS = frozenset({"name", "link", "test_only", "doc"})
KIND_PROPERTY_KEYS = (
    frozenset({"name", "type", "writable", "doc", "enum"}) | SETTER_ERROR_KEYS
)
#: gh-2813: keys this vocabulary once listed and no reader ever used. The
#: binding always calls ``<backing>_get_<name>`` / ``<backing>_set_<name>``
#: (`_csym.property_getter` / `property_setter`), so a row naming its own
#: function was accepted and ignored. `_capsule` refuses them.
KIND_PROPERTY_DEAD_KEYS = ("getter", "setter", "fn")
#: gh-1126. `enum` is optional and names a `[[enum]]` SSOT for a
#: string-valued setting; the others are validated at render time.
KIND_SETTING_KEYS = (
    frozenset({"name", "setter_fn", "getter_fn", "type", "enum", "doc"})
    | SETTER_ERROR_KEYS
)
KIND_SERIALIZER_KEYS = frozenset(
    {"name", "fn", "header", "params", "returns", "doc"}
)
KIND_INIT_PARAM_KEYS = frozenset(
    {
        "name",
        "type",
        "default",
        "enum",
        "capsule",
        "header",
        "doc",
        "kwonly",
        # gh-1224. A composer source is the motivating consumer -- doppler's
        # `Segment(frame=FrameDesc(...))` is a composer-module init_param --
        # so leaving it off here would have registered the key everywhere
        # except the one table that asked for it.
        "object",
    }
)

#: (kind, sub-table) -> the `KIND_KEYS` entry that validates its rows. A table
#: absent from here is not walked, which is why `_kind_tables` reports one it
#: does not know rather than passing it silently -- an unwalked table is the
#: state this whole issue is about.
#: gh-1517: an entry here is a promise that a row in that table is RENDERED,
#: and `tests/test_gh1517_kind_tables_honoured_or_refused.py` holds it by
#: applying one sample row per entry and finding it in the output. Row
#: vocabulary for a table the face refuses is dead weight -- its rows were
#: validated and then ignored, which read as if they did something -- so a
#: refused table has no entry.
KIND_TABLE_VOCAB = {
    ("handle", "methods"): "handle method",
    ("capsule", "methods"): "capsule method",
    ("handle", "getters"): "kind getter",
    ("handle", "factories"): "kind factory",
    ("handle", "create_args"): "kind create_arg",
    ("handle", "create_post"): "kind create_post",
    ("capsule", "properties"): "kind property",
    ("capsule", "init_params"): "kind init_param",
    ("composer", "extra_methods"): "composer extra_method",
    ("composer", "serializers"): "kind serializer",
    ("composer", "settings"): "kind setting",
    ("handle", "depends_on"): "kind depends_on",
    ("capsule", "depends_on"): "kind depends_on",
    ("composer", "depends_on"): "kind depends_on",
}


#: Keys on an object's `[[<obj>.extra_methods]]` row (gh-1997). `fn` names the
#: C function the project writes in the object's `_extra.c`; the rest are
#: its `PyMethodDef` flags and the stub's `args` / `returns` / `doc`.
EXTRA_METHOD_KEYS = frozenset(
    {"name", "fn", "flags", "doc", "args", "returns"}
)

#: Keys on a `[[module.X.extra_methods]]` row (gh-1190): an object's, plus
#: `type`, which says which of the composer's four types the row attaches
#: to, defaulting to the composer type. An object has one type, so `type`
#: on its row is reported as a composer key rather than read.
COMPOSER_EXTRA_METHOD_KEYS = EXTRA_METHOD_KEYS | {"type"}

# ── composer sub-TABLES (gh-1236) ────────────────────────────────────────────
#
# `_check_kind_module` walked a kind module's LIST sub-tables and reported an
# "unwalked sub-table" for any it had no vocabulary for. Its dict ones -- a
# composer's `source`, `segment`, `timeline`, `oo`, `json`, `cli`, `composer`
# -- fell out of that walk entirely, because the guard is
# `isinstance(rows, list)`. Nothing checked a key inside any of them.
#
# gh-1234 is what that cost: `object` written on a `source.fields` row passed
# in silence and came out of the renderer as `KeyError: 'type'`, when `object`
# is a real key one table over and the registry already knows how to say so.
#
# Derived from the writer `_config._dump` had then (one emitter per composer
# table) cross-checked against an AST sweep of every reader, not
# from a grep for `f.get(` -- a set that is wrong in the narrow direction turns
# working manifests red, which is why gh-1236 argued for measuring rather than
# guessing.
COMPOSER_FIELD_KEYS = frozenset(
    {
        "name",
        "type",
        "enum",
        "default",
        "bytes",
        # gh-1184: an owned array's pointer/length members may name a path
        # into a nested struct. These three were READ and not WRITTEN, so a
        # field carrying them was silently flattened on the next save.
        "complex",
        "c_ptr",
        "c_len",
        "coerce",
        # gh-1709: the project's reader for a bit_pattern field's str.
        "coerce_str_fn",
        # gh-2710: the project's resolver a field's Python read goes through.
        "get_fn",
        # gh-2753: the project's writer a field's Python setter calls.
        "set_fn",
        "aliases",
        "doc",
    }
)
#: gh-1711: the four host functions an owned-pointer source field names.
#: All four are required together, because each face calls one of them:
#: binding a capsule and rebuilding a source copy, the source frees, and the
#: text form and the JSON record parse and format.
COMPOSER_OWNED_PTR_FNS = ("copy_fn", "free_fn", "parse_fn", "format_fn")
#: gh-1711: every key an owned-pointer source field adds to a composer field.
#: `object` / `capsule` / `header` are the capsule triangle's own keys,
#: meaning here what they mean on an init_param. The ONE list: the vocabulary
#: below, the manifest writer's layout (`_config._KEY_ORDER`) and the
#: renderer (`_composer.owned_ptr`) all read it. (Since gh-2045 the writer
#: keeps every key whether or not a list names it.)
COMPOSER_OWNED_PTR_KEYS = (
    ("object", "capsule", "header")
    + COMPOSER_OWNED_PTR_FNS
    # gh-1735: `parse_fn` takes a trailing `const char **why`, and a refusal
    # raises the sentence it wrote -- `[module.X.json] from_json_why`'s
    # switch, for the owned pointer's reader.
    + ("parse_why",)
)
#: A SOURCE field's own vocabulary rather than the shared one, because a
#: segment field has no owned-pointer face and a key accepted there would be
#: recognised and inert.
COMPOSER_SOURCE_FIELD_KEYS = COMPOSER_FIELD_KEYS | frozenset(
    COMPOSER_OWNED_PTR_KEYS
)
#: gh-1752: the field vocabularies a project may extend, through
#: ``[project] composer_field_keys``, with the keys its OWN generator reads
#: off the same rows. doppler generates wfmgen's CLI table and JSON schema
#: from ``cli``, ``json``, ``metavar`` ... on its composer field rows; jm reads
#: none of them, and warning on every one buried a real typo among ~20 lines
#: of expected noise per apply. A declared name is skipped on these rows ONLY,
#: so every other unknown key -- a misspelt jm key above all -- still warns.
#:
#: gh-3168: ``[project] method_keys`` is the same thing for a method entry --
#: a note the project's own gate reads there. Each list names the rows it is
#: about, for the refusal, and the vocabularies it extends.
PROJECT_OWN_KEYS: "dict[str, tuple[str, tuple[str, ...]]]" = {
    "composer_field_keys": (
        "composer field row",
        ("composer field", "composer source field"),
    ),
    "method_keys": (
        "method entry",
        ("method", "handle method", "capsule method", "composer method"),
    ),
}
COMPOSER_COMPUTED_KEYS = frozenset({"name", "type", "fn", "doc"})
COMPOSER_SOURCE_KEYS = frozenset(
    {
        "object",
        "struct",
        "type_name",
        "fields",
        "computed",
        "generates",
        # gh-1381: `_composer._ranged_map` reads it off source AND segment --
        # which fields take a (lo, hi) pair. Missing here, 0.77.0 refused
        # doppler's manifest for a key that drives six generated fields.
        # tests/test_gh1236_composer_subtable_keys.py now records every key
        # the renderer reads, so the next one cannot go the same way.
        "ranged",
        # gh-2747: the resolver `Synth.fs`'s read goes through, the source
        # type's `fs` row's `get_fn` (`_composer.source_fs`).
        "fs_get_fn",
        # gh-2856: the whole-struct validator every write face calls
        # (`_composer.check_fn`).
        "check_fn",
        # gh-3119: a source's own fs against its segment's, asked as a
        # composer is built (`_composer.fs_check_fn`).
        "fs_check_fn",
    }
)
COMPOSER_GENERATES_KEYS = frozenset(
    {
        "generator",
        "bridge_fn",
        "bridge_error_fn",
        "state_type",
        "steps_fn",
        "step_fn",
        "reset_fn",
        "destroy_fn",
        "header",
        "output_type",
        # gh-2259: generator methods the source delegates.
        "methods",
    }
)
COMPOSER_SEGMENT_KEYS = frozenset(
    {
        "type_name",
        "struct",
        "sources",
        "sources_member",
        "count_member",
        "flat_sources",
        "fields",
        "ranged",  # gh-1381, as in COMPOSER_SOURCE_KEYS
    }
)
COMPOSER_TIMELINE_KEYS = frozenset({"type_name", "loop"})
COMPOSER_OO_KEYS = frozenset(
    {"factories", "discriminant", "composer_type_name"}
)
#: `[module.X.composer]` -- composer-level ergonomics. Deliberately NOT the
#: module's own key set; the table shares its name with the kind, which is
#: exactly why it needs its own entry rather than falling through.
COMPOSER_ERGONOMICS_KEYS = frozenset(
    {"stream", "to_dict", "realtime", "stream_block_default", "stream_doc"}
)
COMPOSER_JSON_KEYS = frozenset(
    {
        "enabled",
        "to_json_fn",
        "from_json_fn",
        "from_file_fn",
        "to_json_trailing",
        # gh-1706: the delegated factories name their refusal.
        "from_json_why",
        "from_file_why",
        # gh-1725: the generated path's cJSON header and its include dir.
        "header",
        "include_dir",
    }
)
COMPOSER_CLI_KEYS = frozenset({"enabled", "name"})


KIND_KEYS: dict[str, frozenset] = {
    "object": OBJECT_KEYS,
    "view": VIEW_KEYS,  # gh-2713
    "state": STATE_KEYS,
    "init_param": INIT_PARAM_KEYS,
    "init_group": INIT_GROUP_KEYS,
    "array_arg": ARRAY_ARG_KEYS,  # gh-2008
    "method": METHOD_KEYS,
    "param": PARAM_KEYS,
    "property": PROPERTY_KEYS,
    "record": RECORD_KEYS,
    "record field": RECORD_FIELD_KEYS,
    "function": FUNCTION_KEYS,
    "function param": FUNCTION_PARAM_KEYS,
    "extra_method": EXTRA_METHOD_KEYS,  # gh-1997
    "enum": ENUM_KEYS,  # gh-2606
    # gh-1114: the `kind`-bearing module faces. Registered here so `_check`
    # and `Unknown.valid_for` treat them exactly like every other table --
    # a key written on the wrong face is then named as belonging to the
    # right one, which is the whole point.
    "handle module": HANDLE_MODULE_KEYS,
    "capsule module": CAPSULE_MODULE_KEYS,
    "composer module": COMPOSER_MODULE_KEYS,
    "handle method": HANDLE_METHOD_KEYS,
    "capsule method": CC_METHOD_KEYS,
    "composer method": CC_METHOD_KEYS,
    "kind getter": KIND_GETTER_KEYS,
    "kind getter field": KIND_GETTER_FIELD_KEYS,
    "kind factory": KIND_FACTORY_KEYS,
    "kind create_arg": KIND_CREATE_ARG_KEYS,
    "kind create_post": KIND_CREATE_POST_KEYS,
    "kind method arg": KIND_METHOD_ARG_KEYS,
    "kind depends_on": KIND_DEPENDS_ON_KEYS,
    "kind property": KIND_PROPERTY_KEYS,
    "composer extra_method": COMPOSER_EXTRA_METHOD_KEYS,
    "kind serializer": KIND_SERIALIZER_KEYS,
    "kind setting": KIND_SETTING_KEYS,
    "kind init_param": KIND_INIT_PARAM_KEYS,
    # gh-1236: the composer's dict sub-tables and the rows inside them.
    "[module.X.source]": COMPOSER_SOURCE_KEYS,
    "[module.X.source.generates]": COMPOSER_GENERATES_KEYS,
    "[module.X.segment]": COMPOSER_SEGMENT_KEYS,
    "[module.X.timeline]": COMPOSER_TIMELINE_KEYS,
    "[module.X.oo]": COMPOSER_OO_KEYS,
    "[module.X.composer]": COMPOSER_ERGONOMICS_KEYS,
    "[module.X.json]": COMPOSER_JSON_KEYS,
    "[module.X.cli]": COMPOSER_CLI_KEYS,
    "composer field": COMPOSER_FIELD_KEYS,
    "composer source field": COMPOSER_SOURCE_FIELD_KEYS,
    "composer computed": COMPOSER_COMPUTED_KEYS,
}


#: gh-1236. ``(kind, table)`` -> vocabulary, for a sub-table that is a TABLE
#: rather than an array of them. The peer of :data:`KIND_TABLE_VOCAB`, kept
#: separate because the walk differs: a dict sub-table is checked itself and
#: then its own nested tables are, whereas a list one is checked per row.
KIND_DICT_TABLE_VOCAB = {
    ("composer", "source"): "[module.X.source]",
    ("composer", "segment"): "[module.X.segment]",
    ("composer", "timeline"): "[module.X.timeline]",
    ("composer", "oo"): "[module.X.oo]",
    ("composer", "composer"): "[module.X.composer]",
    ("composer", "json"): "[module.X.json]",
    ("composer", "cli"): "[module.X.cli]",
}

#: ``(kind, outer, inner)`` -> vocabulary, for a table nested one level down.
#: ``source.generates`` is a table; ``source.fields`` / ``segment.fields`` /
#: ``source.computed`` are arrays of inline tables.
KIND_NESTED_VOCAB = {
    ("composer", "source", "generates"): "[module.X.source.generates]",
    ("composer", "source", "fields"): "composer source field",
    ("composer", "source", "computed"): "composer computed",
    ("composer", "segment", "fields"): "composer field",
}


#: ``[module.X] kind`` -> the keys that face accepts, derived from
#: :data:`KIND_KEYS` rather than restated. gh-1229: `_config._dump` read it to
#: write back every accepted key it had no hand-written branch for -- the half
#: that was missing when gh-794's `capsule` validated, wrote nothing, and took
#: the handle's `_capsule` property with it on the following command. Since
#: gh-2045 the writer keeps every key a table holds, and reads this only to
#: lay a kind's keys out in the order it always has.
MODULE_KEYS_BY_KIND: dict[str, frozenset] = {
    name.split()[0]: keys
    for name, keys in KIND_KEYS.items()
    if name.endswith(" module")
}


#: ``(kind, key)`` -> the advice that follows "is a <other> key". Only for
#: confusions where jm can name the thing the author actually wanted; a key
#: that is merely misplaced gets the generic message instead.
HINTS: dict[tuple[str, str], str] = {
    # gh-1914: two keys jm accepted for a composer and no generator read.
    ("composer module", "composes"): (
        "jm does not read it, so it has no effect: the generator a source "
        "composes is `[module.X.source] object` (or `generates.generator`). "
        "Delete the line"
    ),
    ("[module.X.oo]", "emit"): (
        "jm does not read it, so it has no effect: a composer's types are "
        "always built in the extension. Delete the line"
    ),
    # gh-1432: found reaching for a way to give a header-only component a
    # dependency. The object-level key is the one that works, and it is also
    # the one that makes jm generate the `process_global` rendezvous -- so a
    # module-level spelling does not merely fail to link, it silently leaves
    # every module with its own copy of a flag that exists to be shared.
    ("object module", "depends_on"): (
        "declare it on the OBJECT that needs it (`[[<obj>.depends_on]]`), "
        "which is also what generates the `process_global` rendezvous"
    ),
    # gh-816. `check_return` raises when a `jm function` returns non-zero;
    # `status_return` is the method spelling of the same intent.
    ("method", "check_return"): (
        "on a method, `status_return = true` translates a non-zero return "
        "into an exception"
    ),
    # gh-805 §G's first instance: TOML binds a key written below
    # `[[<obj>.init_params]]` into that param table, where jm never looks for
    # it. The constructor's error translation is an object-level key.
    ("init_param", "create_error"): (
        "declare it on the `[<object>]` table — an init_param has no error "
        "translation of its own"
    ),
    ("init_param", "create_error_message"): (
        "declare it on the `[<object>]` table, beside `create_error`"
    ),
    # gh-2008: gh-2004 reads a constructor array's shape keys on an init
    # param and nowhere else. An `array_args` row is the older spelling of
    # the same array and does not grow them, so the advice is the table that
    # honours the key, not a key this row lacks.
    **{
        ("array_arg", _k): (
            "a constructor array's shape keys are read on an "
            "`[[<object>.init_params]]` row (gh-2004), so declare the array "
            'there, typed as a C array such as `"float[]"`'
        )
        for _k in SHAPE_KEYS
    },
    # gh-1114. The confusions the two faces invite, each naming the spelling
    # that works here. `status_return` was the one gh-1111 was reported with,
    # until gh-2186 made it a handle method key with its object meaning.
    ("handle method", "error_negative"): (
        "a handle method has one status shape: `error` or "
        "`status_return = true` over an `int` `returns`, which treats any "
        "non-zero return as the failure"
    ),
    ("handle method", "arg_type"): (
        "a handle method declares its arguments as `args = [{ name = ..., "
        "type = ... }]`"
    ),
    ("handle method", "return_type"): ("a handle method spells it `returns`"),
    ("capsule method", "args"): (
        "a capsule/composer method declares one `arg_type` / `return_type` "
        "pair, not an argument list"
    ),
    ("composer method", "args"): (
        "a capsule/composer method declares one `arg_type` / `return_type` "
        "pair, not an argument list"
    ),
    # gh-1517: tables a face accepted and no generator read. Each hint names
    # the table that face DOES read for the same intent.
    ("handle module", "properties"): (
        "a handle's properties come from `[[module.X.getters]]`: one row per C "
        "getter, each exposing its `fields` as properties"
    ),
    ("handle module", "init_params"): (
        "a handle's constructor arguments are `[[module.X.create_args]]`"
    ),
    ("capsule module", "getters"): (
        "a capsule exposes state through `[[module.X.properties]]`, a "
        "`get_<name>` / `set_<name>` pair per row"
    ),
    ("composer module", "getters"): (
        "a composer's read-only derived values are "
        "`[[module.X.source.computed]]` rows; its stored ones are "
        "`source.fields` / `segment.fields`"
    ),
    ("composer module", "properties"): (
        "a composer's attributes are its `source.fields` / `segment.fields`, "
        "and a derived read-only one is a `[[module.X.source.computed]]` row"
    ),
    ("composer module", "init_params"): (
        "a composer is constructed from its segments; a scalar the backing "
        "takes after `create_fn` is a `[[module.X.settings]]` row"
    ),
    **{
        (f"{_k} module", "functions"): (
            "jm generates module-level functions on a plain module only; "
            "declare them on one (`jm module <name>`, then `jm function`)"
        )
        for _k in ("handle", "capsule", "composer")
    },
}


class Unknown:
    """One unrecognised key, and everything needed to explain it.

    Attributes
    ----------
    kind : str
        The table's kind, e.g. ``"method"``.
    where : str
        Human-readable location, e.g. ``"meter.set_truth"``.
    key : str
        The offending key as written.
    valid_for : tuple of str
        Other kinds whose vocabulary *does* contain `key`, in a stable order.
        Empty when the key belongs to no table jm knows.
    """

    __slots__ = ("kind", "where", "key", "valid_for")

    def __init__(self, kind: str, where: str, key: str, valid_for: tuple):
        self.kind = kind
        self.where = where
        self.key = key
        self.valid_for = valid_for

    def message(self) -> str:
        """Render the one-line warning body (no ``warning:`` prefix)."""
        head = f"{self.where}: unknown {self.kind} key `{self.key}`"
        hint = HINTS.get((self.kind, self.key), "")
        if self.valid_for:
            kinds = " or ".join(f"{k}" for k in self.valid_for)
            article = "an" if self.valid_for[0][0] in "aeiou" else "a"
            head += f" — it is {article} {kinds} key"
        if hint:
            head += f"; {hint}"
        elif self.valid_for:
            head += (
                f"; jm does not read it on a {self.kind}, so it has no effect"
            )
        elif self.kind == "unwalked sub-table":
            head = (
                f"{self.where}: sub-table `{self.key}` has no key vocabulary,"
                " so nothing inside it is checked (gh-1114)"
            )
        else:
            head += " — jm does not read it anywhere, so it has no effect"
        return head

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Unknown({self.kind!r}, {self.where!r}, {self.key!r})"


def _check(
    kind: str, where: str, table: dict, own: "dict | None" = None
) -> list:
    """Collect the unrecognised keys of one table.

    Keys beginning with ``_`` are transient render state (``_doc_blocks``) and
    are never manifest-authored, so they are skipped exactly as ``_dump``
    skips them. ``own`` is the keys the project declared as its own, by table
    kind (gh-1752, :func:`project_own_keys`); this kind's are skipped too.
    """
    valid = KIND_KEYS[kind] | (own or {}).get(kind, frozenset())
    out = []
    for key in table:
        if key.startswith("_") or key in valid:
            continue
        valid_for = tuple(
            k for k, keys in KIND_KEYS.items() if k != kind and key in keys
        )
        out.append(Unknown(kind, where, key, valid_for))
    return out


def _entries(table: dict, key: str) -> list:
    """Return ``table[key]`` when it is a list of dicts, else ``[]``."""
    value = table.get(key)
    if not isinstance(value, list):
        return []
    return [e for e in value if isinstance(e, dict)]


def _accepted_keys(kind: str) -> frozenset:
    """The keys a ``kind`` module face accepts, or empty for an unknown kind."""
    return KIND_KEYS.get(f"{kind} module", frozenset())


def project_own_keys(cfg: dict) -> "dict[str, frozenset]":
    """The keys a project declared as its own, by the table kind they are on.

    gh-1752, gh-3168. ``[project] composer_field_keys`` names the keys a
    project's own generator reads off ``source.fields`` / ``segment.fields``
    rows; ``[project] method_keys`` names the ones its own tools read off a
    method entry. jm reads none of them, keeps them on a save as it keeps
    every key (gh-2045), and stops warning that they have no effect -- on
    those rows only (:data:`PROJECT_OWN_KEYS`).

    Parameters
    ----------
    cfg : dict
        A loaded manifest.

    Returns
    -------
    dict of str to frozenset of str
        The declared names under each :data:`KIND_KEYS` kind they apply to;
        empty when no list is declared. A malformed value contributes nothing
        here: :func:`project_own_key_errors` refuses it first, in
        ``_config.load``.

    Examples
    --------
    >>> cfg = {"project": {"composer_field_keys": ["cli", "json"]}}
    >>> sorted(project_own_keys(cfg)["composer field"])
    ['cli', 'json']
    >>> own = project_own_keys({"project": {"method_keys": ["caller_data"]}})
    >>> own["method"]
    frozenset({'caller_data'})
    >>> project_own_keys({"project": {}})
    {}
    """
    proj = cfg.get("project") or {}
    own: "dict[str, frozenset]" = {}
    for name, (_, kinds) in PROJECT_OWN_KEYS.items():
        value = proj.get(name)
        if not isinstance(value, list):
            continue
        keys = frozenset(k for k in value if isinstance(k, str))
        own.update(dict.fromkeys(kinds, keys))
    return own


def project_own_key_errors(cfg: dict) -> list:
    """Why a ``[project]`` list of own keys cannot be honored, if it cannot.

    gh-1752, gh-3168. Two refusals, for each list in
    :data:`PROJECT_OWN_KEYS`:

    - the value is not a list of strings -- there is no name to skip;
    - a listed name is one jm READS on a row the list is about (``doc``,
      ``copy_fn``, ...). Declaring it the project's would claim jm ignores a
      key that changes what jm generates, and would hide a misplaced one: a
      key jm reads on a handle's method and not on an object's still warns
      on the object's. Listing it is a mistake, said so.

    Returns
    -------
    list of str
        One sentence per problem; empty when the declarations are sound.

    Examples
    --------
    >>> project_own_key_errors({"project": {"composer_field_keys": ["cli"]}})
    []
    >>> (err,) = project_own_key_errors(
    ...     {"project": {"composer_field_keys": ["cli", "doc"]}}
    ... )
    >>> print(err)  # doctest: +NORMALIZE_WHITESPACE
    [project] composer_field_keys lists `doc`, which jm reads on a composer
    field row; it cannot be declared the project's own. Remove it from the
    list.
    """
    proj = cfg.get("project") or {}
    errors = []
    for name, (row, kinds) in PROJECT_OWN_KEYS.items():
        if name not in proj:
            continue
        value = proj[name]
        if not isinstance(value, list) or not all(
            isinstance(k, str) for k in value
        ):
            errors.append(
                f"[project] {name} must be a list of key names, got {value!r}"
            )
            continue
        jm_reads = frozenset().union(*(KIND_KEYS[k] for k in kinds))
        errors += [
            f"[project] {name} lists `{k}`, which jm reads on a {row}; it "
            "cannot be declared the project's own. Remove it from the list."
            for k in value
            if k in jm_reads
        ]
    return errors


def _check_dict_subtables(
    kind: str, mod: str, data: dict, own: "dict | None" = None
) -> list:
    """Collect the unrecognised keys of a kind module's TABLE sub-tables.

    gh-1236. :func:`_check_kind_module` walked the sub-tables whose rows are
    arrays of tables and, per its own comment, reported an "unwalked
    sub-table" for any it had no vocabulary for -- "adding a sub-table must
    not be a way back into the silence". Its guard is
    ``isinstance(rows, list)``, so a sub-table that is a plain TABLE was never
    a candidate: a composer's ``source``, ``segment``, ``timeline``, ``oo``,
    ``json``, ``cli`` and ``composer`` fell out of the walk entirely, and
    nothing checked a key inside any of them.

    gh-1234 is what that cost. ``object`` on a ``source.fields`` row passed in
    silence and reached ``_composer._field_fmt`` as ``KeyError: 'type'`` --
    when ``object`` is a real key one table over and this registry already
    knows how to say which. A misplaced key is the most likely mistake on
    these tables precisely because they are nested: TOML binds whatever sits
    under the last header, so a key written two lines too low lands here.

    One level of nesting is walked (``source.generates``, ``source.fields``,
    ``source.computed``, ``segment.fields``) because that is how deep the
    manifest goes; anything deeper would be reported as an unwalked table
    rather than skipped.
    """
    found: list = []
    for tbl, body in data.items():
        if not isinstance(body, dict):
            continue
        vocab = KIND_DICT_TABLE_VOCAB.get((kind, tbl))
        if vocab is None:
            # gh-1232: a name the module face does not accept AT ALL is
            # already reported as an unknown key, and "no vocabulary for its
            # rows" is a different claim about the same mistake -- it reads as
            # "jm cannot check inside this" when the answer is "this does not
            # belong here". One mistake, one message.
            if tbl in _accepted_keys(kind):
                found.append(Unknown("unwalked sub-table", mod, tbl, ()))
            continue
        found += _check(vocab, f"{mod}.{tbl}", body)
        for inner, val in body.items():
            nvocab = KIND_NESTED_VOCAB.get((kind, tbl, inner))
            if nvocab is None:
                continue
            where = f"{mod}.{tbl}.{inner}"
            rows = val if isinstance(val, list) else [val]
            for row in rows:
                if isinstance(row, dict):
                    found += _check(nvocab, where, row, own)
    return found


def _check_kind_module(
    mod: str, data: dict, own: "dict | None" = None
) -> list:
    """Collect the unrecognised keys of one ``kind``-bearing module (gh-1114).

    Sub-tables are walked only when their rows are TABLES. ``composes`` and
    ``extra_link_libs`` are arrays of plain strings, and treating any list as
    a sub-table reported both of doppler's as unknown tables -- found by
    running this over doppler rather than over a manifest jm wrote itself,
    which is the same way the guard in `_procglobal` was found.

    A sub-table jm has no vocabulary for is reported rather than skipped. An
    unwalked table is precisely the state this issue is about, so it must not
    be reachable by simply adding one.
    """
    kind = str(data.get("kind"))
    if f"{kind} module" not in KIND_KEYS:
        return []  # not a kind jm generates; nothing to say about it
    found = _check(f"{kind} module", mod, data)
    found += _check_dict_subtables(kind, mod, data, own)
    for tbl, rows in data.items():
        if not isinstance(rows, list) or not any(
            isinstance(r, dict) for r in rows
        ):
            continue
        vocab = KIND_TABLE_VOCAB.get((kind, tbl))
        if vocab is None:
            # NOT "unknown key" -- the key may be perfectly valid; what is
            # missing is a vocabulary for its ROWS, so everything inside it
            # is unchecked. That is the state this whole issue is about, so
            # it is reported rather than skipped: adding a sub-table must not
            # be a way back into the silence.
            #
            # gh-1232: but only for a key the face ACCEPTS. A name it does not
            # accept is already reported as an unknown key, and this second
            # message says the opposite thing about the same mistake -- "jm
            # cannot check inside this" when the answer is "this does not
            # belong here". gh-1114's own test had to pick `enums`, a key that
            # validated and was read by nobody, precisely to reach this branch
            # without tripping the unknown-key one; that key is gone now, so
            # the interaction is settled here rather than worked around there.
            if tbl in _accepted_keys(kind):
                found.append(Unknown("unwalked sub-table", mod, tbl, ()))
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            where = f"{mod}.{tbl}[{row.get('name', row.get('fn', '?'))}]"
            found += _check(vocab, where, row, own)
            # Nested inline-table arrays: a method's `args`, a getter's
            # `fields`. They carry the shapes most likely to be typo'd.
            for nested, nvocab in (
                ("args", "kind method arg"),
                ("fields", "kind getter field"),
                ("init_params", "kind init_param"),
                ("params", "function param"),
            ):
                for item in row.get(nested, []) or []:
                    if isinstance(item, dict):
                        found += _check(
                            nvocab,
                            f"{where}.{nested}({item.get('name', '?')})",
                            item,
                        )
    return found


def unknown_keys(cfg: dict) -> list:
    """Find every unrecognised key in a merged manifest.

    Parameters
    ----------
    cfg : dict
        A manifest as :func:`_config.load` returns it — fragments already
        merged in, so a split-layout project is covered by the same walk.

    Returns
    -------
    list of Unknown
        In manifest order: objects, then each object's sub-tables, then
        module functions. Empty for every manifest jm itself writes, which is
        what makes this safe to run on every load.

    Notes
    -----
    Tables jm cannot characterise are skipped rather than guessed at; the
    module docstring's Scope section lists what is walked and what is not.
    """
    # `components` is the canonical answer to "which top-level tables are
    # objects" — it already excludes `app`, `enum` and `codec`, which a
    # hand-rolled reserved-name list here silently missed, reporting every
    # `[app]` key as an unknown object key.
    from ._config import components, declared_methods

    own = project_own_keys(cfg)
    found: list = []
    # gh-2606: the top-level `[[enum]]` rows, first because every face
    # reads them.
    for entry in _entries(cfg, "enum"):
        found += _check("enum", f"[[enum]] {entry.get('name', '?')}", entry)
    for name in components(cfg):
        section = cfg[name]  # gh-2974: tables only
        found += _check("object", name, section)
        for entry in _entries(section, "state"):
            found += _check("state", f"{name}.{entry.get('name', '?')}", entry)
        for entry in _entries(section, "init_params"):
            found += _check(
                "init_param", f"{name}.{entry.get('name', '?')}", entry
            )
        for entry in _entries(section, "init_groups"):
            found += _check(
                "init_group", f"{name}.{entry.get('group', '?')}", entry
            )
        # gh-2008: a constructor array declared the older way. Its reader
        # takes two keys, so anything else on the row -- gh-2004's `rank`,
        # a misspelt `dtype` -- was accepted and did nothing, in silence.
        for entry in _entries(section, "array_args"):
            found += _check(
                "array_arg", f"{name}.{entry.get('name', '?')}", entry
            )
        for entry in _entries(section, "properties"):
            found += _check(
                "property", f"{name}.{entry.get('name', '?')}", entry
            )
        # gh-1405: a named record, and the field rows inside it. Both walked,
        # because a typo in a FIELD is the one that silently changes what the
        # runtime dtype describes.
        for entry in _entries(section, "records"):
            where = f"{name}.{entry.get('name', '?')}"
            found += _check("record", where, entry)
            for f in _entries(entry, "fields"):
                found += _check(
                    "record field", f"{where}({f.get('name', '?')})", f
                )
        # gh-2713: a view row (gh-504), and the init-param and property rows
        # it declares, against the vocabularies an object's own rows are
        # held to -- the view's are read by the same readers. Its method
        # rows are walked below, with the object's.
        for entry in _entries(section, "views"):
            where = f"{name}.views({entry.get('class_name', '?')})"
            found += _check("view", where, entry)
            for sub, kind in (
                ("init_params", "init_param"),
                ("properties", "property"),
            ):
                for p in _entries(entry, sub):
                    found += _check(kind, f"{where}.{p.get('name', '?')}", p)
        # gh-2709: an object's methods and its views' (gh-504), through the
        # one walk the load-time param checks share. A view's method rows
        # were walked by nothing, so a key on one -- or on its params --
        # was accepted and did nothing, in silence.
        for table, entry in declared_methods({name: section}):
            owner = table.removesuffix(".methods")
            where = f"{owner}.{entry.get('name', '?')}"
            found += _check("method", where, entry, own)
            # `C.load` read `extra_args` as `params` (gh-2208).
            for p in _entries(entry, "params"):
                found += _check("param", f"{where}({p.get('name', '?')})", p)
        # gh-1997: a typo on a hand-written method's row is the one that
        # silently drops its flags or its stub's signature.
        for entry in _entries(section, "extra_methods"):
            found += _check(
                "extra_method", f"{name}.{entry.get('name', '?')}", entry
            )
    for mod, data in (cfg.get("module") or {}).items():
        if not isinstance(data, dict):
            continue
        if data.get("kind"):
            # gh-1114: it has its own vocabulary -- which is now written down,
            # so it is checked against that rather than skipped.
            found += _check_kind_module(mod, data, own)
            continue
        # gh-1432: `depends_on` is a real key on a `kind` module and is
        # DROPPED on an object module -- no link line, and no
        # `process_global` rendezvous, which is the half that matters:
        # the module then links its own copy of a flag that exists to be
        # shared. Accepted, exit 0, and nothing generated, which is the
        # shape gh-1418 was a catalogue of.
        #
        # Reported rather than given a vocabulary: an object module has no
        # stated key set, and inventing one to hold a single finding is how
        # a channel starts warning on valid keys -- which this module's own
        # docstring calls worse than the silence it replaces.
        if data.get("depends_on"):
            found.append(
                Unknown(
                    kind="object module",
                    where=mod,
                    key="depends_on",
                    valid_for=(
                        "handle module",
                        "capsule module",
                        "composer module",
                    ),
                )
            )
        for entry in _entries(data, "functions"):
            where = f"{mod}.{entry.get('name', '?')}"
            found += _check("function", where, entry)
            for p in _entries(entry, "params"):
                found += _check(
                    "function param", f"{where}({p.get('name', '?')})", p
                )
    return found


#: The constructor's spelling of a default that jm passes through as C
#: (gh-1099), valid on an init-param and nowhere else.
DEFAULT_RAW = "default_raw"

#: gh-2709: every parameter table on which ``default_raw`` means nothing
#: while ``default`` is the spelling that works -- a vocabulary that names a
#: parameter (``... param`` / ``... arg``), takes ``default`` and lacks
#: ``default_raw``. Derived, so a new parameter table is covered by being
#: registered in :data:`KIND_KEYS`: an object's or view's method params, a
#: module function's, a handle's create args, a kind method's args and a kind
#: factory's or capsule's init-params.
DEFAULT_RAW_REFUSED_KINDS = frozenset(
    kind
    for kind, vocab in KIND_KEYS.items()
    if kind.endswith(("param", "arg"))
    and "default" in vocab
    and DEFAULT_RAW not in vocab
)


def default_raw_errors(cfg: dict) -> "list[str]":
    """Every ``default_raw`` on a parameter that does not read it, by row.

    Asked at load (`_config.load`). ``default_raw`` is an init-param's key
    (gh-1099); a method's, a module function's or a kind table's parameter
    takes a named C constant as ``default`` itself (gh-2679). The key was
    reported as unknown and otherwise ignored, so the parameter rendered
    with no default -- an optional argument turned required, which is an
    API break a re-render introduces without anyone seeing it (gh-2709).
    It is refused for that reason, rather than warned about: the warning
    exited 0 and the break shipped.

    The rows are :func:`unknown_keys`' -- the one walk of every table jm
    has a vocabulary for -- so this names exactly the rows that walk
    reaches, and a table added to it is covered here too.

    Examples
    --------
    >>> cfg = {"o": {"methods": [{"name": "run", "params": [
    ...     {"name": "n", "type": "uint32_t", "default_raw": "N_DEF"}]}]}}
    >>> print(default_raw_errors(cfg)[0])  # doctest: +NORMALIZE_WHITESPACE
    o.run(n): `default_raw` is an init-param key that a param does not
    read, so the argument would be required; write the C constant as
    `default = "<C constant>"` (gh-2709)
    >>> cfg["o"]["methods"][0]["params"][0] = {
    ...     "name": "n", "type": "uint32_t", "default": "N_DEF"}
    >>> default_raw_errors(cfg)
    []
    """
    return [
        f"{u.where}: `{DEFAULT_RAW}` is an init-param key that a {u.kind} "
        "does not read, so the argument would be required; write the C "
        'constant as `default = "<C constant>"` (gh-2709)'
        for u in unknown_keys(cfg)
        if u.key == DEFAULT_RAW and u.kind in DEFAULT_RAW_REFUSED_KINDS
    ]


# --- flags (gh-2120) --------------------------------------------------------

#: Every manifest key jm reads as a flag, through :func:`truthy`. Each is
#: refused at load holding anything but :data:`FLAG_SPELLINGS`
#: (:func:`flag_errors`), and respelled by ``jm upgrade`` when it holds the
#: Python spelling an older jm wrote (:data:`PYTHON_SPELLINGS`). A name is a
#: flag only on a table whose kind's vocabulary lists it
#: (:func:`typed_tables`, gh-2840), and `out` only on a param row
#: (:data:`_FLAG_KIND_SCOPE`).
#:
#: `tests/test_gh2120_one_flag_reader.py` holds this set equal to the keys
#: the source reads through `truthy`, refuses a flag read any other way,
#: and holds it equal to the bool keys of jm's typed registries -- a
#: `bool` coercion in `_method._SIGNATURE_COERCIONS`, a bool field of
#: :data:`INIT_PARAM_FIELDS`, a `bool` parameter of a command's `run()`
#: named for a manifest key -- plus :data:`UNTYPED_FLAG_KEYS`, so a bool
#: key with no `truthy` reader fails rather than going unseen.
FLAG_KEYS = frozenset(
    {
        # [project]
        "perf",
        "pytest",
        "pytest_benchmark",
        "strict_examples",
        # an object, and a handle module (`serializable`)
        "mutable",
        "no_state",
        "no_step",
        "no_reset",
        "opaque_state",
        "header_only",
        "process_global",
        "no_python_bench",
        "serializable",
        "exclusive",
        "stream_hooks",
        "streamable",
        "async_stream",
        "step_delegates_to_steps",
        "create_why",
        "create_nogil",
        "create_errno",
        # a module
        "no_generate",
        "functions_in_core",
        "context_manager",
        "sample_type",
        # a composer's `[module.X.json]` and `[module.X.cli]`
        "enabled",
        # a row: an init param, a method, a method param, a property
        "optional",
        "required",
        "retain",
        "bench",
        "consumed_exact",
        "why",
        "status_out",
        "writable",
        # a method's call shape (`_method._SIGNATURE_COERCIONS`)
        "variable_output",
        "batch",
        "none_on_empty",
        "strict",
        "error_on_empty",
        "single",
        "borrow",
        "borrow_writeable",
        "varargs",
        "manual_stub",
        "pass_capacity",
        "exact_max_out",
        "short_out",
        "no_count",
        "nogil",
        "status_return",
        "error_negative",
        "error_errno",
        "short_count",
        # a property, a module function
        "field",
        "getter_status",
        "inline",
        "check_return",
    }
)

#: The flags no typed registry declares a bool -- each lives in a table
#: whose keys are a plain name set, with no command taking it as an
#: argument. Named here, with its table, so the gh-2120 test can hold
#: :data:`FLAG_KEYS` to the registries plus this set; a key that gains a
#: typed home (a `run()` parameter, a coercion) must leave it.
UNTYPED_FLAG_KEYS = frozenset(
    {
        # a module, a composer's `[module.X.cli]` / `[module.X.json]`, a
        # method's bench opt-out, a capsule param
        "no_generate",
        "context_manager",
        "sample_type",
        "enabled",
        "bench",
        "retain",
        # a state row
        "opaque",
        "no_ctor",
        "controllable",
        # a composer field / source field
        "bytes",
        "complex",
        "parse_why",
        # a composer's `[module.X.composer]`, `[module.X.json]`, segments
        "stream",
        "to_dict",
        "from_json_why",
        "from_file_why",
        "flat_sources",
        # a kind module: a getter's cache, a create / init / method arg,
        # a `[[depends_on]]` row
        "cache",
        "kwonly",
        "link",
        "test_only",
        # a capsule / composer method: the caller supplies the out buffer
        "caller_out",
        # a `[codec.X]` table's decode policy, and a codec property's
        # override of it
        "scalar_collapse",
        # a method or function param: an output buffer (only there:
        # :data:`_FLAG_KIND_SCOPE`)
        "out",
    }
)

FLAG_KEYS = FLAG_KEYS | UNTYPED_FLAG_KEYS

#: The values a flag may hold: a TOML bool, or the string form jm writes for
#: the keys it has always written quoted (``perf = "false"``).
FLAG_SPELLINGS = (True, False, "true", "false")

#: The flag spellings an older jm wrote and nothing reads: before gh-2046 its
#: writer put a TOML bool through ``str()`` in quotes, so ``streamable =
#: true`` came back ``"True"``. Only that writer produced them, so ``jm
#: upgrade`` respells each to the bool it was (gh-2120).
PYTHON_SPELLINGS = {"True": True, "False": False}

#: The flags whose own load check already refuses everything but a TOML
#: bool, in a message that says what the switch is for (gh-1722's ``why``,
#: gh-2552's ``create_why``, gh-2584's ``status_out``, gh-2327's
#: ``retain``, gh-1883's ``short_out``, ``no_count``, and a composer's
#: ``from_json_why`` / ``from_file_why`` / gh-1735's ``parse_why``).
#: :func:`flag_errors` leaves them
#: to it, so each is refused once; the ``jm upgrade`` respell still reaches
#: them.
BOOL_ONLY_FLAGS = frozenset(
    {
        "why",
        "create_why",
        "status_out",
        "retain",
        "short_out",
        "no_count",
        "from_json_why",
        "from_file_why",
        "parse_why",
    }
)


def truthy(value: object) -> bool:
    """Whether a manifest flag's *value* is on: the one reading of a flag.

    ``true`` (a TOML bool) and ``"true"`` (the string form jm writes for
    the keys it has always quoted) are on; ``false``, ``"false"`` and an
    absent key (``None``) are off. :func:`flag_errors` refuses every other
    value at load for every key in :data:`FLAG_KEYS`, so by the time a
    reader asks, *value* is one of :data:`FLAG_SPELLINGS` or absent -- a
    spelling this would read as off without meaning it, such as the
    ``"True"`` an older jm wrote (gh-2120), never reaches it.

    Examples
    --------
    >>> [truthy(v) for v in (True, "true", False, "false", None)]
    [True, True, False, False, False]
    """
    return value is True or value == "true"


def is_set(table: dict, key: str) -> bool:
    """Whether *key* is set in *table*: a flag through :func:`truthy`, any
    other key by its truth.

    For a loop over a list of keys that mixes flags with other keys (a
    list of shapes a function may declare): ``table.get(key)`` there read
    ``why = "false"`` as set, which only the flags' own reader gets right.

    Examples
    --------
    >>> row = {"why": "false", "out_size": "n", "variable_output": False}
    >>> [is_set(row, k) for k in ("why", "out_size", "variable_output")]
    [False, True, False]
    """
    value = table.get(key)
    return truthy(value) if key in FLAG_KEYS else bool(value)


#: The flags of the tables :data:`KIND_KEYS` has no vocabulary for: each
#: scope is a table jm reads flags from that no ``unknown_keys`` walk
#: checks -- ``[project]``, a ``[codec.X]`` and its entries -- and a plain
#: (kind-less) module. The one place :func:`typed_tables` takes a flag from
#: outside :data:`KIND_KEYS`.
_UNTYPED_SCOPES = {
    "project": frozenset(
        {"perf", "pytest", "pytest_benchmark", "strict_examples"}
    ),
    "codec": frozenset({"scalar_collapse"}),
    "codec entry": frozenset({"bytes"}),
    "object module": _SHARED_MODULE_KEYS,
    # gh-2955: an `extra_link_libs` table row; `row_errors` checks the
    # rest of it.
    "link lib": frozenset({"name", "test_only", "doc"}),
}

#: Keys a typed vocabulary does not list that are still a flag on it: a
#: container property's override of its codec's decode policy.
_EXTRA_SCOPE_FLAGS = {"property": frozenset({"scalar_collapse"})}

#: Keys that are a flag only on the table kinds named, where another table
#: kind that lists the key holds text in it: a kind module's getter says
#: ``out = "<C type>"``, a property's ``out`` is a type, where a method's
#: param says ``out = true``.
_FLAG_KIND_SCOPE = {"out": frozenset({"param", "function param"})}


def _scope_keys(scope: str) -> frozenset:
    """The keys that may be a flag on a table of kind *scope*."""
    vocab = _UNTYPED_SCOPES.get(scope)
    if vocab is None:
        vocab = KIND_KEYS[scope]
    return (vocab | _EXTRA_SCOPE_FLAGS.get(scope, frozenset())) & FLAG_KEYS


def _rows(path: "tuple[str, ...]", table: object, key: str):
    """``(path, row)`` for each table in the array ``table[key]``.

    A row is named by its ``name`` when it has one, else by its index
    (``o.init_params[w]``). A non-table row, or a *key* that holds no
    array, yields nothing: the key walk names those.
    """
    rows = table.get(key) if isinstance(table, dict) else None
    if not isinstance(rows, list):
        return
    for i, row in enumerate(rows):
        if isinstance(row, dict):
            name = row.get("name")
            tag = name if isinstance(name, str) and name else str(i)
            yield (*path, f"{key}[{tag}]"), row


def _method_tables(path, owner):
    """A method row and its params, for every ``methods`` row of *owner*."""
    for mpath, m in _rows(path, owner, "methods"):
        yield mpath, m, "method"
        for ppath, p in _rows(mpath, m, "params"):
            yield ppath, p, "param"


def _object_tables(path, body):
    """An object's table, and every row table it can hold flags in."""
    yield path, body, "object"
    for key, scope in (
        # gh-2954: the same row a kind module's `depends_on` holds.
        ("depends_on", "kind depends_on"),
        ("extra_link_libs", "link lib"),
        ("state", "state"),
        ("init_params", "init_param"),
        ("properties", "property"),
        ("extra_methods", "extra_method"),
    ):
        for rpath, row in _rows(path, body, key):
            yield rpath, row, scope
    yield from _method_tables(path, body)
    for vpath, view in _rows(path, body, "views"):
        yield vpath, view, "view"
        for key, scope in (
            ("init_params", "init_param"),
            ("properties", "property"),
        ):
            for rpath, row in _rows(vpath, view, key):
                yield rpath, row, scope
        yield from _method_tables(vpath, view)


def _module_tables(path, data):
    """A module's table, and every sub-table it can hold flags in.

    The shapes are the ones the key walk reads -- :data:`KIND_TABLE_VOCAB`,
    :data:`KIND_DICT_TABLE_VOCAB`, :data:`KIND_NESTED_VOCAB` -- so a table
    that walk checks is a table this one reads.
    """
    kind = data.get("kind")
    face = f"{kind} module" if f"{kind} module" in KIND_KEYS else None
    yield path, data, face or "object module"
    for lpath, row in _rows(path, data, "extra_link_libs"):
        yield lpath, row, "link lib"
    for fpath, fn in _rows(path, data, "functions"):
        yield fpath, fn, "function"
        for ppath, p in _rows(fpath, fn, "params"):
            yield ppath, p, "function param"
    if face is None:
        return
    for (k, tbl), scope in KIND_TABLE_VOCAB.items():
        if k != kind:
            continue
        for rpath, row in _rows(path, data, tbl):
            yield rpath, row, scope
            for nested, nscope in (
                ("args", "kind method arg"),
                ("fields", "kind getter field"),
                ("init_params", "kind init_param"),
                ("params", "function param"),
            ):
                for ipath, item in _rows(rpath, row, nested):
                    yield ipath, item, nscope
    for (k, tbl), scope in KIND_DICT_TABLE_VOCAB.items():
        body = data.get(tbl)
        if k != kind or not isinstance(body, dict):
            continue
        tpath = (*path, tbl)
        yield tpath, body, scope
        for (k2, outer, inner), nscope in KIND_NESTED_VOCAB.items():
            if (k2, outer) != (kind, tbl):
                continue
            val = body.get(inner)
            if isinstance(val, dict):
                yield (*tpath, inner), val, nscope
            else:
                for rpath, row in _rows(tpath, body, inner):
                    yield rpath, row, nscope


def typed_tables(tree: object):
    """Yield ``(path, table, scope)`` for every table that can hold a flag.

    The one typed walk of a manifest's flags (gh-2840): *scope* names the
    table's kind -- a :data:`KIND_KEYS` key, or one of
    :data:`_UNTYPED_SCOPES` -- and a key is a flag only where its scope's
    vocabulary lists it (:func:`flag_values`). A manifest is walked by what
    each table IS, not by what a key is called: ``why`` is a bool on a
    method and prose in a composer field's ``exclusive`` row, ``single`` a
    flag on a method and an enumerator's name. *tree* is a merged manifest,
    one fragment, or a ``tomlkit`` document; a component is every top-level
    table that is not a reserved section (`_config.NOT_COMPONENTS`).

    Examples
    --------
    >>> cfg = {"project": {"perf": "true"}, "o": {"state": [
    ...     {"name": "g"}], "methods": [{"name": "m", "params": [
    ...     {"name": "p"}]}]}, "enum": [{"name": "e"}]}
    >>> [(".".join(p), s) for p, _t, s in typed_tables(cfg)]
    ... # doctest: +NORMALIZE_WHITESPACE
    [('project', 'project'), ('o', 'object'), ('o.state[g]', 'state'),
     ('o.methods[m]', 'method'), ('o.methods[m].params[p]', 'param')]
    """
    from ._config import NOT_COMPONENTS

    if not isinstance(tree, dict):
        return
    for top, body in tree.items():
        if not isinstance(body, dict):
            continue
        if top == "project":
            yield ("project",), body, "project"
        elif top == "codec":
            for name, cdc in body.items():
                if isinstance(cdc, dict):
                    cpath = ("codec", str(name))
                    yield cpath, cdc, "codec"
                    for epath, e in _rows(cpath, cdc, "entries"):
                        yield epath, e, "codec entry"
        elif top == "module":
            for mid, data in body.items():
                if isinstance(data, dict):
                    yield from _module_tables(("module", str(mid)), data)
        elif top not in NOT_COMPONENTS:
            yield from _object_tables((str(top),), body)


def flag_values(tree: object):
    """Yield ``(path, table, key)`` for every flag key in *tree*.

    The one walk of the manifest's flags, shared by the load refusal
    (:func:`flag_errors`) and the ``jm upgrade`` respell, so the two cannot
    disagree about which keys are flags. It walks :func:`typed_tables`, and
    a key is a flag only on a table whose kind's vocabulary lists it
    (gh-2840): by name alone, an enum's ``enumerators = { single = 0 }``
    was refused as a flag and a prose ``why`` in a composer row would have
    been respelled.

    Examples
    --------
    >>> cfg = {"o": {"streamable": True, "init_params": [
    ...     {"name": "w", "optional": "false"}]}}
    >>> [(".".join(p), k) for p, _t, k in flag_values(cfg)]
    [('o', 'streamable'), ('o.init_params[w]', 'optional')]

    A name that is not a flag where it sits is not one, and ``out`` is a
    flag only on a param row:

    >>> cfg = {"enum": [{"name": "m", "enumerators": {"single": 0}}],
    ...     "module": {"m": {"functions": [{"name": "f", "params": [
    ...     {"name": "o", "out": True}]}]}}}
    >>> [(".".join(p), k) for p, _t, k in flag_values(cfg)]
    [('module.m.functions[f].params[o]', 'out')]

    A row's flag holding a list or an inline table is a flag (with a value
    :func:`flag_errors` refuses):

    >>> cfg = {"o": {"init_params": [{"name": "w", "optional": {}}],
    ...        "mutable": []}}
    >>> [(".".join(p), k) for p, _t, k in flag_values(cfg)]
    [('o', 'mutable'), ('o.init_params[w]', 'optional')]
    """
    for path, table, scope in typed_tables(tree):
        flags = _scope_keys(scope)
        for key in table:
            if key in flags and scope in _FLAG_KIND_SCOPE.get(key, (scope,)):
                yield path, table, key


def flag_errors(cfg: dict) -> "list[str]":
    """Every flag in *cfg* holding a value that is not a flag, by key.

    Asked at load (`_config.load`), before anything reads a flag.
    :func:`truthy` reads anything but ``true`` / ``"true"`` as off, so a
    value outside :data:`FLAG_SPELLINGS` would switch the feature off in
    silence: a manifest an older jm rewrote says ``streamable = "True"``,
    and ``apply`` rendered no ``stream()`` and exited 0 (gh-2120). That
    spelling is refused with the command that repairs it; any other is
    refused as the mistake it is.

    Examples
    --------
    >>> print(flag_errors({"o": {"streamable": "True"}})[0])
    ... # doctest: +NORMALIZE_WHITESPACE
    o: streamable = "True" is the Python spelling an older jm wrote for
    true, and jm reads only true or false; run `just-makeit upgrade`,
    which respells it (gh-2120)
    >>> print(flag_errors({"project": {"perf": "yes"}})[0])
    project: perf = 'yes' must be true or false
    >>> flag_errors({"o": {"streamable": "true", "mutable": False}})
    []
    >>> flag_errors({"project": {"bench": {"timeout": 5}}})
    []
    """
    out: "list[str]" = []
    for path, table, key in flag_values(cfg):
        if key in BOOL_ONLY_FLAGS:
            continue
        value = table[key]
        # By type first: ``1 == True``, so a bare membership test would
        # take ``1`` and ``0`` as flags.
        if isinstance(value, (bool, str)) and value in FLAG_SPELLINGS:
            continue
        where = ".".join(path) or "(top level)"
        if isinstance(value, str) and value in PYTHON_SPELLINGS:
            out.append(
                f'{where}: {key} = "{value}" is the Python spelling an '
                f"older jm wrote for {value.lower()}, and jm reads only true "
                "or false; run `just-makeit upgrade`, which respells it "
                "(gh-2120)"
            )
        else:
            out.append(f"{where}: {key} = {value!r} must be true or false")
    return out


#: Every manifest list whose entry is a name or a table naming a link
#: item, and the keys such a table may carry (gh-2954, gh-2955). One
#: declaration: :func:`row_errors` checks exactly these.
ROW_LISTS = {
    "depends_on": KIND_DEPENDS_ON_KEYS,
    "extra_link_libs": _UNTYPED_SCOPES["link lib"],
}


#: The issue each list's rows are refused under, for the message.
ROW_ISSUES = {"depends_on": "gh-2954", "extra_link_libs": "gh-2955"}


def row_errors(cfg: dict) -> "list[str]":
    """Every ``depends_on`` or ``extra_link_libs`` entry jm cannot read, by
    place (gh-2954, gh-2955).

    An entry is a name, or a table with a ``name``. Refused rather than
    warned about, as an unknown key elsewhere is: the table says what must
    NOT ship, so a row read without its ``testonly`` or its missing name is
    read as shipped, and nothing downstream can tell. A ``test_only`` that
    is not a flag is :func:`flag_errors`'. A ``kind`` module has no C test,
    so its ``extra_link_libs`` are names only.

    Examples
    --------
    >>> row_errors({"o": {"depends_on": ["a", {"name": "b"}],
    ...                   "extra_link_libs": ["m"]}})
    []
    >>> (err,) = row_errors(
    ...     {"o": {"extra_link_libs": [{"name": "a", "testonly": True}]}})
    >>> print(err)  # doctest: +NORMALIZE_WHITESPACE
    o.extra_link_libs[0]: unknown key `testonly`; extra_link_libs takes
    `doc`, `name`, `test_only` (gh-2955)
    >>> row_errors({"o": {"depends_on": "a"}})
    ["o.depends_on: must be a list, got 'a' (gh-2954)"]
    """
    from ._config import components

    tables = [(name, cfg.get(name)) for name in components(cfg)]
    tables += [
        (f"module.{mod}", data)
        for mod, data in (cfg.get("module") or {}).items()
    ]
    out: "list[str]" = []
    for where, table in tables:
        if not isinstance(table, dict):
            continue
        for key, known in ROW_LISTS.items():
            if key not in table:
                continue
            # gh-1432: a plain module's `depends_on` is read by nothing; it
            # is warned about as dropped (`unknown_keys`), not refused.
            if (
                key == "depends_on"
                and where.startswith("module.")
                and not table.get("kind")
            ):
                continue
            rows = table[key]
            issue = ROW_ISSUES[key]
            if not isinstance(rows, list):
                out.append(
                    f"{where}.{key}: must be a list, got {rows!r} ({issue})"
                )
                continue
            takes = ", ".join(f"`{k}`" for k in sorted(known))
            names_only = key == "extra_link_libs" and bool(
                where.startswith("module.") and table.get("kind")
            )
            for i, row in enumerate(rows):
                at = f"{where}.{key}[{i}]"
                if names_only and isinstance(row, dict):
                    out.append(
                        f"{at}: a {table['kind']} module has no C test, so "
                        "its link libraries are names only (gh-2955)"
                    )
                    continue
                name = row.get("name") if isinstance(row, dict) else row
                if not isinstance(name, str) or not name:
                    out.append(
                        f"{at}: must be a name or a table with a `name` "
                        f"({issue})"
                    )
                    continue
                out += [
                    f"{at}: unknown key `{k}`; {key} takes {takes} ({issue})"
                    for k in (row if isinstance(row, dict) else ())
                    if k not in known and not k.startswith("_")
                ]
    return out


def default_values(tree: object, path: "tuple[str, ...]" = ()):
    """Yield ``(path, row)`` for every row of *tree* that carries a
    ``default``.

    The one walk of the manifest's defaults, as :func:`flag_values` is of
    its flags: a ``default`` is a key of a ROW (a state field, an init
    param, a method or function param, a composer field, an app flag,
    a group field, ...), so a table that merely nests is walked and not
    read. *path* names where the row sits, a row by its ``name``.

    Examples
    --------
    >>> cfg = {"o": {"state": [{"name": "g", "default": True}],
    ...        "methods": [{"name": "m", "params": [
    ...            {"name": "k", "default": "1"}]}]}}
    >>> [(".".join(p), r["default"]) for p, r in default_values(cfg)]
    [('o.state[g]', True), ('o.methods[m].params[k]', '1')]
    """
    if isinstance(tree, dict):
        for key, value in tree.items():
            if isinstance(value, (dict, list)):
                yield from default_values(value, (*path, str(key)))
    elif isinstance(tree, list):
        for i, row in enumerate(tree):
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            tag = name if isinstance(name, str) and name else str(i)
            *head, last = path or ("",)
            here = (*head, f"{last}[{tag}]")
            if "default" in row:
                yield here, row
            yield from default_values(row, here)


def default_errors(cfg: dict) -> "list[str]":
    """Respell a TOML bool ``default`` of a ``bool`` row, and name every
    other ``default`` that is not a string.

    A default is C source text (``default = "0.5"``, ``"N_DEF"``), so jm
    reads it as a string everywhere and a TOML value of another type
    crashed ``apply`` in whichever reader first called ``.strip()`` on it
    (gh-2820). ``default = true`` is the natural spelling for a ``bool``
    field and is valid TOML, so on a row whose ``type`` is ``bool`` it is
    accepted and rewritten IN *cfg* to ``"true"`` / ``"false"`` -- the
    spelling jm writes, never ``str(True)``, which is ``"True"`` and which
    `default_type_error` refuses (gh-2137). Any other non-string default
    (a bool on a non-bool row, a number, a list) is returned as one line
    naming the row, for the caller to refuse.

    Asked at load (`_config.load`), before anything reads a default, so
    every reader -- apply, status, bind -- sees the one spelling.

    Examples
    --------
    >>> cfg = {"o": {"state": [{"name": "g", "type": "bool",
    ...        "default": True}]}}
    >>> default_errors(cfg), cfg["o"]["state"][0]["default"]
    ([], 'true')
    >>> print(default_errors({"o": {"state": [
    ...     {"name": "n", "type": "int", "default": 5}]}})[0])
    ... # doctest: +NORMALIZE_WHITESPACE
    o.state[n]: default = 5 must be a string holding a C expression:
    write it as a string (`default = "5"`); only a bool field takes true
    or false
    >>> print(default_errors({"o": {"state": [
    ...     {"name": "n", "type": "int", "default": True}]}})[0])
    ... # doctest: +NORMALIZE_WHITESPACE
    o.state[n]: default = True must be a string holding a C expression:
    this row's type is 'int', not bool; write its integer form
    (`default = "1"`) or a C expression
    """
    out: "list[str]" = []
    for path, row in default_values(cfg):
        value = row["default"]
        if isinstance(value, str):
            continue
        if isinstance(value, bool) and row.get("type") == "bool":
            row["default"] = "true" if value else "false"
            continue
        if isinstance(value, bool):
            # Before the number branch: bool is an int subclass, and
            # `"True"` is a spelling `default_type_error` refuses.
            hint = '"1"' if value else '"0"'
            advice = (
                f"this row's type is {row.get('type', 'unset')!r}, not "
                f"bool; write its integer form (`default = {hint}`) or a "
                "C expression"
            )
        else:
            hint = f'"{value}"' if isinstance(value, (int, float)) else '"..."'
            advice = (
                f"write it as a string (`default = {hint}`); only a bool "
                "field takes true or false"
            )
        out.append(
            f"{'.'.join(path)}: default = {value!r} must be a string "
            f"holding a C expression: {advice}"
        )
    return out


def warn_unknown_keys(cfg: dict, stream=None) -> list:
    """Print one ``warning:`` line per unrecognised key, deduplicated.

    Returns the messages emitted (for tests). Emits nothing — and costs one
    dict walk — for a manifest jm generated, which is the common case. Once
    per process (`_report.warn` ``once``): a command that loads the manifest
    several times (``jm apply`` loads the real tree and its temp scaffold)
    says each thing once.
    """
    out = []
    for unknown in unknown_keys(cfg):
        text = unknown.message()
        if _report.warn(text, gates=False, stream=stream, once=True):
            out.append(text)
    return out


#: gh-2962: every manifest key whose value names a FILE of the project, and
#: how. ``"include"`` is a header spelled as ``#include "<value>"`` finds it
#: (a method's or init param's `header`, a view's, a composer field's, a
#: serializer's, a module's or generator's `header`, a header-only core's
#: `core_header`); ``"root"`` is a path relative to the project root, with an
#: optional ``::function`` after it (every `*_impl_file`). The ONE list
#: `jm remove` reads to refuse deleting a file something still names, and
#: `status` reads to know a param header is still named.
#: `tests/test_gh2962_remove_referrers.py` holds it to every key this module
#: and `_config` register: a key whose name suggests a path and is in
#: neither this table nor `FILE_KEYS_NOT_FILES` fails there.
FILE_KEYS = {
    "header": "include",
    "core_header": "include",
    "impl_file": "root",
    "create_impl_file": "root",
    "reset_impl_file": "root",
    "destroy_impl_file": "root",
}
#: Keys that look like paths and are not a file a remove can delete, and why.
FILE_KEYS_NOT_FILES = {
    "header_only": "a flag",
    "impl": "an inline C body",
    "create_impl": "an inline C body",
    "reset_impl": "an inline C body",
    "destroy_impl": "an inline C body",
    "extra_include_dirs": "directories the build searches, not files",
    "include_dir": "a directory the build searches",
    "include": "the name of a table, not a path",
    "source": "the name of a table, not a path",
    "sources": "a struct member's name",
    "sources_member": "a struct member's name",
    "flat_sources": "a struct member's name",
    "from_file_fn": "a C function's name",
    "from_file_why": "a C function's name",
}


def file_refs(table: str, node: object) -> "list[tuple[str, str, str, str]]":
    """Every :data:`FILE_KEYS` entry under *node*, at any depth, as
    ``(where, key, how, value)``.

    *where* names the member holding it: ``[[fir.methods]] push, param t``,
    ``[module.dsp]``. *value* is as written, except that a ``root`` path
    loses its ``::function``.

    >>> t = {"methods": [{"name": "push", "params": [
    ...     {"name": "t", "header": "x/y.h"}]}], "impl_file": "a.h::f"}
    >>> for r in file_refs("fir", t):
    ...     print(r)
    ('[[fir.methods]] push, param t', 'header', 'include', 'x/y.h')
    ('[fir]', 'impl_file', 'root', 'a.h')
    """
    out: "list[tuple[str, str, str, str]]" = []

    def label(trail: "list[tuple[str, str]]") -> str:
        if not trail:
            return f"[{table}]"
        first, name = trail[0]
        text = f"[[{table}.{first}]] {name}"
        for key, nm in trail[1:]:
            text += f", {key.removesuffix('s')} {nm}"
        return text

    def walk(n: object, trail: "list[tuple[str, str]]") -> None:
        if isinstance(n, dict):
            for key, value in n.items():
                how = FILE_KEYS.get(key)
                if how and isinstance(value, str) and value:
                    if how == "root":
                        value = value.partition("::")[0]
                    out.append((label(trail), key, how, value))
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            name = str(
                                item.get("name")
                                or item.get("class_name")
                                or "?"
                            )
                            walk(item, [*trail, (key, name)])
                        else:
                            walk(item, trail)
                else:
                    walk(value, trail)
        elif isinstance(n, (list, tuple)):
            for item in n:
                walk(item, trail)

    walk(node, [])
    return out


def header_values(node: object) -> "list[str]":
    """Every header path (a :data:`FILE_KEYS` ``"include"`` key) under *node*.

    >>> header_values({"a": [{"header": "x/y.h", "n": 1}], "core_header": "z"})
    ['x/y.h', 'z']
    >>> header_values(None)
    []
    """
    return [v for _w, _k, how, v in file_refs("", node) if how == "include"]
