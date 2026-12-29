"""gh-3159: leaving out an object argument can mean something C defines.

A capsule (or ``object = ``) constructor argument could only be omitted as
``None``, so "left out" and "``None``" reached ``create()`` as the same
``NULL``. ``default_raw`` names the C expression that leaving it out means.

The project holds one object, a view of it and a standalone object, all with
the argument declared BEFORE a defaulted scalar. The core records what it was
handed: 0 for ``NULL``, else the handle's ``magic``. The default expression
is a call that counts itself, so "evaluated at each construction" is a
number and not a reading of the source.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _jminc import INC_ROOT

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit import _app  # noqa: E402
from just_makeit import _config as C  # noqa: E402
from just_makeit._apply import run as apply_run  # noqa: E402
from just_makeit._module import run as module_run  # noqa: E402
from just_makeit._new import run as new_run  # noqa: E402
from just_makeit._object import run as object_run  # noqa: E402
from just_makeit._property import run as property_run  # noqa: E402
from just_makeit._view import run as view_run  # noqa: E402

from test_gh790_capsule_init_param import CAP, PTR, _hdr  # noqa: E402

DEFAULT = "dp_tlm_default ()"

FOREIGN_H = """#ifndef TELEMETRY_H
#define TELEMETRY_H
#include <stddef.h>
typedef struct { size_t magic; } dp_tlm_t;
/* Static, never freed; `magic` counts the calls, from 1001. */
static inline dp_tlm_t *
dp_tlm_default (void)
{
  static dp_tlm_t t = { 1000 };
  t.magic++;
  return &t;
}
#endif
"""


def _tlm(root: Path, raw: str = DEFAULT, required: bool = False) -> tuple:
    return (
        "tlm",
        PTR,
        "",
        raw,
        "",
        "",
        False,
        "",
        required,
        "The telemetry sink.",
        CAP,
        _hdr(root),
    )


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    seen = [("seen", "size_t", "0")]
    with contextlib.redirect_stdout(io.StringIO()):
        new_run("proj", root, c_prefix=None)
        d = root / INC_ROOT / "telemetry"
        d.mkdir(parents=True)
        (d / "telemetry.h").write_text(FOREIGN_H, encoding="utf-8")
        ip = [_tlm(root), ("n", "size_t", "7")]
        object_run(
            root, "telemetry", None, state_vars=[("magic", "size_t", "0")]
        )
        property_run(
            root, "telemetry", "_capsule", None, "capsule", False, capsule=CAP
        )
        object_run(root, "capture", None, state_vars=seen, init_params=ip)
        module_run(root, "m")
        object_run(root, "capn", "m", state_vars=seen, init_params=ip)
        view_run(root, "capn", "Flavor", "m", "capn_flavor", init_params=ip)
        apply_run(root)
    return root


def _src(root: Path, *parts: str) -> str:
    return root.joinpath(*parts).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    return _project(tmp_path_factory.mktemp("gh3159"))


class TestTheFaces:
    def test_it_is_parsed_after_the_bar_in_its_declared_place(self, project):
        ext = _src(project, "native", "src", "capture", "capture_ext.c")
        assert 'kwlist[] = {"tlm", "n", NULL}' in ext
        assert '"|OO", kwlist' in ext

    @pytest.mark.parametrize(
        "pyi", [("capture.pyi",), ("m", "m.pyi")], ids=["standalone", "module"]
    )
    def test_both_stubs_say_omittable_and_none(self, project, pyi):
        text = _src(project, "src", "proj", *pyi)
        sigs = re.findall(r"def __init__\(self, (tlm.*?)\) -> None", text)
        assert sigs == ["tlm: object | None = ..., n: int = 7"] * len(sigs)
        assert len(sigs) == (2 if len(pyi) == 2 else 1)

    @pytest.mark.parametrize(
        "pyi", [("capture.pyi",), ("m", "m.pyi")], ids=["standalone", "module"]
    )
    def test_the_docstring_names_the_expression_and_the_doc(
        self, project, pyi
    ):
        text = _src(project, "src", "proj", *pyi)
        assert re.search(
            r"tlm : [^\n]*, default " + re.escape(DEFAULT), text
        ), text
        assert "The telemetry sink." in text

    def test_the_c_smoke_test_constructs_with_the_same_default(self, project):
        test = _src(project, "native", "tests", "test_capture_core.c")
        assert f"capture_create({DEFAULT}, 7)" in test

    def test_an_app_can_leave_it_out(self, project):
        assert _app._unflagged_required(C.load(project), "capture") == []

    def test_the_manifest_keeps_the_key(self, project):
        for name in ("capture", "capn"):
            ip = C.load(project)[name]["init_params"][0]
            assert ip["default_raw"] == DEFAULT


class TestRefusals:
    def _object(self, tmp_path: Path, tlm: tuple) -> None:
        root = tmp_path / "proj"
        with contextlib.redirect_stdout(io.StringIO()):
            new_run("proj", root, c_prefix=None)
            object_run(root, "capture", None, init_params=[tlm])

    def test_required_beside_it_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="both required = true and"):
            self._object(tmp_path, _tlm(tmp_path, required=True))

    def test_default_beside_it_is_refused_and_names_this_key(self, tmp_path):
        p = _tlm(tmp_path)
        with pytest.raises(ValueError, match="default_raw"):
            self._object(tmp_path, (*p[:2], "NULL", *p[3:]))


def _build(root: Path) -> None:
    src = root / "native" / "src"
    for comp, fns in (
        ("capture", ["capture_create"]),
        ("capn", ["capn_create", "capn_flavor"]),
    ):
        core = src / comp / f"{comp}_core.c"
        s = core.read_text(encoding="utf-8")
        body = (
            "\n{\n"
            f"    {comp}_state_t *obj = calloc(1, sizeof(*obj));\n"
            "    if (!obj)\n        return NULL;\n"
            "    obj->seen = tlm ? tlm->magic : 0;\n"
            "    (void)n;\n    return obj;\n}"
        )
        for fn in fns:
            s, hits = re.subn(
                rf"({fn}\([^)]*\))\n\{{.*?\n\}}",
                lambda m: m.group(1) + body,
                s,
                count=1,
                flags=re.S,
            )
            assert hits == 1, (fn, s)
        core.write_text(s, encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from just_makeit import _build;"
            "r=Path('.').resolve(); _build._ensure_built(r, r / 'build')",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=900,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src"),
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    root = _project(tmp_path_factory.mktemp("gh3159b"))
    _build(root)
    return root


@pytest.mark.skipif(not shutil.which("cmake"), reason="needs a C toolchain")
class TestTheThreeCalls:
    def _run(self, root: Path, body: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-c", body],
            cwd=root / "src",
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    @pytest.mark.parametrize(
        "cls", ["proj.Capture", "proj.m.Capn", "proj.m.Flavor"]
    )
    def test_left_out_none_and_an_object_are_three_answers(self, built, cls):
        out = self._run(
            built,
            "import gc, sys, proj, proj.m\n"
            f"K = {cls}\n"
            "t = proj.Telemetry(magic=42)\n"
            "print([K().get_seen(), K(n=3).get_seen(),"
            " K(None).get_seen(), K(tlm=None).get_seen(),"
            " K(t).get_seen(), K(tlm=t._capsule).get_seen(),"
            " K().get_seen()])\n"
            # The owner is kept for an object, and swapped on a second init.
            "r = sys.getrefcount(t)\n"
            "k = K(t); assert sys.getrefcount(t) == r + 1\n"
            "k.__init__(); assert sys.getrefcount(t) == r\n"
            "k.__init__(t); del k; gc.collect()\n"
            "assert sys.getrefcount(t) == r\n"
            "try:\n    K(7)\n"
            "except TypeError as e:\n    print(e)\n",
        ).splitlines()
        # 1001, 1002, 1003: the expression ran at each construction.
        assert out[0] == "[1001, 1002, 0, 0, 42, 42, 1003]"
        assert "must be the doppler.telemetry.tlm capsule" in out[1]
