"""gh-3176: an object used after its teardown names its class.

A handle said ``"Reader is closed"``, an object ``"destroyed"``, with no word
on which object. GATE: every guard of a standalone object, a module object
and a view names its own class and the word its teardown has, the generated
test calls that teardown, and ``apply`` settles.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from _jmrun import run_cli

OBJ = """[{o}]
arg_type = "float"
return_type = "float"
serializable = "true"
state = [{{name = "gain", type = "float", default = "1.0", readonly = false}}]

[[{o}.methods]]
name = "run"
arg_type = "float[]"
return_type = "float"
variable_output = true

[[{o}.properties]]
name = "level"
type = "double"
"""


@pytest.fixture(scope="module")
def tree(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("gh3176")
    for args, cwd in (
        (("new", "p", "--object", "seed"), root),
        (("module", "dsp"), root / "p"),
    ):
        r = run_cli(*args, cwd=cwd)
        assert r.returncode == 0, r.stdout + r.stderr
    proj = root / "p"
    close = '\n[{o}.destroy]\nname = "close"\n'
    view = '\n[[tape.views]]\nclass_name = "Reel"\ncreate_fn = "p_tape_reel"\n'
    for o, tail in (
        ("wave", close.format(o="wave")),
        ("tape", close.format(o="tape") + view),
        ("disk", ""),
    ):
        (proj / f"objects/{o}.toml").write_text(
            OBJ.format(o=o) + tail, "utf-8"
        )
    mod = proj / "modules/dsp.toml"
    text = mod.read_text("utf-8")
    assert text.count("objects = []") == 1, text
    mod.write_text(
        text.replace("objects = []", 'objects = ["tape", "disk"]'), "utf-8"
    )
    r = run_cli("apply", cwd=proj)
    assert r.returncode == 0, r.stdout + r.stderr
    return proj


def test_every_guard_names_its_class(tree: Path) -> None:
    said = {
        p.stem: set(
            re.findall(
                r'PyExc_RuntimeError,\s*"([^"]*(?:destroyed|closed))"',
                p.read_text("utf-8"),
            )
        )
        for p in tree.glob("native/src/**/*_ext*.c")
    }
    assert {k: v for k, v in said.items() if v} == {
        "seed_ext": {"Seed is destroyed"},
        "wave_ext": {"Wave is closed"},
        "dsp_ext_tape": {"Tape is closed"},
        "dsp_ext_reel": {"Reel is closed"},
        "dsp_ext_disk": {"Disk is destroyed"},
    }


def test_the_generated_test_uses_the_teardown_there_is(tree: Path) -> None:
    for o, call, word in (
        ("wave", "close", "closed"),
        ("tape", "close", "closed"),
        ("disk", "destroy", "destroyed"),
    ):
        (path,) = tree.glob(f"src/**/test_{o}.py")
        text = path.read_text("utf-8")
        assert f"obj.{call}()" in text and f'match="{word}"' in text, text


def test_it_settles(tree: Path) -> None:
    r = run_cli("status", "--check", cwd=tree)
    assert r.returncode == 0, r.stdout + r.stderr
