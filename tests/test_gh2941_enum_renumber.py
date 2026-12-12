"""gh-2941: an `[[enum]]` renumbering is checked against what jm applied.

A derived-number enum's position IS its C int, so reordering its values --
or removing one, or inserting one before the end -- renumbers every value
already stored. `apply` rewrote the tables and `status --check` passed: the
tree was compared with itself. jm now keeps a record of each such enum's
order as it last applied it (``[project.applied_enums]``, written by
`_config.record_applied` and kept by every `save` through
`_config.enum_record`), and one comparison (`_config.renumbered`) feeds
`apply`'s refusal and `status`'s RENUMBER.

GATE: on a project with an enum property, an append is clean; a reorder or
      a removal is refused by `apply` -- naming `--renumber` and
      `enumerators`, writing nothing -- and fails `status --check` under
      RENUMBER; a verb run meanwhile does not move the record; `jm apply
      --renumber <enum>` accepts it and `status` is clean after; an enum
      that declares `enumerators` is never compared; a project with no
      record yet records it on its first `apply` and refuses nothing; and
      `--renumber` naming an unknown, unrecorded or unmoved enum is refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C


def _tree(root: Path) -> "dict[str, bytes]":
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _ok(root: Path, *argv: str) -> str:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])
    return r.stdout + r.stderr


def _values(root: Path, values: "list[str]", **keys) -> None:
    """Rewrite the enum's row in the manifest by hand, as an author does."""
    man = root / C.FILENAME
    text = man.read_text(encoding="utf-8")
    head = text.index("[[enum]]")
    end = text.find("\n[", head + 1)
    end = len(text) if end == -1 else end + 1
    row = (
        '[[enum]]\nname = "mode"\nvalues = ['
        + ", ".join(f'"{v}"' for v in values)
        + "]\n"
    )
    for k, v in keys.items():
        row += f"{k} = [" + ", ".join(f'"{x}"' for x in v) + "]\n"
    man.write_text(text[:head] + row + text[end:], encoding="utf-8")


@pytest.fixture
def project(tmp_path) -> Path:
    _ok(tmp_path, "new", "p")
    root = tmp_path / "p"
    _ok(root, "module", "m")
    _ok(root, "object", "o", "--module", "m")
    man = root / C.FILENAME
    man.write_text(
        man.read_text(encoding="utf-8")
        + '\n[[enum]]\nname = "mode"\nvalues = ["a", "b"]\n',
        encoding="utf-8",
    )
    _ok(root, "property", "o", "mode", "--type", "int", "--enum", "mode",
        "--writable", "--module", "m")  # fmt: skip
    _ok(root, "apply")
    assert C.load(root)["project"][C.APPLIED_ENUMS] == {"mode": ["a", "b"]}
    assert run_cli("status", "--check", cwd=root).returncode == 0
    return root


def _renumber_reported(root: Path) -> None:
    s = run_cli("status", "--check", cwd=root)
    assert s.returncode == 1, s.stdout[-2000:]
    section = s.stdout[s.stdout.index("RENUMBER (") :].split("\n\n")[0]
    assert "[[enum]] mode" in section, section
    js = json.loads(run_cli("status", "--check", "--json", cwd=root).stdout)
    assert js["gating"].get("RENUMBER") == 1, js["gating"]


def test_an_append_renumbers_nothing(project):
    _values(project, ["a", "b", "c"])
    _ok(project, "apply")
    assert run_cli("status", "--check", cwd=project).returncode == 0
    assert C.load(project)["project"][C.APPLIED_ENUMS] == {
        "mode": ["a", "b", "c"]
    }


@pytest.mark.parametrize(
    "values", [["b", "a"], ["b"], ["a", "x", "b"]],
    ids=["reorder", "removal", "insertion"],
)  # fmt: skip
def test_a_renumbering_is_refused_and_reported(project, values):
    _values(project, values)
    before = _tree(project)
    r = run_cli("apply", cwd=project)
    assert r.returncode == 1, r.stdout[-2000:]
    assert "jm apply --renumber mode" in r.stderr, r.stderr
    assert "`enumerators`" in r.stderr, r.stderr
    assert _tree(project) == before, "a refused `apply` wrote"
    _renumber_reported(project)


def test_a_verb_meanwhile_does_not_move_the_record(project):
    _values(project, ["b", "a"])
    _ok(project, "method", "o", "run2", "--module", "m")
    assert C.load(project)["project"][C.APPLIED_ENUMS] == {"mode": ["a", "b"]}
    _renumber_reported(project)


def test_renumber_accepts_it_on_purpose(project):
    _values(project, ["b", "a"])
    _ok(project, "apply", "--renumber", "mode")
    assert C.load(project)["project"][C.APPLIED_ENUMS] == {"mode": ["b", "a"]}
    assert run_cli("status", "--check", cwd=project).returncode == 0


def test_an_enum_with_enumerators_is_never_compared(project):
    """Each value binds to its C constant, so its number is pinned."""
    _values(project, ["a", "b"], enumerators=["M_A", "M_B"])
    # gh-2948: a kept binding written before the constants converts by
    # position, which `apply` refuses; this one is rendered under them.
    (project / "native" / "src" / "m" / "m_ext_o.c").unlink()
    _ok(project, "apply")
    assert C.APPLIED_ENUMS not in C.load(project)["project"]
    _values(project, ["b", "a"], enumerators=["M_B", "M_A"])
    _ok(project, "apply")
    assert run_cli("status", "--check", cwd=project).returncode == 0


def test_a_project_with_no_record_yet_records_it(project):
    """A project from before the record: nothing to compare, so the first
    `apply` records the order as it stands, and refuses nothing."""
    man = project / C.FILENAME
    text = man.read_text(encoding="utf-8")
    head = text.index(f"[project.{C.APPLIED_ENUMS}]")
    end = text.find("\n[", head + 1)
    man.write_text(
        text[:head] + (text[end + 1 :] if end != -1 else ""), encoding="utf-8"
    )
    _values(project, ["b", "a"])
    _ok(project, "apply")
    assert C.load(project)["project"][C.APPLIED_ENUMS] == {"mode": ["b", "a"]}


@pytest.mark.parametrize(
    "name, says",
    [("nope", "no [[enum]] by that name"),
     ("mode", "renumbers nothing")],
)  # fmt: skip
def test_a_renumber_that_names_no_renumbering_is_refused(project, name, says):
    r = run_cli("apply", "--renumber", name, cwd=project)
    assert r.returncode == 1 and says in r.stderr, r.stderr
