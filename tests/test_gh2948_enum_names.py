"""gh-2948: no name jm derives from an ``[[enum]]`` equals another.

An enum named ``index`` made its table ``_enum_index``, the name of jm's own
choice lookup: ``jm apply`` exited 0 and the extension did not compile. The
same shape had three more members -- a constant-bound ``k`` beside an enum
``k_c`` (``k``'s constants), a module-wide enum ``Gate_level`` beside class
``Gate``'s enum ``level``, and constant-bound params ``k`` and ``k_i``, whose
index local and value were both ``_arg_k_i``.

`_enumc` now names every table, constant array, reverse lookup and lookup in
families no manifest name can cross, and renames the older spellings in the
files jm keeps.

Nothing here lists the colliding names. They are read off what the emitter
declares, under its names now and the ones it had (`_enumc.old_name`), and
off every tail of each; then every face that emits an enum is generated with
enums called exactly that, built, and imported.
"""

from __future__ import annotations

import copy
import itertools
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli

from just_makeit import _config as C
from just_makeit import _docsync, _enumc, _object, _textio
from just_makeit._config import EnumChoices
from just_makeit._docsync import _code_mask, _file_scope_decls

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None

#: The module class whose own names the adversarial enum names aim at.
_CLASS = "Gate"

#: Two C constants every translation unit here has (``stdlib.h``).
_CONSTANTS = ["EXIT_SUCCESS", "EXIT_FAILURE"]

_IDENT = re.compile(r"[A-Za-z_]\w*\Z")


def _declared(prefix: str) -> "set[str]":
    """Every file-scope name the emitter declares for one constant-bound
    enum ``k`` in the *prefix* namespace."""
    reg = {"k": EnumChoices(["a", "b"], _CONSTANTS)}
    return set(
        _file_scope_decls(_enumc.render_tables(["k"], reg, prefix=prefix))
    )


def _adversaries() -> "list[str]":
    """Every enum name that spells part of a name the emitter declares.

    Each declared identifier, as it is now and as it was, and every tail of
    it that begins after an ``_`` -- ``index``, ``k_c``, ``Gate_k``, ...
    Names differing only in case are one name here: they publish one Python
    attribute.
    """
    declared = _declared("") | _declared(_CLASS)
    declared |= {o for n in declared if (o := _enumc.old_name(n))}
    out = {"k"}
    for name in declared:
        parts = name.split("_")
        for i in range(len(parts)):
            tail = "_".join(parts[i:])
            if _IDENT.match(tail):
                out.add(tail)
    by_attribute = {_enumc.py_name(n): n for n in sorted(out)}
    return sorted(by_attribute.values())


def test_the_adversaries_cover_the_reported_shapes() -> None:
    """Armed: a derivation that found nothing would leave every face green."""
    assert {"index", "k_c", "k_name", f"{_CLASS}_k"} <= set(_adversaries())


def test_no_two_derived_names_are_equal() -> None:
    """Every (namespace, enum, role) has its own C name, over enums and
    classes named after each other's parts."""
    names = _adversaries()
    classes = ["", _CLASS, f"{_CLASS}_k", *names]
    made: "dict[str, tuple]" = {}
    for prefix in dict.fromkeys(classes):
        pairs = [(_enumc.symbols(prefix, "")[0], (prefix, "lookup"))]
        for name in names:
            pairs += [
                (_enumc.symbols(prefix, name)[1], (prefix, name, "table")),
                (_enumc.values_name(prefix, name), (prefix, name, "values")),
                (_enumc.reverse_name(prefix, name), (prefix, name, "str")),
            ]
        for cname, what in pairs:
            assert made.setdefault(cname, what) == what, (
                cname,
                made[cname],
                what,
            )


def test_every_old_name_is_read_back_from_the_new_one() -> None:
    """What a kept file is migrated by: the older spelling of each name."""
    for prefix, name in itertools.product(("", _CLASS), _adversaries()):
        was = f"{prefix}_{name}" if prefix else name
        find, table = _enumc.symbols(prefix, name)
        assert _enumc.old_name(find) == "_enum_index" + (
            f"_{prefix}" if prefix else ""
        )
        assert _enumc.old_name(table) == (f"_enum_{was}" if prefix else None)
        assert _enumc.old_name(_enumc.values_name(prefix, name)) == (
            f"_enum_{was}_c"
        )
        assert _enumc.old_name(_enumc.reverse_name(prefix, name)) == (
            f"_enum_{was}_name"
        )


# ── every face, built ────────────────────────────────────────────────────────


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout


def _sh(cwd: Path, *cmd: str) -> str:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (cmd, r.stdout[-3000:], r.stderr[-6000:])
    return r.stdout


def _build(proj: Path) -> None:
    _sh(proj, "cmake", "-S", ".", "-B", "build", PYTHON3_ARG)
    _sh(proj, "cmake", "--build", "build", "--parallel", "8")


def _python(proj: Path, code: str) -> str:
    return _sh(
        proj,
        sys.executable,
        "-c",
        f"import sys; sys.path.insert(0, 'src')\n{code}",
    )


def _enum_rows(names: "list[str]") -> "list[dict]":
    """One ``[[enum]]`` per name, constant-bound so every role is emitted."""
    return [
        {"name": n, "values": ["lo", "hi"], "enumerators": list(_CONSTANTS)}
        for n in names
    ]


def _params(names: "list[str]", stem: str = "k") -> "list[dict]":
    """One enum param per name, ``k0`` / ``k0_i`` first: the pair whose
    locals met."""
    pnames = [f"{stem}0", f"{stem}0_i"]
    pnames += [f"{stem}{i}" for i in range(2, len(names))]
    return [
        {"name": p, "type": "int", "enum": n} for p, n in zip(pnames, names)
    ]


def _object_project(root: Path, names: "list[str]") -> Path:
    """A module object, a view of it, module functions and a standalone
    object, each using every enum in *names*."""
    _jm(root, "new", "p", "--no-c-prefix")
    proj = root / "p"
    _jm(proj, "module", "dsp")
    _jm(proj, "object", "gate", "--module", "dsp")
    _jm(proj, "object", "solo")
    cfg = C.load(proj)
    cfg["enum"] = _enum_rows(names)
    C.save(proj, cfg)
    cfg = C.load(proj)
    for obj in ("gate", "solo"):
        cfg[obj]["properties"] = [
            {"name": f"p{i}", "type": "int", "enum": n, "writable": True}
            for i, n in enumerate(names)
        ]
        cfg[obj]["methods"] = [
            {
                "name": "configure",
                "arg_type": "void",
                "return_type": "void",
                "params": _params(names),
            }
        ]
    cfg["module"]["dsp"]["functions"] = [
        {"name": "pick", "return_type": "int", "params": _params(names)}
    ]
    C.save(proj, cfg)
    _jm(proj, "apply")
    # A view named so that its own names aim at class `Gate`'s.
    _jm(
        proj,
        "view",
        "gate",
        f"{_CLASS}_k",
        "--module",
        "dsp",
        "--create-fn",
        "gate_create_k",
    )
    return proj


def _use(names: "list[str]") -> str:
    args = ", ".join("'hi'" for _ in names)
    return (
        # The view's constructor is a stub: building it is its check.
        "from p.dsp import Gate, Gate_k, pick\n"
        "from p.solo import Solo\n"
        "for o in (Gate(), Solo()):\n"
        f"    o.configure({args})\n"
        f"    for i in range({len(names)}):\n"
        "        setattr(o, f'p{i}', 'hi')\n"
        "        try:\n"
        "            setattr(o, f'p{i}', 'no')\n"
        "        except ValueError:\n"
        "            pass\n"
        "        else:\n"
        "            raise SystemExit('a bad choice was taken')\n"
        f"pick({args})\n"
        "print('ok')\n"
    )


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_objects_views_and_functions_build_and_import(tmp_path) -> None:
    names = _adversaries()
    proj = _object_project(tmp_path, names)
    _build(proj)
    assert _python(proj, _use(names)) == "ok\n"


def _handle_project(root: Path, names: "list[str]") -> Path:
    """A handle whose constructor, method and getter use every enum."""
    _jm(root, "new", "h", "--no-c-prefix")
    proj = root / "h"
    n = range(len(names))
    ctor = ", ".join(f"int a{i}" for i in n)
    fields = " ".join(f"int f{i};" for i in n)
    inc = proj / "native" / "inc" / "h" / "ring"
    inc.mkdir(parents=True)
    _textio.write_text(
        inc / "ring.h",
        "#ifndef RING_H\n#define RING_H\n"
        "typedef struct ring ring_t;\n"
        f"typedef struct {{ {fields} }} ring_info_t;\n"
        f"ring_t *ring_open({ctor});\n"
        "void ring_close(ring_t *r);\n"
        f"void ring_set(ring_t *r, {ctor});\n"
        "void ring_info(const ring_t *r, ring_info_t *out);\n"
        "#endif\n",
    )
    backing = proj / "native" / "src" / "backing"
    backing.mkdir(parents=True)
    _textio.write_text(
        backing / "ring.c",
        '#include "h/ring/ring.h"\n#include <stdlib.h>\n'
        "struct ring { ring_info_t i; };\n"
        f"ring_t *ring_open({ctor}) {{\n"
        "  ring_t *r = calloc(1, sizeof *r);\n"
        f"  ring_set(r, {', '.join(f'a{i}' for i in n)});\n"
        "  return r;\n}\n"
        f"void ring_set(ring_t *r, {ctor}) {{\n"
        + "".join(f"  r->i.f{i} = a{i};\n" for i in n)
        + "}\n"
        "void ring_close(ring_t *r) { free(r); }\n"
        "void ring_info(const ring_t *r, ring_info_t *o) { *o = r->i; }\n",
    )
    _textio.write_text(
        backing / "CMakeLists.txt",
        "add_library(backing_core OBJECT ring.c)\n"
        "target_include_directories(backing_core PUBLIC"
        " ${CMAKE_SOURCE_DIR}/native/inc)\n"
        "set_target_properties(backing_core PROPERTIES"
        " POSITION_INDEPENDENT_CODE ON)\n",
    )
    cfg = C.load(proj)
    cfg["project"]["c_deps"] = ["backing"]
    cfg["enum"] = _enum_rows(names)
    args = [
        {"name": f"a{i}", "type": "int", "enum": e}
        for i, e in enumerate(names)
    ]
    cfg.setdefault("module", {})["ring"] = {
        "kind": "handle",
        "backing": "ring",
        "header": "h/ring/ring.h",
        "type_name": "Ring",
        "create_fn": "ring_open",
        "close_fn": "ring_close",
        "create_args": args,
        "methods": [
            {
                "name": "set",
                "fn": "ring_set",
                "return_type": "void",
                "args": copy.deepcopy(args),
            }
        ],
        "getters": [
            {
                "fn": "ring_info",
                "out": "ring_info_t",
                "fields": [
                    {"name": f"f{i}", "type": "int", "enum": e}
                    for i, e in enumerate(names)
                ],
            }
        ],
        "extra_link_libs": ["backing_core"],
    }
    C.save(proj, cfg)
    _jm(proj, "apply")
    return proj


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_handle_builds_and_imports(tmp_path) -> None:
    names = _adversaries()
    proj = _handle_project(tmp_path, names)
    _build(proj)
    args = ", ".join("'hi'" for _ in names)
    code = (
        "from h.ring.ring import Ring\n"
        f"r = Ring({args})\nr.set({args})\n"
        f"assert all(getattr(r, f'f{{i}}') == 'hi'"
        f" for i in range({len(names)}))\n"
        "print('ok')\n"
    )
    assert _python(proj, code) == "ok\n"


def _composer_project(root: Path, names: "list[str]") -> Path:
    """A composer, with its C command line, using every enum on a source
    field and on a segment field."""
    _jm(root, "new", "c", "--no-c-prefix")
    proj = root / "c"
    src_names = [f"s{i}" for i in range(len(names))]
    seg_names = [f"g{i}" for i in range(len(names))]
    inc = proj / "native" / "inc" / "c" / "mix"
    inc.mkdir(parents=True)
    _textio.write_text(
        inc / "mix_core.h",
        "#ifndef MIX_CORE_H\n#define MIX_CORE_H\n"
        "#include <complex.h>\n#include <stddef.h>\n"
        "typedef struct { "
        + " ".join(f"int {n};" for n in src_names)
        + " double freq; } src_t;\n"
        "typedef struct { src_t *sources; size_t n_sources; "
        + " ".join(f"int {n};" for n in seg_names)
        + " size_t count; double fs; } seg_t;\n"
        "typedef struct mix_state mix_state_t;\n"
        "mix_state_t *mix_create(const seg_t *s, size_t n, int r, int c);\n"
        "mix_state_t *mix_from_file(const char *path);\n"
        "size_t mix_execute(mix_state_t *st, float _Complex *o, size_t m);\n"
        "void mix_destroy(mix_state_t *st);\n"
        "const seg_t *mix_segments(const mix_state_t *s, size_t *n,\n"
        "                          int *repeat, int *continuous);\n"
        "#endif\n",
    )
    backing = proj / "native" / "src" / "backing"
    backing.mkdir(parents=True)
    _textio.write_text(
        backing / "mix_core.c",
        '#include "c/mix/mix_core.h"\n#include <stdlib.h>\n'
        "struct mix_state { int unused; };\n"
        "mix_state_t *mix_create(const seg_t *s, size_t n, int r, int c)\n"
        "{ (void)s; (void)n; (void)r; (void)c;\n"
        "  return calloc(1, sizeof(mix_state_t)); }\n"
        "mix_state_t *mix_from_file(const char *p) { (void)p; return NULL; }\n"
        "size_t mix_execute(mix_state_t *st, float _Complex *o, size_t m)\n"
        "{ (void)st; (void)o; (void)m; return 0; }\n"
        "void mix_destroy(mix_state_t *st) { free(st); }\n"
        "const seg_t *mix_segments(const mix_state_t *s, size_t *n,\n"
        "                          int *repeat, int *continuous)\n"
        "{ (void)s; *n = 0; *repeat = 0; *continuous = 0; return NULL; }\n",
    )
    _textio.write_text(
        backing / "CMakeLists.txt",
        "add_library(backing_core OBJECT mix_core.c)\n"
        "target_include_directories(backing_core PUBLIC"
        " ${CMAKE_SOURCE_DIR}/native/inc)\n"
        "set_target_properties(backing_core PROPERTIES"
        " POSITION_INDEPENDENT_CODE ON)\n",
    )
    cfg = C.load(proj)
    cfg["project"]["c_deps"] = ["backing"]
    cfg["enum"] = _enum_rows(names)

    def fields(cnames: "list[str]") -> "list[dict]":
        return [
            {"name": n, "type": "int", "enum": e, "default": "lo"}
            for n, e in zip(cnames, names)
        ]

    cfg.setdefault("module", {})["mix"] = {
        "kind": "composer",
        "backing": "mix",
        "source": {
            "object": "src",
            "struct": "src_t",
            "type_name": "Src",
            "fields": fields(src_names) + [{"name": "freq", "type": "double"}],
        },
        "segment": {
            "type_name": "Seg",
            "struct": "seg_t",
            "sources": "multi",
            "fields": fields(seg_names)
            + [{"name": "count", "type": "size_t"}],
        },
        "oo": {"composer_type_name": "Mix"},
        "cli": {"enabled": True, "name": "mixcli"},
        "extra_link_libs": ["backing_core"],
    }
    C.save(proj, cfg)
    _jm(proj, "apply")
    return proj


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_composer_and_its_command_line_build_and_import(tmp_path) -> None:
    names = _adversaries()
    proj = _composer_project(tmp_path, names)
    _build(proj)
    code = (
        "from c.mix.mix import Src, Seg\n"
        "s = Src(s0='hi')\ns.s1 = 'hi'\nassert s.s1 == 'hi'\n"
        "g = Seg(g0='hi')\nassert g.g0 == 'hi'\nprint('ok')\n"
    )
    assert _python(proj, code) == "ok\n"


# ── a project from before the rename ─────────────────────────────────────────


def _rewound(text: str) -> str:
    """*text* with every enum name spelled as jm spelled it before."""
    return re.sub(
        r"\b_enum(?:_|val_|str_|find)\w*",
        lambda m: _enumc.old_name(m.group(0)) or m.group(0),
        text,
    )


#: Hand-written C in a kept fragment, calling jm's names as they were.
_MINE = """
/* mine: _enum_Gate_level keeps its spelling in a comment */
static inline int
mine(const char *s)
{
    return _enum_index_Gate(_enum_Gate_level, s) + _enum_Gate_level_c[0]
           + (_enum_Gate_level_name(0) != NULL);
}
"""


def _old_project(
    root: Path, kind: str = C.FRAGMENT_SACRED
) -> "tuple[Path, list[Path]]":
    """A project whose kept fragments are as an older jm wrote them. A
    ``sacred`` one carries hand-written C; a ``generated`` one is jm's."""
    names = ["level"]
    proj = _object_project(root, names)
    if kind == C.FRAGMENT_GENERATED:
        C.save(proj, C.set_fragment_kind(C.load(proj), "gate", kind))
        _jm(proj, "apply")
    ext = proj / "native" / "src" / "dsp"
    frags = [ext / "dsp_ext_gate.c", ext / "dsp_ext_gate_k.c"]
    for path in [*frags, ext / "dsp_ext.c"]:
        text = path.read_text(encoding="utf-8")
        old = _rewound(text)
        assert old != text, path.name
        if path.name == "dsp_ext_gate.c" and kind == C.FRAGMENT_SACRED:
            old += _MINE
        _textio.write_text(path, old)
    return proj, frags


def _old_names_in(path: Path) -> "set[str]":
    code = _code_mask(path.read_text(encoding="utf-8"))
    return set(
        re.findall(
            r"\b(?:_enum_index\w*|_enum_(?:Gate|Gate_k)_level\w*)", code
        )
    )


def _publishes_and_builds(proj: Path, frags: "list[Path]") -> None:
    """The kept files follow the render, and a second apply is a no-op."""
    for frag in frags:
        assert _old_names_in(frag) == set(), frag.name
    # The module still publishes the enum its fragments define.
    _build(proj)
    assert _python(proj, "from p.dsp import LEVEL; print(LEVEL)") == (
        "{0: 'lo', 1: 'hi'}\n"
    )
    after = [f.read_bytes() for f in frags]
    _jm(proj, "apply")
    assert [f.read_bytes() for f in frags] == after


_COMMANDS = {
    "apply": ("apply",),
    "member-verb": (
        ("property", "gate", "n", "--type", "int", "--module", "dsp")
    ),
}


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
@pytest.mark.parametrize("command", sorted(_COMMANDS))
def test_a_kept_fragment_follows_the_rename(tmp_path, command) -> None:
    proj, frags = _old_project(tmp_path)
    _jm(proj, *_COMMANDS[command])
    assert "_enum_Gate_level keeps its spelling" in frags[0].read_text(
        encoding="utf-8"
    )
    _publishes_and_builds(proj, frags)


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
@pytest.mark.parametrize("command", sorted(_COMMANDS))
def test_a_generated_fragment_follows_the_rename(tmp_path, command) -> None:
    """``fragment = "generated"`` is rendered again, with the old file's
    function bodies carried into it: those must be renamed first."""
    proj, frags = _old_project(tmp_path, C.FRAGMENT_GENERATED)
    _jm(proj, *_COMMANDS[command])
    _publishes_and_builds(proj, frags)


def _monolith(proj: Path, frag: Path, text: str) -> None:
    """Put fragment *frag*, as *text*, back inside the module's one
    ``_ext.c``, the layout before fragments."""
    agg = frag.parent / "dsp_ext.c"
    include = f'#include "{frag.name}"'
    head = agg.read_text(encoding="utf-8")
    assert include in head
    # A monolith has no fragment banner: jm knows one by the fragment's
    # name being nowhere in it.
    text = text[text.index("#include") :]
    assert frag.name not in text
    _textio.write_text(agg, head.replace(include, text))
    frag.unlink()


_MY_EDIT = "    /* MY EDIT */\n"


def _edited(text: str, fn: str) -> str:
    """*text* with a comment of the author's inside function *fn*."""
    at = text.index("{\n", text.index(f"\n{fn}(")) + 2
    return text[:at] + _MY_EDIT + text[at:]


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_monoliths_bodies_follow_the_rename(tmp_path) -> None:
    """A member verb splits an old monolith, keeping what is in it."""
    proj, frags = _old_project(tmp_path)
    text = _edited(frags[0].read_text(encoding="utf-8"), "Gate_getprop_p0")
    _monolith(proj, frags[0], text)
    _jm(proj, *_COMMANDS["member-verb"])
    assert _MY_EDIT in frags[0].read_text(encoding="utf-8")
    assert _old_names_in(frags[0]) == set()
    _build(proj)


def test_status_reports_an_older_fragment(tmp_path) -> None:
    proj, _ = _old_project(tmp_path)
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode == 1, r.stdout
    assert "native/src/dsp/dsp_ext.c" in r.stdout


def test_a_held_fragment_keeps_its_names(tmp_path) -> None:
    """A fragment jm may not write is still the one compiled, so the
    aggregator publishes the table under the name it has."""
    proj, frags = _old_project(tmp_path)
    cfg = C.load(proj)
    cfg["project"]["status_allow"] = [
        f.relative_to(proj).as_posix() for f in frags
    ]
    C.save(proj, cfg)
    _jm(proj, "apply")
    assert "_enum_index_Gate" in _old_names_in(frags[0])
    agg = (proj / "native" / "src" / "dsp" / "dsp_ext.c").read_text(
        encoding="utf-8"
    )
    assert "_enum_Gate_level[_i]" in agg


@pytest.mark.parametrize(
    "hook, cls, command",
    [
        (f"dsp/{hook}", "Gate", command)
        for hook in ("dsp_ext_gate_extra.c", "dsp_ext_extra.c")
        for command in (*_COMMANDS.values(), ("status",))
    ]
    # A standalone object's binding has no kept fragment; its hook does.
    + [
        ("solo/solo_ext_extra.c", "Solo", c)
        for c in (
            ("apply",),
            ("status",),
            ("property", "solo", "n", "--type", "int"),
        )
    ],
)
def test_a_hook_spelling_an_old_name_is_refused(
    tmp_path, hook, cls, command
) -> None:
    """jm never edits a hook, so one the rename breaks is named."""
    proj, frags = _old_project(tmp_path)
    path = proj / "native" / "src" / hook
    _textio.write_text(
        path,
        "static inline int\nh(const char *s)\n"
        f"{{\n    return _enum_index_{cls}(_enum_{cls}_level, s);\n}}\n",
    )
    before = [f.read_bytes() for f in [path, *frags]]
    r = run_cli(*command, cwd=proj)
    said = r.stdout + r.stderr
    assert r.returncode != 0, said
    assert f"native/src/{hook} spells" in said
    assert f"`_enum_{cls}_level` (now `_enum_4_{cls}_level`)" in said
    assert f"`_enum_index_{cls}` (now `_enumfind_{cls}`)" in said
    assert [f.read_bytes() for f in [path, *frags]] == before


def _declare(root: Path, name: str) -> Path:
    _jm(root, "new", "p")
    toml = root / "p" / "just-makeit.toml"
    _textio.write_text(
        toml,
        toml.read_text(encoding="utf-8")
        + f'\n[[enum]]\nname = "{name}"\nvalues = ["a"]\n',
    )
    return root / "p"


def test_a_digit_led_enum_name_is_refused(tmp_path) -> None:
    """What keeps a module-wide key from reading as a class's: the gate
    every declared name already passes (`require_declared_names`)."""
    r = run_cli("apply", cwd=_declare(tmp_path, "4_Gate_level"))
    assert r.returncode != 0
    assert "'4_Gate_level' is not a valid enum name" in r.stdout + r.stderr


def test_status_still_reports_a_non_ascii_enum_name(tmp_path) -> None:
    """Its report names every such name before the replay refuses one, so
    nothing may refuse an enum name while the manifest is only loaded."""
    r = run_cli("status", cwd=_declare(tmp_path, "typ\u00e9"))
    assert "NON-ASCII NAMES (1)" in r.stdout, r.stdout + r.stderr
    assert "enum 'typ\u00e9'" in r.stdout


def test_a_render_loads_no_manifest(tmp_path, monkeypatch) -> None:
    """A load can refuse, and a render is not the place for it to."""
    proj = _object_project(tmp_path, ["level"])
    cfg = C.load(proj)

    def refuse(*args, **kwargs):
        raise AssertionError("render_module_ext_c loaded a manifest")

    monkeypatch.setattr(C, "load", refuse)
    text = _object.render_module_ext_c(proj, cfg, "dsp", "p")
    assert "_enum_4_Gate_level[_i]" in text


# ── an [[enum]] edited under a kept fragment ─────────────────────────────────

#: The C constants an edited enum binds, by choice.
_VALUE = {"a": 10, "b": 20, "c": 30, "z": 40}

#: edit -> (choices before, after, whether `enumerators` binds them).
_EDITS = {
    "const-append": ("ab", "abc", True),
    "const-remove": ("abc", "ab", True),
    "const-reorder": ("ab", "ba", True),
    "const-rename": ("ab", "az", True),
    "plain-append": ("ab", "abc", False),
    "plain-remove": ("abc", "ab", False),
    "plain-reorder": ("ab", "ba", False),
}


def _row(name: str, choices: str, consts: bool) -> dict:
    row = {"name": name, "values": list(choices)}
    if consts:
        row["enumerators"] = [f"K_{c.upper()}" for c in choices]
    return row


def _edit_enum(proj: Path, choices: str, consts: bool, name="e") -> None:
    cfg = C.load(proj)
    cfg["enum"] = [_row(name, choices, consts)]
    for obj in ("gate",):
        for prop in cfg[obj]["properties"]:
            if prop.get("enum"):
                prop["enum"] = name
        for method in cfg[obj]["methods"]:
            for param in method["params"]:
                param["enum"] = name
    C.save(proj, cfg)


def _kept_project(
    root: Path, choices: str, consts: bool, kind=C.FRAGMENT_SACRED
) -> Path:
    """A module object with an enum property and an enum method, whose C
    keeps the int it is handed and prints it."""
    _jm(root, "new", "p", "--no-c-prefix")
    proj = root / "p"
    _jm(proj, "module", "dsp")
    _jm(proj, "object", "gate", "--module", "dsp")
    cfg = C.load(proj)
    cfg["enum"] = [_row("e", choices, consts)]
    cfg["gate"]["properties"] = [
        {"name": "mode", "type": "int", "enum": "e", "writable": True}
    ]
    cfg["gate"]["methods"] = [
        {
            "name": "configure",
            "arg_type": "void",
            "return_type": "void",
            "params": [{"name": "k", "type": "int", "enum": "e"}],
        }
    ]
    C.save(proj, cfg)
    header = proj / "native" / "inc" / "p" / "gate" / "gate_core.h"
    text = header.read_text(encoding="utf-8")
    defines = "".join(
        f"#define K_{c.upper()} {v}\n" for c, v in _VALUE.items()
    )
    at = text.index("typedef struct")
    _textio.write_text(header, text[:at] + defines + text[at:])
    _jm(proj, "apply")
    core = proj / "native" / "src" / "gate" / "gate_core.c"
    text = core.read_text(encoding="utf-8")
    # `HELD` is a value C came by on its own: a decoded file, a register.
    for old, new in (
        (
            "    (void)state;\n    return 0; /* placeholder */",
            '    (void)state;\n    return getenv("HELD")'
            ' ? atoi(getenv("HELD")) : held;',
        ),
        ("    (void)state; (void)val;", "    (void)state; held = val;"),
        (
            "/* <<IMPLEMENT: gate_get_mode>> */",
            "#include <stdlib.h>\nstatic int held;",
        ),
    ):
        assert old in text, old
        text = text.replace(old, new, 1)
    _textio.write_text(core, text)
    if kind == C.FRAGMENT_GENERATED:
        C.save(proj, C.set_fragment_kind(C.load(proj), "gate", kind))
        _jm(proj, "apply")
    return proj


def _accepting(proj: Path) -> "tuple[str, ...]":
    """``apply``, accepting whatever renumbering the edit made: removing or
    reordering a plain choice is refused without it (gh-2941)."""
    moved = C.renumbered(C.load(proj))
    return ("apply", *(a for r in moved for a in ("--renumber", r.name)))


def _follows(proj: Path, choices: str, consts: bool, strays=None) -> None:
    """Built: each choice reaches C as its own int and reads back, the
    module publishes the list, and an int that is no choice raises."""
    _build(proj)
    ints = [_VALUE[c] if consts else i for i, c in enumerate(choices)]
    code = (
        "from p import dsp\n"
        "g = dsp.Gate()\n"
        f"for v in {list(choices)!r}:\n"
        "    g.mode = v\n"
        "    g.configure(v)\n"
        ""
        "    print(g.mode)\n"
        "print(dsp.E)\n"
    )
    published = dict(zip(ints, choices)) if consts else tuple(choices)
    assert (
        _python(proj, code)
        == "".join(f"{c}\n" for c in choices) + f"{published}\n"
    )
    # What C was handed: read back raw, through the same published list.
    for want, choice in zip(ints, choices):
        raw = f"import os\nos.environ['HELD'] = '{want}'\n"
        got = _python(proj, raw + "from p.dsp import Gate; print(Gate().mode)")
        assert got == f"{choice}\n", (choice, want, got)
    # Past the choices: the next position, which a table that shrank has
    # its NULL at, and an int that is nothing's.
    for stray in strays or (len(choices), 999999):
        code = (
            f"import os\nos.environ['HELD'] = '{stray}'\n"
            "from p.dsp import Gate\n"
            "try:\n    Gate().mode\n"
            "except ValueError as e:\n    print(e)\n"
        )
        said = _python(proj, code)
        # By position, the message states the range C may hold.
        want = (
            "none of its choices"
            if consts
            else f"(valid: 0..{len(choices) - 1})"
        )
        assert want in said, said


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
@pytest.mark.parametrize(
    "edit, command, kind",
    [(e, "apply", C.FRAGMENT_SACRED) for e in _EDITS]
    + [
        (e, "member-verb", kind)
        for e in ("const-append", "plain-remove")
        for kind in (C.FRAGMENT_SACRED, C.FRAGMENT_GENERATED)
    ],
)
def test_an_edited_enum_moves_every_part(tmp_path, edit, command, kind):
    before, after, consts = _EDITS[edit]
    proj = _kept_project(tmp_path, before, consts, kind)
    _edit_enum(proj, after, consts)
    _jm(
        proj, *(_accepting(proj) if command == "apply" else _COMMANDS[command])
    )
    _follows(proj, after, consts)


#: Edits a kept body cannot follow: (consts before, consts after, new name).
_BLOCKED = {
    "gains-enumerators": (False, True, "e"),
    "loses-enumerators": (True, False, "e"),
    "renamed": (False, False, "f"),
}


@pytest.mark.parametrize("command", ["apply", "member-verb", "status"])
@pytest.mark.parametrize("edit", sorted(_BLOCKED))
def test_an_edit_a_kept_body_cannot_follow_is_refused(
    tmp_path, edit, command
) -> None:
    had, has, name = _BLOCKED[edit]
    proj = _kept_project(tmp_path, "ab", had)
    _edit_enum(proj, "ab", has, name)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    before = frag.read_bytes()
    r = run_cli(*_COMMANDS.get(command, ("status",)), cwd=proj)
    said = r.stdout + r.stderr
    assert r.returncode != 0, said
    for fn in ("Gate_configure", "Gate_getprop_mode", "Gate_setprop_mode"):
        assert f"native/src/dsp/dsp_ext_gate.c: `{fn}`" in said, said
    assert frag.read_bytes() == before


def _without(text: str, fn: str, row: str) -> str:
    """*text* without function *fn* and the method or property *row*."""
    text, n = re.subn(
        rf"^static[^\n]*\n{fn}\b.*?^\}}\n", "", text, flags=re.M | re.S
    )
    assert n == 1, fn
    for table in (_docsync._METHODS_RE, _docsync._GETSET_RE):
        rows = _docsync._array_names(text, _code_mask(text), table)
        if row in rows:
            start, end = rows[row]
            text = _docsync._cut(text, start, end + 1)
    return text


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_the_refusal_names_a_route_that_works(tmp_path) -> None:
    """Delete each function named, with its row, and `apply`."""
    proj = _kept_project(tmp_path, "ab", False)
    _edit_enum(proj, "ab", True)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    text = frag.read_text(encoding="utf-8")
    for fn, row in (
        ("Gate_configure", "configure"),
        ("Gate_getprop_mode", "mode"),
        ("Gate_setprop_mode", "mode"),
    ):
        text = _without(text, fn, row)
    _textio.write_text(frag, text)
    _jm(proj, "apply")
    # The aggregator is rendered before the fragment gains the constants,
    # as for any member `apply` splices in; `status` says so.
    assert run_cli("status", "--check", cwd=proj).returncode == 1
    _jm(proj, "apply")
    assert run_cli("status", "--check", cwd=proj).returncode == 0
    _follows(proj, "ab", True)


_BY_HAND = """
static inline const char *
mine(int i)
{
    return i < 3 ? _enum_4_Gate_e[i] : "";
}
"""


@pytest.mark.parametrize("after, refused", [("ab", True), ("abcz", False)])
def test_a_hand_subscript_blocks_only_a_shorter_table(
    tmp_path, after, refused
) -> None:
    proj = _kept_project(tmp_path, "abc", False)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    _textio.write_text(frag, frag.read_text(encoding="utf-8") + _BY_HAND)
    _edit_enum(proj, after, False)
    r = run_cli(*_accepting(proj), cwd=proj)
    said = r.stdout + r.stderr
    assert (r.returncode != 0) == refused, said
    assert ("`mine` subscripts `_enum_4_Gate_e`" in said) == refused


# ── one attribute per extension ──────────────────────────────────────────────

_PAIR = [
    {"name": "kind", "values": ["a"]},
    {"name": "Kind", "values": ["b", "c"]},
]


def _publisher(name: str, enum: str) -> dict:
    return {"name": name, "type": "int", "enum": enum}


def _paired(root: Path, where: "dict[str, list[str]]") -> Path:
    """A module `dsp` of `gate` and `hold`, a standalone `solo`, and both
    enums declared; *where* gives each object's property enums."""
    _jm(root, "new", "p", "--no-c-prefix")
    proj = root / "p"
    _jm(proj, "module", "dsp")
    _jm(proj, "object", "gate", "--module", "dsp")
    _jm(proj, "object", "hold", "--module", "dsp")
    _jm(proj, "module", "far")
    _jm(proj, "object", "away", "--module", "far")
    _jm(proj, "object", "solo")
    cfg = C.load(proj)
    cfg["enum"] = [dict(e) for e in _PAIR]
    for obj, enums in where.items():
        cfg[obj]["properties"] = [
            _publisher(f"p{i}", e) for i, e in enumerate(enums)
        ]
    # Written past `save`, which refuses the very thing under test.
    _textio.write_text(proj / C.FILENAME, C._dump(cfg))
    return proj


@pytest.mark.parametrize(
    "where, extension",
    [
        ({"gate": ["kind"], "hold": ["Kind"]}, "module `dsp`"),
        ({"gate": ["kind", "Kind"]}, "module `dsp`"),
        ({"solo": ["kind", "Kind"]}, "object `solo`"),
    ],
    ids=["two-objects", "one-object", "standalone"],
)
def test_two_enums_one_extension_would_publish_as_one_are_refused(
    tmp_path, where, extension
) -> None:
    r = run_cli("apply", cwd=_paired(tmp_path, where))
    said = r.stdout + r.stderr
    assert r.returncode != 0, said
    assert (
        f"{extension} publishes [[enum]] 'kind' and [[enum]] 'Kind' as one"
        " attribute `KIND`" in said
    ), said


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_two_extensions_each_publish_their_own(tmp_path) -> None:
    proj = _paired(
        tmp_path, {"gate": ["kind"], "away": ["Kind"], "solo": ["Kind"]}
    )
    _jm(proj, "apply")
    # A property a manifest edit adds to a kept fragment is published by
    # the next apply (gh-2976).
    _jm(proj, "apply")
    _build(proj)
    code = (
        "from p import dsp, far, solo\nprint(dsp.KIND, far.KIND, solo.KIND)\n"
    )
    assert _python(proj, code) == "('a',) ('b', 'c') ('b', 'c')\n"


def test_a_view_hosted_elsewhere_counts_where_it_is(tmp_path) -> None:
    """`far` registers a view of `gate`, so it publishes `gate`'s enum
    beside `away`'s."""
    proj = _paired(tmp_path, {})
    _jm(
        proj, "view", "gate", "GateFar", "--module", "far",
        "--create-fn", "gate_create_far",
    )  # fmt: skip
    cfg = C.load(proj)
    cfg["gate"]["properties"] = [_publisher("p0", "kind")]
    cfg["away"]["properties"] = [_publisher("p0", "Kind")]
    _textio.write_text(proj / C.FILENAME, C._dump(cfg))
    r = run_cli("apply", cwd=proj)
    said = r.stdout + r.stderr
    assert r.returncode != 0, said
    assert "module `far` publishes" in said, said


def test_the_command_that_would_pair_them_is_refused(tmp_path) -> None:
    proj = _paired(tmp_path, {"gate": ["kind"]})
    _jm(proj, "apply")
    before = (proj / C.FILENAME).read_bytes()
    r = run_cli(
        "property", "gate", "q", "--type", "int", "--enum", "Kind",
        "--module", "dsp", cwd=proj,
    )  # fmt: skip
    assert r.returncode != 0, r.stdout
    assert "as one attribute `KIND`" in r.stdout + r.stderr
    assert (proj / C.FILENAME).read_bytes() == before


@pytest.mark.parametrize(
    "second, refused", [('["b"]', True), ('["a"]', False)]
)
def test_a_published_enum_declared_twice(tmp_path, second, refused) -> None:
    """Of two rows with different choices only one is read; a row repeated
    word for word loses nothing."""
    proj = _paired(tmp_path, {"gate": ["kind"]})
    toml = proj / C.FILENAME
    _textio.write_text(
        toml,
        toml.read_text(encoding="utf-8")
        + f'\n[[enum]]\nname = "kind"\nvalues = {second}\n',
    )
    r = run_cli("apply", cwd=proj)
    said = r.stdout + r.stderr
    assert (r.returncode != 0) == refused, said
    assert ("declared twice with different choices" in said) == refused


# ── only jm's own blocks are rewritten ───────────────────────────────────────

_VENDOR = (
    "    if (_v >= 1000) /* vendor codes (valid: 0..9) */\n"
    "        return PyLong_FromLong(_v);\n"
)


def _tables(sizes: "dict[str, int]", consts: bool = False) -> str:
    reg = {
        name: EnumChoices(
            [f"c{i}" for i in range(n)],
            [f"K{i}" for i in range(n)] if consts else None,
        )
        for name, n in sizes.items()
    }
    return _enumc.render_tables(list(sizes), reg, prefix="G")


def _read(enum: str, n: int) -> str:
    reg = {enum: [f"c{i}" for i in range(n)]}
    return _enumc.decode_c("p", enum, "get()", reg, prefix="G")


def _fragment(sizes: "dict[str, int]", *bodies: str) -> str:
    text = _tables(sizes)
    for i, body in enumerate(bodies):
        text += f"static PyObject *\nf{i}(int x)\n{{\n{body}\n}}\n"
    return text


def _refreshed(had: str, want: str) -> str:
    return _docsync.refresh_enum_tables(had, want)[0]


@pytest.mark.parametrize("old, new", [(2, 3), (3, 2), (2, 2)])
def test_the_authors_own_bound_is_left_alone(old, new) -> None:
    def body(n: int) -> str:
        head, rest = _read("k", n).split("\n", 1)
        return f"{head}\n{_VENDOR}{rest}"

    had = _fragment({"k": old}, body(old))
    want = _fragment({"k": new}, body(new))
    assert _refreshed(had, want) == want
    assert _VENDOR in _refreshed(had, want)


def test_two_tables_in_one_body_keep_their_own_bounds() -> None:
    def frag(a: int, b: int) -> str:
        body = f"    if (x) {{\n{_read('a', a)}\n    }}\n{_read('b', b)}"
        return _fragment({"a": a, "b": b}, body)

    for old, new in [((3, 2), (3, 5)), ((3, 2), (4, 5)), ((3, 5), (5, 2))]:
        assert _refreshed(frag(*old), frag(*new)) == frag(*new), (old, new)


def _reflowed(text: str) -> str:
    """The block as a GNU formatter and a narrow column leave it."""
    text = re.sub(r"(\w)\(", r"\1 (", text)
    text = text.replace(" {\n", "\n  {\n")
    text = text.replace("(valid: 0..", '(valid: "\n          "0..')
    return text.replace("%ld", '%"\n          "ld')


def test_a_reflowed_block_is_still_followed() -> None:
    had = _fragment({"k": 2}, _reflowed(_read("k", 2)))
    got = _refreshed(had, _fragment({"k": 3}, _read("k", 3)))
    assert "_v >= 3" in got, got
    assert re.search(r"0\.\.2\)", got) and "0..1" not in got, got


def test_a_reflowed_reverse_lookup_is_still_followed() -> None:
    def braced(text: str) -> str:
        return text.replace(
            "            return _enum", "        {\n            return _enum"
        ).replace("[j];\n    return NULL", "[j];\n        }\n    return NULL")

    had = braced(_tables({"k": 2}, consts=True))
    got = _refreshed(had, _tables({"k": 3}, consts=True))
    assert "j < 3" in got and "K2," in got, got


def test_an_authors_loop_is_left_alone() -> None:
    mine = "    for (int j = 0; j < 7; j++)\n        use(_enum_1_G_k[0]);"
    had = _fragment({"k": 2}, mine)
    assert mine in _refreshed(had, _fragment({"k": 3}, mine))


def test_only_the_edited_enums_messages_change() -> None:
    def refusal(enum: str, n: int) -> str:
        reg = {enum: [f"c{i}" for i in range(n)]}
        return _enumc.validate_c("kind", enum, reg, prefix="G")

    own = (
        "    PyErr_Format(PyExc_ValueError,\n"
        "        \"invalid kind '%s' (choices: c0, c1)\", kind);"
    )
    had = _fragment({"a": 2, "b": 2}, refusal("a", 2), refusal("b", 2), own)
    want = _fragment({"a": 3, "b": 2}, refusal("a", 3), refusal("b", 2), own)
    assert _refreshed(had, want) == want


@pytest.mark.parametrize(
    "body",
    [
        # A message the author reworded: the block is no longer jm's.
        lambda n: _read("k", n).replace("holds out-of-range", "has no"),
        # Two of jm's blocks for one table.
        lambda n: f"    if (x) {{\n{_read('k', n)}\n    }}\n{_read('k', n)}",
        # jm's block, and a read of the author's beside it.
        lambda n: f"    use(_enum_1_G_k[x]);\n{_read('k', n)}",
    ],
    ids=["reworded", "two-blocks", "extra-read"],
)
def test_a_body_jm_cannot_bound_blocks_a_shorter_table(body) -> None:
    had = _fragment({"k": 3}, body(3))
    assert _docsync.enum_blockers(had, _fragment({"k": 2}, body(2))), had
    longer = _fragment({"k": 4}, body(4))
    # With jm's block there exactly once, it takes the new count; without,
    # the body is left byte for byte.
    one_block = body(3).count("_v >= 3") == 1 and "has no" not in body(3)
    assert (body(3) in _refreshed(had, longer)) != one_block
    assert _docsync.enum_blockers(had, longer) == []
    assert _docsync.enum_blockers(had, had) == []
    assert _refreshed(had, had) == had


def test_a_bound_the_author_changed_in_jms_block_is_theirs() -> None:
    """The block no longer says what jm wrote: its bound and the range its
    message states disagree."""
    mine = _read("k", 3).replace("_v >= 3", "_v >= 1")
    had = _fragment({"k": 3}, mine)
    assert mine in _refreshed(had, had)
    assert mine in _refreshed(had, _fragment({"k": 4}, _read("k", 4)))
    assert _docsync.enum_blockers(had, _fragment({"k": 2}, _read("k", 2)))


def test_a_body_jm_cannot_bound_is_named_when_its_table_grows() -> None:
    mine = _read("k", 2).replace("holds out-of-range", "has no")
    had = _fragment({"k": 2}, mine)
    want = _fragment({"k": 3}, _read("k", 3))
    assert _docsync.enum_unfollowed(had, want) == [("f0", "_enum_1_G_k")]
    assert mine in _refreshed(had, want)


def test_an_edited_reverse_lookup_blocks_a_shorter_table() -> None:
    had = _tables({"k": 3}, consts=True).replace("j < 3", "j <= 2")
    want = _tables({"k": 2}, consts=True)
    assert _docsync.enum_blockers(had, want)
    assert _docsync.enum_blockers(had, _tables({"k": 4}, consts=True)) == []


def _with_vendor_line(proj: Path) -> Path:
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    text = frag.read_text(encoding="utf-8")
    at = text.index(
        "    if (_v < 0 || _v >= ", text.index("Gate_getprop_mode")
    )
    _textio.write_text(frag, text[:at] + _VENDOR + text[at:])
    return frag


def test_an_apply_with_no_edit_changes_no_byte(tmp_path) -> None:
    proj = _kept_project(tmp_path, "abc", False)
    frag = _with_vendor_line(proj)
    before = frag.read_bytes()
    _jm(proj, "apply")
    assert frag.read_bytes() == before


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_the_authors_bound_still_runs_after_an_edit(tmp_path) -> None:
    proj = _kept_project(tmp_path, "abc", False)
    frag = _with_vendor_line(proj)
    _edit_enum(proj, "ab", False)
    _jm(proj, *_accepting(proj))
    assert _VENDOR in frag.read_text(encoding="utf-8")
    _follows(proj, "ab", False, strays=(2,))
    code = (
        "import os\nos.environ['HELD'] = '1234'\n"
        "from p.dsp import Gate\nprint(Gate().mode)\n"
    )
    assert _python(proj, code) == "1234\n"


# ── a member moved to a table the file already holds ─────────────────────────


def _two_enums(root: Path) -> Path:
    """`mode` and `configure` on `e`, `other` on `f`: both tables held."""
    proj = _kept_project(root, "abc", False)
    cfg = C.load(proj)
    cfg["enum"].append({"name": "f", "values": ["p", "q"]})
    cfg["gate"]["properties"].append(
        {"name": "other", "type": "int", "enum": "f", "writable": True}
    )
    C.save(proj, cfg)
    _jm(proj, "apply")
    return proj


def _give(proj: Path, enum: "str | None") -> None:
    cfg = C.load(proj)
    if enum:
        cfg["gate"]["properties"][0]["enum"] = enum
    else:
        del cfg["gate"]["properties"][0]["enum"]
    C.save(proj, cfg)


@pytest.mark.parametrize("command", ["apply", "member-verb", "status"])
@pytest.mark.parametrize(
    "enum, said",
    [
        ("f", "the manifest now gives it `_enum_4_Gate_f`"),
        (None, "the manifest no longer gives it that enum"),
    ],
    ids=["another-held", "none"],
)
def test_a_member_moved_to_a_held_table_is_refused(
    tmp_path, command, enum, said
) -> None:
    proj = _two_enums(tmp_path)
    _give(proj, enum)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    before = frag.read_bytes()
    r = run_cli(*_COMMANDS.get(command, ("status",)), cwd=proj)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert f"`Gate_getprop_mode` reads `_enum_4_Gate_e` -- {said}" in out
    assert frag.read_bytes() == before


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_the_moved_member_is_rendered_again(tmp_path) -> None:
    proj = _two_enums(tmp_path)
    _give(proj, "f")
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    text = frag.read_text(encoding="utf-8")
    for fn in ("Gate_getprop_mode", "Gate_setprop_mode"):
        text = _without(text, fn, "mode")
    _textio.write_text(frag, text)
    _jm(proj, "apply")
    _jm(proj, "apply")
    _build(proj)
    code = "from p.dsp import Gate\ng = Gate(); g.mode = 'q'; print(g.mode)\n"
    assert _python(proj, code) == "q\n"


def test_a_body_from_before_the_enum_is_left_alone() -> None:
    """It reads no table, so it converts nothing wrongly (gh-2344)."""
    had = _fragment({"k": 2}, "    return PyLong_FromLong(x);")
    want = _fragment({"k": 2}, _read("k", 2))
    assert _docsync.enum_blockers(had, want) == []


def test_two_parameters_that_traded_enums_are_refused() -> None:
    def frag(first: str, second: str) -> str:
        reg = {"a": ["x"], "b": ["y"]}
        body = "\n".join(
            _enumc.validate_c(p, e, reg, prefix="G")
            for p, e in (("left", first), ("right", second))
        )
        return _fragment({"a": 1, "b": 1}, body)

    assert _docsync.enum_blockers(frag("a", "b"), frag("a", "b")) == []
    said = _docsync.enum_blockers(frag("a", "b"), frag("b", "a"))
    assert said == [
        "`f0` reads `_enum_1_G_a` -- the manifest now gives it `_enum_1_G_b`"
    ], said


def test_a_held_fragment_is_not_refused(tmp_path) -> None:
    """jm may not write it, so there is nothing to refuse."""
    proj = _kept_project(tmp_path, "ab", False)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    cfg = C.load(proj)
    cfg["project"]["status_allow"] = [frag.relative_to(proj).as_posix()]
    C.save(proj, cfg)
    _edit_enum(proj, "ab", True)
    before = frag.read_bytes()
    _jm(proj, "apply")
    _jm(proj, *_COMMANDS["member-verb"])
    assert frag.read_bytes() == before


# ── a read jm's line-based extractor does not see ─────────────────────────────


def _one_line(proj: Path, fn: str) -> Path:
    """*fn*'s return type on the line of its name."""
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    text, n = re.subn(
        rf"static PyObject \*\n({fn}\()",
        r"static PyObject *\1",
        frag.read_text(encoding="utf-8"),
    )
    assert n == 1
    _textio.write_text(frag, text)
    return frag


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_one_line_getter_is_bounded_when_its_enum_shrinks(tmp_path) -> None:
    proj = _kept_project(tmp_path, "abc", False)
    _one_line(proj, "Gate_getprop_mode")
    _edit_enum(proj, "ab", False)
    _jm(proj, *_accepting(proj))
    _follows(proj, "ab", False)


def test_a_one_line_getter_moved_is_refused(tmp_path) -> None:
    proj = _two_enums(tmp_path)
    _one_line(proj, "Gate_getprop_mode")
    _give(proj, "f")
    r = run_cli("apply", cwd=proj)
    assert r.returncode != 0, r.stdout
    assert "`Gate_getprop_mode` reads" in r.stdout + r.stderr


@pytest.mark.parametrize(
    "mine, where",
    [
        (
            "static const char *mine(int i) { return _enum_4_Gate_e[i]; }\n",
            "`mine` subscripts `_enum_4_Gate_e`",
        ),
        (
            "#define THIRD _enum_4_Gate_e[2]\n",
            "subscripts `_enum_4_Gate_e` outside any function jm reads",
        ),
        (
            "const char *theirs(int i) { return _enum_4_Gate_e[i]; }\n",
            "subscripts `_enum_4_Gate_e` outside any function jm reads",
        ),
    ],
    ids=["one-line", "macro", "not-static"],
)
def test_an_unread_subscript_blocks_a_shorter_table(
    tmp_path, mine, where
) -> None:
    proj = _kept_project(tmp_path, "abc", False)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    _textio.write_text(frag, frag.read_text(encoding="utf-8") + mine)
    _edit_enum(proj, "abcz", False)
    r = run_cli("apply", cwd=proj)
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert mine in frag.read_text(encoding="utf-8")
    assert "which gained choices" in out, out
    _edit_enum(proj, "ab", False)
    r = run_cli(*_accepting(proj), cwd=proj)
    said = r.stdout + r.stderr
    assert r.returncode != 0, said
    assert where in said, said


# ── an old monolith, split by a member verb ──────────────────────────────────


def _kept_monolith(root: Path, kind: str = C.FRAGMENT_SACRED) -> "tuple":
    proj = _kept_project(root, "abc", False, kind)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    text = _edited(frag.read_text(encoding="utf-8"), "Gate_getprop_mode")
    _monolith(proj, frag, text)
    return proj, frag


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_monoliths_edited_enum_body_is_kept_and_bounded(tmp_path) -> None:
    """Split after its enum lost a choice: the author's body stays, and
    jm's range check in it takes the new count."""
    proj, frag = _kept_monolith(tmp_path)
    _edit_enum(proj, "ab", False)
    _jm(proj, *_COMMANDS["member-verb"])
    assert _MY_EDIT in frag.read_text(encoding="utf-8")
    _follows(proj, "ab", False)


def test_a_monolith_a_body_cannot_follow_is_refused(tmp_path) -> None:
    proj, frag = _kept_monolith(tmp_path)
    _edit_enum(proj, "abc", True)
    r = run_cli(*_COMMANDS["member-verb"], cwd=proj)
    said = r.stdout + r.stderr
    assert r.returncode != 0, said
    assert "native/src/dsp/dsp_ext.c: `Gate_getprop_mode` converts" in said
    assert not frag.exists()


@pytest.mark.parametrize("command", ["status", "upgrade", "script"])
def test_a_project_already_declaring_a_pair_is_refused(
    tmp_path, command
) -> None:
    r = run_cli(command, cwd=_paired(tmp_path, {"gate": ["kind", "Kind"]}))
    assert r.returncode != 0, r.stdout
    assert "as one attribute `KIND`" in r.stdout + r.stderr


# ── the advice that leads to the second refusal ──────────────────────────────


def _flat(text: str) -> str:
    return " ".join(text.split())


def _solo_project(root: Path) -> Path:
    """A standalone object with an enum property: no kept fragment."""
    _jm(root, "new", "p", "--no-c-prefix")
    proj = root / "p"
    _jm(proj, "object", "gate")
    cfg = C.load(proj)
    cfg["enum"] = [_row("e", "abc", False)]
    cfg["gate"]["properties"] = [
        {"name": "mode", "type": "int", "enum": "e", "writable": True}
    ]
    C.save(proj, cfg)
    _jm(proj, "apply")
    return proj


def _rows(proj: Path, choices: str, consts: bool) -> None:
    cfg = C.load(proj)
    cfg["enum"] = [_row("e", choices, consts)]
    C.save(proj, cfg)


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "standalone"])
def test_the_renumber_advice_says_what_binding_costs(tmp_path, kept) -> None:
    """`apply` and `status` offer `enumerators` for a renumbering; where a
    fragment is kept that route is refused next, and both say so first."""
    proj = (
        _kept_project(tmp_path, "abc", False)
        if kept
        else _solo_project(tmp_path)
    )
    _rows(proj, "ab", False)
    for command in ("apply", "status"):
        r = run_cli(command, cwd=proj)
        said = r.stdout + r.stderr
        assert "--renumber" in said, said
        assert _flat(C.ENUMERATORS_RERENDER) in _flat(said), (command, said)
    # Taking the advice: only the kept fragment has a second step.
    _rows(proj, "abc", True)
    r = run_cli("apply", cwd=proj)
    said = r.stdout + r.stderr
    assert (r.returncode != 0) == kept, said
    assert ("`Gate_getprop_mode` converts" in said) == kept, said


# ── the author's own reads, with nothing edited ──────────────────────────────


def _inside_fn(proj: Path, fn: str, line: str) -> Path:
    """*line* of the author's at the top of function *fn*."""
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    text = frag.read_text(encoding="utf-8")
    at = text.index("{\n", text.index(f"\n{fn}(")) + 2
    _textio.write_text(frag, text[:at] + line + text[at:])
    return frag


#: A function jm renders, and what of its own the author put in it.
_OWN_READS = {
    "where-jm-converts-nothing": (
        "Gate_reset",
        "    (void)_enum_4_Gate_e[0];\n",
    ),
    "beside-jms-other-table": (
        "Gate_getprop_other",
        "    (void)_enum_4_Gate_e[0];\n",
    ),
    "beside-jms-lookup": (
        "Gate_setprop_other",
        '    (void)_enumfind_Gate(_enum_4_Gate_e, "a");\n',
    ),
    "a-name-of-theirs": (
        "Gate_reset",
        "    int _enum_mine = 0;\n    (void)_enum_mine;\n",
    ),
}


@pytest.mark.parametrize("case", sorted(_OWN_READS))
def test_an_unedited_project_accepts_the_authors_reads(tmp_path, case) -> None:
    proj = _two_enums(tmp_path)
    frag = _inside_fn(proj, *_OWN_READS[case])
    before = frag.read_bytes()
    _jm(proj, "apply")
    _jm(proj, "status", "--check")
    assert frag.read_bytes() == before


def test_a_moved_member_beside_the_authors_read_is_still_refused(
    tmp_path,
) -> None:
    proj = _two_enums(tmp_path)
    _inside_fn(proj, "Gate_getprop_mode", "    (void)_enum_4_Gate_f[0];\n")
    _give(proj, "f")
    r = run_cli("apply", cwd=proj)
    said = r.stdout + r.stderr
    assert r.returncode != 0, said
    assert (
        "`Gate_getprop_mode` reads `_enum_4_Gate_e` -- the manifest now"
        " gives it `_enum_4_Gate_f`" in said
    ), said


def test_a_moved_constant_bound_getter_is_refused() -> None:
    """Its jm block is the reverse lookup's call."""
    reg = {n: EnumChoices(["x"], ["K_" + n.upper()]) for n in ("a", "b")}

    def frag(enum: str) -> str:
        body = _enumc.decode_c("p", enum, "get()", reg, prefix="G")
        return _enumc.render_tables(["a", "b"], reg, prefix="G") + (
            f"static PyObject *\nf0(int x)\n{{\n{body}\n}}\n"
        )

    assert _docsync.enum_blockers(frag("a"), frag("a")) == []
    assert _docsync.enum_blockers(frag("a"), frag("b")) == [
        "`f0` reads `_enum_1_G_a` -- the manifest now gives it `_enum_1_G_b`"
    ]


def test_an_unedited_project_accepts_reads_jm_cannot_bound(tmp_path) -> None:
    """The refusals for these are about a table that shrank, a constant
    array that came or went, or a member that moved: none, with no edit."""
    proj = _two_enums(tmp_path)
    frag = proj / "native" / "src" / "dsp" / "dsp_ext_gate.c"
    mine = (
        "static const char *one(int i) { return _enum_4_Gate_e[i]; }\n"
        "#define THIRD _enum_4_Gate_e[2]\n"
        "const char *theirs(int i) { return _enum_4_Gate_f[i]; }\n"
    )
    _textio.write_text(frag, frag.read_text(encoding="utf-8") + mine)
    _inside_fn(proj, "Gate_getprop_mode", "    (void)_enum_4_Gate_e[2];\n")
    before = frag.read_bytes()
    _jm(proj, "apply")
    _jm(proj, "status", "--check")
    assert frag.read_bytes() == before


def test_a_lookup_for_a_parameter_that_lost_its_enum_is_refused() -> None:
    """`right` is still jm's parameter, and no longer looked up."""
    reg = {"a": ["x"], "b": ["y"]}

    def lookup(value: str, enum: str) -> str:
        return _enumc.validate_c(value, enum, reg, prefix="G")

    had = _fragment(
        {"a": 1, "b": 1}, f"{lookup('left', 'a')}\n{lookup('right', 'b')}"
    )
    now = _fragment(
        {"a": 1, "b": 1}, f"{lookup('left', 'a')}\n    use(right);"
    )
    assert _docsync.enum_blockers(had, now) == [
        "`f0` reads `_enum_1_G_b` -- the manifest no longer gives it that enum"
    ]
    # A lookup of the author's own value is theirs.
    theirs = _fragment(
        {"a": 1, "b": 1}, f"{lookup('left', 'a')}\n{lookup('extra', 'b')}"
    )
    mine = _fragment({"a": 1, "b": 1}, lookup("left", "a"))
    assert _docsync.enum_blockers(theirs, mine) == []


def test_only_declared_tables_are_jms() -> None:
    declared = _enumc.jm_tables(["_enum_1_G_a", "_enum_mine"], ["_enum_1_G_b"])
    assert declared == {"_enum_1_G_a", "_enum_1_G_b"}
    code = "_enum_mine[0] + _enumval_1_G_a[0] + _enum_other"
    assert _enumc.tables_used(code, declared) == {"_enum_1_G_a"}
