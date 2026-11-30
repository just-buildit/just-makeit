"""``jm bind`` reads a state struct holding nested aggregates (gh-3007).

The struct was read with a ``[^}]*`` regex, so the first nested closing
brace ended the search and a valid header was refused as having no
``typedef struct`` block. Its braces are matched now on the one reading of
author C (`_docsync._structure`), and each nested member -- which has no
scalar type to bind -- is named in a warning.

GATE: a project whose header nests a union, a struct, an enum, an anonymous
union and an array of structs two deep, under a tagged typedef. ``bind``
writes the binding, binds the scalar fields beside them and no member of
theirs, names each, and the project builds and the class runs.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _bind, _textio
from just_makeit import _config as C

#: The nested members, and what the warning calls each.
NESTED = """\
    union { int i; float f; } word;
    struct { int a; struct { int deep; } inner; } pair;
    enum { P_OFF, P_ON } mode;
    union { int raw; float cooked; };
    struct tag_t { int hidden; } table[2];
    struct {
        int lane;
    } multi;
"""
NAMED = [
    "nested union 'word'",
    "nested struct 'pair'",
    "nested enum 'mode'",
    "anonymous union holding 'raw', 'cooked'",
    "nested struct 'table'",
    # On its own lines, `int lane;` reads like a field of the state's.
    "nested struct 'multi'",
]

_HEADER = """\
typedef struct other {{ int x; }} other_t;
typedef struct {tag}{{
    double gain;
{nested}    int count;
}} p_eng_state_t;
static inline float p_eng_step(const p_eng_state_t *s, float x)
{{ return x; }}
p_eng_state_t *p_eng_create(double gain, int count);
"""


def _ok(root: Path, *argv: str):
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])
    return r


@pytest.mark.parametrize("tag", ["", "p_eng_tag "], ids=["plain", "tagged"])
def test_every_nested_member_is_named_and_the_rest_read(
    tmp_path: Path, tag: str
):
    h = tmp_path / "eng_core.h"
    _textio.write_text(h, _HEADER.format(tag=tag, nested=NESTED))
    with pytest.warns(UserWarning) as said:
        parsed = _bind.parse_header(h)
    assert parsed["component"] == "p_eng"
    assert parsed["fields"] == [("gain", "double"), ("count", "int")]
    assert [str(w.message) for w in said] == [
        f"jm bind: not binding {name} of the state struct of 'p_eng': jm"
        " binds scalar fields only"
        for name in NAMED
    ]


def test_a_struct_of_nested_members_only_is_refused_by_name(tmp_path: Path):
    h = tmp_path / "eng_core.h"
    text = _HEADER.format(tag="", nested=NESTED)
    text = text.replace("    double gain;\n", "").replace(
        "    int count;\n", ""
    )
    _textio.write_text(h, text)
    with pytest.warns(UserWarning), pytest.raises(ValueError) as exc:
        _bind.parse_header(h)
    assert "no parseable scalar fields" in str(exc.value)
    assert all(name in str(exc.value) for name in NAMED), exc.value


def test_a_struct_the_preprocessor_splits_is_refused(tmp_path: Path):
    h = tmp_path / "eng_core.h"
    # A brace opened under a condition and closed outside it.
    split = "#ifdef WIDE\n    union {\n#endif\n    int w;\n    } u;\n"
    _textio.write_text(h, _HEADER.format(tag="", nested=split))
    with pytest.raises(ValueError, match="cannot tell where the body"):
        _bind.parse_header(h)


@pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="cmake or a C compiler not found",
)
def test_the_bound_project_builds_and_runs(tmp_path: Path):
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "object", "eng", "--state", "gain:double:2.0",
        "--state", "count:int:3")  # fmt: skip
    header = root / "native" / "inc" / "p" / "eng" / "eng_core.h"
    text = header.read_text(encoding="utf-8")
    text, n = re.subn(
        r"(\n[ \t]*double gain;[^\n]*)", lambda m: m[1] + "\n" + NESTED, text
    )
    assert n == 1, text
    _textio.write_text(header, text)
    # `bind` is for a header the manifest does not declare (gh-2072).
    cfg = C.load(root)
    del cfg["eng"]
    C.save(root, cfg)
    with pytest.warns(UserWarning, match="nested union 'word'"):
        _bind.run(root, "eng")
    ext = (root / "native" / "src" / "eng" / "eng_ext.c").read_text(
        encoding="utf-8"
    )
    for member in ("word", "pair", "mode", "raw", "table", "hidden", "lane"):
        assert not re.search(rf"\bget_{member}\b", ext), member

    for argv in (
        ["cmake", "-S", ".", "-B", "build", PYTHON3_ARG],
        ["cmake", "--build", "build", "--parallel", "4"],
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'src'); from p import Eng; "
            "e = Eng(gain=4.0, count=5); "
            "assert (e.get_gain(), e.get_count()) == (4.0, 5)",
        ],
    ):
        r = subprocess.run(
            argv, cwd=root, capture_output=True, text=True, timeout=900
        )
        assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-4000:])
