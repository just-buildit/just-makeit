"""gh-1951: the C function a method's ``fn`` names is the one that exists.

``jm method --varargs --fn X`` bound ``X`` and wrote a stub defining
``<stem>_<name>``, so nothing defined ``X`` and the extension did not
import. The Done line named the unbound symbol too.

The same question -- is what the binding calls defined, once, in a source
the build lists? -- had three more wrong answers:

- two methods sharing one ``fn``, or ``fn`` naming existing C, got a
  second definition and did not compile (or link);
- a view's own varargs file was on no ``Python3_add_library`` line, and a
  view overriding a parent's varargs method rewrote the parent's file;
- removing a varargs method named ``_core.c`` as where its function
  stayed, and left a standalone object listing the file.

`_config.method_c_symbol` is what the binding calls and what every stub
defines; `_method.tree_defines` is whether it is there already.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _jmrun import run_cli
from just_makeit._builtins import builtin_method_names


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, f"{args}\n{r.stdout}\n{r.stderr}"
    return r.stdout


def _read(proj: Path, rel: str) -> str:
    return (proj / rel).read_text(encoding="utf-8")


def _definitions(proj: Path, comp: str, sym: str) -> int:
    """How many bodies of *sym* the component's own C holds (the generated
    ``_ext*.c`` only calls and declares it)."""
    pat = re.compile(rf"^{sym}\([^;{{}}]*\)\n\{{", re.M)
    return sum(
        len(pat.findall(p.read_text(encoding="utf-8")))
        for p in (proj / "native" / "src" / comp).glob("*_core.c")
    )


def _sources(proj: Path, cmake: str) -> "list[str]":
    m = re.search(
        r"Python3_add_library\(\S+ MODULE WITH_SOABI([^)]*)\)",
        _read(proj, cmake),
    )
    assert m, cmake
    return m.group(1).split()


def _new(tmp: Path, layout: str = "") -> Path:
    _ok("new", "rq", cwd=tmp)
    if layout:
        manifest = tmp / "rq" / "just-makeit.toml"
        text = manifest.read_text(encoding="utf-8")
        assert "[project]\n" in text
        manifest.write_text(
            text.replace(
                "[project]\n", f'[project]\nlayout = "{layout}"\n', 1
            ),
            encoding="utf-8",
        )
    return tmp / "rq"


#: One method of each stub shape jm writes, as `jm method` flags.
SHAPES = {
    "varargs": ["--varargs"],
    "scalar": ["--return-type", "float"],
    "batch": ["--arg-type", "float", "--return-type", "float", "--batch"],
    "variable": [
        "--arg-type", "float[]", "--return-type", "float",
        "--variable-output",
    ],
    "records": ["--return-type", "rec_t", "--result-field", "n:size_t"],
    "single": [
        "--return-type", "one_t", "--result-field", "n:size_t", "--single",
    ],
    "why": ["--return-type", "int", "--status-return", "--why"],
}  # fmt: skip


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_shared_fn_is_defined_once(tmp_path: Path, shape: str) -> None:
    """The first method's stub defines ``fn``; a second sharing it, none."""
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    flags = [*SHAPES[shape], "--fn", "my_kernel"]
    out = _ok("method", "fir", "a", *flags, cwd=proj)
    assert "Implement my_kernel() in" in out, out
    assert _definitions(proj, "fir", "my_kernel") == 1
    for derived in ("rq_fir_a", "rq_fir_a_max_out"):
        assert _definitions(proj, "fir", derived) == 0, derived
    out = _ok("method", "fir", "b", *flags, cwd=proj)
    assert "b() calls my_kernel(), which is already defined" in out, out
    assert _definitions(proj, "fir", "my_kernel") == 1
    if shape == "variable":
        assert _definitions(proj, "fir", "my_kernel_max_out") == 1


def test_existing_c_is_adopted_and_only_the_missing_part_stubbed(
    tmp_path: Path,
) -> None:
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    core = proj / "native/src/fir/fir_core.c"
    with core.open("a", encoding="utf-8", newline="\n") as f:
        f.write(
            "\nsize_t\nmine(rq_fir_state_t *state, const float *in,"
            " size_t n_in, float *out)\n{\n    return 0;\n}\n"
        )
    _ok(
        "method", "fir", "run", *SHAPES["variable"], "--fn", "mine",
        cwd=proj,
    )  # fmt: skip
    assert _definitions(proj, "fir", "mine") == 1
    # The capacity function was not there, so it is still stubbed.
    assert _definitions(proj, "fir", "mine_max_out") == 1


@pytest.mark.parametrize("layout", ["", "nested"])
def test_a_views_varargs_file_is_listed_and_the_parents_kept(
    tmp_path: Path, layout: str
) -> None:
    proj = _new(tmp_path, layout)
    for mod in ("m", "other"):
        _ok("module", mod, cwd=proj)
    _ok("object", "eng", "--module", "m", cwd=proj)
    _ok("method", "eng", "cfg", "--module", "m", "--varargs", cwd=proj)
    for view, mod in (("EngV", "m"), ("EngX", "other")):
        _ok(
            "view", "eng", view, "--module", mod,
            "--create-fn", "rq_eng_create_v", "--init-param", "n:size_t:1",
            cwd=proj,
        )  # fmt: skip
    (parent,) = proj.glob("native/src/**/eng_cfg_core.c")
    parent.write_text(
        parent.read_text(encoding="utf-8") + "/* mine */\n", encoding="utf-8"
    )
    view = ("method", "eng")
    _ok(
        *view, "only", "--module", "m", "--view", "EngV", "--varargs",
        "--fn", "only_fn", cwd=proj,
    )  # fmt: skip
    _ok(
        *view, "cfg", "--module", "m", "--view", "EngV", "--varargs",
        "--fn", "own_cfg", cwd=proj,
    )  # fmt: skip
    text = parent.read_text(encoding="utf-8")
    assert "/* mine */" in text
    assert "\nrq_eng_cfg(" in text and "\nown_cfg(" in text, text
    for mod, want in (
        ("m", {"eng_cfg_core.c", "eng_only_core.c"}),
        ("other", {"eng_cfg_core.c"}),
    ):
        (cmake,) = proj.glob(f"native/src/**/{mod}/CMakeLists.txt")
        listed = _sources(proj, cmake.relative_to(proj).as_posix())
        varargs = [s for s in listed if s.endswith("_core.c")]
        assert {Path(s).name for s in varargs} == want, listed
        assert len(varargs) == len(want), listed
        for s in varargs:
            assert (cmake.parent / s).is_file(), (mod, s)


def test_remove_names_the_varargs_file_and_unlists_it(
    tmp_path: Path,
) -> None:
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    _ok("method", "fir", "cfg", "--varargs", "--fn", "my_cfg", cwd=proj)
    _ok("method", "fir", "also", "--varargs", "--fn", "my_cfg", cwd=proj)
    out = _ok(
        "remove", "method", "also", "--object", "fir", "--force", cwd=proj
    )
    assert "'cfg' still calls it" in out, out
    assert "delete it by hand" not in out, out
    out = _ok(
        "remove", "method", "cfg", "--object", "fir", "--force", cwd=proj
    )
    assert "my_cfg() remains in fir_cfg_core.c" in out, out
    listed = _sources(proj, "native/src/fir/CMakeLists.txt")
    assert listed == ["fir_ext.c"], listed
    _ok("status", "--check", cwd=proj)


_PROBE = """
from rq.fir import Fir
from rq.m import Eng, EngV
f = Fir()
f.cfg(); f.also(); f.plain(); f.sc(); f.sc2()
Eng().cfg()
assert callable(EngV.vcfg)
"""


def test_every_fn_shape_builds_and_imports(tmp_path: Path) -> None:
    """The linker's own answer: an undefined binder fails the import, a
    second definition fails the build."""
    if not shutil.which("cmake"):
        pytest.skip("cmake not found")
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    for name, shape in sorted(SHAPES.items()):
        for m in (f"{name}_a", f"{name}_b"):
            _ok("method", "fir", m, *shape, "--fn", f"k_{name}", cwd=proj)
    for m, fn in (("cfg", "my_cfg"), ("also", "my_cfg"), ("plain", "")):
        flags = ["--fn", fn] if fn else []
        _ok("method", "fir", m, "--varargs", *flags, cwd=proj)
    for m in ("sc", "sc2"):
        _ok("method", "fir", m, *SHAPES["scalar"], "--fn", "k_sc", cwd=proj)
    _ok("module", "m", cwd=proj)
    _ok("object", "eng", "--module", "m", cwd=proj)
    _ok(
        "method", "eng", "cfg", "--module", "m", "--varargs",
        "--fn", "mod_cfg", cwd=proj,
    )  # fmt: skip
    _ok(
        "view", "eng", "EngV", "--module", "m",
        "--create-fn", "rq_eng_create_v", "--init-param", "n:size_t:1",
        cwd=proj,
    )  # fmt: skip
    _ok(
        "method", "eng", "vcfg", "--module", "m", "--view", "EngV",
        "--varargs", "--fn", "view_cfg", cwd=proj,
    )  # fmt: skip
    # The record types are the author's to declare.
    hdr = proj / "native/inc/rq/fir/fir_core.h"
    inc = '#include "rq/clib_common.h"\n'
    text = hdr.read_text(encoding="utf-8")
    assert inc in text
    hdr.write_text(
        text.replace(
            inc,
            inc + "typedef struct { size_t n; } rec_t;\n"
            "typedef struct { size_t n; } one_t;\n",
            1,
        ),
        encoding="utf-8",
    )
    for cmd in (
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG],
        ["cmake", "--build", "build"],
        [sys.executable, "-c", f"import sys; sys.path[:0]=['src']{_PROBE}"],
    ):
        r = subprocess.run(cmd, cwd=proj, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr


# -- apply asks the author's tree -------------------------------------------

_HAND_VARARGS = """#define PY_SSIZE_T_CLEAN
#include <Python.h>
PyObject *
hand_fn(PyObject *self, PyObject *args, PyObject *kwargs)
{
    (void)self; (void)args; (void)kwargs;
    Py_RETURN_NONE;
}
"""

_HAND_KERNEL = """#include "rq/fir/fir_core.h"
float
hand_fn(rq_fir_state_t *state)
{
    (void)state;
    return 1.0f;
}
"""


@pytest.mark.parametrize(
    "flags, lost, source",
    [
        (["--varargs"], "fir_run_core.c", _HAND_VARARGS),
        (["--return-type", "float"], "fir_core.c", _HAND_KERNEL),
    ],
    ids=["varargs", "kernel"],
)
def test_apply_writes_no_second_definition_beside_the_authors(
    tmp_path: Path, flags: "list[str]", lost: str, source: str
) -> None:
    """`apply` materializes a missing file from a scratch replay, which
    holds none of the author's sources."""
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    _ok("method", "fir", "run", *flags, "--fn", "hand_fn", cwd=proj)
    src = proj / "native/src/fir"
    (src / "mine.c").write_text(source, encoding="utf-8")
    (src / lost).unlink()
    _ok("apply", cwd=proj)
    assert (src / lost).is_file()
    assert _definitions(proj, "fir", "hand_fn") == 0


def test_apply_still_stubs_what_only_the_glue_mentions(
    tmp_path: Path,
) -> None:
    """A call in an ``if`` condition is not a definition: a missing
    ``_core.c`` still gets the stub."""
    from just_makeit._apply import _defines

    assert not _defines("void g(void) { if (k(h) != 0) { return; } }", "k")
    assert not _defines("while (k()) {\n}\n", "k")
    assert _defines("int\nk(int (*cb)(void),\n  int n)\n{\n}\n", "k")
    assert _defines("void k(void) __attribute__((hot)) {}", "k")
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    _ok("method", "fir", "run", "--fn", "my_k", cwd=proj)
    src = proj / "native/src/fir"
    (src / "mine.c").write_text(
        "void\ng(void)\n{\n    if (my_k(0) != 0) {\n    }\n}\n",
        encoding="utf-8",
    )
    (src / "fir_core.c").unlink()
    _ok("apply", cwd=proj)
    assert _definitions(proj, "fir", "my_k") == 1


# -- --impl is used, or refused ---------------------------------------------

_REF = """PyObject *
ref(PyObject *self, PyObject *args, PyObject *kwargs)
{
    return PyLong_FromLong(42);
}

PyObject *
none(PyObject *self)
{
    Py_RETURN_NONE;
}

void
quiet(void)
{
    (void)self;
}
"""


@pytest.mark.parametrize("ref", ["ref", "quiet", "none"])
def test_a_varargs_method_takes_the_lifted_body(
    tmp_path: Path, ref: str
) -> None:
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    (proj / "ref.c").write_text(_REF, encoding="utf-8")
    _ok("method", "fir", "run", "--varargs", "--impl", f"ref.c::{ref}",
        cwd=proj)  # fmt: skip
    text = _read(proj, "native/src/fir/fir_run_core.c")
    assert "<<IMPLEMENT" not in text, text
    if ref == "ref":
        assert "return PyLong_FromLong(42);\n}" in text, text
        assert "Py_RETURN_NONE" not in text, text
    elif ref == "quiet":
        assert "(void)self;\n    Py_RETURN_NONE;\n}" in text, text
    else:
        # A body ending in the macro returns already.
        assert text.count("Py_RETURN_NONE") == 1, text


@pytest.mark.parametrize(
    "flags, why",
    [
        (["--manual-stub"], "a manual_stub method"),
        (["--fn", "rq_fir_run_there"], "is already defined"),
    ],
    ids=["manual-stub", "defined"],
)
def test_an_impl_with_nowhere_to_go_is_refused(
    tmp_path: Path, flags: "list[str]", why: str
) -> None:
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    (proj / "ref.c").write_text(_REF, encoding="utf-8")
    with (proj / "native/src/fir/fir_core.c").open(
        "a", encoding="utf-8", newline="\n"
    ) as f:
        f.write("\nvoid\nrq_fir_run_there(void)\n{\n}\n")
    r = run_cli(
        "method", "fir", "run", *flags, "--impl", "ref.c::ref", cwd=proj
    )
    assert r.returncode == 1, r.stdout
    assert "--impl has nowhere to put its body" in r.stderr, r.stderr
    assert why in r.stderr, r.stderr
    assert 'name = "run"' not in _read(proj, "just-makeit.toml")


def test_an_impl_on_a_builtin_symbol_or_doc_override_is_refused(
    tmp_path: Path,
) -> None:
    proj = _new(tmp_path)
    (proj / "ref.c").write_text(_REF, encoding="utf-8")
    _ok("module", "m", cwd=proj)
    _ok("object", "eng", "--module", "m", cwd=proj)
    # An edited `reset` body is the author's, which jm cannot withdraw.
    _ok("object", "fir", cwd=proj)
    core = proj / "native/src/fir/fir_core.c"
    text = core.read_text(encoding="utf-8")
    edited, n = re.subn(
        r"(rq_fir_reset\([^)]*\)\s*\{)", r"\1\n    state->gain = 7;", text
    )
    assert n == 1, text
    core.write_text(edited, encoding="utf-8")
    r = run_cli(
        "method", "fir", "reset", "--return-type", "void",
        "--impl", "ref.c::ref", cwd=proj,
    )  # fmt: skip
    assert r.returncode == 1 and "nowhere to put" in r.stderr, r.stderr
    assert core.read_text(encoding="utf-8") == edited
    _ok("method", "eng", "run", "--module", "m", cwd=proj)
    _ok(
        "view", "eng", "EngV", "--module", "m",
        "--create-fn", "rq_eng_create_v", "--init-param", "n:size_t:1",
        cwd=proj,
    )  # fmt: skip
    r = run_cli(
        "method", "eng", "run", "--module", "m", "--view", "EngV",
        "--doc", "D.", "--impl", "ref.c::ref", cwd=proj,
    )  # fmt: skip
    assert r.returncode == 1 and "doc-only override" in r.stderr, r.stderr


def test_apply_refuses_an_impl_nothing_would_read(tmp_path: Path) -> None:
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    _ok("method", "fir", "run", "--manual-stub", cwd=proj)
    manifest = proj / "objects/fir.toml"
    text = _read(proj, "objects/fir.toml")
    assert "manual_stub = true\n" in text, text
    manifest.write_text(
        text.replace(
            "manual_stub = true\n", 'manual_stub = true\nimpl = "x;"\n'
        ),
        encoding="utf-8",
    )
    r = run_cli("apply", cwd=proj)
    assert r.returncode != 0, r.stdout
    assert "`impl` is unused" in r.stdout + r.stderr


# -- header-only ------------------------------------------------------------


def test_remove_names_the_header_of_a_header_only_component(
    tmp_path: Path,
) -> None:
    proj = _new(tmp_path)
    _ok("module", "m", cwd=proj)
    _ok("object", "eng", "--module", "m", "--header-only", cwd=proj)
    _ok("method", "eng", "run", "--module", "m", cwd=proj)
    _ok("property", "eng", "level", "--module", "m", "--type", "float",
        cwd=proj)  # fmt: skip
    _ok(
        "view", "eng", "EngV", "--module", "m",
        "--create-fn", "rq_eng_create_v", "--init-param", "n:size_t:1",
        cwd=proj,
    )  # fmt: skip
    for args in (
        ["view", "EngV"],
        ["property", "level"],
        ["method", "run"],
    ):
        out = _ok("remove", *args, "--object", "eng", "--force", cwd=proj)
        assert "in eng_core.h" in out, out
        assert "_core.c" not in out.split("Done!")[1], out


@pytest.mark.parametrize(
    "name", ["reset", "steps", "destroy", "get_gain", "set_gain"]
)
def test_a_method_named_after_a_builtin_is_defined_once_when_prefixed(
    tmp_path: Path, name: str
) -> None:
    """gh-994's protection, under the ``c_prefix`` `jm new` writes: it was
    asked of the component's name, so every one of these was appended a
    second time."""
    proj = _new(tmp_path)
    assert 'c_prefix = "rq"' in _read(proj, "just-makeit.toml")
    _ok("object", "fir", cwd=proj)
    _ok("method", "fir", name, cwd=proj)
    assert _definitions(proj, "fir", f"rq_fir_{name}") == 1


def test_a_tree_holding_its_fn_is_still_clean(tmp_path: Path) -> None:
    """The replay consults the author's tree only for a file it lacks: with
    the file there, the scratch copy is the reference `status` compares,
    and has to hold the stub."""
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    # `fn` in the derived spelling: the replay must declare it itself, or
    # the author's own reads as taking a name jm derives.
    fn = "rq_fir_run"
    _ok("method", "fir", "run", *SHAPES["why"], "--fn", fn, cwd=proj)
    _ok("status", "--check", cwd=proj)


# -- one member, once, on every class ---------------------------------------


def _pyi_defs(proj: Path, cls: str, name: str) -> int:
    """How many members *name* class *cls* declares in module m's stub."""
    text = _read(proj, "src/rq/m/m.pyi")
    body = re.split(r"^class ", text, flags=re.M)
    (mine,) = [b for b in body if b.startswith(f"{cls}:")]
    return len(re.findall(rf"^    def {name}\(", mine, re.M))


def _module(tmp: Path) -> Path:
    proj = _new(tmp)
    _ok("module", "m", cwd=proj)
    _ok("object", "eng", "--module", "m", cwd=proj)
    _ok(
        "view", "eng", "EngV", "--module", "m",
        "--create-fn", "rq_eng_create_v", "--init-param", "n:size_t:1",
        cwd=proj,
    )  # fmt: skip
    return proj


#: A method named after a built-in, on a module object.
ABSORBED = ["reset", "step", "steps", "destroy", "get_gain", "set_gain"]


@pytest.mark.parametrize("name", ABSORBED)
def test_a_module_object_takes_a_builtin_name_as_a_standalone_does(
    tmp_path: Path, name: str
) -> None:
    """The module stub emitted the built-in's member and the method's: a
    traceback when anything sat between them, two members when not."""
    proj = _module(tmp_path)
    _ok("method", "eng", "other", "--module", "m", cwd=proj)
    _ok("method", "eng", name, "--module", "m", cwd=proj)
    assert _pyi_defs(proj, "Eng", name) == 1
    _ok("status", "--check", cwd=proj)


def test_a_declared_steps_listed_first_is_one_stub_member(
    tmp_path: Path,
) -> None:
    proj = _module(tmp_path)
    _ok(
        "method", "eng", "steps", "--module", "m", "--arg-type", "float[]",
        "--variable-output", cwd=proj,
    )  # fmt: skip
    assert _pyi_defs(proj, "Eng", "steps") == 1


def _ext_rows(proj: Path, frag: str, name: str) -> int:
    text = _read(proj, f"native/src/m/m_ext_{frag}.c")
    return len(re.findall(rf'^\s*\{{"{name}",', text, re.M))


@pytest.mark.parametrize("name", ["destroy", "get_gain", "step"])
def test_a_views_method_named_after_a_builtin_binds_once(
    tmp_path: Path, name: str
) -> None:
    """A view naming one its parent does not got a second row."""
    proj = _module(tmp_path)
    flags = [] if name == "destroy" else ["--return-type", "int"]
    _ok("method", "eng", name, "--module", "m", "--view", "EngV", *flags,
        cwd=proj)  # fmt: skip
    assert _ext_rows(proj, "engv", name) == 1
    assert _pyi_defs(proj, "EngV", name) <= 1


def test_a_views_own_function_replaces_what_the_parent_replaced(
    tmp_path: Path,
) -> None:
    proj = _module(tmp_path)
    steps = ["--arg-type", "float[]", "--variable-output"]
    _ok("method", "eng", "steps", "--module", "m", *steps, cwd=proj)
    view = ["--module", "m", "--view", "EngV"]
    _ok("method", "eng", "steps", *view, *steps, "--fn", "my_steps", cwd=proj)
    assert _ext_rows(proj, "engv", "steps") == 1
    assert _pyi_defs(proj, "EngV", "steps") == 1
    _ok("method", "eng", "reset", *view, "--return-type", "void",
        "--fn", "my_reset", cwd=proj)  # fmt: skip
    assert "my_reset(self->handle)" in _read(proj, "native/src/m/m_ext_engv.c")
    assert _ext_rows(proj, "engv", "reset") == 1


def _method(*args: str) -> "list[str]":
    return ["method", "eng", args[0], "--module", "m", *args[1:]]


def _property(*args: str) -> "list[str]":
    return ["property", "eng", args[0], "--module", "m", "--type", "float",
            *args[1:]]  # fmt: skip


#: Every verb that would put a second member under one name.
TWICE = {
    **{
        f"method-fn-{n}": _method(n, "--fn", "zz")
        for n in ABSORBED
        if n != "reset"
    },
    **{
        f"view-method-fn-{n}": _method(n, "--view", "EngV", "--fn", "zz")
        for n in ("step", "destroy")
    },
    **{
        f"view-method-{n}": _method(n, "--view", "EngV")
        for n in ("create", "__enter__", "__exit__")
    },
    "view-method-property": _method("level", "--view", "EngV"),
    **{
        f"property-{n}": _property(n)
        for n in [*ABSORBED, "__enter__", "__exit__", "run"]
    },
    **{
        f"view-property-{n}": _property(n, "--view", "EngV")
        for n in ("destroy", "run")
    },
}


@pytest.fixture(scope="module")
def declared(tmp_path_factory) -> Path:
    proj = _module(tmp_path_factory.mktemp("gh1951tw"))
    _ok("method", "eng", "run", "--module", "m", cwd=proj)
    _ok("property", "eng", "level", "--module", "m", "--type", "float",
        cwd=proj)  # fmt: skip
    return proj


@pytest.mark.parametrize("case", sorted(TWICE))
def test_a_second_member_under_one_name_is_refused(
    declared: Path, case: str
) -> None:
    before = _read(declared, "objects/eng.toml")
    r = run_cli(*TWICE[case], cwd=declared)
    assert r.returncode == 1, r.stdout
    assert "Traceback" not in r.stderr, r.stderr
    assert re.search(r"already|would have two", r.stderr), r.stderr
    assert _read(declared, "objects/eng.toml") == before


def test_apply_refuses_the_same_in_a_manifest(tmp_path: Path) -> None:
    proj = _module(tmp_path)
    _ok("method", "eng", "destroy", "--module", "m", cwd=proj)
    manifest = proj / "objects/eng.toml"
    text = _read(proj, "objects/eng.toml")
    old = 'name = "destroy"\n'
    assert old in text, text
    manifest.write_text(
        text.replace(old, old + 'fn = "zz"\n'), encoding="utf-8"
    )
    r = run_cli("apply", cwd=proj)
    assert r.returncode != 0, r.stdout
    assert "would have two" in r.stderr, r.stderr
    assert "Traceback" not in r.stderr


def test_the_absorbed_members_build_and_import(tmp_path: Path) -> None:
    if not shutil.which("cmake"):
        pytest.skip("cmake not found")
    proj = _module(tmp_path)
    steps = ["--arg-type", "float[]", "--variable-output"]
    view = ["--module", "m", "--view", "EngV"]
    _ok("method", "eng", "steps", "--module", "m", *steps, cwd=proj)
    for name in ("step", "destroy", "get_gain", "set_gain"):
        _ok("method", "eng", name, "--module", "m", cwd=proj)
    _ok("method", "eng", "steps", *view, *steps, "--fn", "my_steps", cwd=proj)
    _ok("method", "eng", "reset", *view, "--return-type", "void",
        "--fn", "my_reset", cwd=proj)  # fmt: skip
    for cmd in (
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG],
        # Not the C benchmark: it is the author's, and still times the
        # built-in `steps` this object replaced (gh-1987).
        ["cmake", "--build", "build", "--target", "m"],
        [
            sys.executable,
            "-c",
            "import sys; sys.path[:0]=['src']; from rq.m import Eng, EngV",
        ],
    ):
        r = subprocess.run(cmd, cwd=proj, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr


def test_a_blockwise_object_has_no_step_to_collide_with(
    tmp_path: Path,
) -> None:
    proj = _new(tmp_path)
    _ok(
        "object", "blk", "--arg-type", "float[]", "--return-type", "float[]",
        cwd=proj,
    )  # fmt: skip
    _ok("property", "blk", "step", "--type", "float", cwd=proj)


# -- a declared `doc` reaches both faces ------------------------------------

#: Every built-in a declared method may name, from the one derivation
#: (`create` is the constructor, no member).
_NAMEABLE = sorted(
    builtin_method_names([("gain", "double", "1.0")]) - {"create"}
)

#: One shape per name that is the built-in's own, and for the two a method
#: may replace (`_OVERRIDE_SLOTS`) one that replaces it too.
_DOC_SHAPES = [(n, ()) for n in _NAMEABLE] + [
    ("reset", ("--return-type", "void")),
    ("reset", ("--return-type", "void", "--param", "start:size_t")),
    ("steps", ("--arg-type", "float[]", "--variable-output")),
]


def _flat(text: str) -> str:
    """*text* with C string quoting and every run of space undone."""
    text = re.sub(r'\\n|"\s*\n\s*"|\\', " ", text)
    return " ".join(text.split())


@pytest.mark.parametrize("module", ["", "m"], ids=["standalone", "module"])
@pytest.mark.parametrize(
    "name, flags", _DOC_SHAPES, ids=[f"{n}{len(f)}" for n, f in _DOC_SHAPES]
)
def test_a_declared_doc_is_on_both_faces_of_a_builtin_name(
    tmp_path: Path, name: str, flags: "tuple[str, ...]", module: str
) -> None:
    """A method naming a built-in may keep the built-in's wrapper; the
    manifest's `doc` is the member's either way, after `apply` too."""
    proj = _new(tmp_path)
    where = ["--module", module] if module else []
    if module:
        _ok("module", module, cwd=proj)
    _ok("object", "eng", *where, cwd=proj)
    doc = "Zebra sentence for this member."
    _ok("method", "eng", name, *where, *flags, "--doc", doc, cwd=proj)
    # Rendered again from the manifest alone.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    shutil.copy(proj / "just-makeit.toml", fresh)
    for d in ("objects", "modules"):
        if (proj / d).is_dir():
            shutil.copytree(proj / d, fresh / d)
    _ok("apply", cwd=fresh)
    _ok("apply", cwd=proj)
    ext = "native/src/m/m_ext_eng.c" if module else "native/src/eng/eng_ext.c"
    pyi = "src/rq/m/m.pyi" if module else "src/rq/eng.pyi"
    for tree in (proj, fresh):
        rows = re.findall(
            rf'^\s*\{{\s*"{name}",(.*?)\}},?\s*$',
            _read(tree, ext),
            re.M | re.S,
        )
        assert len(rows) == 1, (tree.name, rows)
        assert doc in _flat(rows[0]), (tree.name, rows[0])
        stub = _read(tree, pyi)
        member = re.findall(
            rf"^    def {name}\((.*?)(?=^    def |^    @|^class |\Z)",
            stub,
            re.M | re.S,
        )
        assert len(member) == 1, (tree.name, stub)
        assert doc in _flat(member[0]), (tree.name, member[0])


def test_an_authored_builtin_keeps_its_member(tmp_path: Path) -> None:
    """jm cannot withdraw a body the author wrote, says so, and keeps the
    built-in: the class still has it."""
    proj = _new(tmp_path)
    _ok("object", "fir", cwd=proj)
    core = proj / "native/src/fir/fir_core.c"
    edited, n = re.subn(
        r"(rq_fir_reset\([^)]*\)\s*\{)",
        r"\1\n    state->gain = 7;",
        core.read_text(encoding="utf-8"),
    )
    assert n == 1
    core.write_text(edited, encoding="utf-8")
    _ok(
        "method", "fir", "reset", "--return-type", "void",
        "--param", "start:size_t", cwd=proj,
    )  # fmt: skip
    ext = _read(proj, "native/src/fir/fir_ext.c")
    assert len(re.findall(r'^\s*\{"reset",', ext, re.M)) == 1, ext
    assert "rq_fir_reset(self->handle);" in ext, ext


# -- a kept fragment, updated in place (gh-2918) ----------------------------

_AUTHORS = "\n/* the author wrote this */\n#define MINE_OWN 1\n"


@pytest.mark.parametrize("kind", ["", "generated"])
def test_a_replaced_builtin_is_reglued(tmp_path: Path, kind: str) -> None:
    """The wrapper and the table row of a built-in a method replaced are
    taken from the render, by both writers of a verb's fragment: the
    in-place update of a kept one, where the author's text stays, and the
    re-render of a generated one."""
    proj = _module(tmp_path)
    if kind:
        manifest = proj / "objects/eng.toml"
        text = manifest.read_text(encoding="utf-8")
        assert "[eng]\n" in text
        manifest.write_text(
            text.replace("[eng]\n", f'[eng]\nfragment = "{kind}"\n', 1),
            encoding="utf-8",
        )
    frags = [proj / f"native/src/m/m_ext_{f}.c" for f in ("eng", "engv")]
    for frag in frags:
        frag.write_text(
            frag.read_text(encoding="utf-8") + _AUTHORS, encoding="utf-8"
        )
    _ok(
        "method", "eng", "steps", "--module", "m", "--arg-type", "float[]",
        "--variable-output", cwd=proj,
    )  # fmt: skip
    _ok(
        "method", "eng", "reset", "--module", "m", "--return-type", "void",
        "--param", "start:size_t", cwd=proj,
    )  # fmt: skip
    for frag in frags:
        text = frag.read_text(encoding="utf-8")
        # Kept, so updated where it stands: only that path keeps these.
        assert (_AUTHORS in text) is not bool(kind), frag.name
        assert "rq_eng_reset(self->handle, start);" in text, frag.name
        assert "rq_eng_steps_max_out(" in text, frag.name
        for name in ("reset", "steps"):
            rows = re.findall(
                rf'^\s*\{{"{name}",(.*?)\}},?$', text, re.M | re.S
            )
            assert len(rows) == 1, (frag.name, name, rows)
            assert "METH_VARARGS | METH_KEYWORDS" in rows[0], rows[0]
        assert "reset(start) -> None" in text, frag.name
    _ok("status", "--check", cwd=proj)
    if not shutil.which("cmake"):
        pytest.skip("cmake not found")
    probe = (
        "import sys; sys.path[:0]=['src']\n"
        "import numpy as np\n"
        "from rq.m import Eng\n"
        "e = Eng(); e.reset(3); e.reset(start=3)\n"
        "e.steps(np.zeros(4, np.float32))\n"
    )
    for cmd in (
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG],
        # Not the C benchmark, the author's: it times the old `steps`.
        ["cmake", "--build", "build", "--target", "m"],
        [sys.executable, "-c", probe],
    ):
        r = subprocess.run(cmd, cwd=proj, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("kind", ["", "generated"])
def test_removing_the_method_gives_the_builtin_its_binding_back(
    tmp_path: Path, kind: str
) -> None:
    """`reset` and `steps` are the built-in's again once nothing replaces
    them: wrapper, flags and call, on the object and a view's own."""
    proj = _module(tmp_path)
    frag = proj / "native/src/m/m_ext_eng.c"
    if kind:
        manifest = proj / "objects/eng.toml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                "[eng]\n", f'[eng]\nfragment = "{kind}"\n', 1
            ),
            encoding="utf-8",
        )
    frag.write_text(
        frag.read_text(encoding="utf-8") + _AUTHORS, encoding="utf-8"
    )
    view = ["--module", "m", "--view", "EngV"]
    _ok(
        "method", "eng", "reset", *view, "--return-type", "void",
        "--fn", "my_reset", cwd=proj,
    )  # fmt: skip
    _ok(
        "remove", "method", "reset", "--object", "eng", "--view", "EngV",
        "--force", cwd=proj,
    )  # fmt: skip
    engv = _read(proj, "native/src/m/m_ext_engv.c")
    assert "rq_eng_reset(self->handle);" in engv, engv
    assert "my_reset(" not in engv, engv

    _ok(
        "method", "eng", "reset", "--module", "m", "--return-type", "void",
        "--param", "start:size_t", cwd=proj,
    )  # fmt: skip
    out = _ok(
        "remove", "method", "reset", "--object", "eng", "--force", cwd=proj
    )
    assert "binds the built-in reset() again" in out, out
    assert "delete it by hand" not in out, out
    for name in ("eng", "engv"):
        text = _read(proj, f"native/src/m/m_ext_{name}.c")
        rows = re.findall(r'^\s*\{"reset",(.*?)\},?$', text, re.M | re.S)
        assert len(rows) == 1 and "METH_NOARGS" in rows[0], (name, rows)
        assert "rq_eng_reset(self->handle);" in text, name
    assert (_AUTHORS in _read(proj, "native/src/m/m_ext_eng.c")) is not bool(
        kind
    )


def _edit_wrapper(path: Path, name: str) -> None:
    """An author's line inside the wrapper *name*."""
    text = path.read_text(encoding="utf-8")
    new, n = re.subn(
        rf"^({name}\([^\n]*\n\{{\n)",
        r"\1    /* mine */\n",
        text,
        flags=re.M,
    )
    assert n == 1, (name, text)
    path.write_text(new, encoding="utf-8")


def test_removing_a_views_member_leaves_the_parents_wrapper(
    tmp_path: Path,
) -> None:
    """The parent's class does not change with it, so what its author wrote
    in the wrapper stays."""
    proj = _module(tmp_path)
    eng = proj / "native/src/m/m_ext_eng.c"
    _ok(
        "method", "eng", "reset", "--module", "m", "--return-type", "void",
        "--param", "start:size_t", cwd=proj,
    )  # fmt: skip
    _ok(
        "method", "eng", "reset", "--module", "m", "--view", "EngV",
        "--return-type", "void", "--fn", "my_reset", cwd=proj,
    )  # fmt: skip
    _edit_wrapper(eng, "Eng_reset")
    _ok(
        "remove", "method", "reset", "--object", "eng", "--view", "EngV",
        "--force", cwd=proj,
    )  # fmt: skip
    assert "/* mine */" in eng.read_text(encoding="utf-8")
    engv = _read(proj, "native/src/m/m_ext_engv.c")
    assert "my_reset(" not in engv, engv
    assert "rq_eng_reset(self->handle, start);" in engv, engv
