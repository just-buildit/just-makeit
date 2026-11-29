"""gh-2838: two DIFFERENT members of one kind that derive one name.

gh-2804 refused a name twice inside ONE list. A kind's members come from
several lists, and each list turns a name into a C function with its own
template (a handle method ``<Type>_<name>``, a getter field
``<Type>_get_<name>``), so a method ``get_used`` beside a getter field
``used`` defined ``Ring_get_used`` twice, and ``apply`` exited 0 -- measured
by building the bundled ``composites`` example with the method added
(``conflicting types for 'Ring_get_used'``).

The first test derives every such pair from the rendered C. For each named
list it probes the templates its names go through (add a sentinel row, see
which names appear), then gives a row of that list the name that makes one of
them equal each name the kind's render already defines. Where the render then
defines a name twice, ``duplicate_name_errors`` must refuse it. A list or a
template a kind grows later is held without being listed.

gh-2926: the render is read whole, so a helper spelled any way at all is in
the table or fails.

gh-2908: that only sees what a fixture's render defines, so a member written
under a key no fixture set was held by its hand-written table row alone.
``_VARIANTS`` switches every conditional member on, with one more variant per
way two cannot both be on, and one with none on. Over them the kind's member
table must be exactly what the render defines, C names and Python members,
and they must between them run every line of the table's function, so a gate
added there fails until a variant turns it on.

The rest hold the handle's Python members (a name two ways is one type-dict
key, the second silently replacing the first), the composer's
``extra_methods`` repeat (two ``PyMethodDef`` rows under one key, which
built), and the refusal through ``apply``.
"""

from __future__ import annotations

import ast
import copy
import dis
import hashlib
import inspect
import re
import sys
import textwrap
import threading
from collections import Counter
from itertools import combinations
from pathlib import Path

import pytest
from _jmrun import run_cli
from test_gh1525_kind_arg_local_names import _KINDS
from test_gh2804_kind_member_duplicates import (
    _at,
    _named_lists,
    _with_members,
)

from just_makeit import _capsule, _composer, _csym, _handle
from just_makeit import _config as C
from just_makeit._docsync import _code_mask

_SENTINEL = "zqzqzq"


#: A function definition: a return-type line, then ``name(``. Unlike the
#: gh-1525 pattern it reads a parameter list holding a macro call
#: (``Py_UNUSED(ignored)``), which is how ``close`` and the state members
#: are written.
_DEF = re.compile(r"^(?:static\s+)?[A-Za-z_][\w \*]*\n(\w+)\(", re.M)
#: A file-scope object with an initializer: the method, getset and mapping
#: tables. A function named for one of them is a redefinition too.
_OBJECT = re.compile(r"^static\s+[A-Za-z_]\w*\s+(\w+)(?:\[\])?\s*=", re.M)


def _symbols(text: str) -> "list[str]":
    return _DEF.findall(text) + _OBJECT.findall(text)


def _twice(text: str) -> "set[str]":
    return {n for n, c in Counter(_symbols(text)).items() if c > 1}


def _render(kind: str, cfg: dict) -> str:
    gen, _make, module = _KINDS[kind]
    return gen.render_ext(cfg, module)


# ── fixtures: every conditional member on, and off ────────────────────────


def _composer_full() -> dict:
    """Every member a composer writes only under a key."""
    cfg = _with_members("composer")
    sec = cfg["module"]["wmod"]
    sec["composer"] = {
        "stream": True,
        "to_dict": True,
        "realtime": {"clock_create": "wc_c", "pace": "wc_p", "destroy": "d"},
    }
    sec["json"] = {"enabled": True}
    sec["capsule"] = "wc_handle"
    sec["segment"]["flat_sources"] = True
    sec["segment"]["fields"] += [
        {"name": "sg", "type": "double", "get_fn": "g2", "set_fn": "s2"},
        {"name": "sr", "type": "double", "default": "0.0"},
    ]
    sec["segment"]["ranged"] = [{"name": "sr", "flag": "WC_RANGE_R"}]
    # A constant-bound enum has a values table and, decoded, a reverse one.
    cfg["enum"][0]["enumerators"] = ["WC_TONE", "WC_NOISE"]
    src = sec["source"]
    # A host's own str grammar for a bytes run: one `_coerce_<fn>`.
    src["fields"].append(
        {
            "name": "zqj",
            "type": "uint8_t*",
            "bytes": True,
            "coerce": "bit_pattern",
            "coerce_str_fn": "wc_pat",
        }
    )
    src["check_fn"] = "wc_check"
    # One field of each kind: complex, owned pointer, a host-read bytes
    # run, and a scalar through the project's get_fn / set_fn.
    src["fields"] += [
        {"name": "zqf", "type": "float _Complex*", "complex": True},
        {
            "name": "zqg",
            "type": "wc_t *",
            "copy_fn": "wc_cp",
            "free_fn": "wc_fr",
            "parse_fn": "wc_pa",
            "format_fn": "wc_fo",
        },
        {"name": "zqh", "type": "uint8_t*", "bytes": True, "get_fn": "gb"},
        {"name": "zqi", "type": "double", "get_fn": "gi", "set_fn": "si"},
    ]
    # A delegated method with a `_max_out` and one without.
    src["generates"] = {
        "generator": "g",
        "bridge_fn": "wc_bridge",
        "methods": ["prod", "many"],
    }
    cfg["g"] = {
        "methods": [
            {"name": "prod", "arg_type": "float", "return_type": "float"},
            {
                "name": "many",
                "arg_type": "float[]",
                "return_type": "float",
                "variable_output": True,
            },
        ]
    }
    # A hand-written method on each of the other three types.
    sec["extra_methods"] += [
        {"name": f"zx_{t}", "fn": f"Wc_zx_{t}", "type": t}
        for t in ("Synth", "Segment", "Timeline")
    ]
    return cfg


def _composer_delegated_json() -> dict:
    """The other JSON: the project's serializer, which jm's own excludes."""
    cfg = _composer_full()
    cfg["module"]["wmod"]["json"] = {"enabled": True, "to_json_fn": "wc_to"}
    return cfg


def _composer_bare() -> dict:
    """Nothing optional, so a row listed without its gate is caught."""
    cfg = _KINDS["composer"][1]()
    sec = cfg["module"]["wmod"]
    # `capsule_name` publishes the composer's capsule too (gh-2346).
    del sec["timeline"], sec["serializers"], sec["capsule_name"]
    sec["oo"] = {"composer_type_name": "Composer"}
    sec["source"]["fields"] = [{"name": "zqa", "type": "double"}]
    del sec["source"]["ranged"]
    return cfg


def _composer_source_rows() -> dict:
    """A row naming a source that does not generate: the row alone writes
    the source's method table."""
    cfg = _composer_bare()
    sec = cfg["module"]["wmod"]
    sec["extra_methods"] = [{"name": "zx", "fn": "Wc_zx", "type": "Synth"}]
    return cfg


def _composer_generates_only() -> dict:
    """Generation that delegates nothing."""
    cfg = _composer_bare()
    cfg["module"]["wmod"]["source"]["generates"] = {
        "generator": "g",
        "bridge_fn": "wc_bridge",
    }
    return cfg


def _handle_full() -> dict:
    cfg = _with_members("handle")
    sec = cfg["module"]["hmod"]
    sec["context_manager"] = True
    sec["serializable"] = True
    sec["capsule"] = "hb_handle"
    sec["getters"][1]["fields"][0]["writable_fn"] = "hb_set_gain"
    # A constant-bound enum a getter decodes: its values and reverse tables.
    cfg["enum"][0]["enumerators"] = ["HB_A", "HB_B"]
    sec["getters"][0]["fields"].append(
        {"name": "zqe", "type": "int", "enum": cfg["enum"][0]["name"]}
    )
    return cfg


def _handle_bare() -> dict:
    cfg = _KINDS["handle"][1]()
    del cfg["module"]["hmod"]["factories"]
    return cfg


def _capsule_full() -> dict:
    return _with_members("capsule")


def _capsule_bare() -> dict:
    cfg = _KINDS["capsule"][1]()
    cfg["module"]["cmod"]["methods"] = []
    return cfg


#: Every fixture variant by kind; the first has the most on.
_VARIANTS = {
    "handle": (_handle_full, _handle_bare),
    "capsule": (_capsule_full, _capsule_bare),
    "composer": (
        _composer_full,
        _composer_delegated_json,
        _composer_bare,
        _composer_source_rows,
        _composer_generates_only,
    ),
}

_CASES = [
    pytest.param(kind, make, id=make.__name__.lstrip("_"))
    for kind, makes in sorted(_VARIANTS.items())
    for make in makes
]


# ── the member table is the render's ──────────────────────────────────────


def _listed(kind: str, cfg: dict) -> "tuple[set, set]":
    """The kind's member table: ``(C names, {(owner, Python member)})``."""
    module = _KINDS[kind][2]
    if kind == "composer":
        rows = _composer.members(cfg, module)
        return (
            {c for _t, _w, c, _p in rows if c},
            {(t, p) for t, _w, _c, p in rows if p},
        )
    if kind == "handle":
        rows = _handle.members(cfg, module)
        tname = C.handle_type_name(cfg, module)
        owner = {"type": tname, "module": "the module"}
        return (
            {c for _w, c, _p, _s in rows if c},
            {(owner[s], p) for _w, _c, p, s in rows if p},
        )
    names = [fn for _w, fn in _capsule.fn_members(cfg, module)]
    return ({f"_fn_{n}" for n in names}, {("the module", n) for n in names})


#: The file-scope names a render writes that no manifest name goes into:
#: each translation unit's own tables and helpers. A name not here and not in
#: the member table fails, so a definition is classified when it is added.
_FIXED = {
    "capsule": {"_CAPS", "_get_wrap", "_methods", "_moduledef"}
    | {"_wrap_destructor", "_wrap_t"},
    "handle": {"_enum_index", "_moduledef"},
    "composer": {"_enum_index", "_jm_bit_text", "_jm_parse_range"}
    | {"_json_add_source", "_json_num", "_json_parse_source", "_json_ull"}
    | {"_json_ull_item", "_methods", "_moduledef", "_pop_flag"},
}

#: The runtime helpers every kind shares, spelled in jm's own namespace,
#: and the switches the includes read.
_SHARED = ("jm_", "JM_", "PY_SSIZE_T_CLEAN", "NPY_NO_DEPRECATED_API")


def _definitions(text: str) -> "set[str]":
    """Every name the C *text* defines or declares at file scope: functions,
    variables, tables, typedefs and macros. Bodies, initializers, comments,
    strings and parameter lists are not read."""
    scope = _csym._file_scope(_code_mask(text))
    outside, depth = [], 0
    for ch in scope:
        depth -= ch == ")"
        if depth == 0:
            outside.append(ch)
        depth += ch == "("
    names = set(
        re.findall(r"\b([A-Za-z_]\w*)\s*(?=\(|=|\[|;)", "".join(outside))
    )
    names |= set(re.findall(r"^[ \t]*#[ \t]*define[ \t]+(\w+)", text, re.M))
    return names - {"__attribute__"}


def _derived(kind: str, cfg: dict, text: str) -> "set[str]":
    """The definitions of *text* that a member's row can derive: all of them
    but jm's fixed ones, the module's ``PyInit_`` (CPython's name for it)
    and an ``extra_methods`` row's function, which is the author's."""
    module = _KINDS[kind][2]
    theirs = {f"PyInit_{C.module_paths(module).leaf}"}
    theirs |= {
        r["fn"] for r in cfg["module"][module].get("extra_methods") or []
    }
    return {
        n
        for n in _definitions(text) - theirs - _FIXED[kind]
        if not n.startswith(_SHARED)
    }


def _rendered(kind: str, cfg: dict) -> "tuple[set, set]":
    """The same two sets, read off the rendered C.

    The C names are every file-scope definition (:func:`_derived`), with no
    filter on how it is spelled: reading only ``<Type>_*``, ``_attach_*``
    and the like is how ``_<Segment>_sources_c`` and its siblings stayed
    off the table (gh-2926). The Python members are the rows of every method
    and getset table, plus what the module is given with
    ``PyModule_AddObject``.
    """
    module = _KINDS[kind][2]
    text = _render(kind, cfg)
    if kind == "composer":
        types = _composer._type_names(cfg, module)
        module_table = "_methods"
    elif kind == "handle":
        types = [C.handle_type_name(cfg, module)]
        module_table = f"{C.module_paths(module).leaf}_functions"
    else:
        types, module_table = [], "_methods"
    tables = {module_table: "the module"}
    for t in types:
        tables.update({f"{t}_methods": t, f"{t}_getset": t})
    py = {
        ("the module", n)
        for n in re.findall(r'PyModule_AddObject\(m, "(\w+)"', text)
    }
    for name, body in re.findall(
        r"^static Py(?:Method|GetSet)Def (\w+)\[\] = \{\n(.*?)^\};",
        text,
        re.M | re.S,
    ):
        assert name in tables, f"a table no type owns: {name}"
        py |= {
            (tables[name], row)
            for row in re.findall(r'^\s*\{"(\w+)",', body, re.M)
        }
    return _derived(kind, cfg, text), py


@pytest.mark.parametrize("kind", sorted(_VARIANTS))
def test_every_fixed_name_is_still_rendered(kind) -> None:
    """A stale entry in ``_FIXED`` would excuse a name nothing writes."""
    made: "set[str]" = set()
    for make in _VARIANTS[kind]:
        made |= _definitions(_render(kind, make()))
    assert _FIXED[kind] - made == set()


@pytest.mark.parametrize("kind, make", _CASES)
def test_the_member_table_is_what_the_kind_renders(kind, make) -> None:
    """A name the render defines and the table does not list is a member a
    collision hides behind; a row the render does not write is a table that
    drifted from its renderer (or a declared member bound nowhere)."""
    cfg = make()
    assert C.duplicate_name_errors(cfg) == [], "the fixture is legal"
    c_listed, py_listed = _listed(kind, cfg)
    c_made, py_made = _rendered(kind, cfg)
    assert c_made - c_listed == set(), "rendered, not in the member table"
    assert c_listed - c_made == set(), "in the member table, not rendered"
    assert py_made - py_listed == set(), "bound, not in the member table"
    assert py_listed - py_made == set(), "in the member table, not bound"


_TABLE_FUNCTION = {
    "handle": _handle.members,
    "capsule": _capsule.fn_members,
    "composer": _composer.members,
}


def _lines_that_add(fn) -> "set[int]":
    """Every line of *fn* and the functions inside it that has code, but its
    ``def`` lines and its ``continue``s (a skip adds no member)."""
    lines: "set[int]" = set()
    codes = [fn.__code__]
    while codes:
        code = codes.pop()
        lines |= {
            n
            for _o, n in dis.findlinestarts(code)
            if n is not None and n != code.co_firstlineno
        }
        codes += [k for k in code.co_consts if inspect.iscode(k)]
    source, first = inspect.getsourcelines(fn)
    tree = ast.parse(textwrap.dedent("".join(source)))
    skips = {
        first + node.lineno - 1
        for node in ast.walk(tree)
        if isinstance(node, ast.Continue)
    }
    return lines - skips


def _lines_run(fn, call) -> "set[int]":
    """The lines of *fn*'s file that run during *call*. Traced in a thread
    of its own, so a coverage tracer on this one is left alone."""
    path = fn.__code__.co_filename
    seen: "set[int]" = set()
    failed: "list[BaseException]" = []

    def trace(frame, event, _arg):
        if frame.f_code.co_filename != path:
            return None
        if event == "line":
            seen.add(frame.f_lineno)
        return trace

    def body() -> None:
        sys.settrace(trace)
        try:
            call()
        except BaseException as exc:  # re-raised on the test's thread
            failed.append(exc)
        finally:
            sys.settrace(None)

    thread = threading.Thread(target=body)
    thread.start()
    thread.join()
    if failed:
        raise failed[0]
    return seen


@pytest.mark.parametrize("kind", sorted(_VARIANTS))
def test_the_variants_run_every_line_of_the_member_table(kind) -> None:
    """A gate no variant turns on is a member the comparison never sees."""
    fn = _TABLE_FUNCTION[kind]
    module = _KINDS[kind][2]
    cfgs = [make() for make in _VARIANTS[kind]]
    run = _lines_run(fn, lambda: [fn(cfg, module) for cfg in cfgs])
    source, first = inspect.getsourcelines(fn)
    unrun = [
        f"{n}: {source[n - first].strip()}"
        for n in sorted(_lines_that_add(fn) - run)
    ]
    assert not unrun, (
        f"no {kind} fixture variant runs these lines of {fn.__name__};"
        " switch the gate on in a variant:\n  " + "\n  ".join(unrun)
    )


# ── every pair of members is refused ──────────────────────────────────────


def _names_for(kind: str, cfg: dict, path: tuple) -> "set[tuple[str, str]]":
    """Each ``(prefix, suffix)`` the list at *path* wraps a name in, found
    by adding a sentinel row and reading the names that appear."""
    module = _KINDS[kind][2]
    probe = copy.deepcopy(cfg)
    rows = _at(probe["module"][module], path)
    rows.append({**rows[-1], "name": _SENTINEL})
    try:
        new = set(_symbols(_render(kind, probe)))
    except (ValueError, NotImplementedError):
        return set()
    new -= set(_symbols(_render(kind, cfg)))
    return {
        tuple(f.split(_SENTINEL, 1))  # type: ignore[misc]
        for f in new
        if _SENTINEL in f
    }


@pytest.mark.parametrize("kind, make", _CASES)
def test_every_pair_of_members_deriving_one_function_is_refused(
    kind, make
) -> None:
    module = _KINDS[kind][2]
    base = make()
    assert C.duplicate_name_errors(base) == [], "the fixture is legal"
    have = set(_symbols(_render(kind, base)))
    unchecked, armed = [], 0
    for path in _named_lists(base["module"][module]):
        for pre, post in sorted(_names_for(kind, base, path)):
            for fn in sorted(have):
                if not (fn.startswith(pre) and fn.endswith(post)):
                    continue
                name = fn[len(pre) : len(fn) - len(post)]
                if not name.isidentifier():
                    continue
                cfg = copy.deepcopy(base)
                rows = _at(cfg["module"][module], path)
                if any(r["name"] == name for r in rows):
                    continue  # the same list: gh-2804's question
                rows.append({**rows[-1], "name": name})
                try:
                    twice = _twice(_render(kind, cfg))
                except (ValueError, NotImplementedError):
                    continue  # refused by the renderer itself
                if fn not in twice:
                    continue
                armed += 1
                if not C.duplicate_name_errors(cfg):
                    unchecked.append((path, name, fn))
    assert not unchecked, (
        "a row named for a name another member renders defines it twice,"
        " so the scaffold does not compile, but duplicate_name_errors does"
        " not refuse it (gh-2838); add the members to the kind's collision"
        " check:\n  " + "\n  ".join(map(str, unchecked))
    )
    if kind != "capsule" and make is _VARIANTS[kind][0]:
        assert armed >= 4, f"{kind}: only {armed} pairs tried; not armed"


def _handle_with(*extra_methods: str) -> dict:
    cfg = _with_members("handle")
    for n in extra_methods:
        cfg["module"]["hmod"]["methods"].append(
            {"name": n, "fn": "hb_x", "returns": "double"}
        )
    return cfg


@pytest.mark.parametrize(
    "name, clash",
    [
        ("get_used", "C function 'Hb_get_used'"),
        ("close", "C function 'Hb_close'"),
        ("used", "Python member 'used'"),
    ],
)
def test_a_handle_method_clashing_with_another_member_is_refused(
    name, clash
) -> None:
    cfg = _handle_with(name)
    tname = C.handle_type_name(cfg, "hmod")
    errors = C.duplicate_name_errors(cfg)
    assert len(errors) == 1, errors
    assert clash.replace("Hb", tname) in errors[0], errors
    assert f"method '{name}'" in errors[0]


def test_a_method_and_a_getter_field_naming_one_function() -> None:
    """The issue's case, with the message it earns."""
    cfg = _handle_with("get_used")
    tname = C.handle_type_name(cfg, "hmod")
    assert C.duplicate_name_errors(cfg) == [
        "handle module 'hmod': method 'get_used' and getter field 'used'"
        f" both define the C function '{tname}_get_used'; the scaffold"
        " would not compile."
    ]


def test_names_that_do_not_meet_stay_legal() -> None:
    cfg = _handle_with("fill", "get_total", "set_total")
    assert C.duplicate_name_errors(cfg) == []


def test_a_factory_may_share_a_name_with_a_method() -> None:
    """A factory is a module function and a method a class member."""
    cfg = _handle_with("reset")
    cfg["module"]["hmod"]["factories"].append(
        {"name": "reset", "create_fn": "hb_reset", "init_params": []}
    )
    assert C.duplicate_name_errors(cfg) == []


# ── composer extra_methods ────────────────────────────────────────────────


def _composer_extra(*rows: dict) -> dict:
    cfg = _with_members("composer")
    cfg["module"]["wmod"]["extra_methods"] = list(rows)
    return cfg


def _row(name: str, **kw) -> dict:
    return {"name": name, "fn": f"Wc_{name}", "flags": "METH_NOARGS", **kw}


def test_a_composer_extra_method_repeated_is_refused() -> None:
    errors = C.duplicate_name_errors(
        _composer_extra(_row("draws"), _row("draws"))
    )
    assert len(errors) == 1, errors
    assert "'draws' is declared twice" in errors[0]
    assert "second row is unreachable" in errors[0]


def test_an_extra_method_repeating_a_serializer_is_refused() -> None:
    cfg = _composer_extra(_row("draws"))
    name = cfg["module"]["wmod"]["serializers"][0]["name"]
    cfg["module"]["wmod"]["extra_methods"].append(_row(name))
    assert C.duplicate_name_errors(cfg) == [
        f"composer module 'wmod': serializer '{name}' and extra method"
        f" '{name}' both define the member '{name}' of Composer; the second"
        " silently replaces the first."
    ]


@pytest.mark.parametrize(
    "name, what",
    [
        ("close", "the generated close()"),
        ("segments", "the generated segments"),
        ("mode", "setting 'mode'"),
    ],
)
def test_an_extra_method_shadowing_a_generated_member_is_refused(
    name, what
) -> None:
    """A row for a name jm writes on the composer type: two keys in the
    type's dict, the author's silently replacing jm's."""
    errors = C.duplicate_name_errors(_composer_extra(_row(name)))
    assert errors == [
        f"composer module 'wmod': {what} and extra method '{name}' both"
        f" define the member '{name}' of Composer; the second silently"
        " replaces the first."
    ]


def test_extra_methods_on_different_types_may_share_a_name() -> None:
    cfg = _composer_extra(_row("draws"), _row("draws", type="Source"))
    assert C.duplicate_name_errors(cfg) == []


def test_a_source_field_named_for_the_generated_fs_is_refused() -> None:
    """Every source has an ``fs``; a field of that name is the same getter
    twice. It was refused as a constructor local (gh-1525); now earlier, as
    the member it is."""
    cfg = _with_members("composer")
    cfg["module"]["wmod"]["source"]["fields"][1]["name"] = "fs"
    errors = C.duplicate_name_errors(cfg)
    assert len(errors) >= 1
    assert "source field 'fs' and the generated fs both define" in errors[0]


def test_a_generating_sources_members_are_the_ones_it_renders() -> None:
    """``members`` names the generator's methods without rendering them; the
    names are the renderer's own."""
    from just_makeit import _composer

    gen = {"bridge_fn": "wc_bridge"}
    rendered = tuple(m["name"] for m in _composer._source_gen_members(gen))
    assert rendered == _composer.SOURCE_GEN_NAMES
    cfg = _with_members("composer")
    cfg["module"]["wmod"]["source"]["generates"] = {
        "generator": "g",
        "bridge_fn": "wc_bridge",
    }
    names = {m[3] for m in _composer.members(cfg, "wmod") if m[0] == "Synth"}
    assert set(_composer.SOURCE_GEN_NAMES) <= names


# ── what the full fixtures found (gh-2908) ────────────────────────────────


def _owned(name: str) -> dict:
    return {
        "name": name,
        "type": "wc_t *",
        "copy_fn": "wc_cp",
        "free_fn": "wc_fr",
        "parse_fn": "wc_pa",
        "format_fn": "wc_fo",
    }


@pytest.mark.parametrize("name", ["methods", "getset"])
def test_a_serializer_named_for_a_type_table_is_refused(name) -> None:
    """``Composer_methods`` was a function and the method table."""
    cfg = _composer_bare()
    cfg["module"]["wmod"]["serializers"] = [
        {"name": name, "fn": "wc_meta", "returns": "str"}
    ]
    errors = C.duplicate_name_errors(cfg)
    assert len(errors) == 1, errors
    assert f"C name 'Composer_{name}'" in errors[0]


@pytest.mark.parametrize(
    "field",
    [{"name": "bytes", "type": "float _Complex*", "complex": True}]
    + [_owned("bytes")],
    ids=["complex", "owned"],
)
def test_a_field_whose_attach_is_the_shared_coercer_is_refused(field) -> None:
    cfg = _composer_bare()
    cfg["module"]["wmod"]["source"]["fields"].append(field)
    errors = C.duplicate_name_errors(cfg)
    assert any("C name '_attach_bytes'" in e for e in errors), errors


def test_an_extra_method_over_a_delegated_method_is_refused() -> None:
    cfg = _composer_full()
    cfg["module"]["wmod"]["extra_methods"].append(_row("prod", type="Synth"))
    assert C.duplicate_name_errors(cfg) == [
        "composer module 'wmod': delegated method 'prod' and extra method"
        " 'prod' both define the member 'prod' of Synth; the second silently"
        " replaces the first."
    ]


def test_a_factory_declared_twice_is_refused() -> None:
    cfg = _composer_bare()
    cfg["module"]["wmod"]["oo"] = {
        "discriminant": "zqa",
        "factories": ["tone", "tone"],
    }
    errors = C.duplicate_name_errors(cfg)
    assert len(errors) == 1, errors
    assert "oo factories: 'tone' is declared twice" in errors[0]


@pytest.mark.parametrize("kind", ["composer", "handle"])
def test_a_factory_named_for_a_type_is_refused(kind) -> None:
    """The type is added to the module after the factory table, so it
    replaced the factory."""
    if kind == "composer":
        cfg = _composer_bare()
        cfg["module"]["wmod"]["oo"] = {
            "discriminant": "zqa",
            "factories": ["Segment"],
        }
        name = "Segment"
    else:
        cfg = _handle_bare()
        name = C.handle_type_name(cfg, "hmod")
        cfg["module"]["hmod"]["factories"] = [
            {"name": name, "create_fn": "hb_restore", "init_params": []}
        ]
    errors = C.duplicate_name_errors(cfg)
    assert len(errors) == 1, errors
    role = "segment" if kind == "composer" else f"generated {name}"
    assert f"the {role} type and factory '{name}'" in errors[0]


#: Where each of a composer's four types is named.
_TYPE_NAMES = {
    "source": ("source", "type_name"),
    "segment": ("segment", "type_name"),
    "timeline": ("timeline", "type_name"),
    "composer": ("oo", "composer_type_name"),
}


def _types_named(**names: str) -> dict:
    cfg = _composer_bare()
    sec = cfg["module"]["wmod"]
    sec["timeline"] = {"type_name": "Timeline"}
    for role, name in names.items():
        table, key = _TYPE_NAMES[role]
        sec[table][key] = name
    return cfg


@pytest.mark.parametrize("a, b", list(combinations(_TYPE_NAMES, 2)))
def test_two_types_given_one_name_are_refused(a, b) -> None:
    """Their tables carry one label each, so most pairs applied cleanly."""
    errors = C.duplicate_name_errors(_types_named(**{a: "Same", b: "Same"}))
    both = f"the {a} type and the {b} type both define the C name"
    assert any(f"{both} 'SameObject'" in e for e in errors), errors


@pytest.mark.parametrize("role", ["source", "segment", "timeline"])
def test_a_type_named_for_the_stream_iterator_is_refused(role) -> None:
    cfg = _types_named(**{role: "ComposerStream"})
    assert C.duplicate_name_errors(cfg) == [], "no iterator without stream"
    cfg["module"]["wmod"]["composer"] = {"stream": True}
    errors = C.duplicate_name_errors(cfg)
    both = f"the {role} type and the stream iterator type both define"
    assert any(both in e for e in errors), errors


def test_a_factory_may_be_named_for_the_stream_iterator() -> None:
    """The iterator is not a module attribute, and ``_factory_<name>``
    meets none of its names: this builds."""
    cfg = _composer_bare()
    sec = cfg["module"]["wmod"]
    sec["composer"] = {"stream": True}
    sec["oo"] = {"discriminant": "zqa", "factories": ["ComposerStream"]}
    assert C.duplicate_name_errors(cfg) == []


def test_each_type_binds_and_stubs_the_extra_methods_naming_it() -> None:
    """``type =`` picked the composer type or nothing: a row naming another
    type was declared, prototyped, and bound and stubbed nowhere."""
    cfg = _composer_full()
    pyi = ast.parse(_composer.render_pyi(cfg, "wmod"))
    members = {
        c.name: {f.name for f in c.body if isinstance(f, ast.FunctionDef)}
        for c in pyi.body
        if isinstance(c, ast.ClassDef)
    }
    _c, bound = _rendered("composer", cfg)
    for t in ("Synth", "Segment", "Timeline"):
        assert (t, f"zx_{t}") in bound
        assert f"zx_{t}" in members[t]
        assert not any(n.startswith("zx_") for n in members["Composer"])


_FACTORIES_WMOD = """
[module.mix]
kind = "composer"
backing = "mixk"
{extra}
[module.mix.source]
struct = "clip_t"
type_name = "Clip"
fields = [{{ name = "gain", type = "double" }}]

[module.mix.segment]
struct = "track_t"
type_name = "Track"
fields = [{{ name = "dur", type = "size_t" }}]
"""


@pytest.mark.parametrize(
    "extra, says",
    [
        (
            '[module.mix.oo]\nfactories = ["tone"]\n',
            "declares factories but no discriminant",
        ),
        (
            '[[module.mix.extra_methods]]\nname = "x"\nfn = "Mix_x"\n'
            'type = "Clop"\n',
            "type = 'Clop' is not one of the module's types",
        ),
        (
            "[module.mix.composer]\nstream = true\n"
            '[module.mix.timeline]\ntype_name = "ComposerStream"\n',
            "the timeline type and the stream iterator type both define",
        ),
        (
            '[module.mix.timeline]\ntype_name = "Track"\n',
            "the segment type and the timeline type both define",
        ),
    ],
    ids=[
        "factories_without_discriminant",
        "extra_method_of_no_type",
        "type_named_for_the_iterator",
        "two_types_of_one_name",
    ],
)
def test_apply_and_status_refuse_what_would_bind_nothing(
    tmp_path: Path, extra, says
) -> None:
    r = run_cli("new", "p", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    root = tmp_path / "p"
    manifest = root / "just-makeit.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + _FACTORIES_WMOD.format(extra=extra),
        encoding="utf-8",
    )
    before = _snapshot(root)
    for verb in ("apply", "status"):
        r = run_cli(verb, cwd=root)
        assert r.returncode == 1, (verb, r.stdout + r.stderr)
        assert "Traceback" not in r.stderr, r.stderr
        assert says in r.stderr, r.stderr
    assert _snapshot(root) == before, "a refused command wrote to the tree"


# ── through the CLI ───────────────────────────────────────────────────────


def _snapshot(root: Path) -> "dict[str, str]":
    return {
        p.relative_to(root).as_posix(): hashlib.sha1(
            p.read_bytes()
        ).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


_RING = """
[module.ring]
kind = "handle"
backing = "ringbuf"
type_name = "Ring"
create_fn = "ringbuf_open"
close_fn = "ringbuf_close"
create_args = [{ name = "capacity", type = "size_t" }]
methods = [{ name = "get_used", fn = "ringbuf_used", returns = "size_t" }]

[[module.ring.getters]]
fn = "ringbuf_stats"
out = "ringbuf_stats_t"
fields = [{ name = "used", type = "size_t" }]
"""


def test_apply_and_status_refuse_the_issues_method(tmp_path: Path) -> None:
    r = run_cli("new", "p", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    root = tmp_path / "p"
    manifest = root / "just-makeit.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + _RING, encoding="utf-8"
    )
    before = _snapshot(root)
    for verb in ("apply", "status"):
        r = run_cli(verb, cwd=root)
        assert r.returncode == 1, (verb, r.stdout + r.stderr)
        assert "Traceback" not in r.stderr, r.stderr
        assert (
            "method 'get_used' and getter field 'used' both define the C"
            " function 'Ring_get_used'" in r.stderr
        ), r.stderr
    assert _snapshot(root) == before, "a refused command wrote to the tree"
