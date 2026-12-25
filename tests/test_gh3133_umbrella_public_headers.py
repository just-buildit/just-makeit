"""The umbrella header includes every public header (gh-3133).

It listed objects only. A module's functions are public C in the module's own
``<cname>_core.h``, so a caller who included the umbrella could not call them;
and a header jm did not generate could not be added, since `jm apply` removed
an include written by hand.

GATE, through the CLI: the header of a module with functions enters with the
first function and leaves with the last, whichever verb did it; every verb
leaves what `apply` would write (``status --check`` passes); a header shared
with an object is listed once; ``[project] umbrella_include`` is written after
jm's own, and an entry that names no file, or one jm writes, is refused.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from _jmrun import run_cli


def _run(root: Path, *argv: str) -> str:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _function(root: Path, name: str, module: str) -> None:
    _run(
        root, "function", name, "--module", module,
        "--param", "x:double", "--return-type", "double",
    )  # fmt: skip


def _umbrella(root: Path) -> Path:
    return root / "native" / "inc" / "p" / "p.h"


def _includes(root: Path) -> "list[str]":
    text = _umbrella(root).read_text(encoding="utf-8")
    return re.findall(r'^#include "p/(.+)"$', text, re.M)


def _settled(root: Path) -> None:
    """`apply` would change nothing."""
    _run(root, "status", "--check")


def _list(root: Path, value: str) -> None:
    p = root / "just-makeit.toml"
    text = p.read_text(encoding="utf-8")
    assert text.count("[project]\n") == 1
    p.write_text(
        text.replace(
            "[project]\n", f"[project]\numbrella_include = {value}\n"
        ),
        encoding="utf-8",
    )


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    _run(tmp_path, "new", "p")
    root = tmp_path / "p"
    _run(root, "object", "gain")
    _run(root, "module", "dsp.util")
    return root


def test_the_header_follows_the_modules_functions(project: Path) -> None:
    assert _includes(project) == ["gain/gain_core.h"]
    _function(project, "twice", "dsp.util")
    _function(project, "thrice", "dsp.util")
    both = ["gain/gain_core.h", "dsp_util/dsp_util_core.h"]
    assert _includes(project) == both
    _settled(project)
    # An object added later still goes ahead of the modules' headers.
    _run(project, "object", "zed")
    assert _includes(project) == [both[0], "zed/zed_core.h", both[1]]
    _settled(project)
    _run(
        project,
        "remove",
        "function",
        "twice",
        "--module",
        "dsp.util",
        "--force",
    )
    assert both[1] in _includes(project)
    _settled(project)
    _run(
        project,
        "remove",
        "function",
        "thrice",
        "--module",
        "dsp.util",
        "--force",
    )
    assert _includes(project) == [both[0], "zed/zed_core.h"]
    _settled(project)


def test_the_header_leaves_with_the_module(project: Path) -> None:
    _function(project, "twice", "dsp.util")
    _run(project, "remove", "module", "dsp.util", "--force")
    assert _includes(project) == ["gain/gain_core.h"]
    _settled(project)


def test_apply_adds_it_to_an_older_umbrella(project: Path) -> None:
    _function(project, "twice", "dsp.util")
    want = _umbrella(project).read_text(encoding="utf-8")
    line = '#include "p/dsp_util/dsp_util_core.h"\n\n'
    assert line in want
    _umbrella(project).write_text(want.replace(line, ""), encoding="utf-8")
    assert run_cli("status", "--check", cwd=project).returncode == 1
    _run(project, "apply")
    assert _umbrella(project).read_text(encoding="utf-8") == want


def test_a_header_shared_with_an_object_is_listed_once(project: Path) -> None:
    _run(project, "module", "agc")
    _run(project, "object", "agc", "--module", "agc")
    _function(project, "level", "agc")
    assert _includes(project) == ["gain/gain_core.h", "agc/agc_core.h"]
    _settled(project)
    _run(project, "remove", "function", "level", "--module", "agc", "--force")
    assert _includes(project) == ["gain/gain_core.h", "agc/agc_core.h"]
    _settled(project)


def test_listed_headers_follow_jms_own(project: Path) -> None:
    extra = project / "native" / "inc" / "p" / "extra"
    extra.mkdir()
    for n in ("b", "a"):
        (extra / f"{n}.h").write_text(
            f"#ifndef {n.upper()}_H\n#define {n.upper()}_H\n#endif\n",
            encoding="utf-8",
        )
    _list(project, '["extra/b.h", "extra/a.h"]')
    _run(project, "apply")
    mine = ["extra/b.h", "extra/a.h"]
    assert _includes(project) == ["gain/gain_core.h", *mine]
    _settled(project)
    _function(project, "twice", "dsp.util")
    _run(project, "object", "zed")
    assert _includes(project) == [
        "gain/gain_core.h",
        "zed/zed_core.h",
        "dsp_util/dsp_util_core.h",
        *mine,
    ]
    _settled(project)
    _run(project, "remove", "object", "zed", "--force")
    assert _includes(project)[-2:] == mine
    _settled(project)


@pytest.mark.parametrize(
    ("value", "says"),
    [
        ('["extra/no.h"]', "there is no native/inc/p/extra/no.h"),
        ('["gain/gain_core.h"]', "jm already includes 'gain/gain_core.h'"),
        ('["../x.h"]', "is not a header path"),
        ('["/x.h"]', "is not a header path"),
        ('["clib_common.h", "clib_common.h"]', "twice"),
        ('"x.h"', "must be a list"),
    ],
)
def test_an_entry_that_cannot_be_included_is_refused(
    project: Path, value: str, says: str
) -> None:
    before = _umbrella(project).read_text(encoding="utf-8")
    _list(project, value)
    for verb in (("apply",), ("status",)):
        r = run_cli(*verb, cwd=project)
        assert r.returncode == 1, (verb, r.stdout)
        assert says in r.stderr, (verb, r.stderr)
        assert "Traceback" not in r.stderr
    assert _umbrella(project).read_text(encoding="utf-8") == before


@pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler")
def test_a_caller_of_the_umbrella_reaches_the_function(project: Path) -> None:
    _function(project, "twice", "dsp.util")
    src = project / "use.c"
    src.write_text(
        '#include "p/p.h"\ndouble (*f) (double) = p_twice;\n', encoding="utf-8"
    )
    r = subprocess.run(
        ["cc", "-std=c99", "-fsyntax-only", "-Inative/inc", "use.c"],
        cwd=project,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
