"""gh-1922: what `jm status` SAYS gates is what its exit code does.

The KWARGS footer read "Not counted as drift" while KWARGS was counted and
exited 1: gh-823 made it gate and the sentence stayed. It was one of a class
-- hand-written verdicts beside a table that already held the answer:

* ``--strict-examples`` printed "OK — up to date" and then exited 1;
* UNRECONCILED said nothing in it counted "except a missing safety guard"
  over a fragment KWARGS had just counted;
* `apply` printed ``warning !`` ("fails `jm status --check`") for findings
  `status_allow` exempts and for conditions no `status` row carries;
* the docs table called SUPERSEDED advisory and left ORDER's cell blank.

`_report.GATES` is now the one declaration. The static tests derive their
cases from the source, so a new heading, claim or warning cannot be added
beside it unnoticed. The rest plant findings and read the real exit.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
from pathlib import Path

import pytest

import _downstream_gates as G
from _jmrun import run_cli
from _jminc import INC_ROOT
from just_makeit import _report, _status

SRC = Path(_status.__file__).parent
BUILD_MD = Path(__file__).parents[1] / "docs" / "commands" / "build.md"

#: A heading `status` prints: capitals at column 0, then a count or a dash.
_HEADING = re.compile(r"^([A-Z][A-Z-]*(?: [A-Z-]+)*) (?:\(|—)")
#: Words that state a verdict. Only `_report`'s helpers may write them.
_CLAIM = re.compile(
    r"\bcounted\b|\bnot drift\b|\bas drift\b|\bsuppress(?:ed|ible)\b"
    r"|\bgat(?:es|ed|ing)\b|fails? the (?:gate|build)|\(!\)"
    r"|--check`? (?:does not )?fails?\b",
    re.I,
)
_HELPERS = {"verdict", "gates_on", "mark", "bullet", "allowed_note"}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _modules() -> "list[Path]":
    """jm's own modules; templates and bundled examples are not jm talking."""
    return [
        p
        for p in sorted(SRC.rglob("*.py"))
        if not {"templates", "examples"} & set(p.relative_to(SRC).parts)
    ]


def _literals(tree: ast.Module) -> "list[ast.Constant]":
    """Every string the module can print: all literals but docstrings."""
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            docs.add(id(node.value))
    return sorted(
        (
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and id(n) not in docs
        ),
        key=lambda n: (n.lineno, n.col_offset),
    )


def _printed_headings() -> "set[str]":
    found = set()
    for lit in _literals(_tree(SRC / "_status.py")):
        m = _HEADING.match(lit.value)
        if m:
            found.add(m.group(1))
    return found


# -- static: nothing states a verdict beside the table ------------------------


def test_status_writes_no_verdict_of_its_own() -> None:
    bad = [
        (lit.lineno, lit.value)
        for lit in _literals(_tree(SRC / "_status.py"))
        if _CLAIM.search(lit.value)
        # `--json`'s key for the rows themselves.
        and lit.value != "gating"
    ]
    assert not bad, f"say it through a `_report` helper: {bad}"


def test_a_gating_bullet_sits_only_under_a_gating_heading() -> None:
    """``!`` means gates, so a literal one must follow such a heading."""
    heading = None
    bad = []
    seen = 0
    for lit in _literals(_tree(SRC / "_status.py")):
        m = _HEADING.match(lit.value)
        if m:
            heading = m.group(1)
        elif re.match(r"^ +! ", lit.value):
            seen += 1
            if heading not in _report.GATES:
                bad.append((lit.lineno, heading))
    assert seen > 5
    assert not bad, bad


def test_every_helper_call_names_a_real_heading() -> None:
    """A typo would read as advisory: ``verdict("KWARG")``."""
    known = _printed_headings() | set(_report.GATES)
    calls = 0
    bad = []
    for path in _modules():
        if path.name == "_report.py":
            continue
        for node in ast.walk(_tree(path)):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _HELPERS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "_report"
            ):
                continue
            arg = node.args[0]
            if not isinstance(arg, ast.Constant):
                continue
            calls += 1
            if arg.value not in known:
                bad.append((path.name, node.lineno, arg.value))
    assert calls > 50
    assert not bad, bad


def test_no_warning_marks_itself_gating_without_naming_the_row() -> None:
    """``gates`` is ``False``, or asks `gates_on`, which names the row."""
    seen = 0
    bad = []
    for path in _modules():
        for node in ast.walk(_tree(path)):
            if not isinstance(node, ast.keyword) or node.arg != "gates":
                continue
            seen += 1
            value = node.value
            if isinstance(value, ast.Constant) and value.value is False:
                continue
            if not any(
                isinstance(n, ast.Attribute) and n.attr == "gates_on"
                for n in ast.walk(value)
            ):
                bad.append((path.name, value.lineno))
    assert seen > 10
    assert not bad, bad


def _doc_table() -> "dict[str, str]":
    text = BUILD_MD.read_text(encoding="utf-8")
    body = text.split("| Gates CI?", 1)[1].split("\n\n", 1)[0]
    rows = {}
    for line in body.splitlines()[2:]:
        name = re.match(r"\| `([^`]+)`", line).group(1)
        rows[name] = line.rstrip(" |").rsplit("|", 1)[1].strip()
    return rows


def test_the_docs_table_is_the_gating_table() -> None:
    """Both directions: every heading has a row, every cell is the table's."""
    want = {
        h: (
            "no"
            if h not in _report.GATES
            else "yes"
            if _report.GATES[h]
            else "yes, always"
        )
        for h in _printed_headings() | set(_report.GATES)
    }
    assert _doc_table() == want


def test_the_help_lists_what_allow_cannot_exempt() -> None:
    out = " ".join(run_cli("--help", cwd=SRC).stdout.split())
    listed = re.search(r"Cannot exempt: ([A-Z ,-]+)\.", out)
    assert listed, out
    assert set(listed.group(1).split(", ")) == {
        h for h, exemptible in _report.GATES.items() if not exemptible
    }


# -- behavioural: plant a finding and read the exit ---------------------------


@pytest.fixture(scope="module")
def base(tmp_path_factory) -> Path:
    tmp = tmp_path_factory.mktemp("gh1922")
    assert run_cli("new", "p", "--no-c-prefix", cwd=tmp).returncode == 0
    root = tmp / "p"
    for argv in (
        ("module", "m"),
        (
            "object",
            "g",
            "--module",
            "m",
            "--state",
            "a:double:1.0",
            "--state",
            "b:double:2.0",
        ),
        ("object", "w", "--state", "k:double:1.0"),
    ):
        r = run_cli(*argv, cwd=root)
        assert r.returncode == 0, r.stderr
    assert run_cli("status", "--check", cwd=root).returncode == 0
    return root


@pytest.fixture
def root(base: Path, tmp_path: Path) -> Path:
    shutil.copytree(base, tmp_path / "p")
    return tmp_path / "p"


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, (path.name, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _append(path: Path, more: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + more, encoding="utf-8")


def _kwargs(p: Path) -> None:
    _edit(
        p / "native" / "src" / "m" / "m_ext_g.c",
        'kwlist[] = {"a", "b", NULL}',
        'kwlist[] = {"alpha", "b", NULL}',
    )


def _version(p: Path) -> None:
    f = p / "pyproject.toml"
    _edit(f, 'version = "0.1.0"', 'version = "9.9.9"')


def _wiring_line(p: Path) -> str:
    text = (p / "CMakeLists.txt").read_text(encoding="utf-8")
    return re.search(r"(?m)^.*TARGET_OBJECTS:w_core.*\n", text).group(0)


def _unwired(p: Path) -> None:
    _edit(p / "CMakeLists.txt", _wiring_line(p), "")


def _dangling(p: Path) -> None:
    line = _wiring_line(p)
    ghost = line.replace("w_core", "ghost_core")
    _edit(p / "CMakeLists.txt", line, line + ghost)


def _unanchored(p: Path) -> None:
    f = p / "CMakeLists.txt"
    line = re.search(r"(?m)^# ── Modules.*\n", f.read_text(encoding="utf-8"))
    _edit(f, line.group(0), "")


def _strict(p: Path) -> None:
    _edit(
        p / "just-makeit.toml",
        "[project]",
        '[project]\nstrict_examples = "true"',
    )
    anchor = " * @brief Get current k.\n * @param state  Must be non-NULL.\n"
    wide = ">>> value = thing.get_k()" + " " * 60 + "# too wide"
    _edit(
        p / INC_ROOT / "w" / "w_core.h",
        anchor,
        anchor + " *\n * @code\n * " + wide + "\n * @endcode\n",
    )
    assert run_cli("apply", cwd=p).returncode == 0


#: heading -> the edit that produces a finding under it.
_PLANTS = {
    "MISSING": lambda p: (p / "src" / "p" / "w.pyi").unlink(),
    "STALE": lambda p: _append(p / "src" / "p" / "w.pyi", "# edited\n"),
    "VERSION": _version,
    "KWARGS": _kwargs,
    "UNBUILT": lambda p: (
        p / "native" / "tests" / "test_zz_core.c"
    ).write_text("int main(void) { return 0; }\n", encoding="utf-8"),
    "ORPHAN": lambda p: (p / "native" / "src" / "m" / "m_ext_zz.c").write_text(
        "int zz;\n", encoding="utf-8"
    ),
    "UNANCHORED": _unanchored,
    "UNWIRED": _unwired,
    "DANGLING": _dangling,
    "UNEXPLAINED OPT-OUT": lambda p: _edit(
        p / "modules" / "m.toml",
        "[module.m]",
        '[module.m]\nno_generate_reason = "why"',
    ),
    "STRICT EXAMPLES": _strict,
}


def _drift(p: Path) -> None:
    """gh-442's: a hand-written create() doc whose default disagrees."""
    r = run_cli("object", "v", "--init-param", "rate:double:0.5", cwd=p)
    assert r.returncode == 0, r.stderr
    header = p / INC_ROOT / "v" / "v_core.h"
    _edit(header, "@brief Create a v instance.", "@brief Open a v.")
    _edit(header, "(default: 0.5)", "(default: 0.7)")


def _ok(p: Path, *argv: str) -> None:
    r = run_cli(*argv, cwd=p)
    assert r.returncode == 0, (argv, r.stdout + r.stderr)


def _superseded(p: Path) -> None:
    """gh-2429's: a declared layout move that `apply` has not made yet."""
    _edit(
        p / "just-makeit.toml",
        "[project]\n",
        '[project]\nlayout = "mirrored"\n',
    )


def _records(p: Path) -> None:
    """gh-1290's: a second field declared after the record was generated."""
    toml = p / "objects" / "g.toml"
    _append(
        toml,
        '\n[[g.methods]]\nname = "read"\narg_type = "void"\n'
        'return_type = "g_rec_t"\nsingle = true\n'
        '\n[[g.methods.result_fields]]\nname = "a"\ntype = "uint64_t"\n',
    )
    _ok(p, "apply")
    _append(
        toml,
        '\n[[g.methods.result_fields]]\nname = "b"\ntype = "uint64_t"\n',
    )
    _ok(p, "apply")


def _property_status(p: Path) -> None:
    """gh-2538's: the getter's status is thrown away by the wrapper."""
    _append(
        p / "objects" / "g.toml",
        '\n[[g.properties]]\nname = "s"\ntype = "int"\ngetter_status = true\n',
    )
    _ok(p, "apply")
    _edit(
        p / "native" / "src" / "m" / "m_ext_g.c",
        "    int _rc = g_get_s(self->handle, &_got);\n",
        "    g_get_s(self->handle, &_got);\n    int _rc = 0;\n",
    )


def _diagnostics(p: Path) -> None:
    """gh-2555's: the manifest's message moves after the render."""
    _ok(
        p,
        "error",
        "g",
        "--module",
        "m",
        "--category",
        "ValueError",
        "--message",
        "old",
    )
    _edit(p / "objects" / "g.toml", '"old"', '"new"')


def _why(p: Path) -> None:
    """gh-2588's: `why` declared over a definition that lacks it."""
    _ok(
        p,
        "method",
        "w",
        "stat",
        "--param",
        "mode:int",
        "--return-type",
        "int",
        "--status-return",
    )
    _edit(
        p / "objects" / "w.toml",
        'name = "stat"\n',
        'name = "stat"\nwhy = true\n',
    )
    _ok(p, "apply")


def _guard(p: Path) -> None:
    """gh-2581's: a fragment member without the sentinel check."""
    _ok(
        p,
        "method",
        "g",
        "rd",
        "--arg-type",
        "float",
        "--return-type",
        "float",
        "--variable-output",
        "--error-sentinel",
        "SIZE_MAX",
        "--error",
        "OSError",
        "--error-message",
        "bad",
    )
    frag = p / "native" / "src" / "m" / "m_ext_g.c"
    text = frag.read_text(encoding="utf-8")
    block = r"\n[ \t]*if\s*\([^{};]*SIZE_MAX[^{};]*\)\s*\{[^{}]*\}"
    cut, n = re.subn(block, "", text)
    assert n, text
    frag.write_text(cut, encoding="utf-8")


def _changed(p: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """gh-2488's: a drifted stub written again while `status` runs.

    Not an edit to the tree alone: the finding is a write that lands during
    the run, so the replay is wrapped to make one (`run_cli` is in-process).
    """
    stub = p / "src" / "p" / "w.pyi"
    _append(stub, "# edited\n")
    real = _status._apply.run

    def racing(*args, **kwargs):
        # Only `status` replays here, and each run must see a new write.
        _append(stub, "# written during the run\n")
        return real(*args, **kwargs)

    monkeypatch.setattr(_status._apply, "run", racing)


def _undefined(p: Path) -> None:
    """gh-2942's: a declared method no source defines, beside a source the
    core library compiles that jm cannot read."""
    cmake = p / "native" / "src" / "w" / "CMakeLists.txt"
    text = cmake.read_text(encoding="utf-8")
    lib = re.search(r"add_library\(\s*w_core\s+OBJECT\s+[^)]*\)", text)
    assert lib, text
    cmake.write_text(
        text.replace(
            lib.group(0),
            lib.group(0).replace(
                "w_core.c", "w_core.c ${GENERATED_DIR}/gen.c"
            ),
        ),
        encoding="utf-8",
    )
    from just_makeit import _config as C

    cfg = C.load(p)
    cfg["w"]["methods"] = [
        {"name": "m2", "arg_type": "void", "return_type": "float"}
    ]
    C.save(p, cfg)
    r = run_cli("apply", cwd=p)
    assert "does not define w_m2()" in r.stderr, r.stderr


def _family(p: Path) -> None:
    """gh-2942's: a family header whose invocation is written twice."""
    import test_gh1310_core_macro as F

    _append(
        p / "just-makeit.toml",
        F.TEMPLATE.replace("<<module>>", "").replace("<<P>>", "p/"),
    )
    fh = p / INC_ROOT / "cvt" / "f32_to_int.h"
    fh.parent.mkdir(parents=True, exist_ok=True)
    fh.write_text(F.FAMILY_H, encoding="utf-8")
    _ok(p, "apply")
    header = F._header(p)
    text = header.read_text(encoding="utf-8")
    (line,) = F._invocations(text)
    header.write_text(text.replace(line, line + "\n" + line), encoding="utf-8")


def _renumber(p: Path) -> None:
    """gh-2941's: an enum applied as `a, b`, then reordered."""
    _append(
        p / "just-makeit.toml",
        '\n[[enum]]\nname = "e"\nvalues = ["a", "b"]\n',
    )
    _ok(p, "apply")
    _edit(
        p / "just-makeit.toml",
        'values = ["a", "b"]',
        'values = ["b", "a"]',
    )


#: The rest of the table, so every `GATES` entry has a plant.
_PLANTS.update(
    {
        "UNDEFINED": _undefined,
        "FAMILY": _family,
        "RENUMBER": _renumber,
        "SUPERSEDED": _superseded,
        "DRIFT": _drift,
        "CTOR": lambda p: _edit(
            p / INC_ROOT / "w" / "w_core.h",
            "w_create(double k);",
            "w_create(float k);",
        ),
        "ORDER": lambda p: _edit(
            p / "native" / "src" / "g" / "g_core.c",
            "g_create(double a, double b)",
            "g_create(double b, double a)",
        ),
        "DROPPED": lambda p: _append(
            p / "src" / "p" / "w.pyi", "\n    def extra(self) -> int: ...\n"
        ),
        "UNPARSEABLE": lambda p: _append(
            p / "src" / "p" / "w.pyi",
            "\n    # jm:hand\n    def extra(self) -> int: ...\n)))\n",
        ),
        "DOC": lambda p: _edit(
            p / "objects" / "w.toml",
            "[w]",
            '[w]\ndoc = "x\\n\\nParameters\\n----------\\ny : int\\n"',
        ),
        "BACKEND": lambda p: _edit(
            p / "just-makeit.toml", 'build = "cmake"', 'build = "make"'
        ),
        "DECLINED": lambda p: _edit(
            p / "objects" / "w.toml", "[w]", "[w]\nno_python_bench = true"
        ),
        "UNRUN": lambda p: _append(
            p / "native" / "src" / "w" / "CMakeLists.txt",
            "add_executable(bench_zz\n"
            "  ${CMAKE_SOURCE_DIR}/native/benchmarks/bench_w_core.c)\n",
        ),
        "RECORDS": _records,
        "PROPERTY STATUS": _property_status,
        "DIAGNOSTICS": _diagnostics,
        "WHY": _why,
        "GUARD": _guard,
        "CHANGED WHILE STATUS RAN": _changed,
    }
)


def _plant(name: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if name == "CHANGED WHILE STATUS RAN":
        _PLANTS[name](root, monkeypatch)
    else:
        _PLANTS[name](root)


def test_every_gating_heading_is_planted() -> None:
    """A new `GATES` entry fails here until its exemption is measured."""
    assert set(_PLANTS) == set(_report.GATES)


def _gating(p: Path) -> "dict[str, int]":
    js = run_cli("status", "--check", "--json", cwd=p)
    return json.loads(js.stdout)["gating"]


#: The two paragraphs printed after the summary, which carry a verdict
#: without a heading of their own.
_PARAGRAPHS = {
    r"^\d+ authored @code": "STRICT EXAMPLES",
    r"^\d+ generated binding": "UNRECONCILED",
}


def _verdicts(text: str) -> "list[tuple[str, bool]]":
    """``(heading, counted)`` for every verdict line, by its section."""
    heading = None
    out = []
    for line in text.splitlines():
        m = _HEADING.match(line)
        if m:
            heading = m.group(1)
        for pattern, name in _PARAGRAPHS.items():
            if re.match(pattern, line):
                heading = name
        m = re.match(r"^  (Counted as drift|Not drift):", line)
        if m:
            assert heading, (line, text)
            out.append((heading, m.group(1) == "Counted as drift"))
    return out


@pytest.mark.parametrize("check", [(), ("--check",)], ids=["full", "check"])
@pytest.mark.parametrize("name", sorted(_PLANTS))
def test_what_is_printed_agrees_with_the_exit(
    root: Path, monkeypatch: pytest.MonkeyPatch, name: str, check: tuple
) -> None:
    _plant(name, root, monkeypatch)
    gating = _gating(root)
    assert name in gating
    r = run_cli("status", *check, cwd=root)
    assert r.returncode == 1, r.stdout
    assert "OK — up to date" not in r.stdout, r.stdout
    # Counted in the summary's own first terms, which carry no mark.
    # Every other counted heading has a marked term of its own: any one
    # mark would let a heading with none ride on another's (BACKEND did).
    marked = set(gating) - {"MISSING", "STALE", "SUPERSEDED"}
    assert r.stdout.count("(!)") >= len(marked), (marked, r.stdout)
    for heading, counted in _verdicts(r.stdout):
        assert counted == (heading in gating), (heading, r.stdout)


@pytest.mark.parametrize("name", sorted(_PLANTS))
def test_status_allow_exempts_what_the_table_says(
    root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _plant(name, root, monkeypatch)
    assert name in _gating(root), "the plant missed"
    _edit(
        root / "just-makeit.toml",
        "[project]",
        '[project]\nstatus_allow = ["*"]',
    )
    assert (name in _gating(root)) is not _report.GATES[name]


@pytest.mark.parametrize("allowed", [False, True], ids=["open", "allowed"])
def test_a_dropped_symbol_is_a_gating_row_either_way(
    root: Path, monkeypatch: pytest.MonkeyPatch, allowed: bool
) -> None:
    """Gate A records headings from the rows, and an unallowed file's was
    missing. The count and the exit are the same either way: one."""
    _plant("DROPPED", root, monkeypatch)
    if allowed:
        _edit(
            root / "just-makeit.toml",
            "[project]",
            '[project]\nstatus_allow = ["src/p/w.pyi"]',
        )
    r = run_cli("status", "--check", "--json", cwd=root)
    report = json.loads(r.stdout)
    assert report["gating"]["DROPPED"] == 1, report["gating"]
    assert (report["drift"], r.returncode) == (1, 1), report["gating"]
    text = run_cli("status", "--check", cwd=root).stdout
    assert "DROPPED" in G.failing_sections(text, report["gating"]), text


def test_a_backend_mismatch_says_it_is_not_a_number_of_files(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plant("BACKEND", root, monkeypatch)
    gating = _gating(root)
    assert gating["BACKEND"] == 1 and gating["STALE"] >= 1, gating
    out = " ".join(run_cli("status", "--check", cwd=root).stdout.split())
    assert "it is not a number of files" in out, out


def test_the_kwargs_footer_says_counted(root: Path) -> None:
    """The issue's own trigger."""
    _kwargs(root)
    r = run_cli("status", cwd=root)
    assert r.returncode == 1
    section = r.stdout.split("KWARGS (1)", 1)[1].split("\n\n", 1)[0]
    assert _report.verdict("KWARGS") in section, r.stdout
    assert "kwargs-drift (!)" in r.stdout


def test_a_clean_tree_prints_no_gating_mark(root: Path) -> None:
    _append(root / "Makefile", "\n# mine\n")
    r = run_cli("status", cwd=root)
    assert r.returncode == 0, r.stdout
    assert ("OUTDATED", False) in _verdicts(r.stdout), r.stdout
    assert "(!)" not in r.stdout


@pytest.mark.parametrize(
    "plant, row",
    [(_version, "pyproject.toml"), (_unanchored, "CMakeLists.txt")],
    ids=["VERSION", "UNANCHORED"],
)
def test_apply_marks_an_allowed_finding_advisory(
    root: Path, plant, row: str
) -> None:
    plant(root)
    r = run_cli("apply", cwd=root)
    assert "warning !" in r.stdout + r.stderr
    _edit(
        root / "just-makeit.toml",
        "[project]",
        f'[project]\nstatus_allow = ["{row}"]',
    )
    r = run_cli("apply", cwd=root)
    assert r.returncode == 0, r.stderr
    assert "warning !" not in r.stdout + r.stderr, r.stdout + r.stderr
    assert run_cli("status", "--check", cwd=root).returncode == 0
