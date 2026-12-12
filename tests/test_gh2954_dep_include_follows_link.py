"""gh-2954: the ``#include`` jm wrote for a dependency follows the link line.

A ``depends_on`` entry flipped to ``test_only`` left the core's PUBLIC link
line, and the ``#include`` jm had injected into the public ``_core.h`` stayed:
the header went on naming a library the core no longer linked, and nothing
said so. The standalone scaffold render also wrote the include for an entry
that was ``test_only`` from the start.

jm now tags each line it writes ``/* jm:depends_on <name> */``, removes only
a line tagged exactly so, and reports what it cannot claim (an untagged line
from an earlier jm, or one the author wrote more on) as ``UNLINKED INCLUDE``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _textio

_HAVE_TOOLCHAIN = bool(shutil.which("cmake")) and default_cc() is not None

#: A standalone object and a module object, each depending on ``lo``: the two
#: writers of the scaffold's include, and the two reconciles `apply` runs.
OBJECTS = ("mix", "fir")
TEST_ONLY = [{"name": "lo", "test_only": True}]


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _declare(root: Path, entries: "list | None", *objs: str) -> None:
    cfg = C.load(root)
    for obj in objs or OBJECTS:
        if entries is None:
            cfg[obj].pop("depends_on", None)
        else:
            cfg[obj]["depends_on"] = entries
    C.save(root, cfg)


def _project(tmp_path: Path, *new_args: str, layout: str = "") -> Path:
    """``lo``, a standalone ``mix`` and a module object ``fir``."""
    _jm(tmp_path, "new", "demo", *new_args)
    root = tmp_path / "demo"
    if layout:
        cfg = C.load(root)
        cfg["project"]["layout"] = layout
        C.save(root, cfg)
    _jm(root, "object", "lo")
    _jm(root, "object", "mix")
    _jm(root, "module", "dsp")
    _jm(root, "object", "fir", "--module", "dsp")
    return root


def _header(root: Path, obj: str) -> Path:
    return INC.core_h(root, obj)


def _includes_lo(root: Path, obj: str) -> "list[str]":
    """The lines of *obj*'s public header that include ``lo``'s."""
    inc = f'"{INC.core_include("lo", root)}"'
    return [
        ln
        for ln in _header(root, obj).read_text(encoding="utf-8").splitlines()
        if ln.lstrip().startswith("#") and inc in ln
    ]


def _plain(root: Path) -> str:
    return f'#include "{INC.core_include("lo", root)}"'


def _tagged(root: Path) -> str:
    return f"{_plain(root)} /* jm:depends_on lo */"


def _edit(root: Path, obj: str, old: str, new: str) -> None:
    path = _header(root, obj)
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, text
    _textio.write_text(path, text.replace(old, new))


@pytest.fixture
def declared(tmp_path: Path) -> Path:
    root = _project(tmp_path)
    _declare(root, ["lo"])
    _jm(root, "apply")
    return root


@pytest.mark.parametrize(
    "new_args, layout",
    [((), ""), (("--no-c-prefix",), ""), ((), "nested")],
    ids=["default", "no-c-prefix", "nested"],
)
@pytest.mark.parametrize("after", [TEST_ONLY, None], ids=["flip", "removed"])
def test_the_include_goes_with_the_link(
    tmp_path: Path, new_args: tuple, layout: str, after: "list | None"
) -> None:
    root = _project(tmp_path, *new_args, layout=layout)
    _declare(root, ["lo"])
    _jm(root, "apply")
    for obj in OBJECTS:
        assert _includes_lo(root, obj) == [_tagged(root)], obj
    _declare(root, after)
    _jm(root, "apply")
    for obj in OBJECTS:
        assert _includes_lo(root, obj) == [], obj
    assert _jm(root, "status", "--check")


@pytest.mark.parametrize("after", [TEST_ONLY, None], ids=["flip", "removed"])
def test_the_authors_own_include_stays(
    declared: Path, after: "list | None"
) -> None:
    """Written beside jm's line: jm's goes, the author's does not."""
    for obj in OBJECTS:
        _edit(
            declared,
            obj,
            _tagged(declared),
            f"{_tagged(declared)}\n{_plain(declared)}",
        )
    _declare(declared, after)
    _jm(declared, "apply")
    for obj in OBJECTS:
        assert _includes_lo(declared, obj) == [_plain(declared)], obj


def test_an_include_that_was_there_first_is_the_authors(
    tmp_path: Path,
) -> None:
    """jm adds none beside it, so it has none of its own to take back."""
    root = _project(tmp_path)
    anchor = "#ifdef __cplusplus\nextern"
    for obj in OBJECTS:
        _edit(root, obj, anchor, f"{_plain(root)}\n{anchor}")
    _declare(root, ["lo"])
    _jm(root, "apply")
    _declare(root, TEST_ONLY)
    _jm(root, "apply")
    for obj in OBJECTS:
        assert _includes_lo(root, obj) == [_plain(root)], obj


def test_a_reformatted_line_is_still_jms(declared: Path) -> None:
    """A formatter moves the line up and respaces it; the tag travels."""
    for obj in OBJECTS:
        _edit(declared, obj, _tagged(declared) + "\n", "")
        _edit(
            declared,
            obj,
            "#define ",
            f"#  include   {_plain(declared)[9:]}    "
            "/*  jm:depends_on  lo  */\n#define ",
        )
    _declare(declared, TEST_ONLY)
    _jm(declared, "apply")
    for obj in OBJECTS:
        assert _includes_lo(declared, obj) == [], obj


def test_a_line_inside_a_comment_is_not_an_include(declared: Path) -> None:
    """The tag's own ``*/`` closes the comment around a retired line."""
    quoted = f"/* retired:\n{_tagged(declared)}"
    for obj in OBJECTS:
        _edit(declared, obj, _tagged(declared), quoted)
    _declare(declared, TEST_ONLY)
    before = {o: _header(declared, o).read_bytes() for o in OBJECTS}
    _jm(declared, "apply")
    assert {o: _header(declared, o).read_bytes() for o in OBJECTS} == before


EDITED = {
    "other-path": '#include "{pkg}/mix/mix_other.h" /* jm:depends_on lo */',
    "another-dep": '#include "{pkg}/wr/wr_core.h" /* jm:depends_on lo */',
    "angle-brackets": "#include <{path}> /* jm:depends_on lo */",
    "flat-spelling": '#include "lo/lo_core.h" /* jm:depends_on lo */',
    # gh-2983: jm's own include and tag, with the author's note after them.
    "annotated": '#include "{path}" /* jm:depends_on lo */ // mine',
}


@pytest.mark.parametrize("edited", EDITED.values(), ids=EDITED)
@pytest.mark.parametrize("after", [TEST_ONLY, None], ids=["flip", "removed"])
def test_an_edited_tagged_line_is_not_jms(
    declared: Path, edited: str, after: "list | None"
) -> None:
    """The tag alone proves nothing: the path and the quotes are jm's too."""
    line = edited.format(
        pkg=C.load(declared)["project"]["name"],
        path=INC.core_include("lo", declared),
    )
    for obj in OBJECTS:
        _edit(declared, obj, _tagged(declared), line)
    _declare(declared, after)
    _jm(declared, "apply")
    for obj in OBJECTS:
        text = _header(declared, obj).read_text(encoding="utf-8")
        assert text.splitlines().count(line) == 1, text
    out = _jm(declared, "status", "--check")
    assert "UNLINKED INCLUDE (2)" in out, out
    why = (
        "'lo' is test_only or no longer declared"
        if line.endswith("// mine")
        else "not the include jm writes for it"
    )
    assert why in out, out


@pytest.mark.parametrize("after", [TEST_ONLY, None], ids=["flip", "removed"])
def test_a_crlf_header_loses_jms_line_too(
    declared: Path, after: "list | None"
) -> None:
    """gh-2983: a CRLF checkout, as Windows autocrlf leaves one. jm reads
    the header with universal newlines, so the tag still ends its line."""
    for obj in OBJECTS:
        path = _header(declared, obj)
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        assert path.read_bytes().count(b"jm:depends_on lo */\r\n") == 1
    _declare(declared, after)
    _jm(declared, "apply")
    for obj in OBJECTS:
        assert _includes_lo(declared, obj) == [], obj
    assert "UNLINKED" not in _jm(declared, "status", "--check")


def test_an_edited_line_is_reported_while_the_dependency_ships(
    declared: Path,
) -> None:
    line = f"#include <{INC.core_include('lo', declared)}>"
    for obj in OBJECTS:
        _edit(
            declared, obj, _tagged(declared), f"{line} /* jm:depends_on lo */"
        )
    _jm(declared, "apply")
    out = _jm(declared, "status", "--check")
    assert "UNLINKED INCLUDE (2)" in out, out


def test_a_line_jm_moved_to_a_nested_layout_is_still_jms(
    tmp_path: Path,
) -> None:
    """The header moves under the module's package, the line with it."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "dsp")
    _jm(root, "object", "lo", "--module", "dsp")
    _jm(root, "object", "mix")
    _declare(root, ["lo"], "mix")
    _jm(root, "apply")
    before = INC.core_include("lo", root)
    cfg = C.load(root)
    cfg["project"]["layout"] = "nested"
    C.save(root, cfg)
    _jm(root, "apply")
    assert INC.core_include("lo", root) != before
    assert _includes_lo(root, "mix") == [_tagged(root)]
    assert "UNLINKED" not in _jm(root, "status")
    _declare(root, TEST_ONLY, "mix")
    _jm(root, "apply")
    assert _includes_lo(root, "mix") == []


def test_a_layout_declared_but_not_applied_reports_until_apply(
    tmp_path: Path,
) -> None:
    """The dependency's header is spelled by the layout the manifest
    declares, and the line still has the old one until `apply` moves both:
    `status` reports it meanwhile, and not afterwards."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "dsp")
    _jm(root, "object", "lo", "--module", "dsp")
    _jm(root, "object", "mix")
    _declare(root, ["lo"], "mix")
    _jm(root, "apply")
    written = _tagged(root)
    cfg = C.load(root)
    cfg["project"]["layout"] = "nested"
    C.save(root, cfg)
    out = run_cli("status", cwd=root).stdout
    assert "UNLINKED INCLUDE (1)" in out, out
    assert "tagged 'lo', but not the include jm writes for it" in out, out
    assert written in _header(root, "mix").read_text(encoding="utf-8")
    _jm(root, "apply")
    assert "UNLINKED" not in _jm(root, "status")


def test_a_line_written_flat_and_upgraded_is_still_jms(
    tmp_path: Path,
) -> None:
    """A schema-7 project's include, respelled by `upgrade` under <pkg>/."""
    with mock.patch.object(C, "CURRENT_SCHEMA", 7):
        root = _project(tmp_path)
        _declare(root, ["lo"])
        _jm(root, "apply")
    for obj in OBJECTS:
        assert _includes_lo(root, obj) == [_tagged(root)], obj
    assert INC.core_include("lo", root) == "lo/lo_core.h"
    _jm(root, "upgrade")
    _jm(root, "apply")
    assert INC.core_include("lo", root) == "demo/lo/lo_core.h"
    for obj in OBJECTS:
        assert _includes_lo(root, obj) == [_tagged(root)], obj
    _declare(root, TEST_ONLY)
    _jm(root, "apply")
    for obj in OBJECTS:
        assert _includes_lo(root, obj) == [], obj


def test_a_param_header_keeps_the_line(declared: Path) -> None:
    """The same file is still needed by a capsule param's ``header``."""
    cfg = C.load(declared)
    cfg["mix"]["methods"] = [
        {
            "name": "tune",
            "arg_type": "void",
            "return_type": "void",
            "params": [
                {
                    "name": "src",
                    "type": f"{C.c_prefix(cfg)}_lo_state_t *",
                    "capsule": "demo.lo",
                    "header": INC.core_include("lo", declared),
                }
            ],
        }
    ]
    C.save(declared, cfg)
    _declare(declared, TEST_ONLY, "mix")
    _jm(declared, "apply")
    # gh-2962: a param names the header, so the param's tag wins the line.
    inc = INC.core_include("lo", declared)
    assert _includes_lo(declared, "mix") == [
        f'#include "{inc}" /* jm:header {inc} */'
    ]


@pytest.mark.parametrize("obj", OBJECTS)
def test_a_scaffold_writes_none_for_a_test_only_entry(
    tmp_path: Path, obj: str
) -> None:
    """The render `apply` replays for a header that is not there yet."""
    root = _project(tmp_path)
    _declare(root, TEST_ONLY, obj)
    _header(root, obj).unlink()
    _jm(root, "apply")
    assert _header(root, obj).is_file()
    assert _includes_lo(root, obj) == []


@pytest.mark.parametrize("obj", OBJECTS)
def test_a_scaffold_tags_the_line_it_writes(tmp_path: Path, obj: str) -> None:
    root = _project(tmp_path)
    _declare(root, ["lo"], obj)
    _header(root, obj).unlink()
    _jm(root, "apply")
    assert _includes_lo(root, obj) == [_tagged(root)]


def test_status_reports_the_line_apply_will_remove(declared: Path) -> None:
    _declare(declared, TEST_ONLY)
    r = run_cli("status", "--check", "--diff", cwd=declared)
    assert r.returncode != 0, r.stdout
    assert "take back an include it tagged" in r.stdout, r.stdout
    assert f"-{_tagged(declared)}" in r.stdout, r.stdout
    for obj in OBJECTS:
        rel = _header(declared, obj).relative_to(declared).as_posix()
        assert f"~ {rel}" in r.stdout, r.stdout


@pytest.mark.parametrize(
    "kept",
    ["{plain}", "{tagged} // the types are mine too"],
    ids=["earlier-jm", "annotated"],
)
def test_status_reports_what_jm_will_not_remove(
    declared: Path, kept: str
) -> None:
    line = kept.format(plain=_plain(declared), tagged=_tagged(declared))
    for obj in OBJECTS:
        _edit(declared, obj, _tagged(declared), line)
    _declare(declared, TEST_ONLY)
    _jm(declared, "apply")
    for obj in OBJECTS:
        assert _includes_lo(declared, obj) == [line], obj
    out = _jm(declared, "status", "--check")
    assert "UNLINKED INCLUDE (2)" in out, out
    assert "2 unlinked include" in out, out
    rows = json.loads(_jm(declared, "status", "--json"))["unlinked_includes"]
    assert sorted(r["path"] for r in rows) == sorted(
        _header(declared, o).relative_to(declared).as_posix() for o in OBJECTS
    )
    assert {r["dependency"] for r in rows} == {"lo"}
    for r in rows:
        text = (declared / r["path"]).read_text(encoding="utf-8")
        assert text.splitlines()[r["line"] - 1] == line


def test_a_shipped_dependency_is_not_reported(declared: Path) -> None:
    assert "UNLINKED" not in _jm(declared, "status")
    for obj in OBJECTS:
        _edit(declared, obj, _tagged(declared), _plain(declared))
    assert "UNLINKED" not in _jm(declared, "status")


@pytest.mark.skipif(not _HAVE_TOOLCHAIN, reason="needs cmake and a compiler")
def test_the_c_tests_still_build_against_it(declared: Path) -> None:
    """Flipped, each C test still links ``lo`` and calls it."""
    _declare(declared, TEST_ONLY)
    _jm(declared, "apply")
    stem = f"{C.c_prefix(C.load(declared))}_lo"
    for obj in OBJECTS:
        assert _includes_lo(declared, obj) == []
        test = declared / INC.native_rel("test", obj, C.load(declared))
        text = test.read_text(encoding="utf-8")
        use = (
            f"{_plain(declared)}\n"
            f"void (*const uses_lo)(void *) = (void (*)(void *)){stem}"
            "_destroy;\n"
        )
        _textio.write_text(test, use + text)
    build = declared / "build"
    targets = [f"test_{obj}_core" for obj in OBJECTS]
    for cmd in (
        ["cmake", "-S", declared, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build, "--target", *targets],
        ["ctest", "--test-dir", build, "-R", "^test_(mix|fir)_core$"],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr
