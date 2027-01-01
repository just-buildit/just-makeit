"""gh-3207: a returned count below the array input's length raises."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from just_makeit._apply import run as apply_run
from just_makeit._config import load
from just_makeit._context._diagnostics import method_short_count_errors
from just_makeit._docsync import _refusal_values
from just_makeit._new import run as new_run
from just_makeit._object import run as object_run
from just_makeit._report import Refusal

METHODS = """
[[sink.methods]]
name = "put"
arg_type = "float[]"
return_type = "size_t"
short_count = true
error = "OSError"

[[sink.methods]]
name = "free_put"
arg_type = "void"
return_type = "size_t"
short_count = true
nogil = true
error = "OSError"
error_message = "100% of it was wanted"
params = [{ name = "data", type = "uint8_t[]" }, { name = "gain", type = "int" }]

[[sink.methods]]
name = "why_put"
arg_type = "float[]"
return_type = "size_t"
short_count = true
why = true
error = "OSError"

[[sink.methods]]
name = "pairs"
arg_type = "void"
return_type = "size_t"
short_count = true
params = [{ name = "iq", type = "float[]", elements_per_sample = 2 }]
"""

SCRIPT = """
import numpy as np
from cap import Sink


def fails(call, kind, text):
    try:
        got = call()
    except Exception as e:
        assert type(e) is kind and str(e) == text, repr(e)
    else:
        raise AssertionError("returned %r" % (got,))


f = np.ones(1000, np.float32)
b = np.ones(1000, np.uint8)
s = Sink(512)
fails(lambda: s.put(f), OSError, "put failed: took 512 of 1000")
fails(lambda: s.free_put(b, 1), OSError,
      "100% of it was wanted: took 512 of 1000")
fails(lambda: s.why_put(f), OSError, "the disk is full")
fails(lambda: s.pairs(np.ones(2000, np.float32)), ValueError,
      "pairs failed: took 512 of 1000")
# All of it, and nothing at all, are not failures.
assert s.put(f[:512]) == 512 and s.put(f[:0]) == 0
assert s.free_put(b[:512], 1) == 512 and s.why_put(f[:512]) == 512
assert s.pairs(f) == 500

# What the kernel itself raised is the outcome, whatever it counted.
s = Sink(-1)
fails(lambda: s.put(f), KeyError, "'from C'")
s = Sink(0)
fails(lambda: s.why_put(f), OSError, "why_put failed: took 0 of 1000")
print("ok")
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = tmp_path_factory.mktemp("gh3207") / "cap"
    new_run("cap", root)
    object_run(root, "sink", None, [("room", "int", "0")])
    toml = root / "just-makeit.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8") + METHODS, encoding="utf-8"
    )
    apply_run(root)
    return root


def test_a_scaffold_takes_all_of_it(project):
    """jm's own body must not be a failure: every generated call would raise."""
    core = (project / "native" / "src" / "sink" / "sink_core.c").read_text(
        encoding="utf-8"
    )
    assert core.count("return x_len;") == 2
    assert "return data_len;" in core and "return iq_len;" in core


def test_a_short_count_raises(project):
    core = project / "native" / "src" / "sink" / "sink_core.c"
    text = core.read_text(encoding="utf-8")
    take = "return (size_t)state->room < {0} ? (size_t)state->room : {0};"
    for n in ("x_len", "data_len", "iq_len"):
        text = text.replace(f"return {n};", take.format(n))
    # why_put() gives its reason, when it has one.
    head, why, rest = text.partition("cap_sink_why_put(")
    assert why
    rest = rest.replace(
        "    return ",
        '    if (why && state->room > 0) *why = "the disk is full";\n    return ',
        1,
    )
    core.write_text(head + why + rest, encoding="utf-8")
    # A kernel that raises by itself, done in the binding: the C library's
    # own test links no Python.
    ext = project / "native" / "src" / "sink" / "sink_ext.c"
    text = ext.read_text(encoding="utf-8")
    call = "size_t y = cap_sink_put(self->handle, x, x_len);\n"
    assert text.count(call) == 1
    text = text.replace(
        call,
        call + "    if (cap_sink_get_room(self->handle) < 0) {\n"
        "        y = 0;\n"
        '        PyErr_SetString(PyExc_KeyError, "from C");\n'
        "    }\n",
    )
    ext.write_text(text, encoding="utf-8")
    build = subprocess.run(
        ["make", "build"], cwd=project, capture_output=True, text=True
    )
    assert build.returncode == 0, (build.stdout + build.stderr)[-3000:]
    run = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=project,
        env={**os.environ, "PYTHONPATH": str(project / "src")},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    assert run.stdout.strip() == "ok"


def test_both_docs_list_it(project):
    for path in (
        project / "src" / "cap" / "sink.pyi",
        project / "native" / "src" / "sink" / "sink_ext.c",
    ):
        text = re.sub(r'[\s"]+|\\\\n', " ", path.read_text(encoding="utf-8"))
        text = " ".join(text.split())
        assert "fewer elements than `data` holds" in text, path
        assert "``put failed: took N of M``" in text, path


OK = {"short_count": True, "arg_type": "float[]", "return_type": "size_t"}


@pytest.mark.parametrize(
    "change, says",
    [
        ({"return_type": "int64_t"}, "returns 'int64_t'"),
        ({"arg_type": "void"}, "exactly one array input"),
        (
            {"params": [{"name": "y", "type": "float[]"}]},
            "exactly one array input",
        ),
        ({"status_return": True}, "but status_return"),
        ({"error_sentinel": "SIZE_MAX"}, "but error_sentinel"),
        ({"error_negative": True}, "but error_negative"),
        ({"variable_output": True}, "but variable_output"),
        ({"manual_stub": True}, "but manual_stub"),
    ],
)
def test_what_it_cannot_read_is_refused(change, says):
    (err,) = method_short_count_errors("m", {**OK, **change}, [])
    assert says in err


def test_an_output_array_is_not_the_input():
    out = {"name": "o", "type": "float[]", "out": True}
    assert method_short_count_errors("m", {**OK, "params": [out]}, []) == []


def test_the_manifest_is_refused_at_load(tmp_path):
    root = tmp_path / "bad"
    new_run("bad", root)
    object_run(root, "sink", None, [("room", "int", "0")])
    toml = root / "just-makeit.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + '[[sink.methods]]\nname = "put"\narg_type = "void"\n'
        'return_type = "size_t"\nshort_count = true\n',
        encoding="utf-8",
    )
    with pytest.raises(Refusal, match="exactly one array input"):
        load(Path(root))


def test_a_binding_without_the_test_is_seen():
    assert _refusal_values("if (y < x_len)\n{") == {"<x_len"}
    assert _refusal_values("if ( _y < data_len ) {") == {"<data_len"}
