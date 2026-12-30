"""One shape for a single-record result, shared by every face (gh-646).

A method declared ``single = true`` with ``result_fields`` returns one named
record. The C binding builds it as a ``PyStructSequence`` -- a tuple subclass
whose fields are also reachable by name -- and the ``.pyi`` describes it to the
type checker.

Before gh-646 the two faces described that record differently and neither
described it fully: the C descriptor passed ``NULL`` for the type doc and
``NULL`` for every field doc, so ``help(ToneMetrics)`` was empty and
``ToneMetrics.enob`` carried no text; the ``.pyi`` annotated the return as a
bare ``tuple[float, float]``, which types unpacking but leaves ``r.enob``
unknown to the checker and undocumented to the reader. Three writers needed the
same four answers -- the record's public name, its qualified name, its fields
with their docs, and its own doc -- so they live here once rather than as three
derivations that agree until one of them is edited.

Doc sources, in precedence order, for both the record and each field:

1. the manifest -- ``record_doc`` on the method, ``doc =`` on a result field;
2. the sacred header's trailing ``///<`` / ``/**<`` member doc for a field of
   that name (gh-671), which is where a C author has usually already written
   it;
3. for the record only, a CPython-style synopsis (``ToneMetrics(enob, sfdr)``)
   -- factual rather than invented prose, and the same shape CPython's own
   struct sequences carry.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

from . import _types as T
from ._keys import is_set
from ._docstring import struct_member_doc
from ._outbuf import sizing_param
from ._keys import truthy


class RecordField(NamedTuple):
    """One field of a single-record result: its name, C type, and doc."""

    name: str
    ctype: str
    doc: str


def parse_result_field(val: str, face: str) -> dict:
    """Parse one ``--result-field name:type[:doc]`` argument.

    ``jm method`` and ``jm function`` both take this flag and each had its own
    copy of the split-and-validate, so gh-646's optional third component would
    have had to be added twice.

    Parameters
    ----------
    val : str
        The flag's argument.
    face : str
        ``"method"`` or ``"function"``, the command reading it: an array
        type is refused naming what that command takes instead.

    Raises
    ------
    ValueError
        With the message the CLI prints, when the spelling is wrong or the type
        is not a scalar jm can convert.

    Examples
    --------
    >>> parse_result_field("enob:double", "method")
    {'name': 'enob', 'type': 'double'}
    >>> parse_result_field("enob:double:Effective bits.", "method")
    {'name': 'enob', 'type': 'double', 'doc': 'Effective bits.'}
    """
    if ":" not in val:
        raise ValueError(f"--result-field '{val}' must be name:type[:doc]")
    # At most two splits, so the doc itself may contain colons.
    name, ctype, *rest = val.split(":", 2)
    if ctype not in T._CTYPE_META:
        hint = T.result_field_array_hint(ctype, face)
        raise ValueError(
            f"--result-field type '{ctype}' is not a scalar.\n"
            + (f"{hint}\n" if hint else "")
            + f"Supported: {', '.join(sorted(T._CTYPE_META))}"
        )
    out = {"name": name, "type": ctype}
    doc = rest[0].strip() if rest else ""
    if doc:
        out["doc"] = doc
    return out


def is_record(m: dict) -> bool:
    """True when *m* returns ONE named record (a ``PyStructSequence``)."""
    return truthy(m.get("single")) and bool(m.get("result_fields"))


def is_record_list(m: dict) -> bool:
    """True when *m* returns a LIST of records, a ``list[tuple]`` (gh-2184).

    The third shape beside :func:`is_record` and :func:`is_record_array`:
    ``result_fields`` with neither ``single`` nor a record array. Its
    kernel fills ``rec_t *result`` up to ``max_results`` and returns the
    count, and it is the one shape whose binding reads a header-declared
    ``<c>_<m>_max_out`` as the size of that buffer.

    Examples
    --------
    >>> rf = [{"name": "i", "type": "int"}]
    >>> is_record_list({"result_fields": rf})
    True
    >>> is_record_list({"result_fields": rf, "single": True})
    False
    >>> is_record_list({"result_fields": rf, "variable_output": True,
    ...                 "record_dtype": "rec_t"})
    False
    >>> is_record_list({"variable_output": True})
    False
    """
    return (
        bool(m.get("result_fields"))
        and not is_record(m)
        and not is_record_array(
            truthy(m.get("variable_output")),
            m.get("record_dtype"),
            truthy(m.get("borrow")),
        )
    )


def consumed_fn(m: dict) -> str:
    """The C function a list-of-records method re-offers its input through.

    gh-2204. ``consumed_fn = "<fn>"`` names ``size_t <fn>(const <state> *)``:
    how much of its input block the kernel's LAST call took. A kernel whose
    output cannot be bounded before the call (a detector's hit count depends
    on the data) stops when its ``result`` buffer is full; with this declared
    the binding offers it the rest of the input, call after call, and returns
    every record. Author-named, so it is spelled as written (the ``*_fn``
    rule, `_csym.AUTHOR_NAMED_KEYS`). ``""`` when undeclared.

    Examples
    --------
    >>> consumed_fn({"consumed_fn": " det_consumed "})
    'det_consumed'
    >>> consumed_fn({})
    ''
    """
    return str(m.get("consumed_fn", "") or "").strip()


def consumed_fn_why_not(m: dict, what: str) -> str:
    """Why *m*'s ``consumed_fn`` cannot be honoured, or ``""`` (gh-2204).

    Asked by the manifest loader and by ``jm method`` before it writes, so
    every face refuses the same declarations. Each refusal is a key that
    would otherwise be stored and then do nothing:

    - the method is neither a list of records, whose binding offers the rest
      again, nor ``variable_output``, whose binding raises when input is left
      (gh-3175). No other shape's kernel fills a buffer and can stop short.
    - the method has no array input. What is re-offered is the rest of the
      ``arg_type`` block; a ``variable_output`` method may take its input as
      an array param, the one its output is sized from.
    - the value is not a C identifier: it is emitted as a call.

    Examples
    --------
    >>> rf = [{"name": "i", "type": "int"}]
    >>> ok = {"arg_type": "float", "result_fields": rf, "consumed_fn": "f"}
    >>> consumed_fn_why_not(ok, "m")
    ''
    >>> consumed_fn_why_not({**ok, "single": True}, "m").split(":")[0]
    'm'
    >>> vo = {"variable_output": True, "consumed_fn": "f"}
    >>> consumed_fn_why_not({**vo, "arg_type": "float"}, "m")
    ''
    >>> "Drop consumed_exact" in consumed_fn_why_not(
    ...     {**ok, "consumed_exact": False}, "m")
    True
    >>> x = [{"name": "x", "type": "float[]"}]
    >>> consumed_fn_why_not({**vo, "params": x}, "m")
    ''
    >>> "no array input" in consumed_fn_why_not(vo, "m")
    True
    >>> "no array input" in consumed_fn_why_not({**ok, "arg_type": "void"},
    ...                                         "m")
    True
    >>> "C function name" in consumed_fn_why_not({**ok, "consumed_fn": "1x"},
    ...                                          "m")
    True
    """
    fn = consumed_fn(m)
    if not truthy(m.get("consumed_exact", True)) and not (
        fn and truthy(m.get("variable_output", False))
    ):
        return (
            f"{what}: consumed_exact = false leaves the counts out of the "
            "error a variable_output method with a consumed_fn raises, and "
            "this method raises none. Drop consumed_exact."
        )
    if not fn:
        return ""
    from ._borrow import _is_c_identifier

    has_arg = str(m.get("arg_type", "void") or "void").strip() != "void"
    if truthy(m.get("variable_output", False)):
        if not has_arg and sizing_param(False, m.get("params") or []) is None:
            return (
                f"{what}: consumed_fn '{fn}' says how much of its input a "
                "call took, and this method has no array input. Drop "
                "consumed_fn."
            )
    elif not is_record_list(m):
        return (
            f"{what}: consumed_fn '{fn}' re-offers the input a "
            "list-of-records kernel left when its result buffer filled, "
            "and this method does not return a list of records "
            "(result_fields with neither single nor record_dtype), nor is "
            "it variable_output. Drop consumed_fn."
        )
    elif not has_arg:
        return (
            f"{what}: consumed_fn '{fn}' advances the method's input block "
            "past what the last call took, and this method has no array "
            "input (arg_type is void). Give it an arg_type, or drop "
            "consumed_fn."
        )
    if not _is_c_identifier(fn):
        return (
            f"{what}: consumed_fn '{fn}' is not a C function name; it is "
            "emitted as a call in the generated binding."
        )
    return ""


def is_record_array(
    variable_output: object, record_dtype: object, borrow: object
) -> bool:
    """True when a method returns an ARRAY of records — a structured ndarray.

    The peer of :func:`is_record`, which answers the same question for a
    *single* record. Both exist because ``result_fields`` alone does not say
    which shape is meant: with ``single`` it is one ``PyStructSequence``, with
    ``record_dtype`` it is one structured ndarray of rows, and with neither it
    is a ``list[tuple]``.

    **This was spelled inline in four places** — ``_method``'s prototype
    builder and its stub dispatch, and ``_context/_methods``' declaration and
    return-annotation chains. Four copies of one predicate is what drifts, and
    it has: gh-788's note records that when two of those chains disagreed, the
    generated declaration described a kernel the binding never called.

    Taking the flags rather than the method dict, because that is what all
    call sites have in scope at the point they ask.

    **``record_dtype`` names the ELEMENT TYPE; it does not say who owns the
    buffer** (gh-1310). It required ``variable_output`` until a borrow needed
    the same element type, because every record array that existed when it was
    written happened to be variable-output — one flag standing in for a second
    question, the same shape as ``allow_none`` meaning "is this a ctor". The
    two owners stay mutually exclusive (``_borrow.why_not`` refuses them
    together); what is shared is the *shape* of the result.

    ``borrow`` is a **required** argument rather than one defaulting to
    ``False`` on purpose. A call site that had not heard of it would otherwise
    keep answering ``False`` for a borrowed record and silently render the
    ``list[tuple]`` shape — which is exactly the drift this predicate was
    extracted to end, arriving through the fix for it. Required, a stale
    caller is a ``TypeError`` the suite reports by name.

    Examples
    --------
    >>> is_record_array(True, "dp_tlm_rec_t", False)
    True
    >>> is_record_array(False, "dp_tlm_rec_t", True)    # a borrowed record
    True
    >>> is_record_array(False, "dp_tlm_rec_t", False)   # a bare record_dtype
    False
    >>> is_record_array(True, "", False)                # plain variable_output
    False
    >>> is_record_array(False, "", True)                # a scalar borrow
    False
    """
    return bool(record_dtype) and (bool(variable_output) or bool(borrow))


def public_name(m: dict) -> str:
    """The record's public Python type name.

    A manifest ``record_name`` (gh-257) wins outright; otherwise the name is
    derived from the C return type by dropping a ``_t`` suffix and camel-casing
    what is left, so ``tone_metrics_t`` becomes ``ToneMetrics``.

    Examples
    --------
    >>> public_name({"record_name": "ToneMetrics"})
    'ToneMetrics'
    >>> public_name({"return_type": "tone_metrics_t"})
    'ToneMetrics'
    >>> public_name({"return_type": ""})
    'Record'
    """
    if m.get("record_name"):
        return str(m["record_name"])
    rt = str(m.get("return_type", ""))
    base = rt[:-2] if rt.endswith("_t") else rt
    return "".join(w.capitalize() for w in base.split("_") if w) or "Record"


def qualified_name(m: dict, module_tp: str = "<<module_tp>>") -> str:
    """The dotted name the structseq reports as ``type(r).__name__``.

    A manifest ``record_module`` (gh-261) names the module outright
    (``doppler.measure.ToneMetrics``). Otherwise the record is qualified by
    the module its binding's classes are imported from: the ``module_tp``
    slot the class's own ``tp_name`` uses (gh-1486), left for ``render`` to
    fill because the package is not known here. It was the bare C component
    name, which ``__module__`` then reported and pickle could not import.

    *module_tp* is that package when the caller knows it. A module
    function's wrapper (gh-2755) is spliced into the aggregator as rendered
    text, with no ``render`` pass left to fill the slot, so the aggregator
    passes the package it already derived for the module.

    >>> qualified_name({"record_name": "Tone"})
    '<<module_tp>>.Tone'
    >>> qualified_name({"record_name": "Tone"}, "p.dsp")
    'p.dsp.Tone'
    >>> qualified_name({"record_name": "Tone", "record_module": "p.dsp"})
    'p.dsp.Tone'
    """
    module = m.get("record_module") or module_tp
    return f"{module}.{public_name(m)}"


def c_struct(m: dict) -> str:
    """The C struct *m*'s ``result_fields`` are fields OF, or ``""``.

    ``record_dtype`` names the element struct outright. A ``single`` record's
    kernel returns the struct by value, so its ``return_type`` is the struct.
    The list-of-tuples shape has no struct at all -- its columns are written
    to separate buffers -- so it answers ``""``.

    Examples
    --------
    >>> c_struct({"record_dtype": "dp_tlm_rec_t"})
    'dp_tlm_rec_t'
    >>> c_struct({"single": True, "return_type": "struct tone_meas"})
    'tone_meas'
    >>> c_struct({"result_fields": [{"name": "n", "type": "int"}]})
    ''
    """
    if m.get("record_dtype"):
        return str(m["record_dtype"])
    if truthy(m.get("single")):
        rt = str(m.get("return_type") or "").strip()
        return rt[len("struct ") :].strip() if rt.startswith("struct ") else rt
    return ""


def declared(records: "list[dict] | None", name: str) -> dict:
    """The declared record called *name*, or ``{}`` (gh-1405)."""
    for rec in records or []:
        if str(rec.get("name") or "") == name:
            return dict(rec)
    return {}


def is_scalar_element(rec: dict) -> bool:
    """True when a declared element is a SCALAR rather than a struct.

    gh-1404. The two kinds are told apart by which key the declaration
    carries, never by guessing from the name: `type` is a scalar, `fields`
    is a struct, and `_recorddecl.run` refuses both together.

    Examples
    --------
    >>> is_scalar_element({"name": "sample", "type": "float _Complex"})
    True
    >>> is_scalar_element({"name": "iq16_t", "fields": [{"name": "i"}]})
    False
    >>> is_scalar_element({})
    False
    """
    return bool(rec.get("type")) and not rec.get("fields")


def element_ctype(rec: dict) -> str:
    """The C type a declared element stands for (gh-1404).

    A SCALAR element's name is a jm-level alias, so it stands for its
    declared `type`. A STRUCT element's name IS the C struct, so it stands
    for itself -- which is why a record reference needed no resolution
    before gh-1404 and still needs none.

    Examples
    --------
    >>> element_ctype({"name": "sample", "type": "float _Complex"})
    'float _Complex'
    >>> element_ctype({"name": "iq16_t", "fields": [{"name": "i"}]})
    'iq16_t'
    >>> element_ctype({})
    ''
    """
    if is_scalar_element(rec):
        return str(rec["type"])
    return str(rec.get("name") or "")


def resolve_element(spec: str, records: "list[dict] | None") -> str:
    """*spec* with a declared SCALAR element's name replaced by its type.

    gh-1404. One substitution, applied wherever a method spells a type:
    ``"sample[]"`` becomes ``"float _Complex[]"`` and ``"sample"`` becomes
    ``"float _Complex"``, so every consumer downstream sees an ordinary C
    type and needed no change. A struct element is returned untouched --
    its name already IS the C type, and `input_record` below still has to
    recognise it.

    A name nothing declares is returned untouched too, so an ordinary
    ``"float _Complex[]"`` passes straight through and an undeclared name
    reaches the refusal that names the command declaring it.

    Examples
    --------
    >>> recs = [{"name": "sample", "type": "float _Complex"},
    ...         {"name": "iq16_t", "fields": [{"name": "i"}]}]
    >>> resolve_element("sample[]", recs)
    'float _Complex[]'
    >>> resolve_element("sample", recs)
    'float _Complex'
    >>> resolve_element("iq16_t[]", recs)
    'iq16_t[]'
    >>> resolve_element("double", recs)
    'double'
    >>> resolve_element("", recs)
    ''
    """
    if not spec:
        return spec
    suffix = ""
    base = spec
    while base.endswith("[]"):
        base = base[:-2]
        suffix += "[]"
    rec = declared(records, base)
    if not is_scalar_element(rec):
        return spec
    return element_ctype(rec) + suffix


def speaks(m: dict, element: str) -> bool:
    """True when member *m* names the declared *element* as a type.

    gh-2055. The keys :func:`resolve_element` substitutes in, ``arg_type``
    and ``return_type`` with any ``[]``, plus ``record_dtype``, which names
    a struct element outright. Wider than `_invariants`' writer and reader
    on purpose: a member that takes or returns ONE element is not half of a
    pair, but its C prototype still spells the element's type, so a change
    of that type changes it all the same.

    Examples
    --------
    >>> speaks({"arg_type": "sample[]"}, "sample")
    True
    >>> speaks({"return_type": "sample"}, "sample")
    True
    >>> speaks({"record_dtype": "iq16_t"}, "iq16_t")
    True
    >>> speaks({"arg_type": "samples[]"}, "sample")
    False
    >>> speaks({"arg_type": "void", "return_type": "double"}, "sample")
    False
    """
    names = {str(m.get("record_dtype") or "")}
    for key in ("arg_type", "return_type"):
        spec = str(m.get(key) or "")
        while spec.endswith("[]"):
            spec = spec[:-2]
        names.add(spec)
    return bool(element) and element in names


def spoken_as(name: str, struct: bool) -> str:
    """How a member speaks element *name*, one spelling per direction.

    The first declaration's ``Done!`` line teaches it, so does a kind
    switch's route (gh-2055), and so does the refusal of a struct's
    spelling on a scalar (gh-2068): one text, so no two of them can teach
    different spellings.

    Examples
    --------
    >>> spoken_as("sample", False)
    "--arg-type 'sample[]' (in) or --return-type sample (out)"
    >>> spoken_as("iq16_t", True)
    "--arg-type 'iq16_t[]' (rows in) or --record-dtype iq16_t (rows out)"
    """
    if struct:
        return (
            f"--arg-type '{name}[]' (rows in) or --record-dtype {name} "
            "(rows out)"
        )
    return f"--arg-type '{name}[]' (in) or --return-type {name} (out)"


def record_dtype_why_not(
    what: str, record_dtype: str, records: "list[dict] | None"
) -> str:
    """Why *record_dtype* cannot name the element it names, or ``""``.

    gh-2068. ``record_dtype`` is a STRUCT's spelling: the kernel fills
    ``<record_dtype> *out`` and the binding builds the dtype from the
    struct's ``offsetof`` / ``sizeof``. A declared SCALAR element's name is
    a jm-level alias that no C type carries, so a prototype spelled with
    it -- ``s *p_o_read(...)`` -- does not compile (``unknown type name``),
    and nothing said so: the command exited 0, ``status --check`` too.
    A scalar element is read back through ``return_type``, which
    :func:`resolve_element` turns into its C type; :func:`spoken_as` says
    so in the refusal.

    One answer for every face that can declare it: ``jm method`` asks before
    it writes anything; ``apply`` and ``status`` ask through it, because
    their replay runs ``_method.run`` over each manifest row after the
    records (gh-1411), in a scratch tree; and ``jm record`` asks when a
    scalar declaration would land under a member that already reads its
    name as a struct.

    Parameters
    ----------
    what : str
        Names the member in the message, e.g. ``"method 'o.read'"``.
    record_dtype : str
        The member's ``record_dtype``; empty for a member without one.
    records : list of dict or None
        The component's ``[[<obj>.records]]`` declarations.

    Returns
    -------
    str
        The refusal's text, without the ``error:`` prefix the CLI adds, or
        ``""`` when *record_dtype* names no scalar element.

    Examples
    --------
    >>> recs = [{"name": "s", "type": "double"},
    ...         {"name": "iq_t", "fields": [{"name": "i", "type": "int"}]}]
    >>> record_dtype_why_not("method 'o.read'", "iq_t", recs)
    ''
    >>> record_dtype_why_not("method 'o.read'", "undeclared_t", recs)
    ''
    >>> print(record_dtype_why_not("method 'o.read'", "s", recs))
    method 'o.read': --record-dtype s names a SCALAR element (double).
      --record-dtype is a struct's spelling: the kernel fills `s *out`,
      and no C type is called `s` -- the name is jm's alias for double.
      A scalar element is spoken as
      --arg-type 's[]' (in) or --return-type s (out).
    """
    rec = declared(records, record_dtype) if record_dtype else {}
    if not is_scalar_element(rec):
        return ""
    ctype = element_ctype(rec)
    return (
        f"{what}: --record-dtype {record_dtype} names a SCALAR element "
        f"({ctype}).\n"
        f"  --record-dtype is a struct's spelling: the kernel fills "
        f"`{record_dtype} *out`,\n"
        f"  and no C type is called `{record_dtype}` -- the name is jm's "
        f"alias for {ctype}.\n"
        "  A scalar element is spoken as\n"
        f"  {spoken_as(record_dtype, False)}."
    )


def input_record(arg_type: str, records: "list[dict] | None") -> dict:
    """The record an ARRAY *arg_type* names, or ``{}`` (gh-1405).

    ``"iq16_t[]"`` with ``iq16_t`` declared is rows of the author's struct
    crossing in as a structured array. A scalar element, or a name nothing
    declares, is not a record -- the caller then takes its ordinary path,
    and the CLI has already refused an undeclared one with a message
    naming the command that declares it.

    Examples
    --------
    >>> recs = [{"name": "iq16_t", "fields": [{"name": "i", "type": "int16_t"}]}]
    >>> input_record("iq16_t[]", recs)["name"]
    'iq16_t'
    >>> input_record("float[]", recs)
    {}
    >>> input_record("iq16_t", recs)
    {}
    """
    if not arg_type.endswith("[]"):
        return {}
    return declared(records, arg_type[:-2])


def declared_fields(rec: dict) -> list[RecordField]:
    """A declared record's columns as :class:`RecordField` rows (gh-1405).

    The same shape ``fields`` returns for a method's ``result_fields``, so
    ``dtype_c`` describes an input record and an output one by one route.

    Examples
    --------
    >>> declared_fields({"fields": [{"name": "i", "type": "int16_t"}]})
    [RecordField(name='i', ctype='int16_t', doc='')]
    """
    return [
        RecordField(
            str(f.get("name") or ""),
            str(f.get("type") or ""),
            str(f.get("doc") or ""),
        )
        for f in rec.get("fields", [])
    ]


def column_rows(m: dict, records: "list[dict] | None" = None) -> list[dict]:
    """The raw column rows describing *m*'s record, declaration first.

    gh-1407. ``[[<obj>.records]]`` is the SSOT for a record's columns, so a
    ``record_dtype`` naming a declared one reads them from the declaration
    and a method's own ``result_fields`` is not consulted. Restating them
    beside a declared name is refused at declaration time
    (:func:`restated_columns`), so the two can never disagree here -- this
    function decides which is authoritative, not which is present.

    A ``record_dtype`` naming nothing declared keeps reading the method's
    ``result_fields``. That is the spelling every project used before
    gh-1405, and it is already a complete declaration: ``--record-dtype``
    without ``--result-field`` is refused, so the name always arrives with
    its columns.

    Examples
    --------
    >>> iq = {"name": "i", "type": "int16_t"}
    >>> recs = [{"name": "iq16_t", "fields": [iq]}]
    >>> column_rows({"record_dtype": "iq16_t"}, recs)
    [{'name': 'i', 'type': 'int16_t'}]
    >>> n = [{"name": "n", "type": "uint64_t"}]
    >>> column_rows({"record_dtype": "other_t", "result_fields": n}, recs)
    [{'name': 'n', 'type': 'uint64_t'}]
    >>> column_rows({"result_fields": n})
    [{'name': 'n', 'type': 'uint64_t'}]
    """
    rec = declared_struct(m, records)
    if rec:
        return list(rec.get("fields", []))
    return list(m.get("result_fields", []))


def declared_struct(m: dict, records: "list[dict] | None") -> dict:
    """The declared STRUCT record *m*'s result is, or ``{}`` (gh-2889).

    The struct is the one :func:`c_struct` names: a ``record_dtype``'s
    element, a ``single`` method's by-value ``return_type``. *records* is
    the method's scope (`_config.record_scope`), where another
    component's struct records are visible, so two objects returning one
    struct read one declaration. A scalar element names no columns.

    >>> recs = [{"name": "st_t", "fields": [{"name": "n", "type": "int"}]}]
    >>> declared_struct({"single": True, "return_type": "st_t"}, recs)["name"]
    'st_t'
    >>> declared_struct({"single": True, "return_type": "other_t"}, recs)
    {}
    """
    rec = declared(records, c_struct(m))
    return rec if rec.get("fields") else {}


def resolved(m: dict, records: "list[dict] | None") -> dict:
    """*m*, with a ``single`` result's columns read from its declaration.

    gh-2889, the ONE resolver. A ``single`` method returns its
    ``return_type`` struct by value; when that struct is a declared record
    (:func:`declared_struct`, project-wide through *records*), the method
    carries no ``result_fields`` of its own -- :func:`restated_columns`
    refuses them -- and every face that renders the record (the binding,
    both ``.pyi`` producers, the record registrations, the docs gaps)
    reads this row instead of the manifest's. Any other row is returned
    unchanged, so a consumer may map every method through it.

    A ``record_dtype`` row is left to :func:`column_rows`, which its faces
    already ask (gh-1407): its ``result_fields`` also decides the
    list-of-records branch, which must not see the declaration's.

    >>> recs = [{"name": "st_t", "fields": [{"name": "n", "type": "int"}]}]
    >>> resolved({"single": True, "return_type": "st_t"}, recs)["result_fields"]
    [{'name': 'n', 'type': 'int'}]
    >>> resolved({"name": "m"}, recs)
    {'name': 'm'}
    """
    if not truthy(m.get("single")) or m.get("result_fields"):
        return m
    rec = declared_struct(m, records)
    if not rec:
        return m
    return {**m, "result_fields": [dict(f) for f in rec["fields"]]}


def restated_columns(m: dict, records: "list[dict] | None" = None) -> str:
    """Why a method may not restate a declared record's columns; "" if fine.

    gh-1407. ``[[<obj>.records]]`` exists because a restatement drifts, so
    carrying ``result_fields`` beside a ``record_dtype`` that names a
    declared record is refused rather than silently ignored -- a dropped
    restatement looks identical to one that agrees until the day it does
    not.

    In the shape jm's other refusals use: what is wrong, and the one edit
    that fixes it (`_borrow.why_not`).

    Examples
    --------
    >>> iq = {"name": "i", "type": "int16_t"}
    >>> recs = [{"name": "iq16_t", "fields": [iq]}]
    >>> n = [{"name": "n"}]
    >>> restated_columns({"record_dtype": "iq16_t"}, recs)
    ''
    >>> restated_columns({"record_dtype": "other_t", "result_fields": n}, recs)
    ''
    >>> print(restated_columns({"name": "read", "record_dtype": "iq16_t",
    ...                         "result_fields": n}, recs))
    method 'read': record 'iq16_t' already declares its columns.
      Drop the result_fields here -- `[[<obj>.records]]` is where they live,
      so both directions describe the same bytes. Change the columns with
      `just-makeit record <obj> iq16_t --field <name>:<type> ...`.
    """
    name = c_struct(m)
    if not name or not m.get("result_fields"):
        return ""
    # gh-2889: a `single` method's by-value struct is the same declaration.
    if not declared_struct(m, records):
        return ""
    return (
        f"method {str(m.get('name') or '?')!r}: record {name!r} already"
        " declares its columns.\n"
        "  Drop the result_fields here -- `[[<obj>.records]]` is where they"
        " live,\n  so both directions describe the same bytes. Change the"
        f" columns with\n  `just-makeit record <obj> {name}"
        " --field <name>:<type> ...`."
    )


def fields(
    m: dict,
    doc_blocks: dict | None = None,
    records: "list[dict] | None" = None,
) -> list[RecordField]:
    """The record's fields, each carrying whatever documentation exists.

    gh-1300: a field's fallback doc is read from the record's own struct
    (:func:`c_struct`). It used to be any same-named field in the component's
    header or anything it includes, so a record column could be documented
    by an unrelated struct that happened to share the name.

    gh-1407: *records* lets a declared ``[[<obj>.records]]`` supply the
    columns, so the reading face resolves them the same way the writing one
    already does. Omitted, the method's own ``result_fields`` are used and
    the behaviour is what it was.
    """
    struct = c_struct(m)
    return [
        RecordField(
            f["name"],
            f["type"],
            str(f.get("doc") or "")
            or struct_member_doc(doc_blocks, struct, f["name"]),
        )
        for f in column_rows(m, records)
    ]


def type_doc(m: dict, flds: list[RecordField]) -> str:
    """The record type's own documentation.

    Falls back to the CPython-style synopsis rather than to nothing: an empty
    ``help(ToneMetrics)`` tells a reader at the REPL less than the field order
    does, and the synopsis is derived, not invented.

    Examples
    --------
    >>> f = [RecordField("enob", "double", ""), RecordField("sfdr", "double", "")]
    >>> type_doc({"record_name": "ToneMetrics"}, f)
    'ToneMetrics(enob, sfdr)'
    >>> type_doc({"record_name": "T", "record_doc": "Results."}, f)
    'Results.'
    """
    declared = str(m.get("record_doc") or "").strip()
    if declared:
        return declared
    return f"{public_name(m)}({', '.join(f.name for f in flds)})"


# ── the C face ──────────────────────────────────────────────────────────────


def _c_literal(text: str) -> str:
    """*text* as a C string literal, or the bare token ``NULL`` when empty."""
    if not text:
        return "NULL"
    body = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + body.replace("\n", "\\n") + '"'


def descriptor_c(
    sid: str, qualname: str, doc: str, flds: list[RecordField]
) -> str:
    """The static ``PyStructSequence`` descriptor for one record method.

    *sid* is the translation-unit-unique prefix the wrapper already uses, so
    the emitted type stays file-local and module-init wiring is untouched.
    """
    rows = "".join(f'    {{"{f.name}", {_c_literal(f.doc)}}},\n' for f in flds)
    return (
        f"static PyStructSequence_Field {sid}_fields[] = {{\n"
        f"{rows}"
        f"    {{NULL, NULL}},\n"
        f"}};\n"
        f"static PyStructSequence_Desc {sid}_desc = {{\n"
        f'    "{qualname}", {_c_literal(doc)},'
        f" {sid}_fields, {len(flds)}\n"
        f"}};\n"
        f"static PyTypeObject *{sid}_type = NULL;\n\n"
    )


def ensure_type_c(sid: str, release: "str | None" = None) -> str:
    """Create *sid*'s structseq type if module init has not, or fail.

    Module init creates every record type (:func:`registrations`), so this
    is the fallback for a wrapper reached before that ran. *release* is the
    C that frees what the wrapper acquired before it, run on the failure
    path ahead of the ``return NULL``: ``None`` for a wrapper that acquired
    nothing, and a string (possibly empty) for one whose parse block may
    have, which braces the failure path.

    One emitter for both faces that return one record: a method (gh-244)
    and a module function (gh-2755).

    Examples
    --------
    >>> print(ensure_type_c("F_m"), end="")
        if (!F_m_type) {
            F_m_type = PyStructSequence_NewType(&F_m_desc);
            if (!F_m_type) return NULL;
        }
    >>> print(ensure_type_c("F_m", "Py_DECREF(a);").splitlines()[2])
            if (!F_m_type) { Py_DECREF(a); return NULL; }
    >>> print(ensure_type_c("F_m", "").splitlines()[2])
            if (!F_m_type) { return NULL; }
    """
    if release is None:
        fail = " return NULL;"
    else:
        fail = f" {{{' ' + release if release else ''} return NULL; }}"
    return (
        f"    if (!{sid}_type) {{\n"
        f"        {sid}_type = PyStructSequence_NewType(&{sid}_desc);\n"
        f"        if (!{sid}_type){fail}\n"
        f"    }}\n"
    )


class RecordImport(NamedTuple):
    """Where a record type defined by another module comes from (gh-3157).

    ``package`` is the path a user imports it from, the row's own
    ``record_module``; ``extension`` is the C extension that creates it. The
    binding imports the extension, not the package: a package's
    ``__init__.py`` can be half run when it reaches this module, and the
    name is not in it yet.
    """

    package: str
    extension: str


def import_type_c(sid: str, name: str, n_fields: int, extension: str) -> str:
    """The C that points *sid*'s type at the one *extension* defines.

    gh-3157. The import twin of the ``PyStructSequence_NewType`` a module
    init runs for a record of its own. ``PyStructSequence_New`` trusts the
    type it is handed, so one that is not a record of *n_fields* fields --
    an *extension* built from an older manifest -- would be written past its
    end. The type is therefore checked here, once, and refused as an
    ``ImportError`` that says to rebuild.

    Examples
    --------
    >>> c = import_type_c("F_m", "Rate", 2, "p.ber.ber")
    >>> 'PyImport_ImportModule("p.ber.ber")' in c
    True
    >>> "PyStructSequence_NewType" in c
    False
    """
    return (
        f"    if (!{sid}_type) {{\n"
        f"        /* {name}: defined by {extension}, shared by this module */\n"
        f'        PyObject *_mod = PyImport_ImportModule("{extension}");\n'
        f"        PyObject *_typ =\n"
        f'            _mod ? PyObject_GetAttrString(_mod, "{name}") : NULL;\n'
        f"        Py_XDECREF(_mod);\n"
        f"        if (!_typ) return NULL;\n"
        f"        PyObject *_num = PyObject_GetAttrString(_typ,"
        f' "n_fields");\n'
        f"        long _n = _num ? PyLong_AsLong(_num) : -1;\n"
        f"        Py_XDECREF(_num);\n"
        f"        PyErr_Clear();\n"
        f"        if (_n != {n_fields} || !PyType_Check(_typ)\n"
        f"            || !PyType_IsSubtype((PyTypeObject *)_typ,"
        f" &PyTuple_Type)) {{\n"
        f"            Py_DECREF(_typ);\n"
        f"            PyErr_SetString(PyExc_ImportError,\n"
        f'                "{extension}.{name} is not the record of"\n'
        f'                " {n_fields} field(s) this module was built for;"\n'
        f'                " rebuild both");\n'
        f"            return NULL;\n"
        f"        }}\n"
        f"        {sid}_type = (PyTypeObject *)_typ;\n"
        f"    }}"
    )


def pyi_imports(imports: "dict[str, RecordImport]") -> list[str]:
    """The ``.pyi`` import line of each shared record (gh-3157).

    ``X as X`` is the stub spelling of a re-export: the module publishes the
    type too, so ``from p.wfm import X`` has to type-check.

    >>> pyi_imports({"Rate": RecordImport("p.ber", "p.ber.ber")})
    ['from p.ber import Rate as Rate']
    """
    return [
        f"from {imp.package} import {name} as {name}"
        for name, imp in sorted(imports.items())
    ]


def build_c(sid: str, result_fields: list[dict], value: str = "_r") -> str:
    """Fill a new *sid* record from the C struct *value* and return it.

    Each field converts through its ``_CTYPE_META`` ``to_py``, the one
    conversion every record shape uses. The tail of a wrapper whose kernel
    returned the record by value: a method's (gh-244) or a module
    function's (gh-2755).

    Examples
    --------
    >>> print(build_c("F_m", [{"name": "x", "type": "double"}]), end="")
        PyObject *_o = PyStructSequence_New(F_m_type);
        if (!_o) return NULL;
        PyStructSequence_SET_ITEM(_o, 0, PyFloat_FromDouble(_r.x));
        return _o;
    """
    rows = []
    for i, f in enumerate(result_fields):
        to_py = T._CTYPE_META[f["type"]]["to_py"](f"{value}.{f['name']}")
        rows.append(f"    PyStructSequence_SET_ITEM(_o, {i}, {to_py});\n")
    return (
        f"    PyObject *_o = PyStructSequence_New({sid}_type);\n"
        f"    if (!_o) return NULL;\n"
        f"{''.join(rows)}"
        f"    return _o;\n"
    )


def dtype_c(sid: str, record_t: str, flds: list[RecordField]) -> str:
    """A cached ``PyArray_Descr *`` matching the C record's layout exactly.

    gh-788 gap 1. doppler's ``Telemetry.read()`` returns one row per 16-byte C
    record and the drain is a single ``memcpy``, because the numpy dtype *is*
    the struct layout::

        dtype([("n", "<u8"), ("value", "<f4"), ("probe", "<u2"),
               ("flags", "<u2")])

    jm had no ``PyArray_Descr`` concept at all — ``variable_output`` returns a
    plain typed array of one element type — so the module's primary read path
    could not be declared and the whole thing stayed ``no_generate``.

    **The offsets come from ``offsetof`` and the itemsize from ``sizeof``**,
    rather than letting numpy pack the field list itself. That is the whole
    correctness argument. numpy's default for a list of ``(name, format)``
    pairs is *packed*; C inserts padding to satisfy alignment. The two agree
    for doppler's record by luck — ``uint64, float, uint16, uint16`` is 16
    bytes either way — and disagree the moment a field ordering needs padding,
    at which point every row after the first is read from the wrong bytes.
    Deriving the layout from the compiler cannot drift from what the compiler
    actually did, so the ``memcpy`` this exists to enable is safe by
    construction rather than by review.

    The per-field type comes from ``_NP_ENUM``, the same table the plain array
    paths use, so a newly registered ctype reaches this without a second
    mapping to forget (the gh-450 lesson: a parallel table drifts).

    **The row type is ``numpy.record``**, so a row reads as ``row.name`` as
    well as ``row["name"]``. The array stays a plain ``ndarray`` and the dtype
    equals the same fields without it, in both directions, so nothing that
    compares or accepts such an array changes. A field named like an attribute
    a numpy scalar already has (``flags``, ``data``, ``size``) keeps numpy's
    meaning with the dot and is read with brackets.

    Cached in a file-scope static because a descr is immutable and building
    one per call would allocate four Python objects per read on the hot path.
    """
    n = len(flds)
    name_args = ", ".join(f'"{f.name}"' for f in flds)
    off_args = ",\n        ".join(
        f"(Py_ssize_t)offsetof({record_t}, {f.name})" for f in flds
    )
    set_fmts = "".join(
        f"    PyList_SET_ITEM(formats, {i},\n"
        f"        (PyObject *)PyArray_DescrFromType("
        f"{T._NP_ENUM[T._CTYPE_META[f.ctype]['py_type']]}));\n"
        for i, f in enumerate(flds)
    )
    return (
        f"static PyArray_Descr *{sid}_dtype = NULL;\n\n"
        f"/* The record's numpy dtype, built from the compiler's own layout:\n"
        f"   offsetof/sizeof, never numpy's packing rules, so a padded\n"
        f"   struct cannot silently read every row after the first from the\n"
        f"   wrong bytes. */\n"
        f"static PyArray_Descr *\n"
        f"{sid}_get_dtype(void)\n"
        f"{{\n"
        f"    PyObject *names = NULL, *formats = NULL;\n"
        f"    PyObject *offsets = NULL, *spec = NULL;\n"
        f"    PyObject *numpy = NULL, *record = NULL, *pair = NULL;\n"
        f"    PyArray_Descr *out = NULL;\n"
        f"    if ({sid}_dtype) {{\n"
        f"        Py_INCREF({sid}_dtype);\n"
        f"        return {sid}_dtype;\n"
        f"    }}\n"
        f'    names = Py_BuildValue("[{"s" * n}]", {name_args});\n'
        f"    if (!names) goto done;\n"
        f"    formats = PyList_New({n});\n"
        f"    if (!formats) goto done;\n"
        f"{set_fmts}"
        f'    offsets = Py_BuildValue("[{"n" * n}]",\n'
        f"        {off_args});\n"
        f"    if (!offsets) goto done;\n"
        f'    spec = Py_BuildValue("{{s:O,s:O,s:O,s:n}}",\n'
        f'        "names", names, "formats", formats,\n'
        f'        "offsets", offsets,\n'
        f'        "itemsize", (Py_ssize_t)sizeof({record_t}));\n'
        f"    if (!spec) goto done;\n"
        f"    /* numpy.record as the row type: rows[0].name reads a field as\n"
        f'       rows[0]["name"] does. The layout is unchanged. */\n'
        f'    numpy = PyImport_ImportModule("numpy");\n'
        f"    if (!numpy) goto done;\n"
        f'    record = PyObject_GetAttrString(numpy, "record");\n'
        f"    if (!record) goto done;\n"
        f"    pair = PyTuple_Pack(2, record, spec);\n"
        f"    if (!pair) goto done;\n"
        f"    if (!PyArray_DescrConverter(pair, &out)) out = NULL;\n"
        f"done:\n"
        f"    Py_XDECREF(pair);\n"
        f"    Py_XDECREF(record);\n"
        f"    Py_XDECREF(numpy);\n"
        f"    Py_XDECREF(names);\n"
        f"    Py_XDECREF(formats);\n"
        f"    Py_XDECREF(offsets);\n"
        f"    Py_XDECREF(spec);\n"
        f"    if (out) {{\n"
        f"        {sid}_dtype = out;\n"
        f"        Py_INCREF({sid}_dtype);\n"
        f"    }}\n"
        f"    return out;\n"
        f"}}\n\n"
    )


def find_descriptor(text: str, sid: str) -> str:
    """The file-scope structseq statics for wrapper *sid* in *text*, or ``""``.

    gh-729. :func:`descriptor_c` emits three file-scope declarations that the
    wrapper function then references. A **full** render prepends them to the
    function, so they always travel together — but the incremental path that
    adds a member to a sacred ``_ext_<obj>.c`` fragment splices *functions*
    (located by name) and *PyMethodDef rows*, and a static is neither. The
    fragment gained a body referencing ``<sid>_type`` with nothing declaring
    it, and did not compile.

    Kept next to the emitter on purpose: whatever ``descriptor_c`` writes is
    what this has to find, and a copy of that shape living in the splicer is a
    copy that goes stale the first time the descriptor changes.
    """
    m = re.search(
        rf"static PyStructSequence_Field {re.escape(sid)}_fields\[\]"
        rf".*?static PyTypeObject \*{re.escape(sid)}_type = NULL;\n",
        text,
        re.DOTALL,
    )
    return m.group(0) if m else ""


def find_dtype(text: str, sid: str) -> str:
    """The file-scope dtype cache and its builder for *sid* in *text*, or ``""``.

    gh-788, and the exact peer of :func:`find_descriptor` — for the same
    reason and with the same failure mode. :func:`dtype_c` emits two coupled
    file-scope things: the cached ``PyArray_Descr *`` and the function that
    fills it. The incremental splice path (gh-729/gh-779) carries *functions*
    the new wrapper calls and *file-scope declarations with an initialiser*
    it references by name, and this block is neither in the shape that path
    recognises: the wrapper references only ``<sid>_get_dtype()``, which is a
    definition rather than an initialised declaration, and the cache it reads
    is referenced by the builder rather than by the wrapper. Splicing the
    wrapper alone would leave a call to an undeclared function — the gh-729
    symptom, one costume along.

    Kept beside the emitter deliberately: what ``dtype_c`` writes is what this
    has to find, and a copy of that shape living in the splicer is a copy that
    goes stale the first time the emitter changes.

    Examples
    --------
    >>> c = dtype_c("W_read", "rec_t", [RecordField("n", "uint64_t", "")])
    >>> found = find_dtype("/* head */\\n" + c + "\\nstatic int other = 0;", "W_read")
    >>> found.startswith("static PyArray_Descr *W_read_dtype = NULL;")
    True
    >>> "W_read_get_dtype(void)" in found and found.rstrip().endswith("}")
    True
    >>> "other" in found
    False
    >>> find_dtype("nothing here", "W_read")
    ''
    """
    m = re.search(
        rf"static PyArray_Descr \*{re.escape(sid)}_dtype = NULL;"
        # ...through the builder's closing brace, which clang-format keeps
        # at column 0 exactly as it does for every other function.
        rf".*?\n{re.escape(sid)}_get_dtype\(void\).*?\n\}}\n",
        text,
        re.DOTALL,
    )
    return m.group(0) if m else ""


def dtype_builders(text: str) -> "tuple[str, ...]":
    """The name of every dtype builder :func:`dtype_c` wrote into *text*.

    gh-2055. A builder is jm's glue, not the author's: every byte of it is
    the declared columns, and nothing in it can be authored. gh-770 keeps a
    fragment's function bodies as the author's, and was wrong about these
    both ways round:

    - a re-render RESTORED the old builder by name, so the binding kept the
      old columns while the element contract asserted the new ones; the
      regenerating callers ask this of the fresh render
      (`_object.jm_owned_functions`);
    - a remove CARRIED a removed member's builder as hand-written, without
      its cache static (a file-scope declaration, which the carry does not
      take), so the module stopped compiling;
      `_docsync.transplant_hand_written` asks this of the file on disk.

    The second reads a fragment the project's formatter may have reshaped,
    so the shape allows any whitespace between its tokens rather than
    jm's own layout: GNU style's ``name (void)`` is the same builder.

    Examples
    --------
    >>> c = dtype_c("W_read", "rec_t", [RecordField("n", "uint64_t", "")])
    >>> dtype_builders("/* head */\\n" + c)
    ('W_read_get_dtype',)
    >>> dtype_builders("static PyArray_Descr *\\nW_x_get_dtype (void)\\n{")
    ('W_x_get_dtype',)
    >>> dtype_builders("static int other = 0;")
    ()
    """
    return tuple(
        re.findall(
            r"^static\s+PyArray_Descr\s*\*\s*(\w+_get_dtype)\s*\(\s*void\s*\)",
            text,
            re.MULTILINE,
        )
    )


# ── the Python face ─────────────────────────────────────────────────────────


def annotation(flds: list[RecordField]) -> str:
    """The tuple annotation a record unpacks as (``tuple[float, float]``)."""
    types = ", ".join(T.scalar_py_annotation(f.ctype) for f in flds)
    return f"tuple[{types}]"


def field_entries(flds: list[RecordField]) -> list[str]:
    """One numpydoc ``name : type`` entry per field, its doc indented below.

    The one spelling of a record's columns in a docstring. A ``single``
    record's class lists them under ``Attributes`` (:func:`pyi_class`); a
    ``record_dtype`` method lists them in its ``Returns`` entry
    (:func:`returns_fields`, gh-2539). The type is what reading one field
    yields, so both shapes name a column the same way.

    Each doc is laid out as written (gh-2104); an undocumented field is its
    name and type alone, because that much is derived rather than invented.

    Examples
    --------
    >>> field_entries([RecordField("n", "uint64_t", "Count."),
    ...                RecordField("v", "float", "")])
    ['n : int', '    Count.', 'v : float']
    """
    from ._docstring import authored_doc_lines

    out: list[str] = []
    for f in flds:
        out.append(f"{f.name} : {T.scalar_py_annotation(f.ctype)}")
        out += [f"    {ln}" if ln else "" for ln in authored_doc_lines(f.doc)]
    return out


def returns_fields(
    m: dict,
    doc_blocks: dict | None = None,
    records: "list[dict] | None" = None,
) -> list[str]:
    """The record columns a method's ``Returns`` entry lists, or ``[]``.

    gh-2539. A ``record_dtype`` method returns ONE structured ndarray, which
    every stub annotates ``NDArray[Any]``: numpy's typing has no spelling
    for a structured dtype's columns. So the docstring is the only place
    they can be stated, and it is where a ``single`` record already states
    its own (:func:`pyi_class`). They used to reach the runtime ``__doc__``
    alone, in a ``Fields`` section numpydoc does not know, while both
    ``.pyi`` faces said ``Output.``.

    Every method face hands this one answer to the renderer
    (``_docstring.render_numpy_doc`` / ``render_runtime_doc``'s
    *ret_fields*), so a stub and ``help()`` list the same columns, and a
    module object lists what a standalone one does.

    Parameters
    ----------
    m : dict
        The method's manifest row.
    doc_blocks : dict, optional
        The component's parsed header docs, for a field the manifest leaves
        undocumented (:func:`fields`).
    records : list of dict, optional
        The component's ``[[<obj>.records]]``; a ``record_dtype`` naming one
        reads its columns from there (gh-1407).

    Returns
    -------
    list of str
        Unindented lines -- a lead sentence, a blank, then
        :func:`field_entries` -- or ``[]`` for any other result shape.

    Examples
    --------
    >>> m = {"variable_output": True, "record_dtype": "hit_t",
    ...      "result_fields": [{"name": "i", "type": "uint64_t"}]}
    >>> returns_fields(m)
    ['One row per `hit_t` record, with fields:', '', 'i : int']
    >>> returns_fields({"single": True,
    ...                 "result_fields": [{"name": "i", "type": "int"}]})
    []
    """
    if not is_record_array(
        truthy(m.get("variable_output")),
        m.get("record_dtype"),
        truthy(m.get("borrow")),
    ):
        return []
    flds = fields(m, doc_blocks, records)
    if not flds:
        return []
    return [
        f"One row per `{m['record_dtype']}` record, with fields:",
        "",
        *field_entries(flds),
    ]


def pyi_class(name: str, doc: str, flds: list[RecordField]) -> str:
    """The ``.pyi`` class for one record type.

    Subclassing the fixed-length tuple keeps everything the bare ``tuple[...]``
    annotation already gave -- unpacking and indexing both type-check -- and
    adds the two things it could not express: ``r.enob`` is typed, and both the
    record and each field carry their documentation.
    """
    from ._docstring import authored_doc_lines, authored_docstring

    # gh-2104: every doc here is laid out as written, through the helpers
    # every other face uses (gh-1493). The type doc and each field doc were
    # pasted raw, so a multi-line one put its later lines in column 0.
    body = authored_doc_lines(doc) or [doc]
    fdoc = {f.name: authored_doc_lines(f.doc) for f in flds}
    documented = [f for f in flds if fdoc[f.name]]
    if documented:
        body += ["", "Attributes", "----------", *field_entries(documented)]
    # A one-line docstring stays on one line, quotes and all; ruff joins a
    # one-liner split across lines otherwise (gh-1478).
    lines = [
        "@final",
        f"class {name}({annotation(flds)}):",
        *authored_docstring(body, 4),
    ]
    for f in flds:
        ann = T.scalar_py_annotation(f.ctype)
        lines.append("")
        lines.append("    @property")
        # An undocumented field gets the plain stub body rather than prose
        # synthesised from its own name: "sfdr dbc" reads as documentation and
        # says nothing, which is worse for the reader than an honest gap.
        if fdoc[f.name]:
            lines.append(f"    def {f.name}(self) -> {ann}:")
            lines += authored_docstring(fdoc[f.name], 8)
        else:
            lines.append(f"    def {f.name}(self) -> {ann}: ...")
    return "\n".join(lines) + "\n"


def pyi_classes(
    methods: list[dict],
    doc_blocks: dict | None = None,
    imports: "dict[str, RecordImport] | None" = None,
) -> str:
    """Every record class a method table needs, deduplicated by type name.

    Two methods returning the same record declare it once; the first wins, the
    way a C header's first declaration does. Every member reads *doc_blocks*;
    :func:`pyi_classes_of` is the form whose members read their own.
    """
    return pyi_classes_of([(m, doc_blocks) for m in methods], imports)


def pyi_classes_of(
    members: "list[tuple[dict, dict | None]]",
    imports: "dict[str, RecordImport] | None" = None,
) -> str:
    """Every record class *members* need, each read from its own doc blocks.

    gh-2755. A member is ``(row, doc_blocks)``: a method with the blocks of
    the object whose C descriptor it is rendered into, a module function
    with the module header's. Each record's fields are documented from the
    SAME blocks its C descriptor reads (:func:`fields`), so ``help()`` and
    the stub cannot disagree. One map merged across every face did: a
    struct documented in one header documented, in the stub alone, a record
    whose descriptor reads another. First claim on a name wins, the order
    the module registers them in (:func:`resolve`).

    A name in *imports* is another module's class (gh-3157): the stub
    imports it (:func:`pyi_imports`) and declares none.
    """
    seen: set[str] = set(imports or ())
    out: list[str] = []
    for m, doc_blocks in members:
        if not is_record(m):
            continue
        nm = public_name(m)
        if nm in seen:
            continue
        seen.add(nm)
        flds = fields(m, doc_blocks)
        out.append(pyi_class(nm, type_doc(m, flds), flds))
    return "\n".join(out)


class RecordReg(NamedTuple):
    """One record type a ``PyInit_`` must create and publish.

    ``shape`` is the field list reduced to what decides *type identity* —
    each field's name and C type, in order. Two declarations with the same
    ``shape`` describe the same ``PyStructSequence``; docs are excluded
    because they change what the type *says*, not what it *is* — see
    :func:`resolve`, which compares ``shape`` alone, and :func:`doc_conflict`,
    which compares ``doc`` alone for the entries ``resolve`` already agreed
    to alias.

    ``doc`` defaults to ``""`` so every existing caller — one still
    constructs these by hand — keeps working unchanged; :func:`registrations`
    is the only one that fills it with the record's real derived doc.
    """

    sid: str
    name: str
    shape: tuple[tuple[str, str], ...]
    doc: str = ""
    #: The row's own ``record_module``, ``""`` when it declares none. Read by
    #: `_config.record_imports` (gh-3157) to tell a record this binding
    #: defines from one another module of the project already does.
    module: str = ""


def registrations(
    methods: list[dict], wrapper_prefix: str, doc_blocks: dict | None = None
) -> list[RecordReg]:
    """A :class:`RecordReg` for every ``single = true`` method's record.

    gh-1264. The ``.pyi`` declares each record's class at module level
    (:func:`pyi_classes`, deduplicated by name) — but nothing registered the
    *runtime* type anywhere a caller could reach it by name.
    ``PyStructSequence_NewType`` built it lazily inside the method wrapper
    and never handed it to ``PyModule_AddObject``, so ``hasattr(module,
    "X")`` stayed ``False`` even after the method had run and returned an
    instance: `type(r).__name__` read `"X"` while `module.X` did not exist.
    Callers use this to create the type at module init instead, alongside
    every other type jm registers, and add it under its public name.

    **Every** record method is listed, including two that share a public
    name. gh-1264 deduplicated here and that is what made gh-1268 a
    segfault: this function sees ONE component, while the name it is
    deduplicating lives in the *module*, so a view and its parent each
    passed the "first occurrence" test in their own call and the aggregator
    registered two type objects under one key. Deduplication belongs to
    whoever assembles a whole module's list — :func:`resolve`.

    *doc_blocks* is the sacred header's parsed Doxygen (gh-671), passed
    through to :func:`fields` / :func:`type_doc` so ``RecordReg.doc`` (gh-1270)
    is the SAME text the C descriptor and the ``.pyi`` both derive — a second
    computation here would be a second opinion that could disagree with
    either.
    """
    out = []
    for m in methods:
        if not is_record(m):
            continue
        flds = fields(m, doc_blocks)
        out.append(
            RecordReg(
                f"{wrapper_prefix}_{m['name']}",
                public_name(m),
                tuple((f.name, f.ctype) for f in flds),
                type_doc(m, flds),
                str(m.get("record_module") or ""),
            )
        )
    return out


#: The static prefix of a module function's record type (gh-2755): its
#: descriptor and type are ``_jm_fnrec_<fn>_desc`` / ``_type`` in the
#: module aggregator. Not ``_bind_<fn>``, the wrapper's own name, so a
#: function called ``x_type`` cannot collide with ``x``'s record type.
FUNCTION_RECORD_PREFIX = "_jm_fnrec"


def function_registrations(
    functions: list[dict], doc_blocks: dict | None = None
) -> list[RecordReg]:
    """A :class:`RecordReg` for every module function returning one record.

    gh-2755. The function face of :func:`registrations`: the same entries,
    keyed under :data:`FUNCTION_RECORD_PREFIX`, so the aggregator creates
    and publishes a function's record type exactly as it does a method's,
    in the one public-name namespace (:func:`resolve`). A method and a
    function returning the same record therefore share one type.

    >>> rf = [{"name": "n", "type": "int"}]
    >>> regs = function_registrations(
    ...     [{"name": "f", "single": True, "record_name": "R",
    ...       "result_fields": rf}, {"name": "g"}])
    >>> [(r.sid, r.name) for r in regs]
    [('_jm_fnrec_f', 'R')]
    """
    return registrations(functions, FUNCTION_RECORD_PREFIX, doc_blocks)


#: The keys that name or describe the ONE record type a ``single`` result
#: is (gh-257, gh-261, gh-646): with no ``single`` there is no such type.
RECORD_TYPE_KEYS = ("record_name", "record_module", "record_doc")


def single_why_not(
    m: dict,
    what: str,
    type_keys: bool = False,
    records: "list[dict] | None" = None,
) -> str:
    """Why *m*'s ``single`` declaration describes no record, or ``""``.

    One refusal for every face that returns one record (gh-2755): a
    method's command line asks it, and so do a module function's command
    line and the manifest load.

    - ``single`` with no ``result_fields`` has no columns to build the
      record from (gh-244) -- unless its ``return_type`` struct is a
      declared record in *records* (gh-2889, :func:`declared_struct`),
      which is where its columns then come from.
    - ``record_doc`` with no ``single`` documents a type that does not
      exist (gh-646).
    - with *type_keys*, ``record_name`` and ``record_module`` too. A
      method's command line has always accepted those two without
      ``--single``; a module function never has, so its faces refuse them
      rather than accept a key nothing reads.

    Examples
    --------
    >>> print(single_why_not({"single": True}, "function 'f'"))
    function 'f': single = true (--single) needs result_fields \
(--result-field): they are the record's columns.
    >>> single_why_not({"record_name": "R"}, "method 'm'")
    ''
    >>> single_why_not({"record_name": "R"}, "f", type_keys=True)[:42]
    'f: record_name (--record-name) names the s'
    >>> single_why_not({"single": True, "result_fields": [{}]}, "f")
    ''
    """
    if (
        truthy(m.get("single"))
        and not m.get("result_fields")
        and not declared_struct(m, records)
    ):
        return (
            f"{what}: single = true (--single) needs result_fields "
            "(--result-field): they are the record's columns."
            + (
                " Or declare the struct once, for every method returning"
                f" it: `just-makeit record <obj> {c_struct(m)} --field"
                " <name>:<type> ...` (gh-2889)."
                if c_struct(m)
                else ""
            )
        )
    if truthy(m.get("single")):
        return ""
    keys = RECORD_TYPE_KEYS if type_keys else ("record_doc",)
    for key in keys:
        if m.get(key):
            flag = "--" + key.replace("_", "-")
            return (
                f"{what}: {key} ({flag}) names the single record's type, "
                "and there is none without single = true (--single)."
            )
    return ""


#: A module function's keys that a ``single`` result never reads (gh-2755):
#: they size, allocate or check an output the by-value record replaces.
SINGLE_FUNCTION_UNREAD_KEYS = (
    "out_type",
    "variable_output",
    "out_size",
    "max_results",
    "max_results_param",
    "check_return",
    "why",
    "status_errors",
)


def function_single_why_not(
    fn: dict, records: "list[dict] | None" = None
) -> str:
    """Why module function *fn*'s record declaration cannot be honoured.

    gh-2755. :func:`single_why_not`, with the record's type keys refused
    without ``single``, then every key a by-value record leaves unread:
    the function returns the struct itself, so a capacity, an allocated
    output or a status check has nothing to act on, and accepting one
    would drop it silently. ``""`` when the declaration is honoured.

    Examples
    --------
    >>> rf = [{"name": "n", "type": "int"}]
    >>> function_single_why_not({"name": "f", "single": True,
    ...                          "result_fields": rf})
    ''
    >>> print(function_single_why_not({"name": "f", "single": True,
    ...       "result_fields": rf, "check_return": True}))
    function 'f': check_return has no effect on a single = true record, \
which the C function returns by value. Drop one of the two.
    """
    what = f"function {str(fn.get('name') or '?')!r}"
    # gh-2889: a declared struct supplies the columns; a restatement of
    # them beside it is a second copy, refused as a method's is.
    restated = restated_columns(fn, records)
    if restated:
        return restated
    why = single_why_not(fn, what, type_keys=True, records=records)
    if why or not truthy(fn.get("single")):
        return why
    for key in SINGLE_FUNCTION_UNREAD_KEYS:
        if is_set(fn, key):
            return (
                f"{what}: {key} has no effect on a single = true record, "
                "which the C function returns by value. Drop one of the two."
            )
    return ""


def _conflict_message(first: RecordReg, other: RecordReg) -> str:
    """Why *other* cannot publish under a name *first* already claimed."""

    def _shape(reg: RecordReg) -> str:
        return ", ".join(f"{n}:{t}" for n, t in reg.shape) or "(no fields)"

    return (
        f"two records share the public name '{first.name}' but describe\n"
        f"different shapes, so one module attribute cannot name both:\n"
        f"  {first.sid}: {_shape(first)}\n"
        f"  {other.sid}: {_shape(other)}\n"
        f"Give one of them its own name with --record-name, or make the\n"
        f"result_fields agree."
    )


def resolve(
    reg: RecordReg, seen: "dict[str, RecordReg]"
) -> "RecordReg | None":
    """Claim *reg*'s public name in *seen*, or the entry it must alias.

    gh-1268. One extension module publishes one type object per public
    name. ``PyModule_AddObject`` *steals* the reference it is given, so a
    second call under a key already present drops the module's only
    reference to the first type: it is freed at the next GC pass while the
    first wrapper's ``static PyTypeObject *`` still points at it, and the
    next call through that wrapper dereferences freed memory.

    Returns ``None`` when *reg* is the first claim on its name (the caller
    creates and registers it), or the earlier :class:`RecordReg` whose type
    object it must reuse — one public name, one type, so ``isinstance``
    holds for every class that returns the record.

    Raises
    ------
    ValueError
        When the name is claimed by a *different* shape. There is no
        correct C to emit: aliasing would fill a descriptor of one arity
        from a kernel of another, and registering both is the segfault this
        exists to prevent.

    Examples
    --------
    >>> a = RecordReg("Frame_layout", "FrameLayout", (("n", "size_t"),))
    >>> b = RecordReg("FrameDesc_layout", "FrameLayout", (("n", "size_t"),))
    >>> seen = {}
    >>> resolve(a, seen) is None
    True
    >>> resolve(b, seen) is a
    True
    """
    first = seen.get(reg.name)
    if first is None:
        seen[reg.name] = reg
        return None
    if first.shape != reg.shape:
        raise ValueError(_conflict_message(first, reg))
    return first


def name_conflict(regs: "list[RecordReg]") -> str:
    """The refusal *regs* earns as a whole, or ``""``.

    The same walk :func:`resolve` drives one entry at a time, for a caller
    that wants to refuse *before* writing anything rather than partway
    through a render.
    """
    seen: dict[str, RecordReg] = {}
    for reg in regs:
        try:
            resolve(reg, seen)
        except ValueError as exc:
            return str(exc)
    return ""


def _doc_conflict_message(kept: RecordReg, dropped: RecordReg) -> str:
    """Why *dropped*'s own doc never reaches a reader (gh-1270)."""
    return (
        f"two records named '{kept.name}' agree on shape but declare "
        f"different docs -- only one is published, since {dropped.sid} is\n"
        f"aliased to {kept.sid}'s type (gh-1268):\n"
        f"  {kept.sid} (kept):    {kept.doc!r}\n"
        f"  {dropped.sid} (dropped): {dropped.doc!r}\n"
        f"Give {dropped.name} its own name with --record-name, or drop\n"
        f"--record-doc from whichever method should inherit the other's."
    )


def doc_conflict(regs: "list[RecordReg]") -> "list[str]":
    """Advisory messages (gh-1270) for records that alias but disagree on doc.

    gh-1268 made two same-shape records under one name safe — the second is
    aliased to the first's type rather than freeing it — but that alias also
    means the second's OWN doc (whatever ``record_doc`` or a
    ``--result-field`` doc it declared) is compiled and then never used:
    nothing ever calls ``PyStructSequence_NewType`` on its descriptor. A
    reader of the aliased method sees the FIRST method's prose on both faces,
    silently.

    Unlike :func:`name_conflict`, this is not a refusal — two methods sharing
    one record almost always share its documentation, and a doc-only
    mismatch corrupts nothing the way a shape mismatch does (gh-1268's own
    `resolve` already raises for that case, so this never re-flags it: a
    ``ValueError`` from a differing shape means the pair does not reach
    here). This is a report, through the caller's `_report.warn`, of the
    same "one keeps its doc, one loses it" fact `resolve` already decided
    silently — named here so the drop is visible rather than assumed away.
    """
    seen: dict[str, RecordReg] = {}
    out: list[str] = []
    for reg in regs:
        first = seen.get(reg.name)
        if first is None:
            seen[reg.name] = reg
            continue
        if first.shape != reg.shape:
            continue  # resolve()'s refusal, not this function's concern
        if first.doc != reg.doc:
            out.append(_doc_conflict_message(first, reg))
    return out


def validate_record_shape(
    what: str,
    name: str,
    return_type: str,
    result_fields,
    *,
    record_dtype: str = "",
    variable_output: bool = False,
    single: bool = False,
) -> str:
    """Why *name*'s record declaration cannot be generated, or ``""``.

    gh-1064. ``result_fields`` names the columns of a record, and jm produces
    three different results from it -- ONE record (``single``), an ARRAY of
    records (``record_dtype``), or a ``list[tuple]`` (neither). What it could
    not do was say when the declaration it accepted described none of them:
    the binding is generated from the shape and the prototype from the return
    type, nothing compared the two, and the project simply did not build.

    Every combination was measured before these rules were written:

    ======================================  ============================
    declaration                             result before this check
    ======================================  ============================
    fields + row struct                     builds
    fields + ``record_dtype``, any rt       builds
    fields + ``single`` + record struct     builds
    fields + a scalar return type           ``results[i].x`` on a scalar
    fields + ``void`` return                ``array of voids``
    fields + ``variable_output``,           ``KeyError``, or a call to an
    without ``record_dtype``                undeclared ``<name>_max_out``
    ======================================  ============================

    So the two rules are narrow on purpose and fire only where nothing valid
    lives:

    1. without ``record_dtype`` the return type IS the author's struct, so a
       known scalar or ``void`` there is always wrong;
    2. ``variable_output`` belongs to the ``record_dtype`` shape, whose kernel
       fills a caller-sized ``out`` and needs a ``_max_out()`` companion to
       size it. On the plain shape the count is already the return value, so
       the flag has nothing to size and instead selects half of the other
       shape's binding.

    With ``record_dtype`` the return type is deliberately left unconstrained:
    a scalar, a struct and ``void`` all build, because the out-parameter
    carries the shape and the return value is only the count.

    *what* is the noun used in the message (``"method"`` / ``"function"``).
    It lives in this module rather than one of its own because the reason is
    the module's own: these answers are needed by every face, and a second
    home for them is the drift this file exists to prevent.
    """
    if not result_fields or record_dtype:
        return ""
    if variable_output:
        return (
            f"{what} '{name}': --variable-output cannot be combined with "
            f"--result-field unless --record-dtype is given.\n"
            f"  A plain result_fields kernel returns its own count alongside "
            f"a max_results cap, so\n"
            f"  there is nothing for --variable-output to size. Drop the "
            f"flag, or declare\n"
            f"  --record-dtype <struct> to return an array of records instead."
        )
    rt = (return_type or "").strip()
    if rt == "void" or rt in T._CTYPE_META:
        one = "the --single record" if single else "one row"
        return (
            f"{what} '{name}': --return-type must be the C struct that "
            f"{one} of the result is,\n"
            f"  not '{rt or 'void'}'. jm writes the prototype from this type "
            f"and reads the\n"
            f"  --result-field members off it, so a scalar there generates a "
            f"binding that\n"
            f"  cannot compile. Declare the struct in the sacred header and "
            f"name it here."
        )
    return ""


def typedef_text(record: str, flds: "list[RecordField]") -> str:
    """The typedef jm expects the author to write for *record*.

    The struct :func:`record_type_note` prints (gh-1319, gh-2760), rendered
    in one place so every record shape's note shows the same typedef.

    >>> print(typedef_text("pk_t", [RecordField("i", "int", "")]))
    typedef struct
    {
        int i;
    } pk_t;
    """
    body = "\n".join(f"    {f.ctype} {f.name};" for f in flds)
    return f"typedef struct\n{{\n{body}\n}} {record};"


def record_defined(root: "Path", header: "Path", record: str) -> bool:
    """Whether *header*, or a project header it includes, defines *record*.

    gh-2760. "Defines" means a complete struct the C compiler can size: a
    ``typedef struct {...} name;``, or a tagged struct and its typedef. A
    forward ``typedef struct tag name;`` alone is not a definition, because
    the binding takes ``sizeof`` of the record. Includes are followed the
    way struct member docs follow them (gh-724, gh-2778, gh-2779): quoted
    project headers, beside the including header first and then under the
    ``-I`` directory, transitively. A type that only a
    system or angle-bracket header defines is therefore not found, and the
    note says so: such a type needs nothing from the author (gh-2760).
    """
    from . import _incpath as INC
    from ._docstring import extract_struct_member_docs
    from ._object import _included_member_docs

    if not header.is_file():
        return False
    text = header.read_text(encoding="utf-8")
    if record in extract_struct_member_docs(text):
        return True
    _, included, _ = _included_member_docs(
        INC.inc_dir(root), text, header.parent
    )
    return record in included


def record_type_note(
    root: Path, header: Path, record: str, flds: "list[RecordField]"
) -> str:
    """What to tell the author when nothing defines *record*, else ``""``.

    gh-1319. A record result renders prototypes in the author's struct type
    (``record_dtype``; and, since gh-2760, the ``--single`` / ``--result-field``
    return type), and jm accepted the declaration without a word, so the
    untouched tree failed to compile with ``unknown type name 'iq_pair_t'``
    -- in the sacred header AND the sacred source, three files from the
    declaration that caused it.

    **jm reports rather than writes, and that is a deliberate carve-out.**
    Scaffolding the typedef was implemented first and reverted: the record
    struct is routinely added to the header AFTER the method is declared --
    gh-788's own fixtures do exactly that -- so a scaffolded definition
    collides with the author's (``conflicting types for 'dp_tlm_rec_t'``) and
    jm would have created a compile error in a sacred file to avoid a
    different one (gh-1328).

    **Nor does it refuse** (gh-2760, measured): a record may come from a
    system header jm never reads -- the gh-1959 preset returns ``div_t`` from
    ``<stdlib.h>`` -- and ``jm script`` replays the command into a fresh tree
    before the author's struct exists. Both are valid, and a refusal there
    would be one the author cannot act on.

    So *"the untouched scaffold builds"* is **not** met for a record result,
    and the gap is stated rather than papered over. What is fixed is the
    silence: the author is told the exact type to declare, with the field
    list jm already has, at the moment they declare the member. "Defined" is
    :func:`record_defined`: a complete struct in the header or a project
    header it includes.

    >>> print(record_type_note(Path("/nonexistent"), Path("/nonexistent/x.h"),
    ...     "pk_t", [RecordField("i", "int", "")]).splitlines()[1])
    NOTE: nothing defines `pk_t` in a header jm reads, so the tree will
    >>> record_type_note(Path("/x"), Path("/x/x.h"), "", [])
    ''
    """
    if not record or not flds or record_defined(root, header, record):
        return ""
    return (
        f"\nNOTE: nothing defines `{record}` in a header jm reads, so the"
        f" tree will\n"
        f"      not compile until you add it to {header.name} (or a project"
        f" header\n"
        f"      it includes). It is YOURS -- jm reads its layout back with\n"
        f"      offsetof/sizeof, so padding and ordering you choose are"
        f" followed.\n"
        f"      A type a system or library header already defines needs"
        f" nothing:\n"
        f"\n{typedef_text(record, flds)}\n"
    )
