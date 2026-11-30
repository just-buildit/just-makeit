"""A view's constructor is declared as it is called (gh-3005).

The binding's call of a view's ``create_fn`` and the prototype jm declares
and stubs for it were rendered from two argument lists. The prototype's
dropped the parent's ``--array-arg``s and kept its ``no_ctor`` fields, so
the call and the declaration disagreed and the extension did not compile.

GATE, compiled, the project made and applied through ``run_cli``: views of a
parent with an ``--array-arg``, with a ``no_ctor`` field, with nothing but
one, with both, with ``no_state``; inheriting the parent's init-params and
declaring their own, with a ``create_why`` and each per-call dispatch; in the
parent's module, in another, and with a ``create_core``. Each view builds,
constructs, and its constructor is handed what Python passed. A header and
stub left in the old shape are reported with the prototype that, pasted,
clears the finding and builds.
"""

from __future__ import annotations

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
from _jmrun import run_cli  # noqa: E402

_ARRAY = '[[{c}.array_args]]\nname = "h"\ntype = "float32"\n\n'
_GAIN = '[[{c}.state]]\nname = "gain"\ntype = "double"\ndefault = "2.0"\n\n'
_HIDDEN = (
    '[[{c}.state]]\nname = "hid"\ntype = "int"\ndefault = "3"\n'
    "no_ctor = true\n\n"
)


def _core(name: str, *tables: str, no_state: bool = False) -> str:
    """One module object with a ``probe`` method and *tables*."""
    head = f'[{name}]\nmodule = "mod"\nno_step = "true"\n'
    if no_state:
        head += 'no_state = "true"\n'
    probe = (
        f'[[{name}.methods]]\nname = "probe"\narg_type = "void"\n'
        'return_type = "int64_t"\nparams = [{name = "i", type = "int"}]\n\n'
    )
    return head + "\n" + probe + "".join(t.format(c=name) for t in tables)


def _view(core: str, cls: str, extra: str = "", *params: str) -> str:
    out = (
        f'[[{core}.views]]\nclass_name = "{cls}"\n'
        f'create_fn = "p_{cls.lower()}"\n{extra}\n'
    )
    for row in params:
        out += f"[[{core}.views.init_params]]\n{row}\n"
    return out


_FRAGMENT = "".join(
    [
        _core("aa", _GAIN, _ARRAY),
        _view("aa", "Vaa"),
        _view(
            "aa",
            "VaaOwn",
            'create_why = true\ncreate_error = "ValueError"\n',
            'name = "n"\ntype = "size_t"\ndefault = "4"\n',
        ),
        _view(
            "aa",
            "VaaOpt",
            "",
            'name = "w"\ntype = "float[]"\noptional = true\n'
            'create_fn = "p_vaaopt_with"\n',
        ),
        _view(
            "aa",
            "VaaReal",
            "",
            'name = "w"\ntype = "float _Complex[]"\n'
            'real_type = "float"\nreal_create_fn = "p_vaareal_real"\n',
        ),
        _core("nc", _GAIN, _HIDDEN),
        _view("nc", "Vnc"),
        _core("bare", _HIDDEN),
        _view("bare", "Vbare"),
        _core("both", _GAIN, _HIDDEN, _ARRAY),
        _view("both", "Vboth"),
        _core("ns", _ARRAY, no_state=True),
        _view("ns", "Vns"),
        # gh-2516 / gh-2681: the class in another module, its constructor
        # the parent's core's and then that module's own object's.
        _view("aa", "Vfar", 'module = "far"\n'),
        '[hm]\nmodule = "far"\nno_step = "true"\n'
        'depends_on = [{name = "aa", link = true}]\n\n',
        _view("aa", "Vhome", 'module = "far"\ncreate_core = "hm"\n'),
    ]
)

#: ``constructor: (core, what it records)``, in the names of its parameters.
_H = "(long long)h_len, (long long)h[h_len - 1]"
CTORS = {
    "p_vaa": ("aa", f"{_H}, (long long)gain"),
    "p_vaaown": ("aa", f"{_H}, (long long)n"),
    "p_vaaopt": ("aa", f"{_H}, -1"),
    "p_vaaopt_with": ("aa", f"{_H}, (long long)w_len"),
    "p_vaareal": ("aa", f"{_H}, 100 + (long long)w_len"),
    "p_vaareal_real": ("aa", f"{_H}, 200 + (long long)w_len"),
    "p_vnc": ("nc", "-1, -1, (long long)gain"),
    "p_vbare": ("bare", "-1, -1, -1"),
    "p_vboth": ("both", f"{_H}, (long long)gain"),
    "p_vns": ("ns", f"{_H}, -1"),
    "p_vfar": ("aa", f"{_H}, 300 + (long long)gain"),
    "p_vhome": ("hm", f"{_H}, 400 + (long long)gain"),
}

#: Where every constructor records; ``aa``'s is the one ``hm``'s writes too.
_SEEN = {"hm": "extern long long p_aa_seen[3];\n#define seen p_aa_seen\n"}


def _body(text: str, fn: str, body: str) -> str:
    """*text* with the body of the function *fn* replaced by *body*."""
    pattern = re.compile(
        rf"^({re.escape(fn)}\([^)]*\)\n\{{\n).*?(^\}}\n)", re.M | re.S
    )
    new, n = pattern.subn(lambda m: m[1] + body + "\n" + m[2], text)
    assert n == 1, (fn, n, text)
    return new


def _kernels(root: Path) -> None:
    """Each view constructor records what it was handed; ``probe`` reads."""
    for core in sorted({c for c, _ in CTORS.values()}):
        source = root / f"native/src/{core}/{core}_core.c"
        text = source.read_text("utf-8")
        # gh-2681: ``hm``'s constructor builds ``aa``'s state.
        state = "aa" if core == "hm" else core
        if core != "hm":
            text = _body(
                text,
                f"p_{core}_probe",
                "    (void)state;\n    return seen[i];",
            )
        for fn, (home, recorded) in CTORS.items():
            if home == core:
                text = _body(
                    text,
                    fn,
                    f"    const long long got[3] = {{{recorded}}};\n"
                    "    memcpy(seen, got, sizeof(seen));\n"
                    f"    return calloc(1, sizeof(p_{state}_state_t));",
                )
        shared = "#define seen p_aa_seen\nlong long seen[3];\n"
        own = shared if core == "aa" else "static long long seen[3];\n"
        decl = _SEEN.get(core, own)
        first = f"p_{core}_state_t *\n"
        text = text.replace(first, decl + "\n" + first, 1)
        source.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def applied(tmp_path_factory) -> Path:
    where = tmp_path_factory.mktemp("gh3005")
    r = run_cli("new", "p", cwd=where)
    assert r.returncode == 0, r.stderr
    root = where / "p"
    for module in ("mod", "far"):
        r = run_cli("module", module, cwd=root)
        assert r.returncode == 0, r.stderr
    (where / "frag.toml").write_text(_FRAGMENT, encoding="utf-8")
    r = run_cli("apply", str(where / "frag.toml"), cwd=root)
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    # Before `built` writes kernels into it.
    shutil.copytree(root, where / "pristine")
    return root


def test_the_no_state_view_binds_as_its_parent_would(applied):
    """``no_state`` is in the shared list for the binding's sake: without
    it the view's wrappers are named as a stateful object's."""
    fragment = applied / "native/src/mod/mod_ext_vns.c"
    assert "VnsObjType" in fragment.read_text("utf-8")


#: ``view constructor: (core, state core, parameters the base jm wrote)``.
_OLD = {
    "p_vaa": ("aa", "aa", "double gain"),
    "p_vnc": ("nc", "nc", "double gain, int hid"),
    "p_vhome": ("hm", "aa", "double gain"),
}


def _sub(path: Path, pattern: str, new: str) -> None:
    text, n = re.subn(pattern, new, path.read_text("utf-8"), flags=re.M)
    assert n == 1, (path, pattern, n)
    path.write_text(text, encoding="utf-8")


def test_the_printed_prototype_clears_the_finding(applied, tmp_path):
    """A header and stub in the old shape: what ``status`` prints, pasted
    where it says, clears ``CTOR`` and builds."""
    root = tmp_path / "p"
    shutil.copytree(applied.parent / "pristine", root)
    for fn, (core, state, old) in _OLD.items():
        _sub(
            root / f"native/inc/p/{core}/{core}_core.h",
            rf"^p_{state}_state_t \*{fn}\(.*\);$",
            f"p_{state}_state_t *{fn}({old});",
        )
        voids = " ".join(f"(void){p.split()[-1]};" for p in old.split(", "))
        _sub(
            root / f"native/src/{core}/{core}_core.c",
            rf"^{fn}\(.*\)\n(\{{\n.*\n)(    \(void\).*\n)?",
            rf"{fn}({old})\n\1    {voids}\n",
        )
    out = run_cli("status", cwd=root).stdout
    assert "CTOR (3)" in out, out
    assert "which side is stale" not in out, out
    for fn, (core, state, _) in _OLD.items():
        said = re.search(
            rf"Change its declaration in (\S+) to\n\s+"
            rf"(p_{state}_state_t \*{fn}\((.*)\);)\n\s+"
            r"and give its definition in (\S+)\s+the same",
            out,
        )
        assert said, out
        header, proto, params, source = said.groups()
        assert header == f"native/inc/p/{core}/{core}_core.h"
        assert source == f"native/src/{core}/{core}_core.c"
        _sub(root / header, rf"^.*\*{fn}\(.*\);$", proto)
        _sub(root / source, rf"^{fn}\(.*\)$", f"{fn}({params})")
        # "dropping any `(void)name;` left for one it no longer takes"
        text = (root / source).read_text("utf-8")
        head, _, tail = text.partition(f"\n{fn}(")
        if "hid" not in params:
            tail = tail.replace(" (void)hid;", "", 1)
        (root / source).write_text(f"{head}\n{fn}({tail}", encoding="utf-8")
    after = run_cli("status", cwd=root).stdout
    assert "CTOR" not in after, after
    if not shutil.which("cmake") or default_cc() is None:
        pytest.skip("cmake or a C compiler not found")
    for cmd in (
        ["cmake", "-S", str(root), "-B", str(root / "build"), PYTHON3_ARG],
        ["cmake", "--build", str(root / "build")],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, f"{cmd[:2]}:\n{r.stdout}\n{r.stderr}"


def test_status_finds_no_constructor_drift(applied):
    """The header jm just wrote is the one ``status`` renders (gh-1076)."""
    r = run_cli("status", cwd=applied)
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "CTOR" not in r.stdout, r.stdout


@pytest.fixture(scope="module")
def built(applied: Path) -> "tuple[Path, str]":
    """The project, and what its build said when it failed. Returned, not
    raised, so a build that breaks is a FAILED test."""
    if not shutil.which("cmake") or default_cc() is None:
        pytest.skip("cmake or a C compiler not found")
    _kernels(applied)
    build = applied / "build"
    for cmd in (
        ["cmake", "-S", str(applied), "-B", str(build), PYTHON3_ARG],
        ["cmake", "--build", str(build)],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return applied, f"{cmd[:2]}:\n{r.stdout}\n{r.stderr}"
    return applied, ""


_PRELUDE = """\
import numpy as np
from p.far import Vfar, Vhome
from p.mod import Vaa, VaaOpt, VaaOwn, VaaReal, Vbare, Vboth, Vnc, Vns

H = np.array([1, 2, 7], np.float32)


def seen(o):
    return [o.probe(i) for i in range(3)]


"""

#: ``construction: what the view's constructor was handed``.
CONSTRUCTIONS = {
    "Vaa(H, 5.0)": [3, 7, 5],
    "VaaOwn(H, 9)": [3, 7, 9],
    "VaaOpt(H)": [3, 7, -1],
    "VaaOpt(H, [1.0, 2.0])": [3, 7, 2],
    "VaaReal(H, np.zeros(4, np.complex64))": [3, 7, 104],
    "VaaReal(H, np.zeros(5, np.float32))": [3, 7, 205],
    "Vnc(6.0)": [-1, -1, 6],
    "Vbare()": [-1, -1, -1],
    "Vboth(H, 8.0)": [3, 7, 8],
    "Vns(H)": [3, 7, -1],
    "Vfar(H, 5.0)": [3, 7, 305],
    "Vhome(H, 5.0)": [3, 7, 405],
}


@pytest.mark.parametrize("call", CONSTRUCTIONS)
def test_view_is_handed_what_python_passed(built, call):
    root, failed = built
    assert not failed, failed
    r = subprocess.run(
        [sys.executable, "-c", f"{_PRELUDE}print(seen({call}))"],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert r.returncode == 0, r.stderr[-800:]
    assert r.stdout.strip() == str(CONSTRUCTIONS[call])
