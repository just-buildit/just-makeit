"""gh-3175: ``consumed_fn`` on a ``variable_output`` method raises.

A kernel that stops at a full output leaves input behind. The method returns
one array, so the rest was lost with no error. A list of records offers the
rest again (gh-2204); here the binding raises instead.

GATES:

1. Built and run, standalone and in a module: every input shape raises with
   what was left of what, with ``out=`` and without; all taken, also of an empty input,
   does not; ``consumed_exact = false`` says ``some of``; ``reset()`` is
   named only on a class that has one (gh-3197); a declared refusal is raised
   as itself; nothing leaks.
2. ``jm method --consumed-fn`` and ``jm script`` round-trip; a method with no
   array input is refused.
3. ``status`` names a kept fragment that does not ask; a fresh one is quiet.
"""

from __future__ import annotations

import json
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
from just_makeit import _context as Ctx
from test_gh3073_exclusive import _sources, _unnamed

HEAD = """[{o}]
arg_type = "float"
return_type = "float"
state = [{{name = "used", type = "size_t", default = "0"}}]
"""

#: name -> its input's keys. `take` is the most the kernel takes.
SHAPES = {
    "block": 'arg_type = "float[]"\nparams = [\n'
    '  {name = "take", type = "size_t"},\n]',
    "bare": 'arg_type = "float[]"',
    "param": 'arg_type = "void"\nnogil = true\nparams = [\n'
    '  {name = "x", type = "float[]"},\n'
    '  {name = "take", type = "size_t"},\n]',
    "cplx": 'arg_type = "float _Complex[]"\npass_capacity = true\n'
    'params = [\n  {name = "take", type = "size_t"},\n]',
    "chain": 'arg_type = "float[]"\nconsumed_exact = false',
    "refuse": 'arg_type = "float[]"\nerror_sentinel = "SIZE_MAX"\n'
    'error = "ValueError"\nerror_message = "no"',
}


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout + r.stderr


def _toml(o: str, key: bool = True) -> str:
    out = HEAD.format(o=o)
    # gh-3197: one class with a reset() and one without.
    if o == "held":
        out = out.replace("state =", "no_reset = true\nstate =")
    for name, keys in SHAPES.items():
        ret = "float _Complex" if name == "cplx" else "float"
        out += (
            f'\n[[{o}.methods]]\nname = "{name}"\nreturn_type = "{ret}"\n'
            "variable_output = true\n"
            + (keys if key else keys.replace("consumed_exact = false", ""))
            + "\n"
            + (f'consumed_fn = "{o}_used"\n' if key else "")
        )
    return out


def _tree(root: Path, key: bool = True) -> Path:
    _ok("new", "p", "--no-c-prefix", "--object", "seed", cwd=root)
    proj = root / "p"
    _ok("module", "dsp", cwd=proj)
    for o in ("solo", "held"):
        (proj / f"objects/{o}.toml").write_text(_toml(o, key), "utf-8")
    mod = proj / "modules/dsp.toml"
    text = mod.read_text("utf-8")
    assert text.count("objects = []") == 1, text
    mod.write_text(text.replace("objects = []", 'objects = ["held"]'), "utf-8")
    _ok("apply", cwd=proj)
    return proj


def _implement(proj: Path) -> None:
    for o in ("solo", "held"):
        hdr = proj / f"native/inc/p/{o}/{o}_core.h"
        text = hdr.read_text("utf-8")
        cut = text.rindex("#ifdef __cplusplus")
        hdr.write_text(
            f"{text[:cut]}size_t {o}_used(const {o}_state_t *state);\n"
            f"{text[cut:]}",
            "utf-8",
        )
        core = proj / f"native/src/{o}/{o}_core.c"
        text = core.read_text("utf-8")
        for name in SHAPES:
            pat = re.compile(
                rf"^({o}_{name}\(([^)]*)\))\n\{{.*?^\}}", re.M | re.S
            )
            m = pat.search(text)
            assert m, (name, text)
            args = [a.split()[-1].lstrip("*") for a in m[2].split(",")]
            src, n = args[1], args[2]
            take = "take" if "take" in args else "3"
            body = "" if "max_out" not in args else "    (void)max_out;\n"
            if name == "refuse":
                body += f"    if ({n} == 9) {{ state->used = 0; return SIZE_MAX; }}\n"
            body += (
                f"    size_t k = 0;\n"
                f"    for (; k < {n} && k < {take}; k++) out[k] = {src}[k];\n"
                f"    state->used = k;\n    return k;\n"
            )
            text = pat.sub(lambda m, b=body: f"{m[1]}\n{{\n{b}}}", text, 1)
            pat = re.compile(
                rf"^({o}_{name}_max_out\(([^)]*)\))\n\{{.*?^\}}", re.M | re.S
            )
            m = pat.search(text)
            assert m, (name, text)
            n = m[2].split()[-1]
            text = pat.sub(
                lambda m, n=n: (
                    f"{m[1]}\n{{\n    (void)state;\n    return {n};\n}}"
                ),
                text,
                1,
            )
        core.write_text(
            f"{text}\nsize_t\n{o}_used(const {o}_state_t *state)\n"
            "{\n    return state->used;\n}\n",
            "utf-8",
        )


_LOST = (
    "input samples were not processed, because the output was full or memory "
    "ran out. This block's output is lost. "
)
_FAULT = (
    "Unless memory ran out, please report this: it is a fault in the library, "
    "not in your program."
)
#: What the error says after its count: Held has no reset() (gh-3197).
NEXT = {
    "Solo": f"{_LOST}Call reset() before you go on. {_FAULT}",
    "Held": f"{_LOST}{_FAULT}",
}

_PROBE = """
import json, sys
import numpy as np
sys.path.insert(0, "src")
from p import Solo
from p.dsp import Held

def got(f):
    try:
        return len(f())
    except Exception as e:
        return [type(e).__name__, str(e)]

out = {}
for cls in (Solo, Held):
    o = cls()
    x = np.ones(5, np.float32)
    z = np.ones(5, np.complex64)
    res = {}
    for name, a in (("block", x), ("param", x), ("cplx", z)):
        f = getattr(o, name)
        res[name] = [
            got(lambda: f(a, 5)),
            got(lambda: f(a, 2)),
            got(lambda: f(a, 2, out=np.empty_like(a))),
            got(lambda: f(a, 5, out=np.empty_like(a))),
        ]
    res["bare"] = [got(lambda: o.bare(x)), got(lambda: o.bare(x[:3]))]
    res["chain"] = [got(lambda: o.chain(x)),
                    got(lambda: o.chain(x, out=np.empty_like(x)))]
    res["empty"] = got(lambda: o.bare(x[:0]))
    res["refuse"] = got(lambda: o.refuse(np.ones(9, np.float32)))
    # What a raising call held is released.
    buf = np.empty(5, np.float32)
    before = sys.getrefcount(x), sys.getrefcount(buf)
    for _ in range(50):
        got(lambda: o.block(x, 2))
        got(lambda: o.block(x, 2, out=buf))
        got(lambda: o.param(x, 2, out=buf))
    res["held"] = [sys.getrefcount(x) - before[0],
                   sys.getrefcount(buf) - before[1]]
    out[cls.__name__] = res
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def tree(tmp_path_factory) -> Path:
    return _tree(tmp_path_factory.mktemp("gh3175"))


@pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="no cmake / C compiler",
)
def test_input_left_raises_built_and_run(tree: Path, tmp_path: Path) -> None:
    proj = tmp_path / "p"
    shutil.copytree(tree, proj)
    _implement(proj)
    for cmd in (
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG,
         "-DCMAKE_C_FLAGS=-Wall -Wextra -Werror"],
        ["cmake", "--build", "build", "--parallel", "4"],
        [sys.executable, "-c", _PROBE],
    ):  # fmt: skip
        r = subprocess.run(
            cmd, cwd=proj, capture_output=True, text=True, timeout=600
        )
        assert r.returncode == 0, (r.stdout + r.stderr)[-4000:]
    got = json.loads(r.stdout)

    def left(cls: str, name: str, took: int) -> list:
        return [
            "RuntimeError",
            f"{cls}.{name}: {5 - took} of 5 {NEXT[cls]}",
        ]

    for cls in ("Solo", "Held"):
        want = {
            n: [5, left(cls, n, 2), left(cls, n, 2), 5]
            for n in ("block", "param", "cplx")
        }
        want["bare"] = [left(cls, "bare", 3), 3]
        want["chain"] = [
            [
                "RuntimeError",
                f"{cls}.chain: some of the 5 {NEXT[cls]}",
            ]
        ] * 2
        want |= {"empty": 0, "refuse": ["ValueError", "no"], "held": [0, 0]}
        assert got[cls] == want


@pytest.mark.parametrize(
    "kw, says",
    [
        ({}, True),
        ({"no_reset": True}, False),
        (
            {
                "no_reset": True,
                "extra_methods": [{"name": "reset", "fn": "O_r"}],
            },
            True,
        ),
    ],
)
def test_reset_is_named_where_the_class_has_it(kw: dict, says: bool) -> None:
    m = {
        "name": "run", "arg_type": "float[]", "return_type": "float",
        "variable_output": True, "consumed_fn": "o_used",
    }  # fmt: skip
    c = Ctx.make_methods_ctx("o", "O", [m], csym="o", **kw)["extra_methods_c"]
    assert "were not processed" in c
    assert ("Call reset()" in c) is says


def test_a_declared_reset_counts() -> None:
    ms = [
        {"name": "run", "arg_type": "float[]", "return_type": "float",
         "variable_output": True, "consumed_fn": "o_used"},
        {"name": "reset", "arg_type": "void", "return_type": "void",
         "fn": "o_rewind"},
    ]  # fmt: skip
    c = Ctx.make_methods_ctx("o", "O", ms, csym="o", no_reset=True)
    assert "Call reset()" in c["extra_methods_c"]


def test_every_call_in_jm_names_no_reset() -> None:
    # The gate test_gh3073 has for `exclusive`: a render path that drops the
    # key would send the caller to a reset() the class does not have.
    missing = {
        rel: lines
        for rel, tree in _sources().items()
        if (lines := _unnamed(tree, "no_reset", ("make_methods_ctx",)))
    }
    assert not missing, missing


def test_the_command_and_the_script(tmp_path: Path) -> None:
    _ok("new", "p", "--object", "o", cwd=tmp_path)
    proj = tmp_path / "p"
    said = _ok(
        "method", "o", "run", "--param", "x:float[]", "--return-type",
        "float", "--variable-output", "--consumed-fn", "o_used", "--consumed-inexact",
        cwd=proj,
    )  # fmt: skip
    assert "size_t o_used(const" in said, said
    assert "raises RuntimeError when any is left" in said, said
    m = next(m for m in C.methods(C.load(proj), "o") if m["name"] == "run")
    assert m["consumed_fn"] == "o_used" and m["consumed_exact"] is False
    said = _ok("script", cwd=proj)
    assert "--consumed-fn o_used" in said and "--consumed-inexact" in said
    r = run_cli(
        "method", "o", "gen", "--return-type", "float", "--variable-output",
        "--consumed-fn", "o_used", cwd=proj,
    )  # fmt: skip
    assert r.returncode != 0, r.stdout
    assert "has no array input" in " ".join(r.stderr.split()), r.stderr


def test_a_kept_fragment_that_does_not_ask_is_named(tmp_path: Path) -> None:
    proj = _tree(tmp_path, key=False)
    frag = next(proj.glob("native/src/dsp/dsp_ext_held.c"))
    old = frag.read_text("utf-8")
    assert "_took" not in old
    (proj / "objects/held.toml").write_text(_toml("held"), "utf-8")
    said = " ".join(_ok("apply", cwd=proj).split())
    assert "input the kernel leaves when its output is full is lost" in said
    frag.unlink()
    said = " ".join(_ok("apply", cwd=proj).split())
    assert "is lost in silence" not in said, said
    assert "held_used(self->handle)" in frag.read_text("utf-8")
