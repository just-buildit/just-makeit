"""gh-3172: ``stream()``'s default block, its second reader, its hooks.

A composer's default block was fixed at 4096, a constant's name was read as
1024 in silence, and an object's ``stream(0)`` ended at once, so a full
source looked empty.

GATES:

1. ``stream_block_default`` is a number or a C constant's name, on an object
   and on a composer; anything else is refused at load and on the command
   line.
2. Built and run, an object, standalone and in a module: the constant is the
   default, ``block`` 0 is refused, ``stream_flag`` chooses the method,
   ``stream_hooks = false`` removes both hooks, and a pending
   ``KeyboardInterrupt`` ends the loop as itself.
3. Built and run, a composer: a block left out under ``realtime`` lasts
   ``block_seconds``, at most the default and at least one sample; a given
   block wins, also when it equals the default; an error during the pace
   ends the loop as itself.
4. Without the keys, an object's ``stream()`` changes by the check alone.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _config as C
from test_gh2380_composer_compiled import _build as _seams
from test_gh2346_composer_capsule import _cmake, _same_second_as_the_build

_NO_TOOLCHAIN = shutil.which("cmake") is None or default_cc() is None

#: A Python error raised from C that includes no ``Python.h``: the functions
#: are the process's own, looked up when it runs, so that the C tests link
#: without Python. Weak symbols do the same with GNU ld only.
_RAISE = """
#include <dlfcn.h>
#ifndef RTLD_DEFAULT
#define RTLD_DEFAULT ((void *)0)
#endif
static void
jm_test_ctrl_c(void)
{
    int (*ensure)(void);
    void (*release)(int);
    void (*set_none)(void *);
    *(void **)&ensure = dlsym(RTLD_DEFAULT, "PyGILState_Ensure");
    *(void **)&release = dlsym(RTLD_DEFAULT, "PyGILState_Release");
    *(void **)&set_none = dlsym(RTLD_DEFAULT, "PyErr_SetNone");
    int g = ensure();
    set_none(*(void **)dlsym(RTLD_DEFAULT, "PyExc_KeyboardInterrupt"));
    release(g);
}
"""


def _ok(*args: str, cwd: Path) -> str:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout + r.stderr


def _run(proj: Path, code: str) -> dict:
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    return json.loads(r.stdout)


# -- 2. an object --------------------------------------------------------------

OBJ = """[{o}]
arg_type = "float"
return_type = "float"
streamable = "true"
stream_block_default = {block}
stream_flag = {{name = "follow", method = "read_follow"}}
stream_hooks = false
stream_doc = \"\"\"
Read chunks until the source ends.

Each has ``block`` samples, 4 by default; the last may be shorter.

>>> [len(b) for b in {cls}(left=10).stream()]
[4, 4, 2]
\"\"\"
state = [{{name = "left", type = "size_t", default = "10"}}]

[[{o}.methods]]
name = "read"
arg_type = "void"
return_type = "float"
variable_output = true
pass_capacity = true
nogil = true

[[{o}.methods]]
name = "read_follow"
arg_type = "void"
return_type = "float"
variable_output = true
pass_capacity = true
nogil = true
"""

#: A constant by name, and one with the value Python shows.
BLOCK = {
    "tap": '"TAP_BLOCK"',
    "tape": '{constant = "TAP_BLOCK", value = 4}',
}

#: ``read`` gives 1.0 and ``read_follow`` 2.0, until ``left`` runs out; a
#: read of 5 is the one that Ctrl-C meets.
_READ = """    size_t k = 0;
    if (n == 5) {{ jm_test_ctrl_c(); return 0; }}
    while (k < n && k < max_out && state->left > 0) {{
        out[k++] = {v}f;
        state->left--;
    }}
    return k;
"""

_PROBE = """
import inspect, json, sys
sys.path.insert(0, "src")
from p import Tap
from p.io import Tape

def lens(it):
    return [[len(b), float(b[0])] for b in it]

def err(f):
    try:
        f()
    except BaseException as e:
        return [type(e).__name__, str(e)]

out = {}
for cls in (Tap, Tape):
    new = lambda n=10: cls(left=n)
    out[cls.__name__] = {
        "default": lens(new().stream()),
        "iter": lens(iter(new())),
        "given": lens(new().stream(6)),
        "follow": lens(new().stream(6, follow=True)),
        "follow_default": lens(new().stream(follow=True)),
        "zero": err(lambda: new().stream(0)),
        "negative": err(lambda: new().stream(block=-1)),
        "count": err(lambda: new().stream(4, count=1))[0],
        "ctrl_c": err(lambda: lens(new().stream(5)))[0],
        "ctrl_c_follow": err(lambda: lens(new().stream(5, follow=True)))[0],
        "doc": cls.stream.__doc__.splitlines(),
    }
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def tree(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("gh3172")
    _ok("new", "p", "--no-c-prefix", "--object", "seed", cwd=root)
    proj = root / "p"
    _ok("module", "io", cwd=proj)
    for o in ("tap", "tape"):
        (proj / f"objects/{o}.toml").write_text(
            OBJ.format(o=o, cls=o.title(), block=BLOCK[o]), "utf-8"
        )
    mod = proj / "modules/io.toml"
    text = mod.read_text("utf-8")
    assert text.count("objects = []") == 1, text
    mod.write_text(text.replace("objects = []", 'objects = ["tape"]'), "utf-8")
    _ok("apply", cwd=proj)
    for o in ("tap", "tape"):
        hdr = proj / f"native/inc/p/{o}/{o}_core.h"
        text = hdr.read_text("utf-8")
        eol = text.index("\n", text.rindex("#include")) + 1
        hdr.write_text(
            text[:eol]
            + "#undef TAP_BLOCK\n#define TAP_BLOCK 4\n"
            + text[eol:],
            "utf-8",
        )
    return proj


@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_an_object_built_and_run(tree: Path, tmp_path: Path) -> None:
    proj = tmp_path / "p"
    shutil.copytree(tree, proj)
    for o in ("tap", "tape"):
        core = proj / f"native/src/{o}/{o}_core.c"
        text = core.read_text("utf-8")
        for fn, body in {
            "read": _READ.format(v="1.0"),
            "read_follow": _READ.format(v="2.0"),
            "read_max_out": "    (void)state;\n    return n;\n",
            "read_follow_max_out": "    (void)state;\n    return n;\n",
        }.items():
            pat = re.compile(rf"^({o}_{fn}\([^)]*\))\n\{{.*?^\}}", re.M | re.S)
            text, k = pat.subn(lambda m, b=body: f"{m[1]}\n{{\n{b}}}", text)
            assert k == 1, (fn, text)
        eol = text.index("\n", text.rindex("#include")) + 1
        core.write_text(text[:eol] + _RAISE + text[eol:], "utf-8")
    r = subprocess.run(
        ["make", f"PYTHON={sys.executable}"],
        cwd=proj,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert r.returncode == 0, (r.stdout + r.stderr)[-4000:]
    refused = ["ValueError", "block must be > 0"]
    doc = [
        "stream(block=..., follow=False) -> iterator.",
        "",
        "Read chunks until the source ends.",
        "",
        "Each has ``block`` samples, 4 by default; the last may be shorter.",
        "",
        ">>> [len(b) for b in Tap(left=10).stream()]",
        "[4, 4, 2]",
    ]
    want = {
        "default": [[4, 1.0], [4, 1.0], [2, 1.0]],
        "iter": [[4, 1.0], [4, 1.0], [2, 1.0]],
        "given": [[6, 1.0], [4, 1.0]],
        "follow": [[6, 2.0], [4, 2.0]],
        "follow_default": [[4, 2.0], [4, 2.0], [2, 2.0]],
        "zero": refused,
        "negative": refused,
        "count": "TypeError",
        "ctrl_c": "KeyboardInterrupt",
        "ctrl_c_follow": "KeyboardInterrupt",
        "doc": doc,
    }
    assert _run(proj, _PROBE) == {
        "Tap": want,
        "Tape": want
        | {
            "doc": [
                ln.replace("Tap(", "Tape(").replace("=...", "=4") for ln in doc
            ]
        },
    }


def test_both_stubs(tree: Path) -> None:
    pyi = "".join(
        p.read_text("utf-8") for p in (tree / "src/p").rglob("*.pyi")
    )
    sigs = re.findall(r"def stream\((.*?)\) -> Iterator", pyi, re.S)
    assert sorted(" ".join(s.split()) for s in sigs) == [
        "self, block: int = ..., follow: bool = False,",
        "self, block: int = 4, follow: bool = False,",
    ]
    assert pyi.count("Read chunks until the source ends.\n") == 2
    assert "TAP_BLOCK" not in pyi
    assert "on_block" not in pyi and "Callable" not in pyi


def test_the_tree_is_settled(tree: Path) -> None:
    r = run_cli("status", "--check", cwd=tree)
    assert r.returncode == 0, r.stdout + r.stderr


def test_script_says_what_no_flag_carries(tree: Path) -> None:
    said = _ok("script", cwd=tree)
    assert "--stream-block TAP_BLOCK" in said, said
    assert "--stream-block 4" in said, said
    assert "held to the C constant TAP_BLOCK" in said, said
    for o in ("tap", "tape"):
        for key in ("stream_flag", "stream_hooks", "stream_doc"):
            assert f"NOTE: [{o}] {key} has no CLI flag" in said, said


@pytest.mark.parametrize(
    "method, said",
    [("nothing", "names method 'nothing'"), ("plain", "names method 'plain'")],
)
def test_apply_refuses_a_flag_it_cannot_follow(
    tree: Path, tmp_path: Path, method: str, said: str
) -> None:
    proj = tmp_path / "p"
    shutil.copytree(tree, proj)
    frag = proj / "objects/tap.toml"
    frag.write_text(
        frag.read_text("utf-8").replace(
            'method = "read_follow"', f'method = "{method}"'
        )
        + '\n[[tap.methods]]\nname = "plain"\nreturn_type = "float"\n',
        "utf-8",
    )
    r = run_cli("apply", cwd=proj)
    assert r.returncode != 0 and said in r.stderr, r.stdout + r.stderr


# -- 1. the values -------------------------------------------------------------


@pytest.mark.parametrize(
    "table, said",
    [
        ({"stream_block_default": 512}, ""),
        ({"stream_block_default": "512"}, ""),
        ({"stream_block_default": "BLOCK"}, ""),
        ({"stream_block_default": 0}, "0 is not a positive integer"),
        ({"stream_block_default": "-4"}, "'-4' is not a positive integer"),
        ({"stream_block_default": "4 k"}, "'4 k' is not a positive integer"),
        ({"stream_block_default": True}, "True is not a positive integer"),
        ({"stream_block_default": {"constant": "B", "value": 4}}, ""),
        ({"stream_block_default": {"constant": "B", "value": 0}}, "0 is not"),
        ({"stream_block_default": {"constant": "B"}}, "is not {constant, "),
        (
            {"stream_block_default": {"constant": "a b", "value": 4}},
            "is not {",
        ),
        (
            {"realtime": {"block_seconds": {"constant": "S", "value": 0.1}}},
            "",
        ),
        (
            {"realtime": {"block_seconds": {"value": 0.1}}},
            "is not {constant, ",
        ),
        ({"stream_doc": ["a"]}, "is not a text"),
        ({"stream_flag": {"name": "follow"}}, "stream_flag is {name, method}"),
        (
            {"stream_flag": {"name": "block", "method": "m"}},
            "stream_flag is {name, method}",
        ),
        ({"realtime": {"block_seconds": 0.1}}, ""),
        ({"realtime": {"block_seconds": "SECS"}}, ""),
        ({"realtime": {"block_seconds": 0}}, "0 is not a positive number"),
        ({"realtime": {"stopped": "lib_stopped"}}, ""),
        ({"realtime": {"stopped": "f()"}}, "'f()' is not a C function name"),
        ({"realtime": {"stopped": True}}, "True is not a C function name"),
        ({"realtime": {"block_seconds": "1 s"}}, "'1 s' is not a positive"),
    ],
)
def test_a_value_nothing_could_generate_is_refused(
    table: dict, said: str
) -> None:
    for cfg in ({"o": table}, {"module": {"m": {"composer": table}}}):
        if "realtime" in table and "o" in cfg:
            continue
        got = C._stream_key_errors(cfg)
        assert (len(got) == 1 and said in got[0]) if said else not got, got


@pytest.mark.parametrize(
    "given, ok", [("BLOCK", True), ("64", True), ("0", False), ("x-y", False)]
)
def test_the_command_line_reads_it_alike(
    tmp_path: Path, given: str, ok: bool
) -> None:
    _ok("new", "p", cwd=tmp_path)
    r = run_cli(
        "object", "o", "--arg-type", "void", "--stream-block", given,
        cwd=tmp_path / "p",
    )  # fmt: skip
    assert (r.returncode == 0) == ok, r.stdout + r.stderr
    if not ok:
        assert "is not a positive integer or the name" in r.stderr, r.stderr


# -- 3. a composer -------------------------------------------------------------

_CLOCK = """
void *
pl_clock (double fs, int x)
{
  double *c = malloc (sizeof *c);
  (void) x;
  *c = fs;
  return c;
}
void
pl_pace (void *c, size_t n)
{
  (void) n;
  if (*(double *) c == 77.0)
    jm_test_ctrl_c ();
}
void
pl_clock_free (void *c)
{
  free (c);
}
"""

_CPROBE = """
import json, sys, warnings
sys.path.insert(0, "src")
warnings.simplefilter("ignore")
from studio.playlist.playlist import Mix, Track

def first(*a, **k):
    # A finite spec: its first block is the block's length, or the spec's.
    return len(next(iter(Mix([Track(dur=5000)]).stream(*a, **k))))

def err(f):
    try:
        f()
    except BaseException as e:
        return type(e).__name__

print(json.dumps({
    "default": first(),
    "paced": first(realtime=1000.0),
    "paced_high": first(realtime=1e6),
    "paced_low": first(realtime=1.0),
    "round": first(realtime=30.0),
    "given": first(50, realtime=1000.0),
    "given_default": first(2048, realtime=1000.0),
    "zero": err(lambda: first(0, realtime=1000.0)),
    "negative": err(lambda: first(realtime=-1.0)),
    "ctrl_c": err(lambda: first(realtime=77.0)),
    "compose": len(Mix([Track(dur=5000)]).compose()),
    "doc": Mix.stream.__doc__.splitlines(),
}))
"""


@pytest.mark.skipif(_NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_composer_built_and_run(tmp_path: Path) -> None:
    proj = _seams(tmp_path)
    hdr = next(proj.glob("native/inc/**/playlist/playlist_core.h"))
    text = hdr.read_text("utf-8")
    eol = text.index("\n", text.rindex("#include")) + 1
    hdr.write_text(
        text[:eol] + "#define PL_BLOCK 2048\n#define PL_SECS 0.1\n"
        "void *pl_clock (double fs, int x);\n"
        "void pl_pace (void *c, size_t n);\n"
        "void pl_clock_free (void *c);\n" + text[eol:],
        "utf-8",
    )
    core = proj / "native/src/backing/playlist_core.c"
    core.write_text(core.read_text("utf-8") + _RAISE + _CLOCK, "utf-8")
    cfg = C.load(proj)
    cfg["module"]["playlist"]["composer"] = {
        "stream": True,
        "stream_block_default": {"constant": "PL_BLOCK", "value": 2048},
        "stream_doc": "Play it in chunks.",
        "realtime": {
            "clock_create": "pl_clock",
            "pace": "pl_pace",
            "destroy": "pl_clock_free",
            "block_seconds": {"constant": "PL_SECS", "value": 0.1},
        },
    }
    C.save(proj, cfg)
    _ok("apply", cwd=proj)
    _same_second_as_the_build(proj)
    _cmake(proj, "--build", "build", "--parallel", "4", "--clean-first")
    assert _run(proj, _CPROBE) == {
        "default": 2048,
        "paced": 100,
        "paced_high": 2048,
        "paced_low": 1,
        "round": 3,
        "given": 50,
        "given_default": 2048,
        "zero": "ValueError",
        "negative": "ValueError",
        "ctrl_c": "KeyboardInterrupt",
        "compose": 5000,
        "doc": [
            "stream(block=2048, realtime=0.0) -> iterator",
            "",
            "Play it in chunks.",
        ],
    }

    # A value that is no longer the constant's fails the build.
    text = hdr.read_text("utf-8")
    for old, new, said in (
        ("PL_SECS 0.1", "PL_SECS 0.2", "PL_SECS is not 0.1"),
        ("PL_BLOCK 2048", "PL_BLOCK 4096", "PL_BLOCK is not 2048"),
    ):
        assert text.count(old) == 1
        hdr.write_text(text.replace(old, new), "utf-8")
        _same_second_as_the_build(proj)
        r = subprocess.run(
            ["cmake", "--build", "build", "--clean-first"],
            cwd=proj,
            capture_output=True,
            text=True,
            timeout=600,
        )
        assert r.returncode != 0 and said in r.stdout + r.stderr, r.stdout
