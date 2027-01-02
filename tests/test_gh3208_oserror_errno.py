"""gh-3208: an OSError from C carries errno, the filename and a reason."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit._apply import run as apply_run
from just_makeit._context._diagnostics import method_errno_errors
from just_makeit._new import run as new_run

MANIFEST = """
[sink]
arg_type = "float"
return_type = "float"
no_state = false
create_error = "OSError"
create_error_message = "the sink does not open"
create_errno = true
create_filename = "path"
init_params = [{ name = "path", type = "path" }, { name = "code", type = "int" }]
state = [{ name = "code", type = "int", default = "0" }]

[sink.destroy]
name = "close"
returns = "int"
error = "OSError"
error_errno = true
error_filename = "path"
"""
ERR = 'error = "OSError"\nerror_errno = true\n'


def _method(name: str, more: str) -> str:
    return (
        f'\n[[sink.methods]]\nname = "{name}"\narg_type = "void"\n{more}{ERR}'
    )


METHODS = (
    _method(
        "flush",
        'return_type = "int"\nstatus_return = true\nerror_filename = "path"\n',
    )
    + _method(
        "say",
        'return_type = "int"\nstatus_return = true\n'
        'error_message = "100% is not saved"\n',
    )
    + _method(
        "rows",
        'return_type = "int"\nstatus_return = true\n'
        'status_errors = [{ status = "EDOM", error = "KeyError", '
        'message = "row one" }]\n',
    )
    + _method(
        "tell",
        'return_type = "int"\nerror_negative = true\nnogil = true\n'
        'error_filename = "path"\nwhy_fn = "cap_sink_reason"\n',
    )
    + _method(
        "mark",
        'return_type = "size_t"\nerror_sentinel = "SIZE_MAX"\n'
        'why_fn = "cap_sink_reason"\nerror_message = "no mark"\n'
        'params = [{ name = "buf", type = "uint8_t[]", out = true }]\n',
    )
    + _method(
        "put",
        'return_type = "size_t"\nshort_count = true\nnogil = true\n'
        'error_filename = "path"\n'
        'params = [{ name = "x", type = "float[]" }]\n',
    )
)

SCRIPT = """
import errno, os
import numpy as np
from {home} import Sink


def fails(call, kind, number, text, filename=None):
    try:
        got = call()
    except Exception as e:
        assert type(e) is kind, repr(e)
        if kind is not KeyError:
            assert e.errno == number and e.filename == filename, vars(e)
            assert (e.strerror or e.args[0]) == text, (e.strerror, e.args)
        else:
            assert e.args[0] == text, e.args
    else:
        raise AssertionError("returned %r" % (got,))


full = os.strerror(errno.ENOSPC)
gone = os.strerror(errno.ENOENT)

# The constructor: the subclass, the number, the name.
fails(lambda: Sink("no/such", -errno.ENOENT), FileNotFoundError, errno.ENOENT,
      "the sink does not open: " + gone, "no/such")
# A failure that set no errno is raised as it was before the key.
fails(lambda: Sink("x", -1000), OSError, None, "the sink does not open")
os.environ["LC_ALL"] = "C"
# A name that is not text, which Windows has no way to hold.
name = "b.iq" if os.name == "nt" else os.fsdecode(b"caf\\xff")
fails(lambda: Sink(name, -errno.ENOENT), FileNotFoundError, errno.ENOENT,
      "the sink does not open: " + gone, name)

buf = np.zeros(4, np.uint8)
s = Sink("a.iq", errno.ENOSPC)
fails(s.flush, OSError, errno.ENOSPC, full, "a.iq")
fails(s.say, OSError, errno.ENOSPC, "100% is not saved: " + full)
fails(s.rows, OSError, errno.ENOSPC, full)
fails(s.tell, OSError, errno.ENOSPC, "holds 9 samples: " + full, "a.iq")
fails(lambda: s.mark(buf), OSError, errno.ENOSPC, "holds 9 samples: " + full)
x = np.ones(1000, np.float32)
fails(lambda: s.put(x), OSError, errno.ENOSPC,
      "put failed: took 512 of 1000: " + full, "a.iq")
assert s.put(x[:512]) == 512
fails(s.close, OSError, errno.ENOSPC, full, "a.iq")
s.close()  # it is closed: nothing to raise twice

# __exit__ raises what close() does.
def block():
    with Sink("b.iq", errno.EACCES):
        pass
fails(block, PermissionError, errno.EACCES, os.strerror(errno.EACCES), "b.iq")

# errno left at 0: today's errors, and why_fn's sentence stands alone.
s = Sink("c.iq", 1000)
fails(s.flush, OSError, None, "flush failed (rc=1000)")
fails(s.say, OSError, None, "100% is not saved (rc=1000)")
fails(s.tell, OSError, None, "holds 9 samples")
# A declared row goes first, errno or not.
fails(Sink("c.iq", errno.EDOM).rows, KeyError, None, "row one")
# No reason given: what the site says stands in for it.
s = Sink("d.iq", errno.EBADF)
fails(lambda: s.mark(buf), OSError, errno.EBADF, "no mark: " + os.strerror(errno.EBADF))
# Success raises nothing, and an old errno is not read.
s = Sink("e.iq", 0)
assert s.flush() is None and s.tell() == 0
print("ok")
"""

#: One failure for every kernel: `code` is its status, and its errno below
#: 1000. A create() fails on a negative one.
FAIL = """\
static int
fail_(int code)
{
    if (code < 1000)
        errno = code;
    return code;
}

"""


@pytest.fixture(scope="module", params=["cap", "cap.m"])
def project(request, tmp_path_factory):
    """One object by itself, and the same one in a module: two renders."""
    root = tmp_path_factory.mktemp("gh3208") / "cap"
    new_run("cap", root)
    toml = root / "just-makeit.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + (
            '\n[module.m]\nobjects = ["sink"]\n'
            if request.param != "cap"
            else ""
        )
        + MANIFEST
        + METHODS,
        encoding="utf-8",
    )
    apply_run(root)
    return root, request.param


def _fill(root: Path) -> None:
    """Give every scaffolded body its failure."""
    header = next(root.glob("native/inc/**/sink_core.h"))
    text = header.read_text(encoding="utf-8")
    at = text.rindex("#ifdef __cplusplus")
    header.write_text(
        text[:at]
        + "const char *cap_sink_reason(const cap_sink_state_t *state);\n\n"
        + text[at:],
        encoding="utf-8",
    )
    core = root / "native" / "src" / "sink" / "sink_core.c"
    text = core.read_text(encoding="utf-8")
    at = text.index("\n", text.rindex("#include")) + 1
    text = text[:at] + "#include <errno.h>\n\n" + FAIL + text[at:]
    for fn, body in {
        "create": "    if (code < 0) {\n        fail_(-code);\n"
        "        return NULL;\n    }\n",
        "destroy": "    int code = state->code;\n    free(state);\n"
        "    return fail_(code);\n",
        "flush": "    return fail_(state->code);\n",
        "say": "    return fail_(state->code);\n",
        "rows": "    return fail_(state->code);\n",
        "tell": "    return -fail_(state->code);\n",
        "mark": "    fail_(state->code);\n    return SIZE_MAX;\n",
        "put": "    if (x_len <= 512)\n        return x_len;\n"
        "    fail_(state->code);\n    return 512;\n",
    }.items():
        pat = re.compile(rf"(\ncap_sink_{fn}\([^;{{]*\)\s*\{{\n)")
        text, n = pat.subn(lambda m, b=body: m.group(1) + b, text)
        assert n == 1, fn
    assert text.count("    obj->code = 0;\n") == 1
    text = text.replace("    obj->code = 0;\n", "    obj->code = code;\n")
    text += (
        "\nconst char *\ncap_sink_reason(const cap_sink_state_t *state)\n{\n"
        '    return state->code == EBADF ? NULL : "holds 9 samples";\n}\n'
    )
    core.write_text(text, encoding="utf-8")


def test_the_built_module_raises_them(project):
    root, home = project
    _fill(root)
    build = subprocess.run(
        ["make", "build"], cwd=root, capture_output=True, text=True
    )
    assert build.returncode == 0, (build.stdout + build.stderr)[-3000:]
    assert "[-W" not in build.stderr, build.stderr[-3000:]
    run = subprocess.run(
        [sys.executable, "-c", SCRIPT.replace("{home}", home)],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    assert run.stdout.strip() == "ok"


def test_both_docs_say_it(project):
    root, _home = project
    (stub,) = (root / "src").rglob("*.pyi")
    texts = [p for p in (root / "native" / "src").rglob("*.c")]
    (glue,) = [
        p
        for p in texts
        if "Sink_flush(SinkObject" in p.read_text(encoding="utf-8")
    ]
    for path in (stub, glue):
        text = re.sub(r'[\s"]+|\\n', " ", path.read_text(encoding="utf-8"))
        text = " ".join(text.split())
        assert text.count("When the C call set ``errno``") >= 8, path
        assert "carries it and the file's name" in text, path


TAIL = """
[module.m]
objects = ["tail"]

[tail]
arg_type = "float"
return_type = "float"
create_error = "OSError"
create_error_message = "no tail"
create_errno = true
create_filename = "path"
create_nogil = true
init_params = [{ name = "path", type = "path" }, { name = "code", type = "int" }]
state = [{ name = "code", type = "int", default = "0" }]

[tail.destroy]
exit = "finish"
returns = "int"

[[tail.methods]]
name = "finish"
arg_type = "void"
return_type = "int"
status_return = true
error = "OSError"
error_errno = true
error_filename = "path"
why_fn = "cap_tail_reason"

[[tail.views]]
class_name = "Plain"
create_fn = "cap_tail_plain"
create_filename = ""
"""

TAIL_SCRIPT = """
import errno
from cap.m import Plain, Tail


def raised(call):
    try:
        call()
    except OSError as e:
        return type(e), e.errno, e.filename, e.strerror
    raise AssertionError("nothing raised")


gone = "no tail: No such file or directory"
assert raised(lambda: Tail("t.iq", -errno.ENOENT)) == (
    FileNotFoundError, errno.ENOENT, "t.iq", gone)
# The view inherits the number and turned the name off.
assert raised(lambda: Plain("t.iq", -errno.ENOENT)) == (
    FileNotFoundError, errno.ENOENT, None, gone)


def block():
    with Tail("t.iq", errno.ENOSPC):
        pass


want = (OSError, errno.ENOSPC, "t.iq",
        "the tail is cut: No space left on device")
assert raised(Tail("t.iq", errno.ENOSPC).finish) == want
assert raised(block) == want
# The teardown inherits the class, the number and the name, and has no
# sentence of its own.
assert raised(Tail("t.iq", errno.ENOSPC).destroy) == (
    OSError, errno.ENOSPC, "t.iq", "No space left on device")


# The body's own exception goes on, and the close's is a note on it.
def both():
    with Tail("t.iq", errno.ENOSPC):
        raise KeyError("mine")


try:
    both()
except KeyError as e:
    notes = getattr(e, "__notes__", None)
    assert notes is None or "the tail is cut: No space" in notes[0], notes
print("ok")
"""


@pytest.fixture(scope="module")
def tail(tmp_path_factory):
    root = tmp_path_factory.mktemp("gh3208t") / "cap"
    new_run("cap", root)
    toml = root / "just-makeit.toml"
    toml.write_text(toml.read_text(encoding="utf-8") + TAIL, encoding="utf-8")
    apply_run(root)
    return root


def _binding(root: Path) -> Path:
    (path,) = [
        p
        for p in (root / "native" / "src").rglob("*.c")
        if "Tail_finish(TailObject" in p.read_text(encoding="utf-8")
    ]
    return path


def test_a_change_reaches_a_kept_binding(tail):
    """`apply` keeps a module's binding, and brings the key to what is its
    own; what it cannot, `status --check` names."""
    toml, frag = tail / "just-makeit.toml", _binding(tail)
    manifest = toml.read_text(encoding="utf-8")
    before = frag.read_text(encoding="utf-8")
    assert run_cli("status", "--check", cwd=tail).returncode == 0
    try:
        off = manifest.replace(
            'create_errno = true\ncreate_filename = "path"\n', ""
        ).replace('create_filename = ""\n', "")
        assert off != manifest
        toml.write_text(off, encoding="utf-8")
        r = run_cli("status", "--check", cwd=tail)
        assert r.returncode != 0 and "errno" in r.stdout + r.stderr
        assert run_cli("apply", cwd=tail).returncode == 0
        at = frag.read_text(encoding="utf-8")
        init = at[at.index("\nTail_init(") : at.index("\nTail_init(") + 2500]
        assert "errno" not in init[: init.index("\n}")]
        toml.write_text(manifest, encoding="utf-8")
        assert run_cli("apply", cwd=tail).returncode == 0
        assert frag.read_text(encoding="utf-8") == before
        assert run_cli("status", "--check", cwd=tail).returncode == 0
    finally:
        toml.write_text(manifest, encoding="utf-8")
        frag.write_text(before, encoding="utf-8")


def test_a_view_a_released_create_and_a_finalizer(tail):
    for h in tail.glob("native/inc/**/tail_core.h"):
        text = h.read_text(encoding="utf-8")
        at = text.rindex("#ifdef __cplusplus")
        h.write_text(
            text[:at]
            + "const char *cap_tail_reason(const cap_tail_state_t *state);\n\n"
            + text[at:],
            encoding="utf-8",
        )
    core = tail / "native" / "src" / "tail" / "tail_core.c"
    text = core.read_text(encoding="utf-8")
    at = text.index("\n", text.rindex("#include")) + 1
    text = text[:at] + "#include <errno.h>\n\n" + FAIL + text[at:]
    make = (
        "    if (code < 0) {\n        fail_(-code);\n        return NULL;\n"
        "    }\n"
    )
    for fn, body in {
        "create": make,
        "plain": make,
        "destroy": "    int code = state->code;\n    free(state);\n"
        "    return fail_(code);\n",
        "finish": "    return fail_(state->code);\n",
    }.items():
        pat = re.compile(rf"(\ncap_tail_{fn}\([^;{{]*\)\s*\{{\n)")
        text, n = pat.subn(lambda m, b=body: m.group(1) + b, text)
        assert n == 1, fn
    assert "    obj->code = 0;\n" in text
    text = text.replace("    obj->code = 0;\n", "    obj->code = code;\n")
    text += (
        "\nconst char *\ncap_tail_reason(const cap_tail_state_t *state)\n{\n"
        '    (void)state;\n    return "the tail is cut";\n}\n'
    )
    core.write_text(text, encoding="utf-8")
    build = subprocess.run(
        ["make", "build"], cwd=tail, capture_output=True, text=True
    )
    assert build.returncode == 0, (build.stdout + build.stderr)[-3000:]
    run = subprocess.run(
        [sys.executable, "-c", TAIL_SCRIPT],
        cwd=tail,
        env={
            **os.environ,
            "LC_ALL": "C",
            "PYTHONPATH": str(tail / "src"),
        },
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    assert run.stdout.strip() == "ok"


def test_script_says_every_key(project, tail):
    root, _home = project
    out = run_cli("script", cwd=root).stdout
    for flag in ("--error-errno", "--error-filename path", "--why-fn"):
        assert flag in out, flag
    assert "create_errno = true has no CLI flag" in out
    assert 'create_filename = "path" has no CLI flag' in out
    assert (
        'create_filename = "" has no CLI flag'
        in run_cli("script", cwd=tail).stdout
    )


OK = {"status_return": True, "error": "OSError", "error_errno": True}


@pytest.mark.parametrize(
    "row, says",
    [
        ({**OK, "error": "ValueError"}, 'needs error = "OSError"'),
        ({**OK, "error": ""}, 'needs error = "OSError"'),
        ({**OK, "status_return": False}, "none is declared"),
        ({**OK, "borrow": True}, "borrow renders another result"),
        ({**OK, "variable_output": True}, "variable_output renders"),
        ({**OK, "why_fn": "f", "why": True}, "two sources"),
        ({**OK, "why_fn": "f(x)"}, "not a C function name"),
        ({"why_fn": "f"}, "none is declared"),
        ({"error_filename": "path"}, "needs error_errno = true"),
    ],
)
def test_what_cannot_be_raised_is_refused(row, says):
    (err,) = method_errno_errors("m", row, [])
    assert says in err


@pytest.mark.parametrize(
    "old, new, says",
    [
        ('init_params = [{ name = "path"', 'init_params = [{ name = "file"',
         "is not a path init param"),
        ('create_error = "OSError"', 'create_error = "ValueError"',
         "create_errno needs create_error"),
        ('create_errno = true\n', "", "create_filename needs create_errno"),
        ('error_filename = "path"', 'error_filename = "other"',
         "'other' is not a path init param"),
        ('returns = "int"', 'returns = "int"\nerror = "KeyError"\n'
         "error_errno = true", "no other exception carries errno"),
    ],
)  # fmt: skip
def test_a_manifest_is_refused_before_anything_is_written(
    tail, tmp_path, old, new, says
):
    toml = tmp_path / "just-makeit.toml"
    text = (tail / "just-makeit.toml").read_text(encoding="utf-8")
    assert old in text
    toml.write_text(text.replace(old, new, 1), encoding="utf-8")
    r = run_cli("apply", cwd=tmp_path)
    assert r.returncode != 0 and says in r.stderr, r.stderr
    assert "Traceback" not in r.stderr
