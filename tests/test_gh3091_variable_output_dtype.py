"""gh-3091: a kernel returns a size_t count but writes int16_t elements.

Check both stub writers and the Returns section of the built methods against
the arrays they actually return. The view inherits its parent's methods.
"""

import ast
import json
import shutil
import subprocess
import sys

import pytest
from _compilers import default_cc
from _jmrun import run_cli

from just_makeit import _build
from just_makeit._impl import patch_function_body


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("dtype")
    root = base / "demo"

    def jm(cmd, cwd=root):
        r = run_cli(*cmd.split(), cwd=cwd)
        assert r.returncode == 0, r.stdout + r.stderr

    jm("new demo --module dsp", cwd=base)
    for obj, where in (("nms", ""), ("bank", " --module dsp")):
        jm(f"object {obj} --state thr:float:0.5 --no-step{where}")
        flags = (
            "--arg-type float --return-type size_t --out-type int16_t "
            "--variable-output"
        )
        jm(f"method {obj} one {flags}{where}")
        jm(f"method {obj} up {flags} --multi-output float{where}")
    jm("view bank Alternate --module dsp --create-fn alt_create")
    # The scaffold leaves the view's constructor to the author.
    core = root / "native/src/bank/bank_core.c"
    core.write_text(
        patch_function_body(
            core.read_text("utf-8"),
            "alt_create",
            "return demo_bank_create(thr);",
        ),
        encoding="utf-8",
    )
    return root


def _stub(root, cls, name):
    stub = "nms.pyi" if cls == "Nms" else "dsp/dsp.pyi"
    tree = ast.parse((root / "src/demo" / stub).read_text("utf-8"))
    obj = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls
    )
    return next(
        f
        for f in obj.body
        if isinstance(f, ast.FunctionDef) and f.name == name
    )


def _returns(doc):
    return doc.split("\nReturns\n-------\n", 1)[1].splitlines()[0]


@pytest.mark.parametrize("cls", ["Nms", "Bank", "Alternate"])
@pytest.mark.parametrize("name", ["one", "up"])
def test_variable_output_stub(project, cls, name):
    fn = _stub(project, cls, name)
    expected = "NDArray[np.int16]"
    if name == "one":
        out = next(a for a in fn.args.args if a.arg == "out")
        assert ast.unparse(out.annotation) == "npt.NDArray[np.int16] | None"
    else:
        expected = f"tuple[{expected}, NDArray[np.float32]]"
    assert ast.unparse(fn.returns) == expected
    assert _returns(ast.get_docstring(fn)) == expected


_PROBE = """
import json
import numpy as np
from demo import Nms
from demo.dsp import Bank, Alternate

x = np.zeros(4, dtype=np.float32)
for cls in (Nms, Bank, Alternate):
    obj = cls()
    one = obj.one(x)
    assert obj.one(x, out=np.empty(4, dtype=np.int16)).dtype == one.dtype
    for method, arrays in ((obj.one, (one,)), (obj.up, obj.up(x))):
        print(json.dumps([cls.__name__, method.__name__, method.__doc__,
                          [a.dtype.name for a in arrays]]))
"""


@pytest.mark.slow
@pytest.mark.skipif(
    not shutil.which("cmake") or not default_cc(),
    reason="no cmake / C compiler",
)
def test_stub_and_help_match_built_arrays(project):
    _build._ensure_built(project, project / "build")
    lines = subprocess.check_output(
        [sys.executable, "-c", _PROBE], cwd=project / "src", text=True
    ).splitlines()
    assert len(lines) == 6
    for line in lines:
        cls, name, doc, dtypes = json.loads(line)
        arrays = [f"NDArray[np.{dtype}]" for dtype in dtypes]
        expected = (
            arrays[0] if name == "one" else f"tuple[{', '.join(arrays)}]"
        )
        assert _returns(doc) == expected, (cls, name)
        assert ast.unparse(_stub(project, cls, name).returns) == expected
