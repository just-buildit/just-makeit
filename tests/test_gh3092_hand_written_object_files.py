"""gh-3092: ``apply`` writes no file of a ``no_generate`` module's object.

GATE: with every file of the module and its object replaced by the author's
own, or deleted, ``apply`` changes none of them and creates none. Three
passes walked every component of the manifest and so wrote into it: the
link-check table (gh-1361), the element contract (gh-1404), and the
benchmark's CMake target.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from _jmrun import run_cli  # noqa: E402
from just_makeit import _textio  # noqa: E402

#: A writer and a reader of one element: what gets an object a contract.
PAIR = """
[[osc.records]]
name = "sample"
type = "float"

[[osc.methods]]
name = "put"
arg_type = "sample[]"
return_type = "int"

[[osc.methods]]
name = "get"
arg_type = "size_t"
return_type = "sample"
variable_output = true
"""


def _ok(cwd: Path, *argv: str) -> None:
    r = run_cli(*argv, cwd=cwd)
    assert r.returncode == 0, (argv, r.stdout, r.stderr)


def _theirs(proj: Path) -> "dict[str, bytes]":
    """Every file named for the module or its object, the manifest's two
    fragments aside."""
    return {
        p.relative_to(proj).as_posix(): p.read_bytes()
        for top in ("native", "src")
        for p in sorted((proj / top).rglob("*"))
        if p.is_file()
        and any(
            word in p.relative_to(proj / top).as_posix()
            for word in ("gen/", "osc")
        )
    }


@pytest.mark.parametrize("layout", ["flat", "mirrored", "nested"])
@pytest.mark.parametrize("keep", ["replaced", "deleted"])
def test_apply_writes_none_of_them(tmp_path, layout, keep):
    _ok(tmp_path, "new", "demo")
    proj = tmp_path / "demo"
    manifest = proj / "just-makeit.toml"
    if layout != "flat":
        text = manifest.read_text(encoding="utf-8")
        assert text.count("[project]\n") == 1
        _textio.write_text(
            manifest,
            text.replace("[project]\n", f'[project]\nlayout = "{layout}"\n'),
        )
    _ok(proj, "module", "gen")
    _ok(proj, "object", "osc", "--module", "gen", "--no-step")
    toml = proj / "objects/osc.toml"
    _textio.write_text(toml, toml.read_text(encoding="utf-8") + PAIR)
    _ok(proj, "apply")

    jms = _theirs(proj)
    # The control: while jm generates the module, each of the three is there.
    for name in (
        "test_osc_symbols.c",
        "test_osc_invariants.py",
        "bench_osc_core.c",
    ):
        assert any(rel.endswith(name) for rel in jms), (name, sorted(jms))

    frag = proj / "modules/gen.toml"
    text = frag.read_text(encoding="utf-8")
    assert text.count("[module.gen]\n") == 1
    _textio.write_text(
        frag,
        text.replace(
            "[module.gen]\n",
            '[module.gen]\nno_generate = true\nno_generate_reason = "hand"\n',
        ),
    )
    for rel in jms:
        path = proj / rel
        if keep == "deleted" and path.name != "CMakeLists.txt":
            path.unlink()
        else:
            mark = "#" if path.suffix in {".py", ".pyi", ".txt"} else "//"
            _textio.write_text(path, f"{mark} mine\n")
    mine = _theirs(proj)
    assert mine

    _ok(proj, "apply")
    assert _theirs(proj) == mine
    _ok(proj, "status")
    assert _theirs(proj) == mine
