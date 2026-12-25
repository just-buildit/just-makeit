"""A view's teardown follows what the VIEW hands out and runs (gh-3016).

A view is a second class over its parent's core. Its ``destroy()``,
``__exit__``, ``tp_dealloc`` and struct were built from the PARENT's members,
so a member declared on the view alone was not seen:

- a view that alone lends (a capsule, a borrow, a ``buf_field``) freed the
  state at once under what it had lent, a use-after-free;
- a view's own ``nogil`` method counted on a ``_jm_inflight`` its struct did
  not declare, which does not compile.

Both answers are now asked of the view's merged surface -- the parent's
members it keeps, plus its own -- in `_object._make_view_ctx`, and carried in
the context, so the render, the refresh of a kept fragment
(`_object._relent_teardown`) and ``status`` read one answer.

GATE: a table of views over a parent that does nothing and one that does
everything, each rendered through ``jm apply`` and compiled; the freed-under
cases built and run, with a destructor that says when it frees; a view's own
``nogil`` call held in the kernel while another thread destroys the view; and
a fragment written before the fix, which ``status --check`` fails and names,
and ``apply`` repairs unless the author edited it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import test_gh2187_lending_destroy_defers as lend  # noqa: E402
import test_gh2272_teardown_waits_for_nogil as wait  # noqa: E402
from _jmrun import run_cli  # noqa: E402

from just_makeit import _inflight  # noqa: E402
from just_makeit._context._destroy import PARK_FIELD  # noqa: E402
from just_makeit._object import _extract_c_function_bodies  # noqa: E402

_jm = lend._jm

#: Rows a class may declare, under ``{at}``: the parent's table or a view's.
_WAIT = """
[[{at}.methods]]
name = "wait"
arg_type = "void"
return_type = "float _Complex"
borrow = true

[[{at}.methods.params]]
name = "n"
type = "size_t"
"""
_CRUNCH = """
[[{at}.methods]]
name = "crunch"
arg_type = "void"
return_type = "float"
nogil = true
"""
_CAPSULE = """
[[{at}.properties]]
name = "_capsule"
type = "capsule"
capsule = "p.ring"
"""


def _view(name: str, *rows: str, **keys: "list[str]") -> str:
    """A ``[[ring.views]]`` table declaring *rows* of its own."""
    head = f'\n[[ring.views]]\nclass_name = "{name}"\n'
    head += f'create_fn = "ring_create_{name.lower()}"\n'
    for k, v in keys.items():
        head += f"{k} = {v!r}\n".replace("'", '"')
    return head + "".join(r.format(at="ring.views") for r in rows)


#: ``{view: (declaration, parks, counts)}`` over a parent with no such row.
_OWN = {
    "Plain": (_view("Plain"), False, False),
    "Cap": (_view("Cap", _CAPSULE), True, False),
    "Bor": (_view("Bor", _WAIT), True, False),
    "Gil": (_view("Gil", _CRUNCH), False, True),
    "Both": (_view("Both", _WAIT, _CRUNCH), True, True),
}

#: The same over a parent that declares all three.
_KEPT = {
    "Keep": (_view("Keep"), True, True),
    "Again": (_view("Again", _CAPSULE), True, True),
    "Nolend": (
        _view(
            "Nolend",
            exclude_methods=["wait"],
            exclude_properties=["_capsule"],
        ),
        False,
        True,
    ),
    "Bare": (
        _view(
            "Bare",
            exclude_methods=["wait", "crunch"],
            exclude_properties=["_capsule"],
        ),
        False,
        False,
    ),
    "Capsuleonly": (
        _view("Capsuleonly", exclude_methods=["wait", "crunch"]),
        True,
        False,
    ),
}


def _project(tmp: Path, parent: str, views: dict) -> Path:
    """``ring`` in module ``mod`` with *views* over it, from the manifest."""
    root = lend._module_ring(tmp)
    toml = root / "objects" / "ring.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + parent.format(at="ring")
        + "".join(v[0] for v in views.values()),
        encoding="utf-8",
    )
    _jm(root, "apply")
    # Each view's constructor is the author's: the parent's, here.
    core = root / "native/src/ring/ring_core.c"
    text = core.read_text(encoding="utf-8")
    for name in views:
        sig = re.compile(
            rf"(ring_create_{name.lower()}\(size_t cap\)\s*\{{).*?\n\}}", re.S
        )
        text, n = sig.subn(r"\1\n    return ring_create(cap);\n}", text)
        assert n == 1, (name, text)
    core.write_text(text, encoding="utf-8")
    return root


def _frag(root: Path, name: str) -> str:
    path = root / f"native/src/mod/mod_ext_{name.lower()}.c"
    return path.read_text(encoding="utf-8")


def _shape(text: str, name: str) -> "tuple[bool, bool]":
    """``(parks, counts)`` of class *name*, every part of it agreeing."""
    fns = _extract_c_function_bodies(text)
    down = [fns[f"{name}_destroy"], fns[f"{name}_exit"]]
    dealloc = fns[f"{name}_dealloc"]
    parks = {lend._PARK in b for b in down}
    parks |= {PARK_FIELD in dealloc, f"*{PARK_FIELD};" in text}
    counts = {f"jm_inflight_t {_inflight.FIELD};" in text}
    counts |= {"jm_inflight_free" in dealloc}
    assert len(parks) == len(counts) == 1, (name, parks, counts, text)
    lends, releases = parks.pop(), counts.pop()
    # A lending class defers instead of waiting; any other releasing one
    # waits in both teardowns.
    assert {"jm_inflight_wait" in b for b in down} == {releases and not lends}
    return lends, releases


_CASES = {"parent none": ("", _OWN), "parent all": (
    _WAIT + _CRUNCH + _CAPSULE, _KEPT)}  # fmt: skip


@pytest.fixture(scope="module", params=list(_CASES))
def table(request, tmp_path_factory) -> "tuple[Path, dict, bool]":
    parent, views = _CASES[request.param]
    root = _project(tmp_path_factory.mktemp("gh3016"), parent, views)
    return root, views, bool(parent)


def test_each_class_follows_its_own_surface(table) -> None:
    root, views, all_ = table
    got = {n: _shape(_frag(root, n), n) for n in views}
    assert got == {n: v[1:] for n, v in views.items()}
    # The parent does not take on what only a view declares.
    assert _shape(_frag(root, "ring"), "Ring") == (all_, all_)
    _jm(root, "status", "--check")


@pytest.mark.slow
@pytest.mark.skipif(not lend.shutil.which("cmake"), reason="cmake not found")
def test_every_view_compiles(table) -> None:
    root, views, _all = table
    lend._build(root, "mod")
    out = lend._probe(root, f"from p.mod import Ring, {', '.join(views)}\n")
    assert out.returncode == 0, out.stderr


#: Every way a teardown is asked for, on each view that alone lends. The
#: destructor says FREED: it must come after DESTROYED, when what was lent
#: has been let go, and the memory must still hold what the kernel wrote.
_FREED_UNDER = """
import ctypes, gc, sys
from p.mod import Bor, Cap
def say(w):
    sys.stderr.write(w + "\\n"); sys.stderr.flush()
def borrow(o):
    v = o.wait(4)
    return v, lambda: [complex(z) for z in v[1:4]] == [1, 2, 3]
def capsule(o):
    c = o._capsule
    get = ctypes.pythonapi.PyCapsule_GetPointer
    get.restype, get.argtypes = ctypes.c_void_p, [
        ctypes.py_object, ctypes.c_char_p]
    at = get(c, b"p.ring")
    return c, lambda: ctypes.c_size_t.from_address(at).value == 8
for cls, lent in ((Bor, borrow), (Cap, capsule)):
    for down in (lambda o: o.destroy(),
                 lambda o: o.__exit__(None, None, None)):
        o = cls(cap=8)
        held, intact = lent(o)
        assert intact(), "before"
        down(o)
        say("DESTROYED")
        assert intact(), "after"
        del held, intact, o
        gc.collect()
        say("COLLECTED")
print("OK")
"""


@pytest.mark.slow
@pytest.mark.skipif(not lend.shutil.which("cmake"), reason="cmake not found")
def test_what_a_view_lent_outlives_its_teardown(tmp_path) -> None:
    root = _project(tmp_path, "", {k: _OWN[k] for k in ("Bor", "Cap")})
    lend._poison(root)
    lend._build(root, "mod")
    out = lend._probe(root, _FREED_UNDER)
    assert out.returncode == 0 and "OK" in out.stdout, out.stdout + out.stderr
    assert lend._order(out) == ["DESTROYED", "FREED", "COLLECTED"] * 4


@pytest.mark.slow
@pytest.mark.skipif(wait._NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_views_own_released_call_is_waited_for(tmp_path) -> None:
    """The verbs, in the issue's order: the method is the view's alone."""
    proj = tmp_path / "p"
    kernel = tmp_path / "k.c"
    kernel.write_text(
        "int work(void)\n{" + wait._SLEEP + "    return 7;\n}\n",
        encoding="utf-8",
    )
    wait._ok("new", "p", "--no-c-prefix", cwd=tmp_path)
    wait._ok("module", "dsp", cwd=proj)
    wait._ok("object", "w", "--module", "dsp", "--state", "k:int:0", cwd=proj)
    wait._ok("view", "w", "V", "--module", "dsp", "--create-fn", "w_create_v",
             cwd=proj)  # fmt: skip
    wait._ok("method", "w", "work", "--module", "dsp", "--view", "V",
             "--return-type", "int", "--nogil", "--impl", f"{kernel}::work",
             cwd=proj)  # fmt: skip
    core = proj / "native" / "src" / "w" / "w_core.c"
    text, n = re.subn(
        r"(w_create_v\(int k\)\s*\{).*?\n\}",
        r"\1\n    return w_create(k);\n}",
        core.read_text(encoding="utf-8"),
        flags=re.S,
    )
    assert n == 1, text
    core.write_text(text, encoding="utf-8")
    wait._arm_core(core, "w_destroy")
    build = subprocess.run(
        ["make", f"PYTHON={sys.executable}"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert build.returncode == 0, build.stderr[-3000:]
    got = wait._run_probe(proj, "from p.dsp import V", "V(k=0)", "destroy",
                          "get_k")  # fmt: skip
    assert got == "7 RuntimeError waited", got


class TestAFragmentWrittenBeforeTheFix:
    """What an older jm left on disk: the parent's teardown under the view's
    name. Taken from a view that declares nothing, whose render is that."""

    @staticmethod
    def _old(tmp_path: Path, view: str) -> Path:
        root = _project(tmp_path, "", {k: _OWN[k] for k in ("Plain", view)})
        path = root / f"native/src/mod/mod_ext_{view.lower()}.c"
        new = path.read_text(encoding="utf-8")
        plain = _frag(root, "Plain").replace("Plain", view)
        old = _extract_c_function_bodies(plain)
        for fn, body in _extract_c_function_bodies(new).items():
            if fn in (f"{view}_destroy", f"{view}_exit", f"{view}_dealloc"):
                new = new.replace(body, old[fn], 1)
        new = re.sub(
            rf"^.*(\*{PARK_FIELD};|jm_inflight_t {_inflight.FIELD};).*\n",
            "",
            new,
            flags=re.M,
        )
        path.write_text(new, encoding="utf-8")
        return root

    @pytest.mark.parametrize("view", ["Cap", "Bor", "Gil", "Both"])
    def test_status_fails_and_apply_repairs(self, tmp_path, view) -> None:
        root = self._old(tmp_path, view)
        r = run_cli("status", "--check", cwd=root)
        said = r.stdout + r.stderr
        assert r.returncode == 1, said
        assert f"mod_ext_{view.lower()}.c: destroy" in said, said
        _jm(root, "apply")
        assert _shape(_frag(root, view), view) == _OWN[view][1:]
        _jm(root, "status", "--check")

    def test_an_edited_teardown_is_kept_and_still_fails(
        self, tmp_path
    ) -> None:
        root = self._old(tmp_path, "Cap")
        path = root / "native/src/mod/mod_ext_cap.c"
        text = path.read_text(encoding="utf-8")
        body = _extract_c_function_bodies(text)["Cap_destroy"]
        at = body.rindex("    Py_RETURN_NONE;")
        mine = body[:at] + "    my_log();\n" + body[at:]
        path.write_text(text.replace(body, mine, 1), encoding="utf-8")
        _jm(root, "apply")
        fns = _extract_c_function_bodies(_frag(root, "cap"))
        assert "my_log();" in fns["Cap_destroy"]
        assert lend._PARK in fns["Cap_exit"]
        assert run_cli("status", "--check", cwd=root).returncode == 1
