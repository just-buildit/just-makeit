"""A class's ``Parameters`` are what its constructor accepts (gh-2992).

The binding's ``kwlist``, the class docstring's ``Parameters``, the
``.pyi``'s ``__init__`` and the Examples' construction line each derived the
constructor's keywords for themselves. ``Parameters`` listed array state and
``no_ctor`` fields, which the constructor refuses, and left out every
``--array-arg``; the module and standalone signatures each dropped some of
them too.

All of them now read the list the ``kwlist`` is built from. The oracle is
the generated ``kwlist`` and the built type, over every shape of the gh-2959
fixture and the shapes below, where the lists differed.

A constructor with no keyword parsed nothing, so it accepted and dropped any
argument (gh-3006); the module stub of some said ``*args, **kwargs``. Each
now refuses a positional and a keyword argument, and its stub names ``self``
alone.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _compilers import default_cc

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from _cmake import PYTHON3_ARG  # noqa: E402
from test_gh2959_view_examples import (  # noqa: E402
    _DOCTEST,
    _jm,
    _run,
    project,  # noqa: F401
)

from just_makeit._textio import write_text  # noqa: E402

_ARRAY_ARG = """
[[{name}.array_args]]
name = "h"
type = "float32"
"""

_STATE = """
[[{name}.state]]
name = "gain"
type = "double"
default = "1.0"

[[{name}.state]]
name = "taps"
type = "float[4]"

[[{name}.state]]
name = "hid"
type = "int"
default = "3"
no_ctor = true
"""

_HIDDEN = """
[[{name}.state]]
name = "hid"
type = "int"
default = "3"
no_ctor = true
"""

_INIT = """
[[{name}.init_params]]
name = "k"
type = "double"
default = "2.0"

[[{name}.init_params]]
name = "n"
type = "int"
required = true
"""

#: Declared in an order the ``kwlist`` does not keep: the required ones lead.
_MIXED = """
[[{name}.init_params]]
name = "mode"
type = "string_enum:a,b"
default = "b"

[[{name}.init_params]]
name = "tail"
type = "float[]"
default = "[]"

[[{name}.init_params]]
name = "kind"
type = "string_enum:c,d"

[[{name}.init_params]]
name = "where"
type = "path"

[[{name}.init_params]]
name = "taps"
type = "float[]"
"""

_ARRAY_STATE = """
[[{name}.state]]
name = "taps"
type = "float[4]"
"""

_OPAQUE = """
[[{name}.state]]
name = "buf"
type = "float *"
opaque = true
"""

#: {object: (extra table keys, its tables)}. Each is made in module ``m``
#: and, with an ``s`` in front, standalone.
_SHAPES = {
    "pf": ("", _STATE),
    "aa": ("", _ARRAY_ARG + _STATE),
    "ia": ("", _ARRAY_ARG + _INIT + _STATE),
    "no": ("no_state = true", _ARRAY_ARG),
    "ni": ("no_state = true", _ARRAY_ARG + _INIT),
    "mx": ("", _MIXED),
    "hd": ("", _HIDDEN),
    # gh-3006: no constructor keyword, each by another route.
    "nf": ("", ""),
    "ns": ("no_state = true", ""),
    "ar": ("", _ARRAY_STATE),
    "op": ('create_impl = "obj->buf = NULL;"', _OPAQUE),
    "nw": (
        'no_state = true\ncreate_why = true\ncreate_error = "ValueError"\n'
        'create_error_message = "refused"',
        "",
    ),
}
#: gh-3006: the classes whose constructor takes nothing, the view included.
NO_ARGS = {
    f"{p}{key}".capitalize()
    for key in ("hd", "nf", "ns", "ar", "op", "nw")
    for p in ("", "s")
} | {"Vhd"}
NAMES = [
    f"{p}{key}".capitalize() for key in _SHAPES for p in ("", "s")
]  # fmt: skip


def _manifest() -> str:
    out = []
    for key, (extra, tables) in _SHAPES.items():
        for name, module in ((key, 'module = "m"'), (f"s{key}", "")):
            out.append(
                f"[{name}]\n{module}\n{extra}\n"
                'arg_type = "float"\nreturn_type = "float"\n'
                f'doc = "{name}."\n' + tables.format(name=name)
            )
    # gh-3006: and through a view, which gh-3005 lets build.
    out.append('[[hd.views]]\nclass_name = "Vhd"\ncreate_fn = "pp_vhd"\n')
    return "\n".join(out)


def _kwlists(root: Path) -> "dict[str, list[str]]":
    """``{Class: the keywords its tp_init parses}``, from the generated C."""
    out = {}
    for path in (root / "native/src").rglob("*_ext*.c"):
        for cls, body in re.findall(
            r"^(\w+?)(?:Obj)?_init\(\1Object \*self[^{]*\{\n(.*?)^\}",
            path.read_text("utf-8"),
            re.M | re.S,
        ):
            found = re.search(r"kwlist\[\] = \{(.*?)NULL\}", body, re.S)
            out[cls] = re.findall(r'"(\w+)"', found[1]) if found else []
    return out


def _parameters(doc: str) -> "list[str]":
    """The names in *doc*'s numpy ``Parameters`` section, in order."""
    _, found, tail = doc.partition("Parameters\n----------\n")
    if not found:
        return []
    out = []
    for line in tail.split("\n"):
        m = re.match(r"([A-Za-z_]\w*) : ", line)
        if m:
            out.append(m[1])
        elif line and not line.startswith(" "):
            break
    return out


def _stubs(root: Path) -> "dict[str, tuple[list[str], list[str]]]":
    """``{Class: (its __init__ names, its Parameters names)}``, per stub."""
    out = {}
    for stub in (root / "src/pp").rglob("*.pyi"):
        for node in ast.parse(stub.read_text("utf-8")).body:
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if getattr(item, "name", "") == "__init__":
                    extra = [item.args.vararg, item.args.kwarg]
                    out[node.name] = (
                        [a.arg for a in item.args.args[1:]]
                        + [a.arg for a in extra if a],
                        _parameters(ast.get_docstring(node)),
                    )
    return out


#: Run in the built project: what each built type says of the keywords its
#: stub names. ``count`` is how many arguments it takes at all.
_PROBE = r"""
import ast, importlib, inspect, json, re, sys
from pathlib import Path
import numpy as np

sys.path.insert(0, "src")


def value(annotation):
    if "NDArray" in annotation:
        return np.zeros(1, dtype=np.float32)
    first = re.match(r"Literal\['(\w+)'", annotation)
    if first:
        return first[1]
    return "x" if "PathLike" in annotation else 1


def refusal(call):
    try:
        call()
    except TypeError as e:
        return str(e)
    except Exception:
        pass
    return ""


out = {}
for stub in Path("src/pp").rglob("*.pyi"):
    parts = stub.relative_to("src").with_suffix("").parts
    for node in ast.parse(stub.read_text("utf-8")).body:
        if not isinstance(node, ast.ClassDef):
            continue
        for init in node.body:
            if getattr(init, "name", "") != "__init__":
                continue
            module = importlib.import_module(".".join(parts[:-1]))
            cls = getattr(module, node.name)
            named = {
                a.arg: value(ast.unparse(a.annotation))
                for a in init.args.args[1:]
            }
            over = refusal(lambda: cls(*[1] * 99))
            count = re.search(r"takes (?:at most|exactly) (\d+)", over)
            doc = inspect.cleandoc(cls.__doc__)
            out[node.name] = {
                "tp": doc,
                "count": int(count[1]) if count else None,
                "refusal": refusal(lambda: cls(**named)),
                "positional": refusal(lambda: cls(1)),
                "keyword": refusal(lambda: cls(jm_bogus=1)),
            }
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def shapes(project: Path, tmp_path_factory) -> Path:  # noqa: F811
    """The gh-2959 project with this file's shapes added."""
    base = tmp_path_factory.mktemp("gh2992")
    root = base / "pp"
    shutil.copytree(project, root, ignore=shutil.ignore_patterns("build"))
    write_text(base / "shapes.toml", _manifest())
    _jm("apply", str(base / "shapes.toml"), cwd=root)
    return root


@pytest.fixture(scope="module")
def built(shapes: Path) -> dict:
    if not shutil.which("cmake") or default_cc() is None:
        pytest.skip("cmake or a C compiler not found")
    _run(["cmake", "-S", ".", "-B", "build", PYTHON3_ARG], shapes)
    _run(["cmake", "--build", "build"], shapes)
    return json.loads(_run([sys.executable, "-c", _PROBE], shapes))


def test_every_face_lists_the_kwlist(shapes: Path) -> None:
    kwlists, stubs = _kwlists(shapes), _stubs(shapes)
    assert set(NAMES) <= set(stubs), sorted(stubs)
    wrong = {
        cls: {"kwlist": kwlists[cls], "init": init, "Parameters": params}
        for cls, (init, params) in stubs.items()
        if not kwlists[cls] == init == params
    }
    assert not wrong, json.dumps(wrong, indent=1)


def test_the_built_types_take_what_is_listed(
    shapes: Path, built: dict
) -> None:
    kwlists = _kwlists(shapes)
    assert set(NAMES) <= set(built), sorted(built)
    for cls, got in built.items():
        listed = kwlists[cls]
        assert got["count"] == len(listed), (cls, listed, got)
        said = got["refusal"]
        assert not re.search("invalid keyword|missing|takes", said), (cls, got)
        if "Parameters" in got["tp"]:
            assert _parameters(got["tp"]) == listed, (cls, got["tp"])
        else:
            assert cls not in NAMES or not listed, (cls, got["tp"])


def test_a_constructor_of_nothing_refuses_everything(
    shapes: Path, built: dict
) -> None:
    """gh-3006: it accepted and dropped any argument."""
    kwlists = _kwlists(shapes)
    empty = {cls for cls in built if not kwlists[cls]}
    assert NO_ARGS <= empty, sorted(NO_ARGS - empty)
    accepted = {
        cls: how
        for cls in empty
        for how in ("positional", "keyword")
        if not built[cls][how]
    }
    assert not accepted, accepted


def test_every_class_example_runs(shapes: Path, built: dict) -> None:
    classes = {
        n: "" if n.startswith("S") else "m" for n in NAMES
    }  # fmt: skip
    got = json.loads(
        _run([sys.executable, "-c", _DOCTEST, json.dumps(classes)], shapes)
    )
    failed = {k: v["log"] for k, v in got.items() if v["failed"]}
    assert not failed, failed


def test_the_generated_tests_construct_these_shapes(
    shapes: Path, built: dict
) -> None:
    """An ``--array-arg`` beside a required init-param left it out."""
    names = "|".join(n.lower() for n in NAMES)
    _run(
        ["ctest", "--test-dir", "build", "--output-on-failure",
         "-R", f"^test_({names})_core$"],
        shapes,
    )  # fmt: skip
    found = [
        str(p)
        for n in NAMES
        for p in (shapes / "src/pp").rglob(f"test_{n.lower()}.py")
    ]
    assert len(found) == len(NAMES), found
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         *found],
        cwd=shapes,
        env={**os.environ, "PYTHONPATH": str(shapes / "src")},
        capture_output=True,
        text=True,
        timeout=600,
    )  # fmt: skip
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_view_of_a_hidden_field_lists_its_own_kwlist(
    shapes: Path, tmp_path: Path
) -> None:
    """Generated only: gh-2959's views have no ``no_ctor`` parent field."""
    root = tmp_path / "pp"
    shutil.copytree(shapes, root, ignore=shutil.ignore_patterns("build"))
    _jm("view", "pf", "Vpf", "--module", "m", "--create-fn", "v", cwd=root)
    init, params = _stubs(root)["Vpf"]
    assert _kwlists(root)["Vpf"] == init == params == ["gain"]
