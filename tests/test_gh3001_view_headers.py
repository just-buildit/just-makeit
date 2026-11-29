"""gh-3001: what a view declares reaches the header that has to see it.

A capsule param's foreign type comes from the ``header`` it names. An
object's params carried that include into its sacred ``_core.h``
(``_config.param_headers``); a view's did not, so ``jm view`` with a
capsule init-param, or a view method declared in the manifest, wrote a
``_core.h`` / ``_core.c`` naming a type nothing declared and the scaffold
did not build.

A view's own ``init_params`` are its ``create_fn``'s prototype, so their
headers go where that is declared: the parent, or the ``create_core``
object. A view's method params go to the parent, whose core holds every view
method. Each line is jm's, tagged for gh-2962's removal.

A view method or property added by editing the manifest also got no
prototype in the module object's header, only a call and a stub.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from _cmake import PYTHON3_ARG
from _compilers import default_cc
from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC
from just_makeit import _textio

_NEEDS_BUILD = pytest.mark.skipif(
    shutil.which("cmake") is None or default_cc() is None,
    reason="needs cmake and a compiler",
)

FOREIGN = "demo/tlm/tlm.h"
TAGGED = f'#include "{FOREIGN}" /* jm:header {FOREIGN} */'
SPEC = f"t:tlm_t *:capsule:demo.tlm:{FOREIGN}"
PARAM = {
    "name": "t",
    "type": "tlm_t *",
    "capsule": "demo.tlm",
    "header": FOREIGN,
}


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def _project(tmp_path: Path) -> Path:
    """``dsp.lo``, and the header a capsule param's type comes from."""
    _jm(tmp_path, "new", "demo")
    root = tmp_path / "demo"
    _jm(root, "module", "dsp")
    _jm(root, "object", "lo", "--module", "dsp")
    path = INC.resolve(root, FOREIGN)
    path.parent.mkdir(parents=True)
    _textio.write_text(
        path,
        "#ifndef TLM_H\n#define TLM_H\ntypedef struct tlm tlm_t;\n#endif\n",
    )
    return root


def _view(root: Path, *extra: str, module: str = "dsp") -> None:
    _jm(
        root,
        *("view", "lo", "Slow", "--module", module),
        *("--create-fn", "demo_lo_slow", *extra),
    )


def _edit_view(root: Path, **keys) -> None:
    cfg = C.load(root)
    cfg["lo"]["views"][0].update(keys)
    C.save(root, cfg)


def _apply_view_edit(root: Path) -> None:
    """Delete the view's fragment, so it is rendered from the manifest."""
    (INC.src_path(root, "dsp") / "dsp_ext_slow.c").unlink()
    _jm(root, "apply")


def _lines(root: Path, obj: str = "lo") -> "list[str]":
    text = INC.core_h(root, obj).read_text(encoding="utf-8")
    return [ln for ln in text.splitlines() if FOREIGN in ln]


def _build(root: Path) -> None:
    build = root / "build"
    for cmd in (
        ["cmake", "-S", root, "-B", build, PYTHON3_ARG],
        ["cmake", "--build", build],
    ):
        r = subprocess.run(
            [str(c) for c in cmd], capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr


def _method(name: str, *params: dict) -> dict:
    return {
        "name": name,
        "arg_type": "void",
        "return_type": "void",
        "params": list(params),
    }


# -- the view's constructor --------------------------------------------------


def test_jm_view_includes_its_init_params_header(tmp_path: Path) -> None:
    """The verb alone: no ``apply`` is needed for the header to parse."""
    root = _project(tmp_path)
    _view(root, "--init-param", SPEC)
    assert _lines(root) == [TAGGED]
    _jm(root, "status", "--check")


def test_apply_includes_it_for_a_view_declared_by_hand(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path)
    _view(root)
    assert _lines(root) == []
    _edit_view(root, init_params=[PARAM])
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode != 0 and "lo_core.h" in r.stdout, r.stdout
    _jm(root, "apply")
    assert _lines(root) == [TAGGED]


@_NEEDS_BUILD
def test_a_view_with_a_capsule_init_param_builds(tmp_path: Path) -> None:
    """The issue's case A."""
    root = _project(tmp_path)
    _view(root, "--init-param", SPEC)
    _jm(root, "apply")
    _build(root)


@_NEEDS_BUILD
def test_regenerate_keeps_the_view_building(tmp_path: Path) -> None:
    """The header is rendered anew, with the view not yet replayed."""
    root = _project(tmp_path)
    _view(root, "--init-param", SPEC)
    _jm(root, "regenerate", "lo", "--force")
    assert _lines(root) == [TAGGED]
    _jm(root, "status", "--check")
    _build(root)


# -- the view's methods ------------------------------------------------------


def test_apply_includes_a_view_method_params_header(tmp_path: Path) -> None:
    """The issue's case B."""
    root = _project(tmp_path)
    _view(root)
    _edit_view(root, methods=[_method("vpush", PARAM)])
    _apply_view_edit(root)
    assert _lines(root) == [TAGGED]


@_NEEDS_BUILD
def test_a_view_method_with_a_capsule_param_builds(tmp_path: Path) -> None:
    """The issue's case B."""
    root = _project(tmp_path)
    _view(root)
    _edit_view(root, methods=[_method("vpush", PARAM)])
    _apply_view_edit(root)
    _build(root)


#: A view's own member added in the manifest, and the prototype it is owed.
MANIFEST_MEMBERS = {
    "method": (
        {"methods": [_method("vpush")]},
        "void demo_lo_vpush(demo_lo_state_t *state);",
    ),
    "signature-override": (
        {"methods": [{**_method("reset"), "fn": "demo_lo_reset_slow"}]},
        "void demo_lo_reset_slow(demo_lo_state_t *state);",
    ),
    "variable-output": (
        {
            "methods": [
                {
                    "name": "vdrain",
                    "arg_type": "void",
                    "return_type": "float",
                    "variable_output": True,
                }
            ]
        },
        "size_t demo_lo_vdrain_max_out(demo_lo_state_t *state, size_t n);",
    ),
    "property": (
        {"properties": [{"name": "vlevel", "type": "int"}]},
        "int demo_lo_get_vlevel(const demo_lo_state_t *state);",
    ),
    "writable-property": (
        {"properties": [{"name": "vgain", "type": "int", "writable": True}]},
        "void demo_lo_set_vgain(demo_lo_state_t *state, int val);",
    ),
}


def _flat(root: Path, obj: str = "lo") -> str:
    text = INC.core_h(root, obj).read_text(encoding="utf-8")
    return " ".join(text.split())


@pytest.mark.parametrize("case", MANIFEST_MEMBERS)
def test_a_view_member_added_in_the_manifest_is_declared(
    tmp_path: Path, case: str
) -> None:
    keys, proto = MANIFEST_MEMBERS[case]
    root = _project(tmp_path)
    _view(root)
    _edit_view(root, **keys)
    _apply_view_edit(root)
    assert _flat(root).count(proto) == 1, _flat(root)
    _jm(root, "status", "--check")
    _jm(root, "apply")
    assert _flat(root).count(proto) == 1, _flat(root)


def test_status_reports_a_view_prototype_that_is_missing(
    tmp_path: Path,
) -> None:
    """A tree an earlier jm applied: the stub is there, the prototype not."""
    root = _project(tmp_path)
    _view(root)
    _edit_view(root, methods=[_method("vpush")])
    _apply_view_edit(root)
    h = INC.core_h(root, "lo")
    lines = h.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [ln for ln in lines if "demo_lo_vpush(" not in ln]
    assert len(kept) < len(lines), lines
    _textio.write_text(h, "".join(kept))
    r = run_cli("status", "--check", cwd=root)
    assert r.returncode != 0 and "lo_core.h" in r.stdout, r.stdout


def test_a_property_the_view_overrides_is_declared_once(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path)
    cfg = C.load(root)
    cfg["lo"]["properties"] = [{"name": "level", "type": "int"}]
    C.save(root, cfg)
    _view(root)
    _edit_view(
        root, properties=[{"name": "level", "type": "int", "doc": "Mine."}]
    )
    _apply_view_edit(root)
    proto = "int demo_lo_get_level(const demo_lo_state_t *state);"
    assert _flat(root).count(proto) == 1, _flat(root)


@_NEEDS_BUILD
def test_the_view_members_build(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _view(root)
    keys: dict = {}
    for members, _proto in MANIFEST_MEMBERS.values():
        for key, rows in members.items():
            keys.setdefault(key, []).extend(rows)
    _edit_view(root, **keys)
    _apply_view_edit(root)
    _build(root)


#: A container property's keys, and the accessors its binding calls.
CONTAINERS = {
    "dict": (
        {"name": "tags", "type": "dict", "value_type": "int"},
        (
            "size_t demo_lo_num_tags(const demo_lo_state_t *state);",
            "const char *demo_lo_tags_key(",
            "int demo_lo_tags_value(",
        ),
    ),
    "named": (
        {
            "name": "rows",
            "type": "list",
            "value_type": "const char *",
            "count_fn": "demo_lo_row_count",
            "value_fn": "demo_lo_row_at",
        },
        (
            "size_t demo_lo_row_count(const demo_lo_state_t *state);",
            "const char *demo_lo_row_at(",
        ),
    ),
    "object-values": (
        {"name": "meta", "type": "tuple"},
        ("size_t demo_lo_num_meta(",),
    ),
}


@pytest.mark.parametrize("where", ["object", "view"])
@pytest.mark.parametrize("case", CONTAINERS)
def test_a_container_added_in_the_manifest_is_declared(
    tmp_path: Path, case: str, where: str
) -> None:
    """A module object's, and a view's: ``jm property`` declares these."""
    prop, protos = CONTAINERS[case]
    root = _project(tmp_path)
    if where == "view":
        _view(root)
        _edit_view(root, properties=[prop])
        _apply_view_edit(root)
    else:
        cfg = C.load(root)
        cfg["lo"]["properties"] = [prop]
        C.save(root, cfg)
        _jm(root, "apply")
    for proto in protos:
        assert _flat(root).count(proto) == 1, _flat(root)
    _jm(root, "status", "--check")


@_NEEDS_BUILD
def test_scalar_containers_added_in_the_manifest_build(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path)
    cfg = C.load(root)
    cfg["lo"]["properties"] = [
        CONTAINERS["dict"][0],
        CONTAINERS["named"][0],
    ]
    C.save(root, cfg)
    _jm(root, "apply")
    _build(root)


# -- views in another module, and create_core --------------------------------


def _hosted(tmp_path: Path) -> Path:
    """Module ``far``, with ``burst`` linking ``lo``."""
    root = _project(tmp_path)
    _jm(root, "module", "far")
    _jm(root, "object", "burst", "--module", "far")
    cfg = C.load(root)
    cfg["burst"]["depends_on"] = [{"name": "lo", "link": True}]
    C.save(root, cfg)
    _jm(root, "apply")
    return root


@pytest.mark.parametrize("home", ["lo", "burst"])
def test_a_hosted_views_header_goes_where_its_ctor_is(
    tmp_path: Path, home: str
) -> None:
    root = _hosted(tmp_path)
    where = ("--create-core", home) if home == "burst" else ()
    _view(root, "--init-param", SPEC, *where, module="far")
    other = "burst" if home == "lo" else "lo"
    assert _lines(root, home) == [TAGGED]
    assert _lines(root, other) == []
    _jm(root, "apply")
    assert _lines(root, home) == [TAGGED]
    assert _lines(root, other) == []
    _jm(root, "status", "--check")


@_NEEDS_BUILD
@pytest.mark.parametrize("home", ["lo", "burst"])
def test_a_hosted_view_builds(tmp_path: Path, home: str) -> None:
    root = _hosted(tmp_path)
    where = ("--create-core", home) if home == "burst" else ()
    _view(root, "--init-param", SPEC, *where, module="far")
    _jm(root, "apply")
    _build(root)


@_NEEDS_BUILD
def test_a_hosted_views_method_builds(tmp_path: Path) -> None:
    """The method is the parent's core's, whichever module the class is in."""
    root = _hosted(tmp_path)
    _view(root, module="far")
    _edit_view(root, methods=[_method("vpush", PARAM)])
    (INC.src_path(root, "far") / "far_ext_slow.c").unlink()
    _jm(root, "apply")
    assert _lines(root) == [TAGGED]
    assert _lines(root, "burst") == []
    _build(root)


# -- taking it back ----------------------------------------------------------


@pytest.mark.parametrize("home", ["lo", "burst"])
def test_removing_the_view_keeps_the_include_and_says_so(
    tmp_path: Path, home: str
) -> None:
    """jm never removes a param header's include (gh-2962): the
    constructor `remove view` leaves is still spelled with its type."""
    root = _hosted(tmp_path)
    where = ("--create-core", home) if home == "burst" else ()
    _view(root, "--init-param", SPEC, *where, module="far")
    out = _jm(root, "remove", "view", "Slow", "--object", "lo", "--force")
    assert _lines(root, home) == [TAGGED], out
    rel = INC.core_h(root, home).relative_to(root).as_posix()
    assert f'#include "{FOREIGN}" stays in {rel}' in out, out
    _jm(root, "apply")
    assert _lines(root, home) == [TAGGED]
    assert "UNLINKED INCLUDE" in _jm(root, "status")


@_NEEDS_BUILD
def test_a_project_still_builds_after_remove_view(tmp_path: Path) -> None:
    """The constructor stays, spelled with `tlm_t`: so does its include."""
    root = _project(tmp_path)
    _view(root, "--init-param", SPEC)
    _jm(root, "remove", "view", "Slow", "--object", "lo", "--force")
    _build(root)
