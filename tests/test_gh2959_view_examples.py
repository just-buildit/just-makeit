"""A view's class Examples claim nothing its constructor decides (gh-2959).

A view (gh-504) is built by its own C function, which jm scaffolds as
``return NULL`` and the author writes. Its class docstring read the parent's
state back at the declared defaults all the same -- ``obj.get_gain()``
answering ``1.0``, and "Reset restores defaults" -- whenever the view took
its parent's arguments.

GATE: build a project whose view constructors leave every field somewhere
other than its default, import it, and run each class docstring's doctest
lines, from the ``.pyi`` and from ``tp_doc``. Every line holds against the
compiled extension. A view reads nothing back; its parent still does.

An object whose manifest supplies ``create_impl`` is the same case: jm does
not write that body, so neither its Examples nor its generated C and Python
tests say what a field holds after construction. ``jm object --impl
create::`` records the body it lifts as that key, so it is the same case.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _compilers import default_cc

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from _cmake import PYTHON3_ARG  # noqa: E402
from _jmrun import run_cli  # noqa: E402

from just_makeit._textio import write_text  # noqa: E402

#: {class: (module, the constructor body that replaces the scaffold's)}.
#: ``Inh`` and ``FarInh`` take a ``--state`` parent's arguments, ``IpInh``
#: an ``init_params`` parent's, ``Own`` declares its own.
VIEWS = {
    "Inh": ("m", "return pp_rc_create(gain * 5.0, n + 3);"),
    "FarInh": ("far", "return pp_rc_create(gain * 5.0, n + 3);"),
    "Own": ("m", "return pp_rc_create(7.0 + k, 9);"),
    "IpInh": (
        "m",
        "pp_ip_state_t *obj = pp_ip_create(size);\n"
        "    if (obj)\n        obj->level = 9.0;\n    return obj;",
    ),
}
PARENTS = {"Rc": "m", "Ip": "m"}
#: {class: module} of the objects whose constructor body is supplied: by the
#: manifest, inline and from a file, or lifted by ``--impl create::``. "" is
#: a standalone object.
SUPPLIED = {"Cm": "m", "Cs": "", "Lm": "m", "Ls": ""}
#: The ones ``jm object --impl create::`` makes.
LIFTED = {n: m for n, m in SUPPLIED.items() if n.startswith("L")}

#: What ``--impl`` lifts: a string literal holding what TOML must escape, and
#: a name ``--replace`` changes.
_LIFTED_C = r"""
void body(void)
{
    if ("a\n\"\"\""[0] == 'a')
        obj->gain = gain * SCALE;
}
"""

_CREATE_IMPL = """\
[cm]
module = "m"
arg_type = "float"
return_type = "float"
doc = "The cm."
create_impl = "obj->gain = gain * 3.0;"

[[cm.state]]
name = "gain"
type = "double"
default = "1.0"

[cs]
arg_type = "float"
return_type = "float"
doc = "The cs."
create_impl_file = "body.c::body"

[[cs.state]]
name = "gain"
type = "double"
default = "1.0"
"""

_DOCTEST = """
import ast, doctest, importlib, json, sys
from pathlib import Path

sys.path.insert(0, "src")
out = {}
for name, module in json.loads(sys.argv[1]).items():
    cls = getattr(importlib.import_module(f"pp.{module}".rstrip(".")), name)
    stub = f"{module}/{module}" if module else name.lower()
    tree = ast.parse(Path(f"src/pp/{stub}.pyi").read_text("utf-8"))
    node = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == name
    )
    for face, doc in (("pyi", ast.get_docstring(node)), ("tp", cls.__doc__)):
        test = doctest.DocTestParser().get_doctest(doc, {}, name, None, 0)
        log = []
        result = doctest.DocTestRunner().run(test, out=log.append)
        out[f"{name}.{face}"] = {
            "doc": doc,
            "lines": [e.source.strip() for e in test.examples],
            "failed": result.failed,
            "log": "".join(log),
        }
print(json.dumps(out))
"""


def _jm(*args: str, cwd: Path) -> None:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, f"jm {args}:\n{r.stdout}\n{r.stderr}"


def _run(cmd: "list[str]", cwd: Path) -> str:
    r = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, timeout=600
    )
    assert r.returncode == 0, f"{cmd[:3]}:\n{r.stdout}\n{r.stderr}"
    return r.stdout


def _lift(root: Path, source: Path, name: str, module: str):
    """``jm object NAME --impl create::SOURCE::body``."""
    return run_cli(
        "object", name, *(("--module", module) if module else ()),
        "--arg-type", "float", "--return-type", "float",
        "--state", "gain:double:1.0",
        "--impl", f"create::{source}::body", "--replace", "SCALE::3.0",
        cwd=root,
    )  # fmt: skip


def _create_body(root: Path, comp: str) -> str:
    """The body of *comp*'s constructor in its ``_core.c``."""
    text = (root / f"native/src/{comp}/{comp}_core.c").read_text("utf-8")
    _, found, tail = text.partition(f"\npp_{comp}_create(")
    assert found, text
    return tail.partition("\n}\n")[0]


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    """Parents and views, each view's constructor written by hand."""
    base = tmp_path_factory.mktemp("gh2959")
    _jm("new", "pp", cwd=base)
    root = base / "pp"
    _jm("module", "m", cwd=root)
    _jm("module", "far", cwd=root)
    shape = ("--module", "m", "--arg-type", "float", "--return-type", "float")
    _jm(
        "object", "rc", *shape, "--state", "gain:double:1.0",
        "--state", "n:int:4", cwd=root,
    )  # fmt: skip
    _jm(
        "object", "ip", *shape, "--state", "level:double:2.0",
        "--init-param", "size:int:8", cwd=root,
    )  # fmt: skip

    def view(obj: str, name: str, *extra: str) -> None:
        # `--doc` makes the view's `tp_doc` the whole class block.
        _jm(
            "view", obj, name, "--module", VIEWS[name][0],
            "--create-fn", f"pp_{obj}_create_{name.lower()}",
            "--doc", f"The {name} class.", *extra, cwd=root,
        )  # fmt: skip

    view("rc", "Inh")
    view("rc", "FarInh")
    view("rc", "Own", "--init-param", "k:int:2")
    view("ip", "IpInh")
    # And a documented parent, so its `tp_doc` is the whole block too.
    for obj in ("rc", "ip"):
        path = root / "objects" / f"{obj}.toml"
        if not path.is_file():
            path = root / "just-makeit.toml"
        text = path.read_text("utf-8")
        assert text.count(f"[{obj}]\n") == 1, text
        write_text(
            path,
            text.replace(f"[{obj}]\n", f'[{obj}]\ndoc = "The {obj}."\n'),
        )
    _jm("apply", cwd=root)
    write_text(
        root / "body.c",
        "void body(void)\n{\n    obj->gain = gain + 5.0;\n}\n",
    )
    write_text(base / "supplied.toml", _CREATE_IMPL)
    _jm("apply", str(base / "supplied.toml"), cwd=root)
    write_text(base / "lifted.c", _LIFTED_C)
    after = {}
    for name, module in LIFTED.items():
        r = _lift(root, base / "lifted.c", name.lower(), module)
        assert r.returncode == 0, r.stdout + r.stderr
        # Right after the creation, before anything else re-renders.
        r = run_cli("status", "--check", cwd=root)
        after[name] = [r.returncode, r.stdout + r.stderr]
    write_text(base / "status-after.json", json.dumps(after))
    # A member verb re-renders the object's tests from the manifest.
    _jm("method", "cm", "extra", "--module", "m", cwd=root)
    _jm("method", "cs", "extra", cwd=root)
    for name, (_, body) in VIEWS.items():
        obj = "ip" if name == "IpInh" else "rc"
        core = root / f"native/src/{obj}/{obj}_core.c"
        text = core.read_text("utf-8")
        head, found, tail = text.partition(
            f"\npp_{obj}_create_{name.lower()}("
        )
        assert found and "return NULL;" in tail, text
        write_text(core, head + found + tail.replace("return NULL;", body, 1))
    return root


@pytest.fixture(scope="module")
def faces(project: Path) -> dict:
    """``{Class.face: doctest outcome}`` against the built extensions."""
    if not shutil.which("cmake") or default_cc() is None:
        pytest.skip("cmake or a C compiler not found")
    _run(["cmake", "-S", ".", "-B", "build", PYTHON3_ARG], project)
    _run(["cmake", "--build", "build"], project)
    classes = {
        **{n: m for n, (m, _) in VIEWS.items()},
        **PARENTS,
        **SUPPLIED,
    }
    return json.loads(
        _run([sys.executable, "-c", _DOCTEST, json.dumps(classes)], project)
    )


@pytest.mark.parametrize("face", ["pyi", "tp"])
@pytest.mark.parametrize("name", [*VIEWS, *PARENTS, *SUPPLIED])
def test_every_class_example_holds(faces, name, face):
    got = faces[f"{name}.{face}"]
    assert got["failed"] == 0, got["log"]


@pytest.mark.parametrize("face", ["pyi", "tp"])
@pytest.mark.parametrize("name", [*VIEWS, *SUPPLIED])
def test_nothing_is_read_back(faces, name, face):
    got = faces[f"{name}.{face}"]
    # Armed: the construction demo is still there to be run. A lifted
    # object declares no `doc`, so its `tp_doc` carries no block at all.
    if face == "pyi" or name not in LIFTED:
        assert any(f"obj = {name}(" in line for line in got["lines"]), got
    assert not [x for x in got["lines"] if ".get_" in x], got["doc"]
    assert "Reset restores defaults" not in got["doc"]


@pytest.mark.parametrize("face", ["pyi", "tp"])
def test_a_view_keeps_the_parameters_it_parses(faces, face):
    """The arguments are the binding's own, so their defaults are true."""
    doc = faces[f"Inh.{face}"]["doc"]
    assert "gain : float, default 1.0" in doc, doc
    assert "n : int, default 4" in doc, doc


@pytest.mark.parametrize("face", ["pyi", "tp"])
def test_the_parents_still_read_their_state(faces, face):
    rc = faces[f"Rc.{face}"]["lines"]
    assert {"obj.get_gain()", "obj.get_n()", "obj.reset()"} <= set(rc), rc
    ip = faces[f"Ip.{face}"]["lines"]
    assert "obj.get_level()" in ip, ip


@pytest.mark.parametrize("name", SUPPLIED)
def test_the_generated_tests_pass_over_a_supplied_body(project, faces, name):
    """The accessor tests assert no value the supplied body decided."""
    comp = name.lower()
    _run(
        ["ctest", "--test-dir", "build", "--output-on-failure",
         "-R", f"^test_{comp}_core$"],
        project,
    )  # fmt: skip
    where = f"src/pp/{SUPPLIED[name]}/tests".replace("//", "/")
    test = f"{where}/test_{comp}.py"
    assert (project / test).is_file(), test
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", test],
        cwd=project,
        env={**os.environ, "PYTHONPATH": str(project / "src")},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("name", LIFTED)
def test_status_is_clean_right_after_a_lift(project: Path, name: str) -> None:
    after = json.loads(
        (project.parent / "status-after.json").read_text("utf-8")
    )
    code, said = after[name]
    assert code == 0, said


@pytest.mark.parametrize("name", LIFTED)
def test_the_recorded_body_replays_as_it_was_lifted(
    project: Path, tmp_path: Path, name: str
) -> None:
    """``apply`` writes the lifted constructor again, byte for byte."""
    root = tmp_path / "pp"
    shutil.copytree(project, root, ignore=shutil.ignore_patterns("build"))
    comp = name.lower()
    lifted = _create_body(root, comp)
    assert "obj->gain = gain * 3.0;" in lifted, lifted
    (root / f"native/src/{comp}/{comp}_core.c").unlink()
    _jm("apply", cwd=root)
    assert _create_body(root, comp) == lifted


@pytest.mark.parametrize(
    "source, why",
    [
        ("void body(void)\n{\n}\n", "an empty body"),
        ('void body(void)\n{\n    puts("{component}");\n}\n', "placeholder"),
    ],
)
def test_a_body_that_would_not_replay_is_refused(
    project: Path, tmp_path: Path, source: str, why: str
) -> None:
    root = tmp_path / "pp"
    shutil.copytree(project, root, ignore=shutil.ignore_patterns("build"))
    write_text(tmp_path / "no.c", source)
    r = _lift(root, tmp_path / "no.c", "no", "")
    assert r.returncode != 0 and why in r.stderr, r.stdout + r.stderr
    assert not (root / "native/src/no").exists()


def test_status_is_clean(project: Path) -> None:
    r = run_cli("status", "--check", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
