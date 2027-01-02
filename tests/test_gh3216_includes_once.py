"""gh-3216: a generated binding file includes a header once.

The ``jm_oserror`` helper (gh-3208) carried its own ``<errno.h>`` and
``<string.h>`` into the middle of every binding file, below an include list
that often had ``<string.h>`` already. The compiler accepts a repeat, so no
build shows one; a project's own lint may refuse it, and the project cannot
edit a generated file.

GATE: in every kind of binding file, no header is included twice in one
preprocessor branch, and the two the shared helpers need are there, above
the helpers.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _jmrun import run_cli  # noqa: E402
from just_makeit import _coerce, _composer  # noqa: E402
from just_makeit._function import run as function_run  # noqa: E402
from test_gh1700_array_arg_str_bytes import (  # noqa: E402
    _capsule_ext,
    _composer_ext,
    _handle_ext,
)
from test_gh2139_composer_json_64bit import _with_wide  # noqa: E402

_DIRECTIVE = re.compile(r"^\s*#\s*(\w+)\s*(.*)$")
_TARGET = re.compile(r'<[^>]*>|"[^"]*"')


def _repeats(text: str) -> list[str]:
    """The headers *text* includes where an earlier include already holds.

    >>> _repeats("#include <a.h>\\n#if X\\n#include <a.h>\\n#endif\\n")
    ['<a.h>']
    >>> _repeats("#if X\\n#include <a.h>\\n#else\\n#include <a.h>\\n#endif\\n")
    []
    """
    branch: list[tuple[int, int]] = []
    seen: dict[str, list[tuple]] = {}
    found = []
    for n, line in enumerate(text.splitlines()):
        m = _DIRECTIVE.match(line)
        word = m.group(1) if m else ""
        if word in ("if", "ifdef", "ifndef"):
            branch.append((n, 0))
        elif word in ("elif", "else"):
            at, i = branch.pop()
            branch.append((at, i + 1))
        elif word == "endif":
            branch.pop()
        elif word == "include":
            target = _TARGET.match(m.group(2)).group()
            here = tuple(branch)
            held = seen.setdefault(target, [])
            if any(here[: len(h)] == h for h in held):
                found.append(target)
            held.append(here)
    return found


def _check(text: str) -> None:
    assert _repeats(text) == []
    helpers = text.index(_coerce.TU_HELPERS_C)
    for line in _coerce.TU_INCLUDES_C.splitlines():
        assert 0 <= text.find(line) < helpers, line


def _wide_composer_ext() -> str:
    """A 64-bit JSON field, whose reader needs ``errno``."""
    return _composer.render_ext(_with_wide(), "wfm_compose")


@pytest.mark.parametrize(
    "ext",
    [_handle_ext, _capsule_ext, _composer_ext, _wide_composer_ext],
    ids=["handle", "capsule", "composer", "composer-64bit"],
)
def test_a_kind_module_includes_a_header_once(ext):
    _check(ext())


def _jm(*args: str, cwd: Path) -> None:
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, r.stdout + r.stderr


def test_an_object_and_a_module_include_a_header_once(tmp_path):
    """Each with an ``[[enum]]``, whose lookup needs ``strcmp``."""
    _jm("new", "p", cwd=tmp_path)
    root = tmp_path / "p"
    manifest = root / "just-makeit.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + '\n[[enum]]\nname = "kind"\nchoices = ["raw", "wav"]\n',
        encoding="utf-8",
    )
    prop = ("--type", "int", "--field", "--writable", "--enum", "kind")
    _jm("object", "solo", "--state", "k:int:0", cwd=root)
    _jm("property", "solo", "k", *prop, cwd=root)
    _jm("module", "grp", cwd=root)
    _jm("object", "one", "--module", "grp", "--state", "k:int:0", cwd=root)
    _jm("property", "one", "k", *prop, cwd=root)
    pick = [("k", "int", False, "", "kind")]
    function_run(root, "pick", "grp", params=pick, return_type="int")
    _jm("apply", cwd=root)

    solo = (root / "native/src/solo/solo_ext.c").read_text(encoding="utf-8")
    grp = (root / "native/src/grp/grp_ext.c").read_text(encoding="utf-8")
    one = (root / "native/src/grp/grp_ext_one.c").read_text(encoding="utf-8")
    assert "strcmp(" in solo and "strcmp(" in grp and "strcmp(" in one
    _check(solo)
    _check(grp)
    # A fragment is included below the aggregator's list, which it relies on.
    assert "#include <" not in one
