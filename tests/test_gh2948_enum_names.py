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
from just_makeit import _enumc, _object, _textio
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
        ("solo/solo_ext_extra.c", "Solo", c) for c in (("apply",), ("status",))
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
