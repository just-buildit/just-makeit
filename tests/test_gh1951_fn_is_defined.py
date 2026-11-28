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
        "--impl", f"{core}::mine", cwd=proj,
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
