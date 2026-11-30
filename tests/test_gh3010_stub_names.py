"""Every class a generated ``.pyi`` names is declared or imported (gh-3010).

An ``object`` init-param is annotated with the referenced class. The
standalone stub imported it; a module's never did, so a consumer in another
module read ``def __init__(self, s: Src)`` with no ``Src`` anywhere, and
``status --check`` passed: both sides of its comparison are jm's render.
Two shapes beside it: a view registered in another module was imported from
its parent's, and a class named like one the stub declares was annotated as
that one.

GATE, over one project holding every producer kind a reference can name
(a module object, a view registered elsewhere, a standalone object, a
handle, a composer) and every stub that can consume one: each name in every
``.pyi`` jm wrote is bound in that file, each import from the project finds
the name where it points, and each constructor annotation resolves to the
producer the manifest names. ``test_gh3010_stub_names_mypy.py`` reads the
same tree with mypy.
"""

from __future__ import annotations

import ast
import builtins
from pathlib import Path

import pytest

from _jmrun import run_cli
from just_makeit import _config as C
from just_makeit import _incpath as INC

PKG = "p"


def _ok(root: Path, *argv: str) -> None:
    r = run_cli(*argv, cwd=root)
    assert r.returncode == 0, (argv, (r.stdout + r.stderr)[-3000:])


def _lends(root: Path, obj: str, *module: str) -> None:
    _ok(root, "property", obj, "_capsule", *module, "--type", "capsule",
        "--capsule", f"{PKG}.{obj}")  # fmt: skip


#: A handle and a composer that publish a capsule, as their manifest tables.
_HANDLE = {
    "kind": "handle",
    "backing": "wr",
    "package": "hnd",
    "type_name": "Writer",
    "create_fn": "wr_open",
    "close_fn": "wr_close",
    "capsule": f"{PKG}.wr",
    "create_args": [{"name": "path", "type": "path"}],
}
_COMPOSER = {
    "kind": "composer",
    "backing": "wfm_compose",
    "header": "wfm/wfm.h",
    "capsule": f"{PKG}.wc",
    "segment": {
        "struct": "wfm_seg_t",
        # Named like the class its source binds below.
        "type_name": "A1src",
        "fields": [{"name": "n", "type": "size_t"}],
    },
    "source": {
        "object": "synth",
        "struct": "wfm_src_t",
        "type_name": "Synth",
        "fields": [
            {"name": "freq", "type": "double"},
            # An owned copy of another component's state.
            {
                "name": "held",
                "object": "a1src",
                "copy_fn": "a_copy",
                "free_fn": "a_free",
                "parse_fn": "a_parse",
                "format_fn": "a_format",
            },
        ],
    },
}

#: ``{consumer class: {annotation's class: where it is declared}}``: the
#: file, relative to ``src/<pkg>``, each stub's constructor must reach.
EXPECT = {
    ("dsp/dsp.pyi", "FromModule"): ("A1src", "a0gen/a0gen.pyi"),
    ("dsp/dsp.pyi", "FromView"): ("Away", "away/away.pyi"),
    ("dsp/dsp.pyi", "FromSolo"): ("A1solo", "a1solo.pyi"),
    ("dsp/dsp.pyi", "FromHandle"): ("Writer", "hnd/wr.pyi"),
    ("dsp/dsp.pyi", "FromComposer"): ("Composer", "wc/wc.pyi"),
    ("dsp/dsp.pyi", "FromSibling"): ("A2base", "dsp/dsp.pyi"),
    ("dsp/dsp.pyi", "ViewOfBase"): ("A1src", "a0gen/a0gen.pyi"),
    ("away/away.pyi", "Foreign"): ("A1src", "a0gen/a0gen.pyi"),
    ("clash/clash.pyi", "Consumer"): ("p_a0gen_A1src", "a0gen/a0gen.pyi"),
    ("z_from_module.pyi", "ZFromModule"): ("A1src", "a0gen/a0gen.pyi"),
    ("z_from_view.pyi", "ZFromView"): ("Away", "away/away.pyi"),
    ("z_from_handle.pyi", "ZFromHandle"): ("Writer", "hnd/wr.pyi"),
    ("z_from_composer.pyi", "ZFromComposer"): ("Composer", "wc/wc.pyi"),
    # A standalone class named like the one it consumes.
    ("z_shadow.pyi", "A1src"): ("a0gen_A1src", "a0gen/a0gen.pyi"),
}


def build(where: Path) -> Path:
    """The fixture project; also read by the mypy face."""
    _ok(where, "new", PKG)
    root = where / PKG
    for mod in ("a0gen", "dsp", "away", "clash"):
        _ok(root, "module", mod)
    _ok(root, "object", "a1src", "--module", "a0gen")
    _lends(root, "a1src", "--module", "a0gen")
    _ok(root, "object", "a1other", "--module", "a0gen")
    _lends(root, "a1other", "--module", "a0gen")
    _ok(root, "view", "a1other", "Away", "--module", "away",
        "--create-fn", f"{PKG}_other_away")  # fmt: skip
    _ok(root, "object", "a1solo")
    _lends(root, "a1solo")

    cfg = C.load(root)
    cfg["module"]["wr"] = {
        **_HANDLE,
        "package": "hnd",
        "header": INC.include("wr/wr.h", root),
    }
    cfg["module"]["wc"] = dict(_COMPOSER)
    C.save(root, cfg)
    _ok(root, "apply")

    def consumer(name: str, ref: str, *module: str) -> None:
        _ok(root, "object", name, *module, "--init-param", f"s:object:{ref}")

    dsp = ("--module", "dsp")
    _ok(root, "object", "a2base", *dsp)
    _lends(root, "a2base", *dsp)
    consumer("from_module", "a1src", *dsp)
    consumer("from_view", "a1other.Away", *dsp)
    consumer("from_solo", "a1solo", *dsp)
    consumer("from_handle", "wr", *dsp)
    consumer("from_composer", "wc", *dsp)
    consumer("from_sibling", "a2base", *dsp)
    _ok(root, "view", "a2base", "ViewOfBase", *dsp, "--create-fn",
        f"{PKG}_base_view", "--init-param", "s:object:a1src")  # fmt: skip
    _ok(root, "view", "a2base", "Foreign", "--module", "away", "--create-fn",
        f"{PKG}_base_foreign", "--init-param", "s:object:a1src")  # fmt: skip
    # A module that declares its own `A1src` and consumes the other one.
    _ok(root, "object", "mine", "--module", "clash")
    _ok(root, "view", "mine", "A1src", "--module", "clash", "--create-fn",
        f"{PKG}_mine_src")  # fmt: skip
    consumer("consumer", "a1src", "--module", "clash")
    consumer("z_from_module", "a1src")
    consumer("z_from_view", "a1other.Away")
    consumer("z_from_handle", "wr")
    consumer("z_from_composer", "wc")
    consumer("z_shadow", "a1src")
    cfg = C.load(root)
    cfg["z_shadow"]["class_name"] = "A1src"
    C.save(root, cfg)
    _ok(root, "apply")
    return root


@pytest.fixture(scope="module")
def tree(tmp_path_factory) -> Path:
    return build(tmp_path_factory.mktemp("gh3010")) / "src" / PKG


def _statements(body: list):
    for node in body:
        yield node
        if isinstance(node, ast.If):
            yield from _statements(node.body + node.orelse)


def _binds(body: list) -> "dict[str, ast.stmt]":
    """``{name: statement}`` for every name *body* binds."""
    out: "dict[str, ast.stmt]" = {}
    for node in _statements(body):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                out[a.asname or a.name.split(".")[0]] = node
        elif isinstance(
            node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            out[node.name] = node
        elif isinstance(node, ast.AnnAssign):
            out[getattr(node.target, "id", "")] = node
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                out[getattr(t, "id", "")] = node
    return out


def _names(ann: "ast.expr | None"):
    """Every name an annotation reads, forward references included."""
    if ann is None:
        return
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        yield from _names(ast.parse(ann.value, mode="eval").body)
        return
    if isinstance(ann, ast.Name):
        yield ann.id
        return
    if isinstance(ann, ast.Subscript) and ast.unparse(ann.value) == "Literal":
        yield "Literal"
        return
    for child in ast.iter_child_nodes(ann):
        if isinstance(child, ast.expr):
            yield from _names(child)


def undefined_names(text: str) -> "set[str]":
    """The names *text*'s annotations, bases and decorators read and
    nothing in it binds."""
    module = ast.parse(text)
    top = set(_binds(module.body)) | set(dir(builtins))
    out: "set[str]" = set()

    def walk(body: list, scope: set) -> None:
        for node in _statements(body):
            if isinstance(node, ast.ClassDef):
                for e in node.bases + node.decorator_list:
                    out.update(set(_names(e)) - scope)
                walk(node.body, scope | set(_binds(node.body)))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = node.args
                anns = [
                    p.annotation
                    for p in a.posonlyargs
                    + a.args
                    + a.kwonlyargs
                    + [a.vararg, a.kwarg]
                    if p is not None
                ]
                for e in anns + [node.returns]:
                    out.update(set(_names(e)) - scope)
                for d in node.decorator_list:
                    # `@x.setter` names the property above it.
                    out.update(set(_names(d)) - scope)
            elif isinstance(node, ast.AnnAssign):
                out.update(set(_names(node.annotation)) - scope)

    walk(module.body, top)
    return out


def _target(tree: Path, pyi: Path, node: ast.ImportFrom) -> "Path | None":
    """The file an in-project ``from ... import`` reads, or None if *node*
    imports from outside the project."""
    parts = (node.module or "").split(".")
    if node.level:
        base = pyi.parent
        for _ in range(node.level - 1):
            base = base.parent
    elif parts[0] == tree.name:
        base, parts = tree, parts[1:]
    else:
        return None
    where = base.joinpath(*parts)
    stub = where.with_suffix(".pyi")
    return stub if stub.is_file() else where / "__init__.py"


def declared_in(tree: Path, pyi: Path, name: str) -> "Path | None":
    """The ``.pyi`` that declares the class *name* means in *pyi*."""
    node = _binds(ast.parse(pyi.read_text(encoding="utf-8")).body).get(name)
    if isinstance(node, ast.ClassDef):
        return pyi
    if not isinstance(node, ast.ImportFrom):
        return None
    original = next(a.name for a in node.names if (a.asname or a.name) == name)
    target = _target(tree, pyi, node)
    if target is None or not target.is_file():
        return None
    if target.name == "__init__.py":
        # A package re-exports its extension's classes from the stub.
        init = ast.parse(target.read_text(encoding="utf-8"))
        again = _binds(init.body).get(original)
        if not isinstance(again, ast.ImportFrom):
            return None
        target = _target(tree, target, again)
        if target is None or not target.is_file():
            return None
    return (
        target
        if original
        in _binds(ast.parse(target.read_text(encoding="utf-8")).body)
        else None
    )


def test_the_checker_sees_an_unbound_name():
    assert undefined_names(
        "from x import A\nclass C:\n    def f(self, a: A, s: 'Src') -> B: ..."
    ) == {"Src", "B"}


def test_no_stub_names_what_it_does_not_bind(tree: Path):
    stubs = sorted(tree.rglob("*.pyi"))
    assert len(stubs) >= 10, stubs
    bad = {
        p.relative_to(tree).as_posix(): sorted(missing)
        for p in stubs
        if (missing := undefined_names(p.read_text(encoding="utf-8")))
    }
    assert not bad, bad


def test_every_project_import_finds_its_name(tree: Path):
    bad = []
    for pyi in sorted(tree.rglob("*.pyi")):
        for node in ast.parse(pyi.read_text(encoding="utf-8")).body:
            if not isinstance(node, ast.ImportFrom):
                continue
            if _target(tree, pyi, node) is None:
                continue
            bad += [
                (pyi.relative_to(tree).as_posix(), ast.unparse(node))
                for a in node.names
                if declared_in(tree, pyi, a.asname or a.name) is None
            ]
    assert not bad, bad


@pytest.mark.parametrize("stub, cls", sorted(EXPECT))
def test_the_annotation_means_the_referenced_class(
    tree: Path, stub: str, cls: str
):
    wanted, home = EXPECT[stub, cls]
    pyi = tree / stub
    node = _binds(ast.parse(pyi.read_text(encoding="utf-8")).body)[cls]
    init = _binds(node.body)["__init__"]
    (param,) = [a for a in init.args.args if a.arg == "s"]
    used = [n for n in _names(param.annotation) if n != "None"]
    assert len(used) == 1, ast.unparse(init)
    found = declared_in(tree, pyi, used[0])
    assert found == tree / home, (ast.unparse(init), found)
    # The name too: a class the stub declares is never imported again, and
    # only a taken name is bound under another.
    assert used[0] == wanted, used


def test_a_class_home_is_read_from_the_whole_manifest():
    """A replay holds only what it has reached (gh-3003): the view that
    moves the class must still be seen."""
    part = {"module": {"a": {"objects": ["o"]}, "b": {"objects": []}}}
    part["o"] = {}
    whole = {**part, "o": {"views": [{"class_name": "V", "module": "b"}]}}
    with C.replay_manifest(whole):
        assert C.object_ref_home(part, "o.V") == "b"


def test_a_composer_field_means_the_bound_class(tree: Path):
    """The composer declares an ``A1src`` of its own (its segment)."""
    pyi = tree / "wc" / "wc.pyi"
    stub = ast.parse(pyi.read_text(encoding="utf-8"))
    init = _binds(_binds(stub.body)["Synth"].body)["__init__"]
    (arg,) = [
        a for a in init.args.args + init.args.kwonlyargs if a.arg == "held"
    ]
    (used,) = [n for n in _names(arg.annotation) if n not in ("None", "str")]
    assert declared_in(tree, pyi, used) == tree / "a0gen" / "a0gen.pyi", used


def test_status_agrees_with_what_was_written(tree: Path):
    r = run_cli("status", "--check", cwd=tree.parent.parent)
    assert r.returncode == 0, r.stdout + r.stderr
