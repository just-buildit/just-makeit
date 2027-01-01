"""gh-3206: a failed close in ``__exit__`` keeps the body's exception.

One project, compiled once, with the three routes a fallible ``__exit__`` is
rendered by: the destructor, a destructor that waits for a GIL-free call, and
an ``exit`` finalizer whose failure is a ``status_errors`` row.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from just_makeit._apply import run as apply_run
from just_makeit._module import run as module_run
from just_makeit._new import run as new_run
from just_makeit._object import run as object_run

CLOSE = """
[{obj}.destroy]
name = "close"
returns = "int"
error = "OSError"
error_message = "the close failed"
"""
NOGIL = """
[[waits.methods]]
name = "work"
arg_type = "void"
return_type = "void"
nogil = true
"""
FINAL = """
[fin.destroy]
exit = "finish"

[[fin.methods]]
name = "finish"
arg_type = "void"
return_type = "int"
status_return = true
error = "RuntimeError"
error_message = "the finish failed"

[[fin.methods.status_errors]]
status = "SEEK_END"
error = "OSError"
message = "the disk is full"
"""

SCRIPT = """
import sys
from cap import Fin, Plain, Waits

NOTES = sys.version_info >= (3, 11)


def outcome(make, first):
    try:
        with make():
            if first is not None:
                raise first
    except BaseException as e:
        return e
    return None


rows = [
    (lambda rc: lambda: Plain(rc), 1, OSError, "the close failed"),
    (lambda rc: lambda: Waits(rc), 1, OSError, "the close failed"),
    (lambda rc: lambda: Fin(rc), 2, OSError, "the disk is full"),
    (lambda rc: lambda: Fin(rc), 9, RuntimeError, "the finish failed (rc=9)"),
]
for make, rc, kind, text in rows:
    # Nothing under way: the failed close raises (gh-541).
    e = outcome(make(rc), None)
    assert type(e) is kind and str(e) == text, repr(e)
    # The body raised: that very object goes on, and carries the other.
    for first in (KeyError("first"), KeyboardInterrupt()):
        e = outcome(make(rc), first)
        assert e is first, repr(e)
        want = ["closing it also failed: %s: %s" % (kind.__name__, text)]
        assert getattr(e, "__notes__", []) == (want if NOTES else []), e
    # A close that works adds nothing.
    first = KeyError("first")
    assert outcome(make(0), first) is first
    assert not hasattr(first, "__notes__")
    assert outcome(make(0), None) is None

# The body's exception is no reason to leave the object open.
p = Plain(1)
try:
    with p:
        raise KeyError("first")
except KeyError:
    pass
assert p.close() is None, "the object was left open"

# Called by hand, as contextlib and test doubles do.
for args in ((), (None, None, None)):
    try:
        Plain(1).__exit__(*args)
    except OSError:
        pass
    else:
        raise AssertionError("no raise for %r" % (args,))
print("ok")
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = tmp_path_factory.mktemp("gh3206") / "cap"
    new_run("cap", root)
    for obj, extra in (
        ("plain", CLOSE.format(obj="plain")),
        ("waits", CLOSE.format(obj="waits") + NOGIL),
        ("fin", FINAL),
    ):
        object_run(root, obj, None, [("fail", "int", "0")])
        toml = root / "just-makeit.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8") + extra, encoding="utf-8"
        )
    apply_run(root)
    return root


def _core(root, obj, old, new):
    path = root / "native" / "src" / obj / f"{obj}_core.c"
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, text
    path.write_text(text.replace(old, new), encoding="utf-8")


def test_the_first_exception_goes_on(project):
    for obj in ("plain", "waits"):
        _core(
            project,
            obj,
            "    free(state);\n    return 0;",
            "    int rc = state->fail;\n    free(state);\n    return rc;",
        )
    _core(
        project,
        "fin",
        "    (void)state;\n    return (int)0;",
        "    return state->fail;",
    )
    build = subprocess.run(
        ["make", "build"], cwd=project, capture_output=True, text=True
    )
    assert build.returncode == 0, build.stderr[-3000:]
    assert "[-W" not in build.stderr, build.stderr[-3000:]
    run = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=project,
        env={**os.environ, "PYTHONPATH": str(project / "src")},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    assert run.stdout.strip() == "ok"


def test_both_docs_say_which_exception_wins(project):
    for path in (
        project / "src" / "cap" / "plain.pyi",
        project / "native" / "src" / "plain" / "plain_ext.c",
    ):
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert "If the body raised and closing fails too" in text, path


def test_apply_updates_a_kept_module_fragment(tmp_path):
    root = tmp_path / "old"
    new_run("old", root)
    module_run(root, "io")
    object_run(root, "sink", "io", [("fail", "int", "0")])
    toml = root / "just-makeit.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8") + CLOSE.format(obj="sink"),
        encoding="utf-8",
    )
    apply_run(root)
    frag = root / "native" / "src" / "io" / "io_ext_sink.c"
    now = frag.read_text(encoding="utf-8")
    # The body jm wrote before gh-3206: it raised, whatever was under way.
    label = now.index("_jm_close_failed:\n")
    end = now.index("\n}\n", label)
    before = now[:label] + now[end + 1 :]
    before = before.replace("goto _jm_close_failed;", "return NULL;")
    frag.write_text(before, encoding="utf-8")
    apply_run(root)
    assert frag.read_text(encoding="utf-8") == now


def test_an_interrupted_wait_still_raises(project):
    """A Ctrl-C while ``__exit__`` waits for a running call did not close the
    object, so that path raises: a note on the body's exception would say
    that the close failed when it never ran."""
    text = (project / "native" / "src" / "waits" / "waits_ext.c").read_text(
        encoding="utf-8"
    )
    body = text[text.index("\nWaits_exit(") :]
    wait, test, _ = body.partition("if (rc != 0)")
    assert test and "jm_inflight_wait" in wait
    assert "return NULL;" in wait and "goto" not in wait
