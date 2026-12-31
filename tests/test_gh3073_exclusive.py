"""gh-3073: ``exclusive = true`` refuses a second concurrent ``nogil`` call.

``nogil`` releases the GIL around a kernel, and gh-2272 counts the released
call so a teardown waits for it -- but nothing kept two calls apart. Two
threads on one object then ran a stateful kernel (a filter's delay line, an
FFT plan's scratch) at once: corrupt state and no error, where before
``nogil`` the GIL had serialized them. doppler found it adding ``nogil`` to
its FFT, FFT2D and RateConverter methods (doppler-dsp/doppler#3746).

``exclusive = true`` on the object (``jm object --exclusive``) makes the
second call raise ``RuntimeError`` without entering the kernel. The check is
`_inflight.busy`, read right before the region counts the call in, with the
GIL held on both, so no other call can slip between them.

The gates, cheapest first:

1. one spelling: `busy`'s render is what `_docsync` recognises
   (`BUSY_BLOCK_RE`), so a fragment carrying jm's form is never reported;
2. every released region of every method shape on an exclusive object is
   preceded by the refusal, and none is without the key;
3. ``apply`` renders a module object's fresh fragment with it -- the replay
   names each object key, and an unnamed one is silently absent (it was,
   while this was written) -- and reports a kept fragment lacking it as a
   GUARD that fails ``status --check``;
4. ``jm script`` round-trips the key;
5. compiled: while one call is held inside the kernel, a second raises
   naming the class and never enters; once the first returns, a call runs.
   Without the key, the second call enters -- the control that shows the
   probe can see an overlap.
"""

# gh-1591: this file's hand-written C spells jm's bare derived names, so its
# projects opt out of the prefix `jm new` now defaults to.

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest
from _jmrun import run_cli, script_round_trip
from test_gh2259_batch_method_faces import SHAPES
from test_gh2272_teardown_waits_for_nogil import (
    _HELPER,
    _NO_TOOLCHAIN,
    _PRELUDE,
    _PROBE_HEAD,
    _RUNNING,
    _SLEEP,
)

SRC = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(SRC))

from just_makeit import _config as C  # noqa: E402
from just_makeit import _docsync  # noqa: E402
from just_makeit import _inflight  # noqa: E402

_ENTER = "jm_inflight_enter(&self->_jm_inflight);"


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout + r.stderr


def _guarded(c: str) -> "tuple[int, int]":
    """``(regions, regions preceded by the busy refusal)`` in binding *c*.

    Read on the comment-and-string-masked text, as `_docsync` reads a
    fragment; the shared helper's own definition is not a region.
    """
    code = _docsync._code_mask(_HELPER.sub("", c))
    regions = code.count(_ENTER)
    pre = re.compile(
        _inflight.BUSY_BLOCK_RE.pattern + r"\s*" + re.escape(_ENTER)
    )
    return regions, len(pre.findall(code))


# -- 1. one spelling ---------------------------------------------------------


def test_the_render_is_what_docsync_recognises():
    block = _inflight.busy("self", "W", "Py_DECREF(a);")
    masked = _docsync._code_mask(block)
    assert _inflight.BUSY_BLOCK_RE.fullmatch(masked.strip()), masked
    assert "W is in use by another thread" in block


# -- 2. every released shape -------------------------------------------------


def _object_ext(root: Path, *flags: str) -> str:
    _ok("new", "mp", "--no-c-prefix", cwd=root)
    proj = root / "mp"
    _ok("object", "o", *flags, "--state", "k:double:0.0", cwd=proj)
    for name, mflags in SHAPES.items():
        _ok("method", "o", name, *mflags, "--nogil", cwd=proj)
    return (proj / "native/src/o/o_ext.c").read_text(encoding="utf-8")


def test_every_released_shape_refuses_a_second_call(tmp_path):
    regions, guarded = _guarded(_object_ext(tmp_path, "--exclusive"))
    assert regions >= len(SHAPES) - 1, regions
    assert guarded == regions, (guarded, regions)


def test_without_the_key_nothing_is_refused(tmp_path):
    regions, guarded = _guarded(_object_ext(tmp_path))
    assert regions >= len(SHAPES) - 1, regions
    assert guarded == 0, guarded


# -- 3. apply: a module object's fragment ------------------------------------


def _module_project(root: Path) -> Path:
    _ok("new", "p", "--no-c-prefix", cwd=root)
    proj = root / "p"
    _ok("module", "dsp", cwd=proj)
    _ok("object", "m", "--module", "dsp", "--state", "k:int:0", cwd=proj)
    _ok("method", "m", "work", "--return-type", "int", "--nogil", cwd=proj)
    frag = proj / "objects" / "m.toml"
    text = frag.read_text(encoding="utf-8")
    assert text.count("[m]\n") == 1, text
    frag.write_text(
        text.replace("[m]\n", "[m]\nexclusive = true\n"), encoding="utf-8"
    )
    return proj


def test_apply_renders_a_fresh_module_fragment_with_it(tmp_path):
    proj = _module_project(tmp_path)
    frag = proj / "native/src/dsp/dsp_ext_m.c"
    frag.unlink()
    _ok("apply", cwd=proj)
    regions, guarded = _guarded(frag.read_text(encoding="utf-8"))
    assert regions == guarded == 1, (regions, guarded)
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_kept_fragment_without_it_is_a_guard_finding(tmp_path):
    proj = _module_project(tmp_path)
    out = _ok("apply", cwd=proj)
    assert "does not refuse a second call while one is running" in out
    # One fix, named once: the refusal's raise is not ALSO read as a
    # result shape the manifest declares.
    assert "result shape needs raises" not in out, out
    r = run_cli("status", "--check", cwd=proj)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "nogil-exclusive" in r.stdout, r.stdout


def test_a_fragment_holding_the_gil_is_told_once(tmp_path):
    """A fragment rendered before ``nogil`` holds the GIL, which already
    keeps a second call out: it is told it holds the GIL, not also that it
    does not refuse a call nothing could start."""
    _ok("new", "p", "--no-c-prefix", cwd=tmp_path)
    proj = tmp_path / "p"
    _ok("module", "dsp", cwd=proj)
    _ok("object", "m", "--module", "dsp", "--state", "k:int:0", cwd=proj)
    _ok("method", "m", "work", "--return-type", "int", cwd=proj)
    frag = proj / "objects" / "m.toml"
    text = frag.read_text(encoding="utf-8")
    assert text.count("[m]\n") == 1 and text.count('name = "work"\n') == 1
    frag.write_text(
        text.replace("[m]\n", "[m]\nexclusive = true\n").replace(
            'name = "work"\n', 'name = "work"\nnogil = true\n'
        ),
        encoding="utf-8",
    )
    out = _ok("apply", cwd=proj)
    assert "calls the kernel holding the GIL" in out, out
    assert "does not refuse a second call" not in out, out


# -- 4. jm script ------------------------------------------------------------


def test_script_round_trips_the_key(tmp_path):
    """The whole manifest survives ``jm script``, beside the flags placed
    next to it -- the replay first put the key inside `serializable`'s
    block, and its status rows went missing."""
    _ok("new", "p", "--no-c-prefix", cwd=tmp_path)
    proj = tmp_path / "p"
    _ok(
        "object",
        "w",
        "--exclusive",
        "--serializable",
        "--set-state-status-error",
        "W_BAD:ValueError",
        cwd=proj,
    )
    _ok("object", "v", "--exclusive", cwd=proj)
    orig, replayed = script_round_trip(proj, tmp_path / "replay")
    assert C.is_exclusive(orig, "w") and C.is_exclusive(orig, "v")
    assert orig["w"]["set_state_status_errors"]
    assert orig == replayed


# -- 5. compiled -------------------------------------------------------------

#: A held in the kernel; B called once A is observed inside, on its own
#: thread so an admitted B (the control) holds at its own gate instead of
#: blocking the probe. Then both are let out, and C runs alone. Prints each
#: result and how many calls ever entered.
PROBE = (
    _PROBE_HEAD
    + """
def call(tag):
    try:
        res[tag] = repr(w.work())
    except Exception as e:
        res[tag] = type(e).__name__ + ": " + str(e)
a = threading.Thread(target=call, args=("a",)); a.start()
until(lambda: count("ENTERED") == 1, "A in the kernel")
b = threading.Thread(target=call, args=("b",)); b.start()
until(lambda: "b" in res or count("ENTERED") == 2, "B refused or inside")
for n in (1, 2, 3):
    go(n)
a.join(); b.join()
call("c")
print(res["a"], "|", res["b"], "|", res["c"], "|", count("ENTERED"))
"""
)


@pytest.mark.slow
@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
@pytest.mark.parametrize(
    "variant", ["standalone", "module", "standalone_without_the_key"]
)
def test_a_second_call_is_refused_while_one_runs(tmp_path, variant):
    kfile = tmp_path / "k.c"
    kfile.write_text(
        "int work(void)\n{" + _SLEEP + "    return 7;\n}\n", encoding="utf-8"
    )
    _ok("new", "p", "--no-c-prefix", cwd=tmp_path)
    proj = tmp_path / "p"
    where = []
    if variant == "module":
        _ok("module", "dsp", cwd=proj)
        where = ["--module", "dsp"]
    key = [] if variant.endswith("without_the_key") else ["--exclusive"]
    _ok("object", "w", *where, *key, "--state", "k:int:0", cwd=proj)
    _ok(
        "method",
        "w",
        "work",
        "--return-type",
        "int",
        "--nogil",
        "--impl",
        f"{kfile}::work",
        cwd=proj,
    )
    core = proj / "native" / "src" / "w" / "w_core.c"
    core.write_text(
        _PRELUDE + _RUNNING + core.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    build = subprocess.run(
        ["make", f"PYTHON={sys.executable}"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert build.returncode == 0, build.stderr[-3000:]
    imp = "from p.dsp import W" if variant == "module" else "from p import W"
    script = proj / "probe.py"
    script.write_text(PROBE.format(imp=imp, make="W(k=0)"), encoding="utf-8")
    out = subprocess.run(
        [sys.executable, str(script)],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, (out.returncode, out.stderr[-2000:])
    got = out.stdout.strip()
    if key:
        assert got == (
            "7 | RuntimeError: W is in use by another thread; "
            "use one instance per thread | 7 | 2"
        ), got
    else:
        assert got == "7 | 7 | 7 | 3", got


# -- 6. every render path names the key -------------------------------------

#: The entry points that take the key with a default (for callers outside
#: jm). Inside jm a call that leaves it out renders an exclusive object
#: without its refusal, silently -- the shape of the `apply` replay miss.
_TAKES_IT = ("make_methods_ctx", "render_pack")


def _unnamed(
    tree: ast.AST,
    key: str = "exclusive",
    takes: "tuple[str, ...]" = _TAKES_IT,
) -> "list[int]":
    """Line of each call to a function in *takes* that does not name *key*."""
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if name in takes and not any(k.arg == key for k in node.keywords):
            out.append(node.lineno)
    return out


def _sources() -> "dict[str, ast.AST]":
    """jm's own modules, parsed; `templates/` holds rendered files, not
    jm's code (a ``.py`` there carries ``<<slot>>`` placeholders)."""
    pkg = SRC / "just_makeit"
    return {
        str(p.relative_to(pkg)): ast.parse(p.read_text(encoding="utf-8"))
        for p in sorted(pkg.rglob("*.py"))
        if "templates" not in p.relative_to(pkg).parts
    }


def test_every_call_in_jm_names_the_key():
    trees = _sources()
    missing = {
        rel: lines for rel, tree in trees.items() if (lines := _unnamed(tree))
    }
    calls = sum(
        isinstance(n, ast.Call)
        and getattr(n.func, "attr", getattr(n.func, "id", "")) in _TAKES_IT
        for tree in trees.values()
        for n in ast.walk(tree)
    )
    assert calls >= 8, calls  # armed: it found the calls it guards
    assert not missing, missing


def test_the_gate_sees_a_call_without_it():
    tree = ast.parse("Ctx.make_methods_ctx(a, b, [], csym=s)\n")
    assert _unnamed(tree) == [1]
