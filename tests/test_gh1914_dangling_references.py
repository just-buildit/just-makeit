"""gh-1914: a name that refers to no declaration is refused, not dropped.

A ``[[<obj>.init_groups]]`` row naming no ``[[group]]`` was skipped by the
expansion: ``status``, ``config`` and ``apply`` all exited 0 and the
constructor simply lacked the params. Measured with a real ``apply``, the
same held for a property's ``codec`` (on a property that is not a container),
an ``enum`` in a handle or composer module (an empty choice table), any
``enum`` in a capsule module (nothing), a composer ``ranged`` row naming no
field, and a composer discriminant or factory that no call could satisfy.

A value jm passes through to C is left alone: the compiler names a typo.

``composes`` and ``[module.X.oo] emit`` were accepted and read by nothing;
they are now reported as unread keys.
"""

from __future__ import annotations

import copy
import shutil
import sys
from pathlib import Path

import pytest
from _jmrun import run_cli
from test_capsule_apply import _capsule_module
from test_composer_apply import _composer_module
from test_handle_apply import _ring_module

SRC = Path(__file__).parent.parent / "src"
sys.path.insert(0, SRC.as_posix())

from just_makeit import _config as C  # noqa: E402

_ENUM = {"name": "wfm_type", "values": ["tone", "noise", "pn"]}


def _jm(root: Path, *args: str) -> None:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, (args, r.stdout, r.stderr)


@pytest.fixture(scope="module")
def projects(tmp_path_factory) -> "dict[str, Path]":
    """One applied, clean project per face that holds a reference."""
    base = tmp_path_factory.mktemp("gh1914")
    out = {}
    for kind, mod, factory in (
        ("object", "", None),
        ("handle", "ringbuf", _ring_module),
        ("capsule", "ddc_fn", _capsule_module),
        ("composer", "wfm_compose", _composer_module),
    ):
        root = base / kind
        _jm(
            base,
            "new",
            "p",
            str(root),
            "--object",
            "g",
            "--state",
            "gain:double:1.0",
        )
        if factory:
            cfg = C.load(root)
            cfg.setdefault("enum", []).append(copy.deepcopy(_ENUM))
            cfg.setdefault("module", {})[mod] = factory()
            C.save(root, cfg)
        else:
            _jm(root, "module", "m")
            _jm(
                root,
                "function",
                "peaks",
                "--module",
                "m",
                "--param",
                "n:int",
                "--return-type",
                "int",
            )
        _jm(root, "apply")
        out[kind] = root
    return out


def _comp(cfg: dict) -> dict:
    return cfg["module"]["wfm_compose"]


def _group_row(row: dict):
    def mutate(cfg):
        cfg["group"] = [
            {
                "name": "freq",
                "fields": [{"name": "hz", "type": "double", "default": "1.0"}],
            }
        ]
        cfg["g"]["init_groups"] = [row]

    return mutate


def _enum_row(table):
    """Point ``table(cfg)``, a manifest row, at an undeclared enum."""

    def mutate(cfg):
        table(cfg)["enum"] = "nosuch"

    return mutate


def _records(cap: str):
    """The module function, returning a list of records capped by *cap*."""

    def mutate(cfg):
        cfg["module"]["m"]["functions"][0].update(
            return_type="peak_t",
            result_fields=[{"name": "at", "type": "int"}],
            max_results_param=cap,
        )

    return mutate


def _oo(**keys):
    return lambda cfg: _comp(cfg)["oo"].update(keys)


def _declared_capsule_enum(cfg) -> None:
    cfg.setdefault("enum", []).append(copy.deepcopy(_ENUM))
    cfg["module"]["ddc_fn"]["init_params"][0]["enum"] = "wfm_type"


def _added(rows, row: dict) -> dict:
    rows.append(row)
    return row


#: case -> (project, mutation, what the refusal must say)
CASES = {
    "init_group-unknown": (
        "object",
        _group_row({"group": "nosuch", "prefix": "rx"}),
        '[[g.init_groups]] row 1: `group = "nosuch"` names no [[group]]. '
        "Declared groups: freq.",
    ),
    "init_group-no-registry": (
        "object",
        lambda c: c["g"].__setitem__("init_groups", [{"group": "nosuch"}]),
        "Declared groups: (none declared).",
    ),
    "init_group-not-a-string": (
        "object",
        _group_row({"group": ["freq"]}),
        "[[g.init_groups]] row 1",
    ),
    "init_group-no-key": (
        "object",
        _group_row({"prefix": "rx"}),
        "[[g.init_groups]] row 1: no `group`",
    ),
    "scalar-property-codec": (
        "object",
        lambda c: c["g"].__setitem__(
            "properties", [{"name": "q", "codec": "nosuch"}]
        ),
        "g.q: property references codec 'nosuch'",
    ),
    "view-property-codec": (
        "object",
        lambda c: c["g"].__setitem__(
            "views",
            [
                {
                    "class_name": "V",
                    "properties": [{"name": "q", "codec": "nosuch"}],
                }
            ],
        ),
        "g.q: property references codec 'nosuch'",
    ),
    "handle-method-arg-enum": (
        "handle",
        _enum_row(lambda c: c["module"]["ringbuf"]["methods"][0]["args"][0]),
        "module.ringbuf.methods[0].args[0]",
    ),
    "handle-create-arg-enum": (
        "handle",
        _enum_row(lambda c: c["module"]["ringbuf"]["create_args"][0]),
        "module.ringbuf.create_args[0] ('capacity')",
    ),
    "handle-getter-field-enum": (
        "handle",
        _enum_row(lambda c: c["module"]["ringbuf"]["getters"][0]["fields"][0]),
        "module.ringbuf.getters[0].fields[0]",
    ),
    "capsule-init-param-enum": (
        "capsule",
        _enum_row(lambda c: c["module"]["ddc_fn"]["init_params"][0]),
        "module.ddc_fn.init_params[0] ('norm_freq'): "
        '`enum = "nosuch"` is not read',
    ),
    "capsule-property-enum": (
        "capsule",
        _enum_row(lambda c: c["module"]["ddc_fn"]["properties"][0]),
        "module.ddc_fn.properties[0]",
    ),
    "composer-source-field-enum": (
        "composer",
        _enum_row(lambda c: _comp(c)["source"]["fields"][0]),
        "module.wfm_compose.source.fields[0] ('type')",
    ),
    "composer-segment-field-enum": (
        "composer",
        _enum_row(lambda c: _comp(c)["segment"]["fields"][0]),
        "module.wfm_compose.segment.fields[0]",
    ),
    "composer-setting-enum": (
        "composer",
        _enum_row(
            lambda c: _added(
                _comp(c).setdefault("settings", []),
                {
                    "name": "mode",
                    "type": "int",
                    "setter_fn": "set_mode",
                    "getter_fn": "get_mode",
                },
            )
        ),
        "module.wfm_compose.settings[0] ('mode')",
    ),
    "composer-source-ranged": (
        "composer",
        lambda c: _comp(c)["source"].__setitem__(
            "ranged", [{"name": "nosuch", "flag": "R"}]
        ),
        "[module.wfm_compose.source] ranged: 'nosuch'",
    ),
    "composer-segment-ranged": (
        "composer",
        lambda c: _comp(c)["segment"].__setitem__(
            "ranged", [{"name": "nosuch", "flag": "R"}]
        ),
        "[module.wfm_compose.segment] ranged: 'nosuch'",
    ),
    "capsule-declared-enum": (
        "capsule",
        _declared_capsule_enum,
        '`enum = "wfm_type"` is not read',
    ),
    "composer-discriminant": (
        "composer",
        _oo(discriminant="nosuch"),
        '[module.wfm_compose.oo] `discriminant = "nosuch"` names no source '
        "field.",
    ),
    # Refused with no factories too: the key names a field or nothing.
    "composer-discriminant-no-factories": (
        "composer",
        _oo(discriminant="nosuch", factories=[]),
        '`discriminant = "nosuch"` names no source field.',
    ),
    "composer-factory-value": (
        "composer",
        _oo(factories=["tone", "nosuch"]),
        "factory 'nosuch' is not a value of [[enum]] 'wfm_type'",
    ),
    "composer-discriminant-no-enum": (
        "composer",
        _oo(discriminant="freq"),
        "that source field has no `enum`",
    ),
}


@pytest.mark.parametrize("command", ["status", "config", "apply"])
@pytest.mark.parametrize("case", sorted(CASES))
def test_a_dangling_reference_is_refused(
    projects, tmp_path, case: str, command: str
) -> None:
    kind, mutate, says = CASES[case]
    root = tmp_path / "t"
    shutil.copytree(projects[kind], root)
    cfg = C.load(root)
    mutate(cfg)
    C.save(root, cfg)
    r = run_cli(command, cwd=root)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert says in out, out
    assert "Traceback" not in out, out


def test_a_template_instance_row_is_checked(projects, tmp_path) -> None:
    """After the unfolding: the row is the template's, named by instance."""
    root = tmp_path / "t"
    shutil.copytree(projects["object"], root)
    manifest = root / C.FILENAME
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + "\n[template.t]\nno_state = true\n"
        'init_groups = [{ group = "nosuch" }]\n'
        'instances = [{ id = "a_1" }]\n',
        encoding="utf-8",
    )
    r = run_cli("status", cwd=root)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "[[a_1.init_groups]]" in r.stdout + r.stderr


def test_a_declared_group_still_expands(projects, tmp_path) -> None:
    root = tmp_path / "t"
    shutil.copytree(projects["object"], root)
    cfg = C.load(root)
    _group_row({"group": "freq", "prefix": "rx"})(cfg)
    C.save(root, cfg)
    _jm(root, "apply")
    header = next(root.glob("native/inc/**/g/g_core.h"))
    assert "double rx_hz" in header.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "kind, mutate",
    [
        # A factory keyword may be an alias: it is folded onto its field.
        (
            "composer",
            lambda c: (
                _comp(c)["source"]["fields"][0].update(aliases=["kind"]),
                _comp(c)["oo"].update(discriminant="kind"),
            ),
        ),
    ],
    ids=["discriminant-alias"],
)
def test_a_name_that_resolves_is_accepted(
    projects, tmp_path, kind, mutate
) -> None:
    root = tmp_path / "t"
    shutil.copytree(projects[kind], root)
    cfg = C.load(root)
    mutate(cfg)
    C.save(root, cfg)
    _jm(root, "apply")


@pytest.mark.parametrize("cap", ["n", "64", "N_PEAKS"])
def test_a_capacity_jm_passes_to_c_still_applies(
    projects, tmp_path, cap: str
) -> None:
    """``max_results_param`` is C: a param, a constant or a macro."""
    root = tmp_path / "t"
    shutil.copytree(projects["object"], root)
    cfg = C.load(root)
    _records(cap)(cfg)
    C.save(root, cfg)
    _jm(root, "apply")
    ext = next(root.glob("native/src/m/m_ext.c")).read_text(encoding="utf-8")
    assert f"(size_t){cap}" in ext, ext


@pytest.mark.parametrize(
    "table, key, says",
    [
        (None, "composes", "unknown composer module key `composes`; jm does"),
        ("oo", "emit", "unknown [module.X.oo] key `emit`; jm does not read"),
    ],
)
def test_a_key_nothing_reads_is_reported(
    projects, tmp_path, table, key, says
) -> None:
    """A warning, so a manifest that built still does."""
    root = tmp_path / "t"
    shutil.copytree(projects["composer"], root)
    r = run_cli("status", cwd=root)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert f"`{key}`" not in r.stdout + r.stderr
    cfg = C.load(root)
    (_comp(cfg)[table] if table else _comp(cfg))[key] = "x"
    C.save(root, cfg)
    r = run_cli("status", cwd=root)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert says in r.stdout + r.stderr
