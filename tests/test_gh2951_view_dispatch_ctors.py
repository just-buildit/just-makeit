"""A view's dispatch constructors are declared and stubbed (gh-2951).

A view may declare its own ``init_params``, an ``optional`` array or a dtype
dispatch among them. Its binding then calls the array's ``create_fn`` (or
``real_create_fn``), which only an OBJECT's scaffold declared and stubbed
(gh-1827): the view's did neither, so the extension did not compile.

GATE: each route that adds such a view (``jm view``, an ``apply`` that makes
the object, one that adds the view to an object already there) declares and
stubs every constructor, and the untouched scaffold compiles. ``remove``
names them all as left behind, and a later ``create_core`` reports each one
still in the parent's core.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _compilers import default_cc

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from _cmake import PYTHON3_ARG  # noqa: E402
from _jmrun import run_cli  # noqa: E402


def _jm(*args: str, cwd: Path):
    r = run_cli(*args, cwd=cwd)
    assert r.returncode == 0, f"jm {args}:\n{r.stdout}\n{r.stderr}"
    return r


def _view(cls: str, fn: str, *param: str) -> str:
    rows = ["[[v.views]]", f'class_name = "{cls}"', f'create_fn = "{fn}"']
    rows += ["", "[[v.views.init_params]]", 'name = "taps"', *param]
    return "\n".join(rows) + "\n\n"


_OBJECT = '[v]\nmodule = "mod"\nno_state = "true"\nno_step = "true"\n\n'
_OPT = _view(
    "Opt",
    "p_v_opt",
    'type = "float[][]"',
    "optional = true",
    'create_fn = "p_v_opt_with"',
)
_REAL = _view(
    "Real",
    "p_v_real",
    'type = "float _Complex[]"',
    'real_type = "float[]"',
    'real_create_fn = "p_v_real_r"',
)

#: Every constructor the three views below call.
CTORS = (
    "p_v_opt",
    "p_v_opt_with",
    "p_v_real",
    "p_v_real_r",
    "p_v_cli",
    "p_v_cli_with",
)


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    """``Opt`` applied with its object, ``Real`` added to the manifest
    afterwards, ``Cli`` added by ``jm view``."""
    where = tmp_path_factory.mktemp("gh2951v")
    _jm("new", "p", cwd=where)
    root = where / "p"
    _jm("module", "mod", cwd=root)
    (where / "frag.toml").write_text(_OBJECT + _OPT, encoding="utf-8")
    _jm("apply", str(where / "frag.toml"), cwd=root)
    manifest = root / "objects/frag.toml"
    manifest.write_text(
        manifest.read_text("utf-8") + "\n" + _REAL, encoding="utf-8"
    )
    _jm("apply", cwd=root)
    _jm(
        "view",
        "v",
        "Cli",
        "--module",
        "mod",
        "--create-fn",
        "p_v_cli",
        "--init-param",
        "taps:float[]:optional:p_v_cli_with",
        cwd=root,
    )
    return root


@pytest.mark.parametrize("fn", CTORS)
def test_each_constructor_is_declared_and_stubbed(project, fn):
    header = (project / "native/inc/p/v/v_core.h").read_text("utf-8")
    source = (project / "native/src/v/v_core.c").read_text("utf-8")
    assert header.count(f"p_v_state_t *{fn}(") == 1, header
    assert source.count(f"\n{fn}(") == 1, source


def test_the_manifest_matches_the_tree(project):
    r = run_cli("status", "--check", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_untouched_scaffold_compiles(project, tmp_path):
    if not shutil.which("cmake") or default_cc() is None:
        pytest.skip("cmake or a C compiler not found")
    root = tmp_path / "p"
    shutil.copytree(project, root)
    build = root / "build"
    for cmd in (
        ["cmake", "-S", str(root), "-B", str(build), PYTHON3_ARG],
        ["cmake", "--build", str(build)],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, f"{cmd[:2]}:\n{r.stdout}\n{r.stderr}"


def test_remove_names_every_constructor_left_behind(project, tmp_path):
    root = tmp_path / "p"
    shutil.copytree(project, root)
    r = _jm("remove", "view", "Opt", "--object", "v", "--force", cwd=root)
    assert "p_v_opt(), p_v_opt_with() remain in" in r.stdout, r.stdout


def _add(root: Path, name: str, anchor: str, line: str) -> None:
    path = root / "objects" / name
    text = path.read_text("utf-8")
    assert text.count(anchor) == 1, text
    path.write_text(text.replace(anchor, anchor + line, 1), encoding="utf-8")


def _with_second_core(project: Path, root: Path) -> None:
    """A copy of *project* at *root* with an object ``w`` that can be a
    ``create_core``."""
    shutil.copytree(project, root)
    args = ("--module", "mod", "--no-state", "--no-step")
    _jm("object", "w", *args, cwd=root)
    _add(
        root, "w.toml", "[w]\n", 'depends_on = [{ name = "v", link = true }]\n'
    )


def _assert_both_stranded(r) -> None:
    assert r.returncode != 0, r.stdout
    for fn in ("p_v_opt", "p_v_opt_with"):
        assert f"still names `{fn}`" in r.stderr, r.stderr


def test_apply_reports_each_stranded_constructor(project, tmp_path):
    """A view moved to another core leaves the dispatch constructor too."""
    root = tmp_path / "p"
    _with_second_core(project, root)
    _add(root, "frag.toml", 'create_fn = "p_v_opt"\n', 'create_core = "w"\n')
    _assert_both_stranded(run_cli("apply", cwd=root))


def test_view_reports_each_stranded_constructor(project, tmp_path):
    """The same from ``jm view``, re-adding a removed view elsewhere."""
    root = tmp_path / "p"
    _with_second_core(project, root)
    _jm("remove", "view", "Opt", "--object", "v", "--force", cwd=root)
    r = run_cli(
        "view",
        "v",
        "Opt",
        "--module",
        "mod",
        "--create-fn",
        "p_v_opt",
        "--create-core",
        "w",
        "--init-param",
        "taps:float[][]:optional:p_v_opt_with",
        cwd=root,
    )
    _assert_both_stranded(r)
