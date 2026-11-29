"""gh-2942: `status --check` fails a tree `apply` warns does not build.

Two trees `apply` warns about (gating) and leaves as they are, which
`status` had no row for -- so `status --check` passed a project that did
not build:

- a declared function no source defines, in a component whose core library
  also compiles sources jm cannot read: `apply` will not append a body that
  one of them might already define, and the extension does not link;
- a family header (gh-1310) whose ``core_macro`` invocation never closes or
  is written twice: `apply` cannot tell which line to keep in sync, and the
  header does not compile.

Each is reported by the function `apply` asks
(`_apply.undefined_beside_extra_sources`, `_apply.family_invocation_problems`),
under a heading that gates.

GATE: each case makes `status --check` exit 1, naming the file and the
      symbol under its heading, and counted in ``--json``'s ``gating``; the
      same project without the defect stays clean.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import test_gh1310_core_macro as F
from _jmrun import run_cli
from just_makeit import _config as C


def _status(root: Path) -> "tuple[int, str, dict]":
    s = run_cli("status", "--check", cwd=root)
    js = run_cli("status", "--check", "--json", cwd=root)
    return s.returncode, s.stdout, json.loads(js.stdout)["gating"]


@pytest.fixture
def beside_extra_sources(tmp_path) -> Path:
    """A core compiling a vendor source beside it, and a method declared in
    the manifest that no source defines."""
    assert run_cli("new", "p", "--no-c-prefix", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    assert run_cli("object", "o", cwd=root).returncode == 0
    assert _status(root)[0] == 0, "the control must be clean"
    cmake = root / "native" / "src" / "o" / "CMakeLists.txt"
    text = cmake.read_text(encoding="utf-8")
    lib = re.search(r"add_library\(\s*o_core\s+OBJECT\s+[^)]*\)", text)
    assert lib, text
    cmake.write_text(
        text.replace(
            lib.group(0), lib.group(0).replace("o_core.c", "o_core.c vendor.c")
        ),
        encoding="utf-8",
    )
    (root / "native" / "src" / "o" / "vendor.c").write_text(
        "int o_vendor_helper(void) { return 1; }\n", encoding="utf-8"
    )
    cfg = C.load(root)
    cfg["o"]["methods"] = [
        {"name": "m2", "arg_type": "void", "return_type": "float"}
    ]
    C.save(root, cfg)
    apply = run_cli("apply", cwd=root)
    assert "does not define o_m2()" in apply.stderr, apply.stderr
    return root


def test_a_definition_missing_beside_extra_sources_gates(beside_extra_sources):
    code, out, gating = _status(beside_extra_sources)
    assert code == 1, out
    section = out[out.index("UNDEFINED (") :].split("\n\n")[0]
    assert "native/src/o/o_core.c: o_m2()" in section, section
    assert "vendor.c" in section, section
    assert gating.get("UNDEFINED") == 1, gating


def _family(tmp_path, edit) -> Path:
    root = F._project(tmp_path)
    assert _status(root)[0] == 0, "the control must be clean"
    header = F._header(root)
    text = header.read_text(encoding="utf-8")
    (line,) = F._invocations(text)
    header.write_text(edit(text, line), encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "edit, says",
    [
        (lambda t, ln: t.replace(ln, ln + "\n" + ln), "2 times"),
        (lambda t, ln: t.replace(ln, ln.rstrip(")")), "never closes"),
    ],
    ids=["doubled", "unclosed"],
)
def test_a_family_invocation_jm_cannot_sync_gates(tmp_path, edit, says):
    root = _family(tmp_path, edit)
    code, out, gating = _status(root)
    assert code == 1, out
    section = out[out.index("FAMILY (") :].split("\n\n")[0]
    assert "f32_to_i16/f32_to_i16_core.h" in section, section
    assert "DECLARE_F32_TO_INT" in section and says in section, section
    assert gating.get("FAMILY") == 1, gating
