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
from just_makeit import _config as C, _report


def _status(root: Path) -> "tuple[int, str, dict]":
    s = run_cli("status", "--check", cwd=root)
    js = run_cli("status", "--check", "--json", cwd=root)
    return s.returncode, s.stdout, json.loads(js.stdout)["gating"]


def _with_extra_source(tmp_path, source: str, text: "str | None") -> Path:
    """`o`'s core library also compiling *source* -- written, at that path
    in the project, with *text* when given -- and a method `m2` declared in
    the manifest, then applied."""
    assert run_cli("new", "p", "--no-c-prefix", cwd=tmp_path).returncode == 0
    root = tmp_path / "p"
    assert run_cli("object", "o", cwd=root).returncode == 0
    assert _status(root)[0] == 0, "the control must be clean"
    cmake = root / "native" / "src" / "o" / "CMakeLists.txt"
    lists = cmake.read_text(encoding="utf-8")
    lib = re.search(r"add_library\(\s*o_core\s+OBJECT\s+[^)]*\)", lists)
    assert lib, lists
    cmake.write_text(
        lists.replace(
            lib.group(0),
            lib.group(0).replace("o_core.c", f"o_core.c {source}"),
        ),
        encoding="utf-8",
    )
    if text is not None:
        # Where CMake resolves it: from the project root under
        # ${CMAKE_SOURCE_DIR}, else from the component's directory.
        top = "${CMAKE_SOURCE_DIR}/"
        path = (
            root / source[len(top) :]
            if source.startswith(top)
            else cmake.parent / source
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    cfg = C.load(root)
    cfg["o"]["methods"] = [
        {"name": "m2", "arg_type": "void", "return_type": "float"}
    ]
    C.save(root, cfg)
    return root


def test_a_definition_missing_beside_unreadable_sources_gates(tmp_path):
    """A source jm cannot read -- a CMake variable it cannot resolve --
    may define the symbol, so jm appends nothing; the tree does not link,
    and status says so."""
    root = _with_extra_source(tmp_path, "${GENERATED_DIR}/gen.c", None)
    apply = run_cli("apply", cwd=root)
    assert "does not define o_m2()" in apply.stderr, apply.stderr
    code, out, gating = _status(root)
    assert code == 1, out
    section = out[out.index("UNDEFINED (") :].split("\n\n")[0]
    assert "native/src/o/o_core.c: o_m2()" in section, section
    assert "${GENERATED_DIR}/gen.c" in section, section
    assert _report.verdict("UNDEFINED") in " ".join(section.split()), section
    assert gating.get("UNDEFINED") == 1, gating


def _definitions(root: Path) -> int:
    core = (root / "native" / "src" / "o" / "o_core.c").read_text("utf-8")
    return len(re.findall(r"\bo_m2\s*\([^;{}]*\)\s*\{", core))


def test_a_definition_in_a_listed_project_file_is_found(tmp_path):
    """The source the build lists is read, wherever in the project it is:
    a definition there is not missing, and nothing is appended beside it."""
    root = _with_extra_source(
        tmp_path,
        "${CMAKE_SOURCE_DIR}/vendor/m2.c",
        '#include "o/o_core.h"\nfloat\no_m2(o_state_t *state)\n'
        "{\n    (void)state;\n    return 0.0f;\n}\n",
    )
    apply = run_cli("apply", cwd=root)
    assert "does not define" not in apply.stderr, apply.stderr
    assert _definitions(root) == 0, "a second definition was appended"
    code, out, gating = _status(root)
    assert "UNDEFINED" not in out and "UNDEFINED" not in gating, out


def test_with_every_listed_source_read_the_body_is_appended(tmp_path):
    """Every listed source read and none defines it: nothing can, so the
    missing body is appended as for any core (gh-1294), and no UNDEFINED."""
    root = _with_extra_source(
        tmp_path, "vendor.c", "int o_vendor_helper(void) { return 1; }\n"
    )
    apply = run_cli("apply", cwd=root)
    assert "does not define" not in apply.stderr, apply.stderr
    assert _definitions(root) == 1, "the missing body was not appended"
    code, out, gating = _status(root)
    assert "UNDEFINED" not in out and "UNDEFINED" not in gating, out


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
    assert _report.verdict("FAMILY") in " ".join(section.split()), section
    assert gating.get("FAMILY") == 1, gating
